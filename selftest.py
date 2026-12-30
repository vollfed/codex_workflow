"""End-to-end deterministic workflow test. No network, no LLM, no credentials."""

import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from test_support import install_fixture


def run():
    with tempfile.TemporaryDirectory(prefix="wf-selftest-") as tmp:
        root = Path(tmp) / "project"
        wf = install_fixture(root)
        config = wf / "workflow.toml"
        content = config.read_text()
        content = content.replace("soft_limit = 30000", "soft_limit = 80").replace(
            "hard_limit = 60000", "hard_limit = 160"
        )
        config.write_text(content)

        def cli(*args, check=True):
            r = subprocess.run(
                [sys.executable, str(wf / "wf.py"), *args],
                cwd=root,
                text=True,
                capture_output=True,
                timeout=60,
            )
            print("+", *args, "\n", r.stdout.strip())
            if check and r.returncode:
                raise RuntimeError(r.stderr)
            return r

        def meta(id_):
            return json.loads((wf / "tasks" / id_ / "META.json").read_text())

        assert "fixture-master" in cli("models").stdout
        # Simulate a previously observed deadline passing while the CLI was closed.
        deadline = int(time.time()) - 1
        (wf / "runtime/limits.json").write_text(
            json.dumps({"five_hours": {"resets_at": deadline, "starts_at": deadline - 18000}})
        )
        cli("init")
        events_log = wf / "runtime/events.jsonl"
        events = [json.loads(line) for line in events_log.read_text().splitlines()]
        assert [e["reset_at"] for e in events if e["event"] == "reset_five_hours"] == [deadline]

        response = cli("master", "Initialize fixture project")
        assert "Preparing fixture.\nFixture master ready." in response.stdout
        cli("compact")
        task = root / "task.md"
        task.write_text("# Objective\nCreate fixture file.\n# Verify\nCheck it exists.\n")
        cli(
            "new",
            "--title",
            "First task",
            "--file",
            str(task),
            "--description",
            "Original human description",
        )
        cli("new", "--title", "Dependent task", "--file", str(task), "--depends", "0001")
        cli("run", "--id", "0002")
        assert meta("0002")["status"] == "pending"
        cli("run", "--id", "0001")
        assert meta("0001")["status"] == "verify" and (root / "implemented-0001.txt").exists()
        session = json.loads((wf / "runtime/sessions/worker-0001.json").read_text())
        assert session["restarts"] == 1, session
        events = [e["event"] for e in session["events"]]
        assert "compact" in events and "compact_observation" in events and "restart" in events
        assert len(session["threads"]) == 2 and session["last_input"] == 20
        prompts = [
            json.loads(line)
            for line in (wf / "runtime/fixture-prompts.jsonl").read_text().splitlines()
        ]
        for index, tid in enumerate(session["threads"]):
            first = next(r["prompt"] for r in prompts if r["thread_id"] == tid)
            if index == 0:
                assert first.startswith(
                    "**Номер задачи: #0001**\n\n**Человеческое описание**\nOriginal human description\n\n**PROMPT**\n# Objective"
                ), first
            else:
                assert (
                    first.startswith("**Номер задачи: #0001**\nВерсия требований: v1")
                    and "**Продолжение работы**" in first
                )
                assert (
                    "Original human description" not in first
                    and "# Objective" not in first
                    and ".workflow/tasks/0001/TASK.md" in first
                )
            assert all(
                "**Номер задачи:" not in r["prompt"]
                for r in [r for r in prompts if r["thread_id"] == tid][1:]
            )
        cli("review", "0001")
        assert meta("0001")["status"] == "accepted"
        cli("run", "--all", "--review")
        assert meta("0002")["status"] == "accepted"
        # Verify a competing worker lock blocks a run.
        (wf / "runtime/work.lock").write_text("fixture")
        assert cli("run", check=False).returncode != 0
        (wf / "runtime/work.lock").unlink()
        # User-side transition validation.
        assert cli("retry", "0001", check=False).returncode != 0
        # Monitor actual local supplied fixture data.
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with subprocess.Popen(
            [sys.executable, str(wf / "wf.py"), "dashboard", "--port", str(port)],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as server:
            try:
                for i in range(50):
                    try:
                        with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/api/status", timeout=1
                        ) as resp:
                            data = json.load(resp)
                        break
                    except OSError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError("Dashboard unavailable")
                assert len(data["tasks"]) == 2 and all(
                    t["status"] == "accepted" for t in data["tasks"]
                )
                assert data["observed_threads"] >= 5 and data["totals"]["totalTokens"] > 0
                totals = {k: 0 for k in data["totals"]}
                fixture = json.loads((wf / "runtime/fixture-threads.json").read_text())
                for thread in fixture.values():
                    for k, v in thread["total"].items():
                        totals[k] += v
                windows = data["limit_windows"]
                assert windows["five_hours"]["used_percent"] == 26
                assert windows["week"]["used_percent"] == 60
                assert (
                    windows["five_hours"]["tokens"]
                    == windows["week"]["tokens"]
                    == totals["totalTokens"]
                )
                assert data["totals"] == totals, (data["totals"], totals)
                assert {r["stage"] for r in data["usage_records"]} >= {
                    "initialization",
                    "planning",
                    "execution",
                    "review",
                }
                assert {r["model"] for r in data["usage_records"]} == {
                    "fixture-master",
                    "fixture-worker",
                }
                assert any(f["path"].endswith("PROJECT.md") for f in data["files"])
                for path in ["/", "/app.js", "/style.css"]:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}" + path) as resp:
                        assert resp.status == 200 and resp.read()
                print("Dashboard JSON + 3 frontend assets: OK")
            finally:
                server.terminate()
        print(
            "PASS: install → master → compact → queue/dependencies → worker → compact/reset → review → dashboard"
        )


if __name__ == "__main__":
    run()
