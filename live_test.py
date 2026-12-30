"""Opt-in REAL integration test. Uses current Codex login and consumes model tokens.
No fixture, no fallback provider and no private project content. Run only on a trusted machine.
"""

import argparse
import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent


def run(browser=False, keep=False):
    with (
        contextlib.nullcontext(tempfile.mkdtemp(prefix="wf-live-", dir=BASE.parent))
        if keep
        else tempfile.TemporaryDirectory(prefix="wf-live-", dir=BASE.parent)
    ) as tmp:
        project = Path(tmp) / "project"
        project.mkdir()
        (project / "README.md").write_text(
            "# Disposable workflow live test\nCreate one text file with a known value.\n"
        )
        subprocess.run([sys.executable, str(BASE / "install.py"), str(project)], check=True)
        wf = project / ".workflow"
        config = wf / "workflow.toml"
        cfg = (
            config.read_text()
            .replace("soft_limit = 30000", "soft_limit = 1000000")
            .replace("hard_limit = 60000", "hard_limit = 2000000")
        )
        config.write_text(cfg)
        expected = tomllib.loads(cfg)

        def cli(*args):
            print("+", *args, flush=True)
            subprocess.run(
                [sys.executable, str(wf / "wf.py"), *args], cwd=project, check=True, timeout=2400
            )

        cli("doctor")
        cli("models")  # Authentication and catalog failure stop here: NO model calls.
        cli("init")

        def session(key):
            return json.loads((wf / "runtime/sessions" / f"{key}.json").read_text())

        master_initial = session("master")["thread_id"]
        assert session("master")["model"] == expected["master"]["model"]
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        server = subprocess.Popen(
            [sys.executable, str(wf / "wf.py"), "dashboard", "--port", str(port)], cwd=project
        )
        try:

            def status():
                with urllib.request.urlopen(base + "/api/status", timeout=5) as r:
                    return json.load(r)

            for i in range(60):
                try:
                    d = status()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("Dashboard unavailable")

            def post(path, data):
                req = urllib.request.Request(
                    base + path,
                    data=json.dumps(data).encode(),
                    headers={
                        "Origin": base,
                        "Content-Type": "application/json",
                        "X-Workflow-CSRF": d["csrf_token"],
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=2400) as r:
                    return json.load(r)

            request = "Create exactly one file live-marker.txt in the project root containing the exact text workflow-live-ok followed by a newline. Verify its exact contents. Do not modify other project files."
            draft = post("/api/analyze", {"request": request})["draft"]
            assert not status()["tasks"]
            taskid = post("/api/tasks", draft)["id"]
            assert status()["tasks"][0]["status"] == "pending"
            assert session("master")["thread_id"] == master_initial
            cli("run", "--id", taskid, "--review")
            task = wf / "tasks" / taskid
            assert (project / "live-marker.txt").read_text() == "workflow-live-ok\n"
            assert all(
                (task / n).is_file()
                for n in ("REQUEST.md", "TASK.md", "STATE.md", "RESULT.md", "REVIEW.md")
            )
            assert json.loads((task / "META.json").read_text())["status"] == "accepted"
            master = session("master")
            worker = session("worker-" + taskid)
            assert master["thread_id"] == master_initial and worker["thread_id"] != master_initial
            assert (
                master["model"] == expected["master"]["model"]
                and worker["model"] == expected["worker"]["model"]
            )
            for name, s in [("master", master), ("worker", worker)]:
                assert s["configured_effort"] == expected[name]["effort"]
                # Thread response/settings are actual reported effort, not just config.
                actual = s.get("observed_settings", {}).get("effort") or s.get("reasoning_effort")
                if actual != expected[name]["effort"]:
                    raise AssertionError(
                        f"{name}: server did not confirm configured effort (reported {actual!r})"
                    )
                print(name, "server model:", s["model"], "server effort:", actual)
            cli("compact")
            cli(
                "master",
                "Confirm the disposable task is accepted, report concisely, update MASTER_STATE.md, do not edit project code or create new tasks.",
            )
            master = session("master")
            assert master["thread_id"] == master_initial
            native = [e for e in master["events"] if e["event"] == "native_compaction"]
            obs = [e for e in master["events"] if e["event"] == "compact_observation"]
            assert native and obs, "Real compaction confirmation or next-turn observation missing"
            print(
                "Observed compaction comparison:",
                [(e["before_input"], e["after_input"]) for e in obs],
            )
            data = status()
            latest = {}
            role = {}
            # Independently derive totals from raw observed cumulative counters (fresh project; reject regression rather than guess).
            for line in (wf / "runtime/usage-audit.jsonl").read_text().splitlines():
                row = json.loads(line)
                tid = row["thread_id"]
                cur = row["total"]
                prev = latest.get(tid, {})
                assert all(
                    cur.get(k, 0) >= v for k, v in prev.items()
                ), "Counter regression: inspect raw metrics before claiming independent reconciliation"
                latest[tid] = cur
                role[tid] = row["role"]
            sums = {k: sum(t.get(k, 0) for t in latest.values()) for k in data["totals"]}
            assert data["totals"] == sums, (data["totals"], sums)
            for role_name in ("master", "worker"):
                print(
                    role_name,
                    {
                        k: sum(t.get(k, 0) for tid, t in latest.items() if role[tid] == role_name)
                        for k in sums
                    },
                )
            if browser:
                from playwright.sync_api import expect, sync_playwright

                with sync_playwright() as p:
                    b = p.chromium.launch(
                        executable_path=os.environ.get("CHROMIUM_PATH"), headless=True
                    )
                    try:
                        page = b.new_page()
                        errors = []
                        page.on("pageerror", lambda e: errors.append(str(e)))
                        page.goto(base)
                        expect(page.locator(".lane").nth(3)).to_contain_text(
                            data["tasks"][0]["title"]
                        )
                        expect(page.locator("#history")).to_contain_text("Codex подтвердил сжатие")
                        assert not errors, errors
                    finally:
                        b.close()
            else:
                print("Real browser not tested; run with --browser separately.")
        finally:
            server.terminate()
            server.wait(timeout=10)
        # Upgrade and restart dashboard process from preserved state.
        preserve = {
            p: p.read_bytes()
            for p in [
                wf / "PROJECT.md",
                wf / "TREE.md",
                wf / "DECISIONS.md",
                wf / "MASTER_STATE.md",
                task / "TASK.md",
                task / "REQUEST.md",
                task / "STATE.md",
                task / "RESULT.md",
                task / "REVIEW.md",
                task / "META.json",
                wf / "runtime/sessions/master.json",
                wf / "runtime/usage-audit.jsonl",
                config,
            ]
        }
        subprocess.run(
            [sys.executable, str(BASE / "install.py"), str(project), "--upgrade"], check=True
        )
        assert all(p.read_bytes() == b for p, b in preserve.items())
        cli("status")
        print(
            "PASS: actual Codex install, init, analysis draft, queue, independent worker, master review, real compaction + metrics, session resume, upgrade"
        )
        if keep:
            print("Test data retained at", tmp)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        required=True,
        help="Explicit permission to make paid/quota-counting model calls",
    )
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--keep", action="store_true")
    a = parser.parse_args()
    run(a.browser, a.keep)
