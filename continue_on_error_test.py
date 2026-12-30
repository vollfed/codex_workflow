"""Deterministic queue isolation on protocol exceptions and per-run retry switch."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from test_support import install_fixture


def run():
    with tempfile.TemporaryDirectory(prefix="wf-continue-") as tmp:
        project = Path(tmp) / "project"
        wf = install_fixture(project)
        (project / "task.md").write_text("# Objective\nFixture.\n")

        def cli(*a, env=None, ok=True):
            r = subprocess.run(
                [sys.executable, str(wf / "wf.py"), *a],
                cwd=project,
                env=dict(os.environ, **(env or {})),
                capture_output=True,
                text=True,
                timeout=60,
            )
            if ok and r.returncode:
                raise AssertionError(r.stdout + "\n" + r.stderr)
            if not ok and not r.returncode:
                raise AssertionError("Expected nonzero result")
            return r

        def meta(id_):
            return json.loads((wf / "tasks" / id_ / "META.json").read_text())

        for title in (
            "Worker error",
            "Review error",
            "Independent task",
            "Dependent on first",
            "Negative review / no retry",
            "Independent final",
        ):
            args = ["new", "--title", title, "--file", str(project / "task.md")]
            if title == "Dependent on first":
                args += ["--depends", "0001"]
            cli(*args)
        result = cli(
            "run", "--all", "--review", env={"WF_FIXTURE_FAIL_WORKER_IDS": "0001"}, ok=False
        )
        assert (
            meta("0001")["status"] == "blocked" and meta("0002")["status"] == "pending"
        ), "Default must stop at first exception"
        # Then test review failure, worker failure, and a negative review with per-run no retries.
        cli("retry", "0001")
        result = cli(
            "run",
            "--all",
            "--review",
            "--continue-on-error",
            "--no-auto-retry",
            env={
                "WF_FIXTURE_FAIL_WORKER_IDS": "0001",
                "WF_FIXTURE_FAIL_REVIEW_IDS": "0002",
                "WF_FIXTURE_REWORKS": "1",
                "WF_FIXTURE_REWORK_IDS": "0005",
            },
            ok=False,
        )
        assert (
            meta("0001")["status"] == "blocked"
            and meta("0002")["status"] == "verify"
            and meta("0004")["status"] == "pending"
        )
        assert meta("0005")["status"] == "rework" and meta("0005")["attempts"] == 1
        for id_ in ("0003", "0006"):
            assert meta(id_)["status"] == "accepted" and meta(id_)["attempts"] == 1, id_
        assert "Continuing with other ready tasks" in result.stderr
        assert meta("0006")["attempts"] == 1
        events = [
            json.loads(line) for line in (wf / "runtime/events.jsonl").read_text().splitlines()
        ]
        assert {
            "worker_started",
            "worker_completed",
            "review_started",
            "master_reviewed",
            "dispatch_error",
        } <= {e["event"] for e in events}
        assert {e["task_id"] for e in events if e["event"] == "dispatch_error"} == {"0001", "0002"}
        assert all(e.get("time") for e in events)
        print(
            "PASS: default fail-fast; --continue-on-error isolates worker/review exceptions, processes independent tasks, preserves dependencies and exits nonzero; --no-auto-retry leaves rework after one attempt; activity journal"
        )


if __name__ == "__main__":
    run()
