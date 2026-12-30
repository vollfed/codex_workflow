"""Small fail-closed JSON-RPC v2 stdio client for Codex app-server."""

import json
import queue
import subprocess
import threading
import time

from config import VERSION


class ProtocolError(RuntimeError):
    pass


class RPC:
    def __init__(self, command, cwd, timeout, log_path, observer=lambda msg: None):
        self.command, self.cwd, self.timeout = command, cwd, timeout
        self.log_path, self.observer = log_path, observer
        self.messages = queue.Queue()
        self.pending = []
        self.counter = 0
        self.proc = None

    def __enter__(self):
        self.log = self.log_path.open("a", encoding="utf-8")
        try:
            self.proc = subprocess.Popen(
                self.command,
                cwd=self.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.log,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            threading.Thread(target=self._read, daemon=True).start()
            self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "workflow_template",
                        "title": "Workflow Template",
                        "version": VERSION,
                    }
                },
            )
            self.send({"method": "initialized"})
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *exc):
        if self.proc:
            if self.proc.stdin:
                self.proc.stdin.close()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
            if self.proc.stdout:
                self.proc.stdout.close()
        self.log.close()

    def _read(self):
        try:
            for line in self.proc.stdout:
                try:
                    msg = json.loads(line)
                    if isinstance(msg, dict):
                        self.messages.put(msg)
                except ValueError:
                    # Ignore non-JSON startup notices; never execute their contents.
                    pass
        finally:
            self.messages.put(None)

    def send(self, msg):
        try:
            self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise ProtocolError("App-server disconnected") from exc

    def _next(self, deadline):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise queue.Empty
            msg = self.messages.get(timeout=remaining)
        except queue.Empty as exc:
            raise ProtocolError("App-server timed out") from exc
        if msg is None:
            raise ProtocolError("App-server closed its output; inspect runtime/server.log")
        if "method" in msg and "id" in msg:
            # No interactive approvals, credentials, or user inputs are automatically provided.
            method = msg["method"]
            if method in (
                "item/commandExecution/requestApproval",
                "item/fileChange/requestApproval",
            ):
                self.send({"id": msg["id"], "result": {"decision": "decline"}})
            else:
                self.send(
                    {
                        "id": msg["id"],
                        "error": {
                            "code": -32000,
                            "message": "Interactive request not supported by workflow; denied",
                        },
                    }
                )
            return {}
        if "method" in msg:
            self.observer(msg)
        return msg

    def request(self, method, params, timeout=None):
        self.counter += 1
        rid = self.counter
        self.send({"id": rid, "method": method, "params": params})
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            msg = self._next(deadline)
            if msg.get("id") == rid:
                if "error" in msg:
                    raise ProtocolError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            if "method" in msg:
                self.pending.append(msg)

    def wait(self, thread_id, turn_id=None, compact=False):
        deadline = time.monotonic() + self.timeout
        final = ""
        saw_compact = False
        while True:
            msg = self.pending.pop(0) if self.pending else self._next(deadline)
            p = msg.get("params", {})
            if p.get("threadId") != thread_id:
                continue
            if turn_id and p.get("turnId") and p["turnId"] != turn_id:
                continue
            method = msg.get("method")
            if method == "item/completed":
                item = p.get("item", {})
                if item.get("type") == "agentMessage":
                    final = item.get("text", "")
                if item.get("type") == "contextCompaction":
                    saw_compact = True
            if method == "turn/completed":
                turn = p.get("turn", {})
                if turn_id and turn.get("id") != turn_id:
                    continue
                if turn.get("status") != "completed":
                    raise ProtocolError(f"Turn {turn.get('status')}: {turn.get('error')}")
                if compact and not saw_compact:
                    raise ProtocolError("Compaction turn finished without contextCompaction item")
                if not final:
                    for item in turn.get("items", []):
                        if item.get("type") == "agentMessage":
                            final = item.get("text", "")
                return final

    def turn(self, thread_id, prompt, effort="", schema=None, model=None):
        params = {"threadId": thread_id, "input": [{"type": "text", "text": prompt}]}
        if model:
            params["model"] = model
        if effort:
            params["effort"] = effort
        if schema:
            params["outputSchema"] = schema
        result = self.request("turn/start", params)
        return self.wait(thread_id, result["turn"]["id"])

    def compact(self, thread_id):
        # Wait for the actual compaction turn, not simply the immediate RPC ack.
        self.request("thread/compact/start", {"threadId": thread_id})
        self.wait(thread_id, compact=True)
