#!/usr/bin/env python3
"""Portable, serial Codex workflow. Run from any directory."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from activity import append_event, timestamp
from budget import count, file_rows
from config import VERSION, configured_model, efforts, load_config, model_id, models
from limits import merge_limits
from monitoring import item_phase, record_test
from rpc import RPC, ProtocolError
from usage import record as record_usage

WF = Path(__file__).resolve().parent
ROOT = WF.parent
RT = WF / "runtime"
TASKS = WF / "tasks"
try:
    CFG = load_config(WF / "workflow.toml")
except ValueError as exc:
    raise SystemExit(str(exc)) from None
RT.mkdir(exist_ok=True)
TASKS.mkdir(exist_ok=True)
(RT / "sessions").mkdir(exist_ok=True)
MEMORY_FILES = ("PROJECT.md", "TREE.md", "DECISIONS.md", "MASTER_STATE.md")
IN_PROGRESS = {"running", "reviewing"}
TERMINAL = {"accepted", "blocked", "rework", "cancelled"}


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def log_event(event, **details):
    try:
        append_event(RT, event, **details)
    except (OSError, ValueError) as exc:
        print(f"Warning: activity journal unavailable: {exc}", file=sys.stderr)


def read(p, default=None):
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def atomic(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=p.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save(p, data):
    atomic(p, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


@contextlib.contextmanager
def lock(name):
    """No automatic stale break (another process could be alive)."""
    p = RT / (name + ".lock")
    try:
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise RuntimeError(f"Busy or stale lock: {p.name}; see README recovery.") from exc
    try:
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        yield
    finally:
        p.unlink(missing_ok=True)


def task_dir(task_id):
    if not re.fullmatch(r"[0-9]{4,8}", str(task_id)):
        raise ValueError("Invalid task ID")
    p = TASKS / str(task_id)
    if not (p / "META.json").is_file() or p.is_symlink():
        raise ValueError(f"No task {task_id}")
    return p


def metas():
    return [read(p) for p in sorted(TASKS.glob("[0-9]*/META.json")) if not p.parent.is_symlink()]


def update(directory, **changes):
    """Persist task changes before publishing the corresponding status event."""
    task = read(directory / "META.json")
    previous = task["status"]
    current = changes.get("status", previous)
    changed_at = now()
    if current != previous:
        apply_task_timing(task, changes, previous, current, changed_at)
    task.update(changes, updated_at=changed_at)
    save(directory / "META.json", task)
    if current != previous:
        log_status_change(task, previous, current)
    return task


def apply_task_timing(task, changes, previous, current, changed_at):
    """Count execution and review separately, excluding time spent in the queue."""

    def seconds_since(start):
        try:
            return max(
                0,
                (
                    dt.datetime.fromisoformat(changed_at) - dt.datetime.fromisoformat(start)
                ).total_seconds(),
            )
        except (TypeError, ValueError):
            return 0

    if previous == "running":
        changes["execution_seconds"] = task.get("execution_seconds", 0) + seconds_since(
            task.get("attempt_started_at")
        )
        changes["worker_finished_at"] = changed_at
    elif previous == "reviewing":
        changes["review_seconds"] = task.get("review_seconds", 0) + seconds_since(
            task.get("review_started_at")
        )
    if current == "running":
        changes.update(
            started_at=task.get("started_at") or changed_at,
            attempt_started_at=changed_at,
            worker_finished_at=None,
            finished_at=None,
        )
    elif current == "verify" and previous == "running":
        changes["worker_finished_at"] = changed_at
    elif current == "reviewing":
        changes["review_started_at"] = changed_at
    elif current in ("accepted", "blocked", "rework", "cancelled"):
        changes["finished_at"] = changed_at
    elif current == "pending":
        changes["finished_at"] = None


def log_status_change(task, previous, current):
    if previous == "reviewing":
        event = {
            "accepted": "master_reviewed",
            "pending": "master_reviewed",
            "rework": "master_reviewed",
            "blocked": "master_reviewed",
            "verify": "review_error",
        }.get(current, "status_changed")
        verdict = {
            "accepted": "accept",
            "pending": "rework",
            "rework": "rework",
            "blocked": "blocked",
        }.get(current)
        log_event(
            event,
            task_id=task["id"],
            status=current,
            verdict=verdict,
            version=task.get("requirements_version", 1),
        )
        if current == "pending":
            log_event("retry_queued", task_id=task["id"], attempt=task["attempts"] + 1)
    else:
        event = {
            "running": "worker_started",
            "verify": "worker_completed",
            "reviewing": "review_started",
            "accepted": "task_accepted",
            "blocked": "worker_blocked" if previous == "running" else "task_blocked",
            "pending": "task_returned",
            "rework": "task_rework",
            "cancelled": "task_cancelled",
        }.get(current, "status_changed")
        log_event(
            event,
            task_id=task["id"],
            status=current,
            version=task.get("requirements_version", 1),
            attempt=task.get("attempts", 0),
        )


def requirements_version(m):
    return int(m.get("requirements_version", 1))


def version_dir(p, v):
    return p / "requirements" / f"v{v:04d}"


def save_requirements_version(p, m, source="initial", clarification=None):
    v = requirements_version(m)
    dest = version_dir(p, v)
    if dest.exists():
        return
    dest.mkdir(parents=True)
    for name in ("TASK.md", "REQUEST.md"):
        src = p / name
        atomic(dest / name, src.read_text(encoding="utf-8") if src.is_file() else m["title"] + "\n")
    save(
        dest / "VERSION.json",
        {
            "version": v,
            "time": now(),
            "source": source,
            "title": m["title"],
            "priority": m["priority"],
            "depends_on": m["depends_on"],
            "clarification": clarification,
        },
    )


def requirements_history(id_):
    p = task_dir(id_)
    m = read(p / "META.json")
    history = []
    for d in sorted((p / "requirements").glob("v*")):
        info = read(d / "VERSION.json")
        if info:
            info["body"] = (
                (d / "TASK.md").read_text(encoding="utf-8") if (d / "TASK.md").is_file() else ""
            )
            info["human_description"] = (
                (d / "REQUEST.md").read_text(encoding="utf-8")
                if (d / "REQUEST.md").is_file()
                else info["title"]
            )
            history.append(info)
    if not history:
        history = [
            {
                "version": requirements_version(m),
                "time": m.get("created_at"),
                "source": "legacy",
                "title": m["title"],
                "priority": m["priority"],
                "depends_on": m["depends_on"],
                "body": (p / "TASK.md").read_text(encoding="utf-8"),
                "human_description": (p / "REQUEST.md").read_text(encoding="utf-8")
                if (p / "REQUEST.md").is_file()
                else m["title"],
            }
        ]
    return history


def failures(task):
    if "failures" in task:
        return int(task["failures"])
    # Old tasks only recorded attempts. Exclude the current unfinished attempt.
    attempts = task.get("attempts", 0)
    if task.get("status") not in {"blocked", "rework", "pending"}:
        attempts -= 1
    return max(0, attempts)


def add_task(title, text, priority=10, depends=None, description=None):
    if not title.strip() or not text.strip():
        raise ValueError("Title and task body are required")
    depends = depends or []
    with lock("queue"):
        existing = metas()
        known = {m["id"] for m in existing}
        if not set(depends) <= known:
            raise ValueError("Dependencies must be existing task IDs")
        idx = max([int(m["id"]) for m in existing] + [0]) + 1
        id_ = f"{idx:04d}"
        p = TASKS / id_
        p.mkdir()
        atomic(p / "TASK.md", text.strip() + "\n")
        atomic(
            p / "REQUEST.md",
            (description.strip() if description and description.strip() else title.strip()) + "\n",
        )
        atomic(p / "STATE.md", "# State\nNot started.\n")
        m = {
            "id": id_,
            "title": title.strip(),
            "status": "pending",
            "priority": priority,
            "depends_on": depends,
            "attempts": 0,
            "total_attempts": 0,
            "failures": 0,
            "requirements_version": 1,
            "created_at": now(),
            "updated_at": now(),
            "thread_id": None,
            "error": None,
        }
        save_requirements_version(p, m)
        save(p / "META.json", m)
        log_event("task_created", task_id=id_, version=1)
    return id_


def ready(m, all_m):
    statuses = {x["id"]: x["status"] for x in all_m}
    return m["status"] == "pending" and all(statuses.get(d) == "accepted" for d in m["depends_on"])


def claim(id_=None):
    with lock("queue"):
        all_m = metas()
        candidates = sorted(
            [m for m in all_m if ready(m, all_m)], key=lambda m: (m["priority"], m["id"])
        )
        if id_ is not None:
            candidates = [m for m in candidates if m["id"] == id_]
        for m in candidates:
            if m["attempts"] >= CFG["worker"]["max_attempts"]:
                update(task_dir(m["id"]), status="blocked", error="Attempt limit reached")
                continue
            return update(
                task_dir(m["id"]),
                status="running",
                attempts=m["attempts"] + 1,
                total_attempts=m.get("total_attempts", m["attempts"]) + 1,
                failures=failures(m),
                error=None,
            )
        return None


def archive_file(p, task_id):
    if p.is_file():
        dest = (
            RT
            / "archive"
            / task_id
            / (dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%f") + "-" + p.name)
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(p, dest)


def git_snapshot(p):
    def git(*args):
        try:
            r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=30)
            return r.stdout.strip() if r.returncode == 0 else "Unavailable"
        except (OSError, subprocess.TimeoutExpired):
            return "Unavailable"

    atomic(
        p,
        "HEAD: "
        + git("rev-parse", "HEAD")
        + "\n\nSTATUS\n"
        + git("status", "--short", "--untracked-files=normal")
        + "\n\nDIFF STAT\n"
        + git("diff", "--stat", "HEAD")
        + "\n",
    )


def nonempty(p):
    return p.is_file() and bool(p.read_text(encoding="utf-8").strip())


def fingerprint(p):
    return (p.stat().st_mtime_ns, p.stat().st_size) if p.is_file() else None


WORKER_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["done", "continue", "blocked"]},
        "summary": {"type": "string"},
    },
    "required": ["status", "summary"],
    "additionalProperties": False,
}
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["accept", "rework", "blocked"]},
        "summary": {"type": "string"},
    },
    "required": ["verdict", "summary"],
    "additionalProperties": False,
}


def structured(text, field, choices):
    try:
        d = json.loads(text)
        if isinstance(d, dict) and d.get(field) in choices and isinstance(d.get("summary"), str):
            return d
    except (ValueError, TypeError):
        pass
    raise ProtocolError(f"Missing or invalid structured {field} response")


class Session:
    """Keep a role's saved state across RPC connections and context restarts."""

    def __init__(
        self,
        key,
        role,
        checkpoint,
        force_new=False,
        stage=None,
        task_id=None,
        sandbox="workspace-write",
        stream=True,
        role_config=None,
    ):
        self.key, self.role, self.checkpoint = key, role, checkpoint
        self.path = RT / "sessions" / (key + ".json")
        self.state = read(
            self.path,
            {
                "key": key,
                "role": role,
                "thread_id": None,
                "threads": {},
                "last_input": None,
                "compactions": 0,
                "restarts": 0,
                "pending_compare": None,
                "active": False,
                "events": [],
            },
        )
        self.force_new = force_new
        self.rpc = None
        self.streamed = False
        self.usage_generation = 0
        self.role_config = role_config or CFG[role]
        self.stage = stage or ("execution" if role == "worker" else "planning")
        self.task_id = task_id or (key.removeprefix("worker-") if role == "worker" else None)
        self.last_message_id = None
        self.message_text = {}
        self.turn_input = None
        self.resumed = False
        self.compacting = False
        self.effective_model = None
        self.rerouted = None
        self.sandbox = sandbox
        self.stream = stream
        self.started_threads = set()
        self.last_activity_flush = 0.0

    def persist(self):
        self.state["updated_at"] = now()
        save(self.path, self.state)

    def event(self, name, **details):
        self.state["events"] = (self.state["events"] + [{"time": now(), "event": name, **details}])[
            -100:
        ]
        self.persist()
        if name in {"native_compaction", "restart", "checkpoint_warning"}:
            log_event(name, session=self.key, role=self.role, task_id=self.task_id)

    def touch(self, phase=None, action=None, flush=False):
        self.state["last_activity_at"] = timestamp()
        if phase:
            self.state["activity_phase"] = phase
        if action:
            self.state["last_action"] = action
        if flush or time.monotonic() - self.last_activity_flush >= 0.5:
            self.persist()
            self.last_activity_flush = time.monotonic()

    def observe_activity(self, method, params, tid):
        if method in ("item/started", "item/completed"):
            item = params.get("item", {})
            phase = item_phase(item)
            completed = method == "item/completed"
            if completed and record_test(self.state, tid, item):
                log_event(
                    "tests_completed",
                    task_id=self.task_id,
                    session=self.key,
                    role=self.role,
                    exit_code=item.get("exitCode"),
                )
            self.touch(phase, phase + ("_completed" if completed else "_started"), True)
        elif method == "turn/started":
            self.touch("turn", "turn_started", True)
        elif method == "turn/completed":
            self.touch("turn", "turn_completed", True)
        elif method == "turn/plan/updated":
            self.touch("planning", "planning_started", True)
        elif method.startswith("item/reasoning/") or method.startswith("item/agentMessage/"):
            # Delta may be frequent; timestamp only, no raw content in monitoring.
            self.touch()
        elif method in (
            "item/commandExecution/outputDelta",
            "item/fileChange/outputDelta",
            "item/mcpToolCall/progress",
            "thread/tokenUsage/updated",
            "mcpServer/toolCall/progress",
        ):
            self.touch()

    def observe_limits(self, payload):
        path = RT / "limits.json"
        try:
            previous = read(path, {})
            limits, resets = merge_limits(previous, payload, int(time.time()))
            if limits != previous:
                save(path, limits)
            for key, boundary in resets:
                log_event("reset_" + key, reset_at=boundary)
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as error:
            print(f"Warning: quota information unavailable: {error}", file=sys.stderr)

    def observe(self, msg):
        method = msg.get("method")
        p = msg.get("params", {})
        # Account notifications have no thread ID.
        if method == "account/rateLimits/updated":
            self.observe_limits(p)
            return
        tid = p.get("threadId")
        if not tid or tid != self.state["thread_id"]:
            return
        self.observe_activity(method, p, tid)
        if method == "thread/tokenUsage/updated":
            usage = p.get("tokenUsage", {})
            self.usage_generation += 1
            t = self.state["threads"].setdefault(tid, {})
            last = usage.get("last", {})
            if usage.get("total"):
                observed_at = int(time.time())
                accounted = record_usage(
                    t,
                    usage["total"],
                    p.get("turnId"),
                    "compaction" if self.compacting else self.stage,
                    (self.rerouted or {}).get("toModel") or self.state.get("model", "unknown"),
                    self.task_id,
                    self.resumed,
                    observed_at=observed_at,
                )
                if accounted and p.get("turnId") != t.get("turn_id"):
                    self.resumed = False
                audit = RT / "usage-audit.jsonl"
                with audit.open("a", encoding="utf-8") as f:
                    f.write(
                        json.dumps(
                            {
                                "observed_at": observed_at,
                                "session": self.key,
                                "role": self.role,
                                "thread_id": tid,
                                "turn_id": p.get("turnId"),
                                "model": (self.rerouted or {}).get("toModel")
                                or self.state.get("model"),
                                "stage": "compaction" if self.compacting else self.stage,
                                "task_id": self.task_id,
                                "total": usage["total"],
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                if not accounted:
                    self.persist()
                    return
            t.update(
                last=last,
                model_context_window=usage.get("modelContextWindow"),
                turn_id=p.get("turnId"),
            )
            if not self.compacting and (last.get("inputTokens") or 0) > 0:
                self.turn_input = last["inputTokens"]
            self.persist()
        elif method == "item/completed" and p.get("item", {}).get("type") == "contextCompaction":
            self.event("native_compaction")
        elif method == "item/agentMessage/delta" and self.role == "master" and self.stream:
            # User-visible master responses only, not tool logs or reasoning.
            self.emit_message(p.get("itemId"), p.get("delta", ""))
        elif (
            method == "item/completed"
            and self.role == "master"
            and self.stream
            and p.get("item", {}).get("type") == "agentMessage"
        ):
            item = p["item"]
            iid, full = item.get("id"), item.get("text", "")
            shown = self.message_text.get(iid, "")
            if full and not shown:
                self.emit_message(iid, full)
            elif full.startswith(shown) and len(full) > len(shown):
                self.emit_message(iid, full[len(shown) :])
        elif method == "model/rerouted":
            self.rerouted = p
            self.event("model_rerouted", model=p.get("toModel"))
        elif method == "thread/settings/updated":
            settings = p.get("threadSettings", {})
            self.state["observed_settings"] = {
                "model": settings.get("model"),
                "effort": settings.get("effort"),
            }
            self.persist()

    def emit_message(self, iid, chunk):
        if not chunk:
            return
        if self.streamed and iid != self.last_message_id:
            print(flush=True)
        self.streamed = True
        self.last_message_id = iid
        self.message_text[iid] = self.message_text.get(iid, "") + chunk
        print(chunk, end="", flush=True)

    def verify_model(self, response):
        actual = response.get("model")
        if actual != self.effective_model:
            raise ProtocolError(
                f"{self.role}: expected {self.effective_model!r}, app-server returned {actual!r}; use a fresh session or correct config"
            )
        self.state["model"] = actual
        self.state["reasoning_effort"] = response.get("reasoningEffort")
        if (
            self.state["reasoning_effort"] is not None
            and self.role_config["effort"]
            and self.state["reasoning_effort"] != self.role_config["effort"]
        ):
            raise ProtocolError(
                f"{self.role}: configured effort {self.role_config['effort']!r}, app-server returned {self.state['reasoning_effort']!r}"
            )
        if self.sandbox == "read-only" and response.get("sandbox", {}).get("type") != "readOnly":
            raise ProtocolError("Initialization requires server-confirmed read-only sandbox")
        self.state["configured_effort"] = self.role_config["effort"]
        self.state.pop("observed_settings", None)
        self.state["threads"].setdefault(self.state["thread_id"], {})["model"] = actual

    def __enter__(self):
        cfg = CFG["server"]
        self.rpc = RPC(
            cfg["command"], ROOT, cfg["timeout_seconds"], RT / "server.log", self.observe
        )
        self.rpc.__enter__()
        try:
            try:
                limits = self.rpc.request(
                    "account/rateLimits/read", {"excludeResetCreditDetails": True}, timeout=3
                )
                self.observe_limits(limits)
            except ProtocolError:
                # Older servers and API-key accounts may have no subscription windows.
                pass
            self.effective_model = configured_model(
                models(self.rpc), {self.role: self.role_config}, self.role
            )
            self.state["active"] = True
            self.state["current_task_id"] = self.task_id
            self.state["stage"] = self.stage
            self.state["session_started_at"] = timestamp()
            if self.role == "worker" and self.force_new:
                prior = self.state.pop("test_progress", None)
                if prior:
                    self.state["test_history"] = (
                        self.state.get("test_history", [])
                        + [{k: v for k, v in prior.items() if k != "seen"}]
                    )[-20:]
            self.touch("turn", "session_started", True)
            if self.force_new or not self.state["thread_id"]:
                self.start_new(reset=bool(self.state["thread_id"]))
            else:
                response = self.rpc.request(
                    "thread/resume",
                    {
                        "threadId": self.state["thread_id"],
                        "cwd": str(ROOT),
                        "excludeTurns": True,
                        "sandbox": self.sandbox,
                        "approvalPolicy": "never",
                        "config": {"model_reasoning_effort": self.role_config["effort"]}
                        if self.role_config["effort"]
                        else {},
                    },
                )
                self.verify_model(response)
                self.resumed = True
            self.persist()
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def __exit__(self, *exc):
        self.state["active"] = False
        self.state["session_ended_at"] = timestamp()
        self.persist()
        if self.rpc:
            self.rpc.__exit__(*exc)

    def start_new(self, reset=False):
        if reset and not nonempty(self.checkpoint):
            raise RuntimeError("Cannot reset without persisted checkpoint")
        cfg = self.role_config
        config = {}
        if CFG["context"].get("native_auto_compact_limit"):
            config["model_auto_compact_token_limit"] = CFG["context"]["native_auto_compact_limit"]
        if cfg.get("effort"):
            config["model_reasoning_effort"] = cfg["effort"]
        instructions = (WF / "roles" / (self.role + ".md")).read_text(encoding="utf-8")
        local = WF / "roles" / (self.role + ".local.md")
        if local.is_file():
            instructions += "\n\n" + local.read_text(encoding="utf-8")
        params = {
            "cwd": str(ROOT),
            "sandbox": self.sandbox,
            "approvalPolicy": "never",
            "developerInstructions": instructions,
            "config": config,
        }
        params["model"] = self.effective_model
        r = self.rpc.request("thread/start", params)
        self.state.update(
            thread_id=r["thread"]["id"],
            last_input=None,
            compactions=0,
            pending_compare=None,
            reset_due=False,
            policy_deferred=False,
        )
        self.verify_model(r)
        self.resumed = False
        if reset:
            self.state["restarts"] += 1
        self.event("restart" if reset else "start", thread_id=self.state["thread_id"])

    def compact(self):
        if not nonempty(self.checkpoint):
            raise RuntimeError("Checkpoint is required before compacting")
        before = self.state["last_input"]
        self.compacting = True
        try:
            self.rpc.compact(self.state["thread_id"])
        finally:
            self.compacting = False
        self.state["compactions"] += 1
        self.state["pending_compare"] = before
        # The next ordinary request, not the compaction request, provides the comparison value.
        self.event("compact", before_input=before, after_input=None)

    def prepare(self):
        """Apply policy only between turns. Never interrupt a running tool call."""
        c = CFG["context"]
        last = self.state["last_input"]
        if last is None or self.state.get("policy_deferred"):
            return
        if self.state.get("reset_due") or (
            last >= c["soft_limit"] and self.state["compactions"] >= c["max_compactions"]
        ):
            self.start_new(reset=True)
            self.state["reset_due"] = False
            self.persist()
        elif last >= c["soft_limit"] and self.state["pending_compare"] is None:
            self.compact()

    def turn(self, prompt, schema=None, initial_prompt=None, restart_prompt=None):
        self.prepare()
        tid = self.state["thread_id"]
        if initial_prompt is not None and tid not in self.started_threads:
            prompt = (
                restart_prompt
                if self.started_threads and restart_prompt is not None
                else initial_prompt
            )
        self.started_threads.add(tid)
        self.turn_input = None
        self.streamed = False
        self.message_text = {}
        self.last_message_id = None
        self.rerouted = None
        self.touch("turn", "turn_started", True)
        result = self.rpc.turn(
            self.state["thread_id"],
            prompt,
            self.role_config.get("effort", ""),
            schema,
            model=self.effective_model,
        )
        if self.rerouted:
            raise ProtocolError("App-server rerouted configured model; inspect session event")
        observed = self.state.get("observed_settings", {})
        if observed.get("model") and observed["model"] != self.effective_model:
            raise ProtocolError("App-server settings report a different model")
        if (
            observed.get("effort")
            and self.role_config["effort"]
            and observed["effort"] != self.role_config["effort"]
        ):
            raise ProtocolError("App-server settings report a different reasoning effort")
        if (
            self.role == "master"
            and self.stream
            and result
            and result not in self.message_text.values()
        ):
            self.emit_message("final-fallback", result)
        last = self.turn_input
        if last is not None:
            self.state["last_input"] = last
        before = self.state["pending_compare"]
        if before is not None and last is not None:
            reduction = round(100 * (before - last) / max(before, 1), 1)
            self.event(
                "compact_observation",
                before_input=before,
                after_input=last,
                reduction_percent=reduction,
            )
            self.state["pending_compare"] = None
            if last >= CFG["context"]["soft_limit"] and (
                reduction < CFG["context"]["min_reduction_percent"]
                or last >= CFG["context"]["hard_limit"]
            ):
                self.state["reset_due"] = True
        self.persist()
        return result


def budgets_text(role):
    names = (
        ("PROJECT.md", "TREE.md", "DECISIONS.md", "MASTER_STATE.md", "TASK.md", "REVIEW.md")
        if role == "master"
        else ("STATE.md", "RESULT.md")
    )
    return (
        "File token budgets (local estimates): "
        + ", ".join(f"{name}={CFG['budgets'][name]}" for name in names)
        + ". Keep essential facts, test results and errors; compress wording, never truncate evidence. You can run python .workflow/wf.py check-files to inspect estimates."
    )


def oversized(paths):
    found = []
    for p in paths:
        if p.is_file() and p.name in CFG["budgets"]:
            n = count(p.read_text(encoding="utf-8"), CFG["monitor"]["encoding"])
            if n > CFG["budgets"][p.name]:
                found.append(f"{p.relative_to(ROOT).as_posix()}: {n} / {CFG['budgets'][p.name]}")
    return found


def worker_header(p, full=True):
    m = read(p / "META.json")
    if not full:
        rel = p.relative_to(ROOT).as_posix()
        return (
            f"**Номер задачи: #{m['id']}**\nВерсия требований: v{requirements_version(m)} · {m['title']}\n\n"
            f"**Продолжение работы**\nПрочитай актуальный {rel}/TASK.md, сохранённый {rel}/STATE.md и замечания {rel}/REVIEW.md (если есть). "
            f"Исходное человеческое описание — {rel}/REQUEST.md, обращайся к нему только при необходимости. Продолжай с сохранённого состояния; не повторяй сделанное."
        )
    human = (
        (p / "REQUEST.md").read_text(encoding="utf-8").strip()
        if (p / "REQUEST.md").is_file()
        else m["title"]
    )
    task = (p / "TASK.md").read_text(encoding="utf-8").strip()
    return (
        f"**Номер задачи: #{m['id']}**\n\n**Человеческое описание**\n{human}\n\n**PROMPT**\n{task}"
    )


def worker_prompt(p):
    rel = p.relative_to(ROOT).as_posix()
    return f"""Assigned task only. Read .workflow/PROJECT.md and {rel}/STATE.md. The approved task is in {rel}/TASK.md. Read it if the full approved PROMPT was not included in this thread, or if you need to verify the current requirements. The human description is background; follow the approved task scope.
If present, read {rel}/REVIEW.md for rework feedback. Inspect only relevant project files.
Continue from saved state and existing changes; no duplicate work. Before returning, UPDATE {rel}/STATE.md (even if blocked).
If done, write {rel}/RESULT.md with changed paths and actual verification evidence.
{budgets_text('worker')}
Return the required structured status: done, continue (more bounded steps needed), or blocked."""


def worker_configuration(m):
    cfg = CFG["worker"]
    if cfg.get("escalation_model") and failures(m) >= cfg["escalation_after_failures"]:
        return {**cfg, "model": cfg["escalation_model"], "effort": cfg["escalation_effort"]}, True
    return cfg, False


def run_task(id_=None):
    """Claim a task, run one worker attempt, and leave the result ready for review."""
    with lock("work"):
        m = claim(id_)
        if m is None:
            return None
        p = task_dir(m["id"])
        print(f"Worker #{m['id']} — {m['title']}", flush=True)
        try:
            git_snapshot(p / "BEFORE.txt")
            # A retry starts a new worker chat; previous files and usage remain.
            archive_file(p / "RESULT.md", m["id"])
            worker_cfg, escalated = worker_configuration(m)
            if escalated:
                print(
                    f"  Escalation after {failures(m)} failed attempts: {worker_cfg['model']} / {worker_cfg['effort']}",
                    flush=True,
                )
                log_event(
                    "worker_escalated",
                    task_id=m["id"],
                    model=worker_cfg["model"],
                    attempt=m["attempts"],
                )
            update(
                p,
                worker_model=worker_cfg["model"],
                worker_effort=worker_cfg["effort"],
                escalated=escalated,
            )
            with Session(
                "worker-" + m["id"],
                "worker",
                p / "STATE.md",
                force_new=True,
                role_config=worker_cfg,
            ) as session:
                correction = None
                correction_used = False
                full_first = m.get("total_attempts", m["attempts"]) == 1
                first_header = worker_header(p, full=full_first)
                restart_header = worker_header(p, full=False)
                for k in range(CFG["worker"]["max_turns"]):
                    old_state = fingerprint(p / "STATE.md")
                    prompt = worker_prompt(p) if correction is None else correction
                    result = structured(
                        session.turn(
                            prompt,
                            WORKER_SCHEMA,
                            initial_prompt=first_header + "\n\n---\n\n" + prompt,
                            restart_prompt=restart_header + "\n\n---\n\n" + prompt,
                        ),
                        "status",
                        {"done", "continue", "blocked"},
                    )
                    correction = None
                    update(
                        p,
                        thread_id=session.state["thread_id"],
                        worker_model=session.state.get("model"),
                        worker_effort=session.state.get("reasoning_effort") or worker_cfg["effort"],
                    )
                    if not nonempty(p / "STATE.md") or fingerprint(p / "STATE.md") == old_state:
                        raise RuntimeError("Worker did not update STATE.md")
                    print(f"  step {k+1}: {result['status']} — {result['summary']}", flush=True)
                    if result["status"] == "blocked":
                        update(
                            p, status="blocked", failures=failures(m) + 1, error=result["summary"]
                        )
                        return m["id"]
                    if result["status"] == "done":
                        if not nonempty(p / "RESULT.md"):
                            raise RuntimeError("Worker did not write RESULT.md")
                        over = oversized([p / "STATE.md", p / "RESULT.md"])
                        if over and not correction_used and k + 1 < CFG["worker"]["max_turns"]:
                            correction_used = True
                            correction = (
                                worker_prompt(p)
                                + "\nOnly compress your own STATE.md and RESULT.md within budget; retain all material facts, checks and errors. Do not edit implementation again. Report done if previous work remains complete. Over budget: "
                                + "; ".join(over)
                            )
                            print("  One budget correction turn:", "; ".join(over), flush=True)
                            continue
                        if over:
                            print(
                                "Warning: file budget exceeded:", "; ".join(over), file=sys.stderr
                            )
                        git_snapshot(p / "AFTER.txt")
                        update(p, status="verify", error=None)
                        return m["id"]
                update(
                    p,
                    status="blocked",
                    failures=failures(m) + 1,
                    error="Worker turn limit reached; state retained",
                )
        except BaseException as e:
            update(p, status="blocked", failures=failures(m) + 1, error=str(e)[:800])
            raise
        return m["id"]


def master(prompt, schema=None, force_new=False, work_locked=False, stage="planning", task_id=None):
    with contextlib.nullcontext() if work_locked else lock("work"), lock("master"):
        state = WF / "MASTER_STATE.md"
        with Session(
            "master", "master", state, force_new=force_new, stage=stage, task_id=task_id
        ) as session:
            old = fingerprint(state)

            def master_documents():
                paths = [WF / name for name in MEMORY_FILES]
                paths.extend(TASKS.glob("*/TASK.md"))
                paths.extend(TASKS.glob("*/REVIEW.md"))
                return paths

            before = {p: fingerprint(p) for p in master_documents()}
            full = (
                "Read .workflow/PROJECT.md, .workflow/MASTER_STATE.md, and consult TREE.md / DECISIONS.md as needed. "
                "Keep MASTER_STATE.md updated before finishing this turn.\n\n"
                + budgets_text("master")
                + "\n\n"
                + prompt
            )
            result = session.turn(full, schema)
            if fingerprint(state) == old and (
                session.state.get("reset_due")
                or (
                    session.state["last_input"] is not None
                    and session.state["last_input"] >= CFG["context"]["soft_limit"]
                )
            ):
                # Never discard a thread if an agent failed to update external memory.
                session.state["reset_due"] = False
                session.state["policy_deferred"] = True
                session.event("checkpoint_warning")
                print(
                    "\nWarning: master state not updated; automatic reset deferred.",
                    file=sys.stderr,
                )
            elif fingerprint(state) != old:
                session.state["policy_deferred"] = False
                session.persist()
            # If no streamed text (some servers only send final item), print it.
            print("" if session.streamed else result, flush=True)
            changed = [p for p in master_documents() if fingerprint(p) != before.get(p)]
            over = oversized(changed)
            if over:
                print("One budget correction turn:", "; ".join(over), flush=True)
                session.turn(
                    "Compress only the listed documents you just edited, without changing decisions, acceptance verdict, task requirements or actual verification evidence. Do not edit code or create tasks. Preserve essential facts and errors. "
                    + budgets_text("master")
                    + "\n"
                    + "\n".join(over)
                )
                print(flush=True)
                remaining = oversized(changed)
                if remaining:
                    print(
                        "Warning: file budget still exceeded:",
                        "; ".join(remaining),
                        file=sys.stderr,
                    )
            return result


DRAFT_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "body": {"type": "string"},
        "priority": {"type": "integer"},
        "depends_on": {"type": "array", "items": {"type": "string"}},
        "questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title", "body", "priority", "depends_on", "questions"],
    "additionalProperties": False,
}


def validate_draft(data, task_id=None):
    if not isinstance(data, dict):
        raise ValueError("Invalid draft")
    title, body, priority, depends = (
        data.get(k) for k in ("title", "body", "priority", "depends_on")
    )
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise ValueError("Title is required (max 200 characters)")
    if not isinstance(body, str) or not body.strip() or len(body) > 50000:
        raise ValueError("Task Markdown is required (max 50000 characters)")
    if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 100:
        raise ValueError("Priority must be an integer from 0 to 100")
    if not isinstance(depends, list) or not all(
        isinstance(x, str) and re.fullmatch(r"[0-9]{4,8}", x) for x in depends
    ):
        raise ValueError("Invalid dependency IDs")
    known = {m["id"]: m for m in metas()}
    if not set(depends) <= set(known):
        raise ValueError("Dependencies must be existing task IDs")
    if task_id:
        frontier = list(depends)
        visited = set()
        while frontier:
            dep = frontier.pop()
            if dep == task_id:
                raise ValueError("Dependency cycle is not allowed")
            if dep in visited:
                continue
            visited.add(dep)
            frontier.extend(known.get(dep, {}).get("depends_on", []))
    result = {
        "title": title.strip(),
        "body": body.strip(),
        "priority": priority,
        "depends_on": list(dict.fromkeys(depends)),
    }
    human = data.get("human_description")
    if human is not None:
        if not isinstance(human, str) or not human.strip() or len(human) > 50000:
            raise ValueError("Human description is required (max 50000 characters)")
        result["human_description"] = human.strip()
    return result


def draft_task(request, task_id=None):
    if not isinstance(request, str) or not request.strip() or len(request) > 12000:
        raise ValueError("Request is required (max 12000 characters)")
    queue = [{"id": m["id"], "title": m["title"], "status": m["status"]} for m in metas()]
    existing = None
    human = request.strip()
    if task_id:
        p = task_dir(task_id)
        m = read(p / "META.json")
        if m["status"] in IN_PROGRESS:
            raise ValueError("Cannot clarify an active task")
        existing = {
            "id": task_id,
            "version": requirements_version(m),
            "title": m["title"],
            "body": (p / "TASK.md").read_text(encoding="utf-8"),
            "priority": m["priority"],
            "depends_on": m["depends_on"],
        }
        previous = (
            (p / "REQUEST.md").read_text(encoding="utf-8").strip()
            if (p / "REQUEST.md").is_file()
            else m["title"]
        )
        human = previous + "\n\nУточнение требований:\n" + request.strip()
    prompt = (
        "Create ONLY a draft of one independently executable task from the user's request. Read the project memory and inspect relevant files in read-only mode if needed. "
        "Do not edit files, implement anything, run workers, enqueue tasks or create a TASK.md on disk. Return structured JSON with title, body (Markdown in the user's language), priority (0-100, default 10), depends_on (existing task IDs only), questions (clarifications/unknowns). "
        "The body must specify objective, relevant paths, allowed scope, requirements, acceptance criteria, reproducible verification steps. Do not invent file paths, commands or facts; mark assumptions and questions. A human will review/edit the draft before enqueueing. "
        + budgets_text("master")
        + "\nExisting queue (data): "
        + json.dumps(queue, ensure_ascii=False)
        + "\nUser request:\n"
        + request.strip()
    )
    if existing:
        prompt += (
            "\nYou are revising an existing task based on the user's clarification. Preserve requirements not superseded by clarification, do not depend on the task itself, and return a full replacement TASK.md. Existing task (data): "
            + json.dumps(existing, ensure_ascii=False)
        )
    with lock("work"), lock("master"):
        with Session(
            "master",
            "master",
            WF / "MASTER_STATE.md",
            stage="analysis",
            task_id=task_id,
            sandbox="read-only",
            stream=False,
        ) as session:
            # This turn cannot update checkpoint memory. Do not reset a stale checkpoint
            # merely to prepare an unconfirmed draft.
            session.state["policy_deferred"] = True
            result = session.turn(prompt, DRAFT_SCHEMA)
            if (
                session.state.get("reset_due")
                or (session.state.get("last_input") or 0) >= CFG["context"]["soft_limit"]
            ):
                session.state["reset_due"] = False
                session.event("checkpoint_warning")
            else:
                session.state["policy_deferred"] = False
                session.persist()
    try:
        data = json.loads(result)
    except (ValueError, TypeError) as e:
        raise ProtocolError("Model returned invalid task draft JSON") from e
    draft = validate_draft(data, task_id)
    questions = data.get("questions", [])
    if not isinstance(questions, list) or not all(isinstance(x, str) for x in questions):
        raise ProtocolError("Invalid draft questions")
    draft["questions"] = questions
    draft["human_description"] = human
    if existing:
        draft.update(
            task_id=task_id, expected_version=existing["version"], clarification=request.strip()
        )
    draft["estimated_tokens"] = count(draft["body"], CFG["monitor"]["encoding"])
    draft["budget"] = CFG["budgets"]["TASK.md"]
    log_event("draft_ready", task_id=task_id)
    return draft


def revise_task(id_, data, expected_version, clarification):
    if (
        isinstance(expected_version, bool)
        or not isinstance(expected_version, int)
        or expected_version < 1
    ):
        raise ValueError("Expected requirements version required")
    if (
        not isinstance(clarification, str)
        or not clarification.strip()
        or len(clarification) > 12000
    ):
        raise ValueError("Clarification required")
    with lock("work"), lock("queue"):
        p = task_dir(id_)
        m = read(p / "META.json")
        if m["status"] in IN_PROGRESS:
            raise ValueError("Cannot revise an active task")
        if requirements_version(m) != expected_version:
            raise ValueError("Task requirements changed; prepare a new draft")
        draft = validate_draft(data, id_)
        save_requirements_version(p, m, "legacy")
        next_version = expected_version + 1
        revised = {
            **m,
            "title": draft["title"],
            "priority": draft["priority"],
            "depends_on": draft["depends_on"],
            "requirements_version": next_version,
            "attempts": 0,
            "failures": 0,
            "total_attempts": m.get("total_attempts", m["attempts"]),
            "status": "pending",
            "error": None,
            "thread_id": None,
            "escalated": False,
            "worker_model": None,
            "worker_effort": None,
            "started_at": None,
            "attempt_started_at": None,
            "worker_finished_at": None,
            "review_started_at": None,
            "finished_at": None,
            "execution_seconds": 0,
            "review_seconds": 0,
            "updated_at": now(),
        }
        old = {
            n: (p / n).read_text(encoding="utf-8") if (p / n).is_file() else None
            for n in ("TASK.md", "REQUEST.md", "STATE.md", "META.json")
        }
        try:
            atomic(p / "TASK.md", draft["body"] + "\n")
            human = draft.get("human_description") or (
                (old["REQUEST.md"] or m["title"]).rstrip()
                + "\n\nУточнение требований:\n"
                + clarification.strip()
            )
            atomic(p / "REQUEST.md", human.rstrip() + "\n")
            archive = RT / "archive" / id_
            archive.mkdir(parents=True, exist_ok=True)
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%f")
            for name in ("STATE.md", "META.json"):
                if (p / name).exists():
                    shutil.copy2(p / name, archive / (stamp + "-" + name))
            atomic(
                p / "STATE.md",
                f"# State\nRequirements revised to v{next_version}. Inspect existing implementation and updated TASK.md; previous checkpoint archived.\n",
            )
            save_requirements_version(p, revised, "user clarification", clarification.strip())
            save(p / "META.json", revised)
        except BaseException:
            for n, content in old.items():
                if content is None:
                    (p / n).unlink(missing_ok=True)
                else:
                    atomic(p / n, content)
            if version_dir(p, next_version).exists():
                shutil.rmtree(version_dir(p, next_version))
            raise
        # Keep previous evidence but do not present it as evaluation of the new requirements.
        for n in ("RESULT.md", "REVIEW.md"):
            archive_file(p / n, id_)
        log_event("requirements_revised", task_id=id_, version=next_version)
        return revised


def clarify_task(id_, message, apply=False):
    draft = draft_task(message, id_)
    if apply:
        revised = revise_task(id_, draft, draft["expected_version"], message)
        print(f"Task #{id_} revised to v{revised['requirements_version']} and returned to queue.")
    else:
        print(json.dumps(draft, ensure_ascii=False, indent=2))
    return draft


def return_task(id_, reason):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 12000:
        raise ValueError("Return reason required")
    with lock("work"), lock("queue"):
        p = task_dir(id_)
        m = read(p / "META.json")
        if m["status"] not in {"verify", "accepted", "rework", "blocked"}:
            raise ValueError("Task must be waiting for review, accepted, blocked or rework")
        if m["attempts"] >= CFG["worker"]["max_attempts"]:
            raise ValueError("Attempt limit reached; clarify requirements to create a new revision")
        archive_file(p / "REVIEW.md", id_)
        atomic(p / "REVIEW.md", "# Manual return\n" + reason.strip() + "\n")
        return update(
            p,
            status="pending",
            error=reason.strip(),
            failures=failures(m) + (1 if m["status"] in {"verify", "accepted"} else 0),
        )


def initialize_project():
    names = MEMORY_FILES
    schema = {
        "type": "object",
        "properties": {name: {"type": "string"} for name in names},
        "required": list(names),
        "additionalProperties": False,
    }
    prompt = (
        "Inspect this repository in read-only mode. Do not edit files, install anything, run implementation, enqueue tasks or start agents. "
        "Read existing memory; preserve confirmed facts and decisions. Identify purpose, tech stack, directories, architecture, entry points, run/test commands, existing decisions, constraints and open questions. "
        "Distinguish verified facts from plans and unknowns. Return proposed Markdown content for the four memory files in the schema. "
        + budgets_text("master")
    )
    with lock("work"), lock("master"):
        if (RT / "init.json").is_file():
            print("Project already initialized; existing project memory retained.")
            return
        with Session(
            "master",
            "master",
            WF / "MASTER_STATE.md",
            stage="initialization",
            sandbox="read-only",
            stream=False,
        ) as session:
            data = json.loads(session.turn(prompt, schema))
            if set(data) != set(names) or not all(
                isinstance(data[n], str) and data[n].strip() for n in names
            ):
                raise ProtocolError("Initialization returned incomplete memory")
            backup = (
                RT
                / "initialization-backups"
                / dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%f")
            )
            backup.mkdir(parents=True)
            for n in names:
                if (WF / n).is_file():
                    shutil.copy2(WF / n, backup / n)
            try:
                for n in names:
                    current = (
                        (backup / n).read_text(encoding="utf-8") if (backup / n).exists() else ""
                    )
                    seed = WF / "seed" / n
                    initial = seed.is_file() and current == seed.read_text(encoding="utf-8")
                    content = data[n].strip() + "\n"
                    if current.strip() and not initial:
                        content = (
                            current.rstrip() + "\n\n## Initial inspection additions\n" + content
                        )
                    atomic(WF / n, content)
                save(RT / "init.json", {"time": now(), "backup": str(backup.relative_to(WF))})
            except BaseException:
                for n in names:
                    if (backup / n).exists():
                        atomic(WF / n, (backup / n).read_text(encoding="utf-8"))
                raise
            session.state["policy_deferred"] = False
            session.persist()
            over = oversized([WF / n for n in names])
            if over:
                print("Warning: memory budget exceeded:", "; ".join(over), file=sys.stderr)
    log_event("project_initialized")
    print("Memory initialized; prior documents preserved under", backup.relative_to(ROOT))


def check_files():
    exceeded = []
    for f in file_rows(ROOT, WF, CFG):
        flags = (
            "OVER"
            if f["tokens"] >= f["budget"]
            else "WARN"
            if f["tokens"] * 100 / f["budget"] >= CFG["monitor"]["warning_percent"]
            else "OK"
        )
        print(f"{flags:4} {f['tokens']:6} / {f['budget']:<6} {f['path']}")
        if flags == "OVER":
            exceeded.append(f)
    return exceeded


def doctor(live=False):
    print("Workflow:", VERSION, "| Python:", sys.version.split()[0])
    print("workflow.toml: OK")
    cli = CFG["server"]["command"][0]

    def call(args):
        return subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=30)

    if not shutil.which(cli):
        raise RuntimeError("Codex CLI / configured server executable not found")
    ver = call([cli, "--version"])
    if ver.returncode:
        raise RuntimeError("CLI version check failed")
    print("Codex CLI:", ver.stdout.strip())
    login = call([cli, "login", "status"])
    print("Authorization:", "OK" if login.returncode == 0 else "NOT LOGGED IN / unavailable")
    failed = []
    if login.returncode:
        failed.append("authorization")
    for path in (WF, RT, TASKS, RT / "sessions"):
        if not path.is_dir() or not os.access(path, os.R_OK | os.W_OK):
            failed.append("directory " + str(path))
    for p in RT.glob("*.lock"):
        print("Lock present (active or stale; verify PID manually):", p.name)
        failed.append("lock " + p.name)
    with RPC(CFG["server"]["command"], ROOT, 30, RT / "server.log") as rpc:
        print("JSON-RPC initialize + initialized: OK")
        catalog = models(rpc)
        for role in ("master", "worker"):
            try:
                print(
                    role,
                    ":",
                    configured_model(catalog, CFG, role),
                    "/",
                    CFG[role]["effort"] or "default",
                )
            except RuntimeError as e:
                print(e)
                failed.append(role + " model/effort")
        if CFG["worker"].get("escalation_model"):
            try:
                cfg, _ = worker_configuration(
                    {"failures": CFG["worker"]["escalation_after_failures"]}
                )
                print(
                    "worker escalation:",
                    configured_model(catalog, {"worker": cfg}, "worker"),
                    "/",
                    cfg["effort"],
                )
            except RuntimeError as e:
                print(e)
                failed.append("worker escalation model/effort")
    if failed:
        raise RuntimeError("Doctor failed: " + ", ".join(failed))
    if live:
        for role in ("master", "worker"):
            with RPC(
                CFG["server"]["command"], ROOT, CFG["server"]["timeout_seconds"], RT / "server.log"
            ) as rpc:
                model = configured_model(models(rpc), CFG, role)
                r = rpc.request(
                    "thread/start",
                    {
                        "cwd": str(ROOT),
                        "sandbox": "read-only",
                        "approvalPolicy": "never",
                        "model": model,
                        "ephemeral": True,
                        "config": {"model_reasoning_effort": CFG[role]["effort"]}
                        if CFG[role]["effort"]
                        else {},
                    },
                )
                if r.get("model") != model:
                    raise ProtocolError(f"{role}: unexpected model")
                result = rpc.turn(
                    r["thread"]["id"],
                    "Reply with exactly OK, do not call tools.",
                    CFG[role]["effort"],
                    model=model,
                )
                if result.strip() != "OK":
                    raise ProtocolError(f"{role}: unexpected live reply")
                print(
                    f'{role}: live OK; server model={model}, server thread reasoningEffort={r.get("reasoningEffort")}, requested turn effort={CFG[role]["effort"]}'
                )


def list_models():
    with RPC(CFG["server"]["command"], ROOT, 30, RT / "server.log") as rpc:
        for m in models(rpc):
            print(model_id(m), "|", m.get("displayName", ""), "|", ", ".join(efforts(m)))


def review_task(id_, auto_retry=None):
    with lock("work"):
        p = task_dir(id_)
        with lock("queue"):
            m = read(p / "META.json")
            if m["status"] != "verify":
                raise ValueError("Only verify tasks can be reviewed")
            update(p, status="reviewing")
        rel = p.relative_to(ROOT).as_posix()
        try:
            archive_file(p / "REVIEW.md", id_)
            result = structured(
                master(
                    f"""Review task #{id_}. Read {rel}/TASK.md, RESULT.md, STATE.md, BEFORE.txt, AFTER.txt.
Inspect current source and git diff (snapshots are only status/stat, not an isolated patch). Verify acceptance independently; run required checks when feasible.
Do not implement fixes in this review. Write {rel}/REVIEW.md with verdict, evidence, and exact rework if applicable. Update durable memory if accepted. Return structured verdict; if uncertainty or missing test evidence, return rework or blocked.""",
                    REVIEW_SCHEMA,
                    work_locked=True,
                    stage="review",
                    task_id=id_,
                ),
                "verdict",
                {"accept", "rework", "blocked"},
            )
            if not nonempty(p / "REVIEW.md"):
                raise RuntimeError("Master did not write REVIEW.md")
            status = {"accept": "accepted", "rework": "rework", "blocked": "blocked"}[
                result["verdict"]
            ]
            if (
                status == "rework"
                and (CFG["worker"]["auto_retry_review"] if auto_retry is None else auto_retry)
                and m["attempts"] < CFG["worker"]["max_attempts"]
            ):
                status = "pending"
                print(
                    f"  Review requested rework; retry {m['attempts']+1}/{CFG['worker']['max_attempts']} queued.",
                    flush=True,
                )
            update(
                p,
                status=status,
                failures=failures(m) + (0 if status == "accepted" else 1),
                error=None if status == "accepted" else result["summary"],
            )
            return status
        except BaseException as e:
            update(p, status="verify", error=str(e)[:800])
            raise


def review_and_retry(id_, auto_retry=None):
    status = review_task(id_, auto_retry)
    while status == "pending":
        if run_task(id_) is None:
            break
        if read(task_dir(id_) / "META.json")["status"] != "verify":
            break
        status = review_task(id_, auto_retry)
    return status


def set_status(id_, action, reason=""):
    with lock("work"), lock("queue"):
        p = task_dir(id_)
        m = read(p / "META.json")
        allowed = {
            "accept": {"verify"},
            "retry": {"blocked", "rework"},
            "rework": {"verify"},
            "cancel": {"pending", "blocked", "rework", "verify"},
        }
        if m["status"] not in allowed[action]:
            raise ValueError(f"{action} not allowed from {m['status']}")
        if action == "retry" and m["attempts"] >= CFG["worker"]["max_attempts"]:
            raise ValueError(
                "Attempt limit reached; deliberately increase max_attempts in config or create a new task."
            )
        if action == "rework" and reason:
            archive_file(p / "REVIEW.md", id_)
            atomic(p / "REVIEW.md", "# Manual review\n" + reason + "\n")
        update(
            p,
            status={
                "accept": "accepted",
                "retry": "pending",
                "rework": "rework",
                "cancel": "cancelled",
            }[action],
            failures=failures(m) + (1 if action == "rework" else 0),
            error=reason or None,
        )


def print_status():
    for m in metas():
        print(
            f"{m['id']}  {m['status']:<10}  attempts={m['attempts']}  {m['title']}"
            + (f"  ({m['error']})" if m.get("error") else "")
        )


def drain(id_=None, all_=False, review=False, continue_on_error=False, auto_retry=None):
    """Re-evaluate dependencies after each attempt and skip failed tasks for this run."""
    if (RT / "work.lock").exists():
        raise RuntimeError("Busy or stale lock: work.lock; see README recovery.")
    skipped = set()
    errors = []
    while True:
        all_m = metas()
        candidates = sorted(
            [
                m
                for m in all_m
                if ready(m, all_m) and m["id"] not in skipped and (id_ is None or m["id"] == id_)
            ],
            key=lambda m: (m["priority"], m["id"]),
        )
        if not candidates:
            print("No ready tasks.")
            break
        candidate = candidates[0]["id"]
        try:
            task = run_task(candidate)
            if not task:
                skipped.add(candidate)
            elif review and read(task_dir(task) / "META.json")["status"] == "verify":
                review_and_retry(task, auto_retry)
        except Exception as exc:
            if not continue_on_error or str(exc).startswith("Busy or stale lock"):
                raise
            # Do not keep claiming a task whose operation failed (including a pre-claim exception).
            skipped.add(candidate)
            errors.append(candidate)
            print(
                f"Error in task #{candidate}: {exc}. Continuing with other ready tasks.",
                file=sys.stderr,
                flush=True,
            )
            log_event("dispatch_error", task_id=candidate, kind=type(exc).__name__)
        if not all_:
            break
    if errors:
        print(
            "Tasks with exceptions (not retried by dispatcher): " + ", ".join(errors),
            file=sys.stderr,
        )
    return len(errors)


def compact_master():
    if not read(RT / "sessions/master.json", {}).get("thread_id"):
        raise ValueError("Start a master session first")
    with (
        lock("work"),
        lock("master"),
        Session("master", "master", WF / "MASTER_STATE.md") as session,
    ):
        session.compact()
        print("Compaction completed. Reduction is estimated after next ordinary request.")


def chat():
    print(
        "Master chat. /run = process + review ready tasks; /compact = compact master; /status; /review ID; /new = fresh thread next message; /quit"
    )
    new = False
    while True:
        try:
            message = input("\nMaster > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not message:
            continue
        if message in {"/quit", "/exit"}:
            return
        try:
            if message == "/run":
                drain(all_=True, review=True)
            elif message == "/compact":
                compact_master()
            elif message == "/status":
                print_status()
            elif message == "/new":
                new = True
                print("Next message starts a new thread from MASTER_STATE.md.")
            elif message.startswith("/review "):
                review_and_retry(message.split(maxsplit=1)[1])
            else:
                master(message, force_new=new)
                new = False
        except (RuntimeError, ValueError, OSError, KeyError) as e:
            print(f"Error: {e}", file=sys.stderr)


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    command = sub.add_parser("new", help="enqueue a task from a Markdown file")
    command.add_argument("--title", required=True)
    command.add_argument("--file", required=True)
    command.add_argument("--priority", type=int, default=10)
    command.add_argument("--depends", nargs="*", default=[])
    command.add_argument(
        "--description",
        help="Original human request/description (shown in the first worker message)",
    )
    command = sub.add_parser("master", help="send a message to the managed persistent master")
    command.add_argument("message")
    command.add_argument("--new-thread", action="store_true")
    command.add_argument(
        "--dispatch", action="store_true", help="after master turn, run and review all ready tasks"
    )
    sub.add_parser("chat", help="interactive master with /run, /compact and /new")
    command = sub.add_parser("run", help="run ready workers serially")
    command.add_argument("--id")
    command.add_argument("--all", action="store_true")
    command.add_argument("--review", action="store_true")
    command.add_argument(
        "--continue-on-error",
        action="store_true",
        help="continue independent ready tasks after an exception",
    )
    command.add_argument(
        "--no-auto-retry",
        action="store_true",
        help="disable automatic negative-review retry for this invocation",
    )
    command = sub.add_parser(
        "review", help="master verifies a worker result and retries fixable negative reviews"
    )
    command.add_argument("id")
    command.add_argument("--no-auto-retry", action="store_true")
    command = sub.add_parser(
        "clarify",
        help="prepare a revised task from user clarification; --apply saves a new version",
    )
    command.add_argument("id")
    source = command.add_mutually_exclusive_group(required=True)
    source.add_argument("--message")
    source.add_argument(
        "--draft-file", help="apply an already reviewed JSON draft, without a model call"
    )
    command.add_argument("--apply", action="store_true")
    command = sub.add_parser("versions", help="list immutable task requirements versions")
    command.add_argument("id")
    command = sub.add_parser(
        "return", help="return a reviewed or blocked task to pending with human feedback"
    )
    command.add_argument("id")
    command.add_argument("--reason", required=True)
    for action in ("accept", "retry", "rework", "cancel"):
        command = sub.add_parser(action)
        command.add_argument("id")
        command.add_argument("--reason", default="")
    sub.add_parser("status")
    command = sub.add_parser(
        "recover",
        help="mark a task interrupted after manually verifying no worker is alive and removing stale locks",
    )
    command.add_argument("id")
    sub.add_parser("compact", help="manually compact the managed master thread")
    command = sub.add_parser("dashboard")
    command.add_argument("--port", type=int, default=CFG["dashboard"]["port"])
    command = sub.add_parser("doctor")
    command.add_argument(
        "--handshake", action="store_true", help="compatibility flag; handshake is always tested"
    )
    command.add_argument(
        "--live", action="store_true", help="explicitly call both configured models"
    )
    sub.add_parser("models", help="list models and available reasoning efforts without model turns")
    sub.add_parser("init", help="read-only master inspection and project memory initialization")
    sub.add_parser("check-files", help="inspect approximate token budgets")
    return parser


def main():
    parser = make_parser()
    args = parser.parse_args()
    if args.cmd == "new":
        print(
            add_task(
                args.title,
                Path(args.file).read_text(encoding="utf-8"),
                args.priority,
                args.depends,
                args.description,
            )
        )
    elif args.cmd == "master":
        master(args.message, force_new=args.new_thread)
        if args.dispatch:
            drain(all_=True, review=True)
    elif args.cmd == "chat":
        chat()
    elif args.cmd == "run":
        if args.id and args.all:
            parser.error("--id and --all are exclusive")
        if drain(
            args.id,
            args.all,
            args.review,
            args.continue_on_error,
            False if args.no_auto_retry else None,
        ):
            sys.exit(1)
    elif args.cmd == "review":
        review_and_retry(args.id, False if args.no_auto_retry else None)
    elif args.cmd == "clarify":
        if args.draft_file:
            if not args.apply:
                raise ValueError("--draft-file requires --apply")
            draft = json.loads(Path(args.draft_file).read_text(encoding="utf-8"))
            if draft.get("task_id") != args.id:
                raise ValueError("Draft belongs to another task")
            m = revise_task(
                args.id, draft, draft.get("expected_version"), draft.get("clarification")
            )
            print(f"Task #{args.id} revised to v{m['requirements_version']} and returned to queue.")
        else:
            clarify_task(args.id, args.message, args.apply)
    elif args.cmd == "versions":
        print(json.dumps(requirements_history(args.id), ensure_ascii=False, indent=2))
    elif args.cmd == "return":
        return_task(args.id, args.reason)
    elif args.cmd in {"accept", "retry", "rework", "cancel"}:
        set_status(args.id, args.cmd, args.reason)
    elif args.cmd == "status":
        print_status()
    elif args.cmd == "recover":
        with lock("work"), lock("queue"):
            p = task_dir(args.id)
            m = read(p / "META.json")
            if m["status"] not in IN_PROGRESS:
                raise ValueError("Task is not running or reviewing")
            update(
                p,
                status="verify" if m["status"] == "reviewing" else "blocked",
                error="Recovered after interruption; inspect files and checks",
            )
    elif args.cmd == "compact":
        compact_master()
    elif args.cmd == "dashboard":
        from dashboard_server import serve

        serve(args.port)
    elif args.cmd == "doctor":
        doctor(args.live)
    elif args.cmd == "models":
        list_models()
    elif args.cmd == "init":
        initialize_project()
    elif args.cmd == "check-files":
        if check_files():
            sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, KeyError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
