"""Deterministic HTTP tests of the new Analysis tab backend, not a live LLM."""

import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from test_support import install_fixture


def run():
    with tempfile.TemporaryDirectory(prefix="wf-analysis-") as tmp:
        project = Path(tmp) / "project"
        wf = install_fixture(project)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        p = subprocess.Popen(
            [sys.executable, str(wf / "wf.py"), "dashboard", "--port", str(port)],
            cwd=project,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:

            def status():
                with urllib.request.urlopen(base + "/api/status", timeout=2) as r:
                    return json.load(r)

            for i in range(60):
                try:
                    d = status()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("Dashboard did not start")
            token = d["csrf_token"]

            def post(path, data, origin=base, csrf=token):
                req = urllib.request.Request(
                    base + path,
                    data=json.dumps(data).encode(),
                    headers={
                        "Origin": origin,
                        "X-Workflow-CSRF": csrf,
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        return r.status, json.load(r)
                except urllib.error.HTTPError as e:
                    return e.code, json.load(e)

            assert status()["tasks"] == [] and not (wf / "runtime/usage-audit.jsonl").exists()
            assert (
                post("/api/analyze", {"request": "test"}, origin="https://unrelated.example")[0]
                == 403
            )
            assert post("/api/analyze", {"request": "test"}, csrf="wrong")[0] == 403
            assert post("/api/analyze", {"request": "   "})[0] == 400
            (wf / "runtime/work.lock").write_text("fixture")
            assert post("/api/analyze", {"request": "make something"})[0] == 409
            (wf / "runtime/work.lock").unlink()
            code, res = post("/api/analyze", {"request": "Create a tiny file"})
            assert code == 200, res
            draft = res["draft"]
            assert (
                draft["title"] == "Draft fixture task"
                and draft["human_description"] == "Create a tiny file"
                and draft["questions"]
                and draft["budget"] > 0
            )
            before = status()
            assert before["tasks"] == [] and before["usage_records"][0]["stage"] == "analysis"
            assert not list((wf / "tasks").glob("*/TASK.md"))
            audit = (wf / "runtime/usage-audit.jsonl").read_bytes()
            assert (
                post("/api/tasks", {**draft, "title": "Edited title", "depends_on": ["9999"]})[0]
                == 400
            )
            code, res = post(
                "/api/tasks",
                {
                    **draft,
                    "title": "Edited title",
                    "body": "# Objective\nEdited Markdown",
                    "priority": 5,
                },
            )
            assert code == 201, res
            assert res["id"] == "0001"
            task = status()["tasks"][0]
            assert (
                task["title"] == "Edited title"
                and task["status"] == "pending"
                and task["priority"] == 5
            )
            assert (wf / "tasks/0001/REQUEST.md").read_text() == "Create a tiny file\n"
            assert (wf / "tasks/0001/TASK.md").read_text() == "# Objective\nEdited Markdown\n"
            assert (
                wf / "runtime/usage-audit.jsonl"
            ).read_bytes() == audit, "Enqueue must not call a model"
            print(
                "PASS: analysis draft with configured master (fixture), no task before explicit enqueue, edited data saved, no model call when enqueueing/polling, invalid origin/token/input blocked, competing work lock respected"
            )
            code, res = post("/api/tasks", {**draft, "title": "Dependent", "depends_on": ["0001"]})
            assert code == 201
            code, res = post("/api/analyze", {"request": "New clarification", "task_id": "0001"})
            assert code == 200, res
            revision = res["draft"]
            assert (
                revision["expected_version"] == 1
                and status()["tasks"][0]["requirements_version"] == 1
            )
            assert (
                post("/api/revise", {**revision, "depends_on": ["0002"]})[0] == 400
            ), "Dependency cycle must be rejected"
            assert post("/api/revise", {**revision, "expected_version": 2})[0] == 400
            code, res = post("/api/revise", {**revision, "title": "Revised task"})
            assert code == 200 and res["version"] == 2
            assert post("/api/revise", revision)[0] == 400, "Stale draft must be rejected"
            with urllib.request.urlopen(base + "/api/tasks/0001/versions") as r:
                versions = json.load(r)["versions"]
            assert (
                len(versions) == 2
                and versions[0]["title"] == "Edited title"
                and versions[1]["title"] == "Revised task"
            )
            subprocess.run(
                [sys.executable, str(wf / "wf.py"), "run", "--id", "0001", "--review"],
                cwd=project,
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert status()["tasks"][0]["status"] == "accepted"
            code, res = post("/api/return", {"task_id": "0001", "reason": "Human return feedback"})
            assert code == 200
            assert (
                status()["tasks"][0]["status"] == "pending"
                and "Human return feedback" in (wf / "tasks/0001/REVIEW.md").read_text()
            )
            print(
                "PASS: HTML API revision preview/apply, immutable versions, dependency-cycle and stale-version rejection, manual return"
            )
        finally:
            p.terminate()
            p.wait(timeout=5)


if __name__ == "__main__":
    run()
