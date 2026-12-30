"""Deterministic requirements/negative review/escalation tests; no model calls."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from test_support import install_fixture


def run():
    with tempfile.TemporaryDirectory(prefix="wf-revisions-") as tmp:
        project = Path(tmp) / "project"
        wf = install_fixture(project)
        (project / "task.md").write_text(
            "# Objective\nOriginal requirement.\n# Verify\nCheck fixture.\n"
        )

        def cli(*a, reworks=0):
            r = subprocess.run(
                [sys.executable, str(wf / "wf.py"), *a],
                cwd=project,
                env=dict(os.environ, WF_FIXTURE_REWORKS=str(reworks)),
                capture_output=True,
                text=True,
                timeout=60,
            )
            if r.returncode:
                raise AssertionError(r.stdout + "\n" + r.stderr)
            return r.stdout

        def meta(id_):
            return json.loads((wf / "tasks" / id_ / "META.json").read_text())

        cli("init")
        cli(
            "new",
            "--title",
            "Retry me",
            "--description",
            "Human request",
            "--file",
            str(project / "task.md"),
        )
        task = wf / "tasks/0001"
        old = (task / "TASK.md").read_bytes()
        out = cli("run", "--id", "0001", "--review", reworks=2)
        m = meta("0001")
        assert (
            m["status"] == "accepted"
            and m["attempts"] == 3
            and m["failures"] == 2
            and m["escalated"]
            and m["worker_model"] == "fixture-master"
        ), m
        assert "Escalation after 2 failed attempts" in out
        s = json.loads((wf / "runtime/sessions/worker-0001.json").read_text())
        assert [t["model"] for t in s["threads"].values()] == [
            "fixture-worker",
            "fixture-worker",
            "fixture-master",
        ]
        prompts = [
            json.loads(line)
            for line in (wf / "runtime/fixture-prompts.jsonl").read_text().splitlines()
        ]
        headers = [
            next(r["prompt"] for r in prompts if r["thread_id"] == tid) for tid in s["threads"]
        ]
        assert (
            "**Человеческое описание**\nHuman request" in headers[0]
            and "**PROMPT**\n# Objective" in headers[0]
        )
        assert all(
            "Human request" not in h
            and "Original requirement." not in h
            and "**Продолжение работы**" in h
            for h in headers[1:]
        )
        print(
            "PASS: two negative reviews retried automatically; third worker uses configured stronger model; accepted"
        )
        # Second task exhausts the limit; no fourth attempt.
        cli("new", "--title", "Exhaust attempts", "--file", str(project / "task.md"))
        cli("run", "--id", "0002", "--review", reworks=10)
        m2 = meta("0002")
        assert m2["status"] == "rework" and m2["attempts"] == 3 and m2["failures"] == 3
        print("PASS: negative review retry terminates at configured max_attempts")
        preview = json.loads(
            cli("clarify", "0001", "--message", "Clarify the acceptance criterion.")
        )
        assert (
            preview["expected_version"] == 1
            and meta("0001")["requirements_version"] == 1
            and (task / "TASK.md").read_bytes() == old
        )
        draft_file = project / "reviewed-draft.json"
        draft_file.write_text(json.dumps(preview))
        cli("clarify", "0001", "--draft-file", str(draft_file), "--apply")
        m = meta("0001")
        assert (
            m["status"] == "pending"
            and m["requirements_version"] == 2
            and m["attempts"] == 0
            and m["failures"] == 0
            and m["total_attempts"] == 3
        )
        assert (task / "requirements/v0001/TASK.md").read_bytes() == old and (
            task / "requirements/v0002/TASK.md"
        ).read_bytes() == (task / "TASK.md").read_bytes()
        assert (
            "Human request" in (task / "REQUEST.md").read_text()
            and "Clarify the acceptance criterion." in (task / "REQUEST.md").read_text()
        )
        assert len(json.loads(cli("versions", "0001"))) == 2
        assert list((wf / "runtime/archive/0001").glob("*RESULT.md")) and list(
            (wf / "runtime/archive/0001").glob("*REVIEW.md")
        )
        cli("run", "--id", "0001", "--review")
        assert (
            meta("0001")["status"] == "accepted"
            and meta("0001")["worker_model"] == "fixture-worker"
        )
        cli("return", "0001", "--reason", "One more adjustment")
        assert (
            meta("0001")["status"] == "pending"
            and "One more adjustment" in (task / "REVIEW.md").read_text()
        )
        print(
            "PASS: clarification preview, apply v2, immutable v1, archived results/review/state, reset per-version budget, original human request retained, manual return"
        )


if __name__ == "__main__":
    run()
