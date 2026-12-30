"""Run actual dashboard against active deterministic app-server events; optional Chromium checks.
No external network, no LLM. Use --browser for real Chromium (Playwright installed separately).
"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from test_support import install_fixture


def wait_for(poll, description, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if value := poll():
                return value
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.08)
    raise AssertionError("Timed out: " + description)


def check(browser=False):
    with tempfile.TemporaryDirectory(prefix="wf-ui-") as tmp:
        root = Path(tmp) / "project"
        wf = install_fixture(root)
        config = wf / "workflow.toml"
        content = config.read_text()
        content = (
            content.replace("soft_limit = 30000", "soft_limit = 80")
            .replace("hard_limit = 60000", "hard_limit = 160")
            .replace("refresh_seconds = 3", "refresh_seconds = 1")
            .replace("inactivity_warning_seconds = 120", "inactivity_warning_seconds = 1")
        )
        config.write_text(content)

        def cli(*a):
            return subprocess.run(
                [sys.executable, str(wf / "wf.py"), *a],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )

        cli("init")
        (root / "task.md").write_text("# Verify\nCreate fixture file.\n")
        cli("new", "--title", "UI test task", "--file", str(root / "task.md"))
        (wf / "PROJECT.md").write_text("# LARGE\n" + "oversized project memory unit. " * 3500)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"

        def snapshot():
            with urllib.request.urlopen(url + "/api/status", timeout=2) as r:
                return json.load(r)

        server = subprocess.Popen(
            [sys.executable, str(wf / "wf.py"), "dashboard", "--port", str(port)],
            cwd=root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        worker = None
        try:
            wait_for(snapshot, "dashboard API")

            def run_worker():
                env = dict(os.environ, WF_FIXTURE_DELAY_SECONDS="2.5")
                return subprocess.Popen(
                    [sys.executable, str(wf / "wf.py"), "run", "--id", "0001", "--review"],
                    cwd=root,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )

            def live():
                d = snapshot()
                s = next((x for x in d["sessions"] if x["key"] == "worker-0001"), None)
                return (
                    s
                    if s
                    and s["active"]
                    and (
                        s["threads"].get(s["thread_id"], {}).get("last", {}).get("inputTokens") or 0
                    )
                    > 0
                    and s["last_input"] is None
                    else None
                )

            def zero():
                d = snapshot()
                s = next(x for x in d["sessions"] if x["key"] == "worker-0001")
                return (
                    s
                    if s["active"]
                    and s["last_input"] == 100
                    and s["threads"][s["thread_id"]]["last"].get("inputTokens") == 0
                    else None
                )

            if browser:
                from playwright.sync_api import expect, sync_playwright

                with sync_playwright() as p:
                    executable = os.environ.get("CHROMIUM_PATH") or (
                        shutil.which("chromium")
                        if not Path(p.chromium.executable_path).exists()
                        else None
                    )
                    # No insecure external access or fake browser fallback.
                    b = p.chromium.launch(executable_path=executable, headless=True)
                    try:
                        page = b.new_page(viewport={"width": 1280, "height": 900})
                        errors = []
                        page.on("pageerror", lambda e: errors.append(str(e)))
                        page.on(
                            "console",
                            lambda msg: errors.append(msg.text) if msg.type == "error" else None,
                        )
                        page.goto(url)
                        expect(page.locator("#task-count")).to_have_text("1 задача")
                        expect(page.locator(".lane").nth(0)).to_contain_text("UI test task")
                        project_file = page.locator(".file").filter(
                            has=page.locator(".path", has_text=".workflow/PROJECT.md")
                        )
                        expect(project_file.locator(".bad-text")).to_be_visible()
                        project_file.locator("summary").click()
                        expect(project_file.locator("details")).to_have_attribute("open", "")
                        page.wait_for_timeout(1400)
                        expect(project_file.locator("details")).to_have_attribute("open", "")
                        page.select_option("#file-filter", "warning")
                        expect(project_file).to_be_visible()
                        assert page.locator(".file").count() < len(snapshot()["files"])
                        page.select_option("#file-filter", "all")
                        expect(project_file.locator("details")).to_have_attribute("open", "")
                        worker = run_worker()
                        wait_for(live, "input visible before turn completion")
                        expect(page.locator(".lane").nth(1)).to_contain_text("UI test task")
                        expect(
                            page.locator(".session").filter(has_text="worker-0001").locator(".val")
                        ).to_contain_text("100 / 80")
                        wait_for(zero, "zero-valued compaction event")
                        expect(
                            page.locator(".session").filter(has_text="worker-0001").locator(".val")
                        ).to_contain_text("100 / 80")
                        expect(page.locator("#history")).to_contain_text("Codex подтвердил сжатие")
                        expect(page.locator(".lane").nth(3)).to_contain_text(
                            "UI test task", timeout=25000
                        )
                        expect(page.locator("#history")).to_contain_text("100 → 95 (−5%)")
                        assert not page.locator("#history").inner_text().count("→ —")
                        page.select_option("#usage-group", "role")
                        expect(page.locator("#breakdown")).to_contain_text("Исполнитель")
                        page.locator("#tab-analysis").click()
                        page.locator("#user-request").fill(
                            "Prepare fixture task from this description"
                        )
                        page.locator("#analyze-button").click()
                        expect(page.locator("#draft-form")).to_be_visible(timeout=20000)
                        expect(page.locator("#draft-description")).to_have_value(
                            "Prepare fixture task from this description"
                        )
                        page.locator("#draft-title").fill("Edited draft via browser")
                        page.locator("#draft-body").fill("# Objective\nEdited body")
                        page.wait_for_timeout(1400)
                        expect(page.locator("#draft-title")).to_have_value(
                            "Edited draft via browser"
                        )
                        page.locator("#enqueue-button").click()
                        expect(page.locator(".lane").nth(0)).to_contain_text(
                            "Edited draft via browser"
                        )
                        accepted = (
                            page.locator(".lane")
                            .nth(3)
                            .locator(".task")
                            .filter(has_text="UI test task")
                        )
                        accepted.get_by_role("button", name="Версии").click()
                        expect(page.locator("#task-versions")).to_contain_text("v1")
                        accepted.get_by_role("button", name="Вернуть").click()
                        page.locator("#return-reason").fill("Browser fixture return feedback")
                        page.locator("#return-button").click()
                        expect(page.locator(".lane").nth(0)).to_contain_text("UI test task")
                        page.locator(".lane").nth(0).locator(".task").filter(
                            has_text="UI test task"
                        ).get_by_role("button", name="Уточнить").click()
                        expect(page.locator("#analysis-heading")).to_have_text(
                            "Уточнение требований"
                        )
                        page.locator("#user-request").fill("The clarified browser fixture request")
                        page.locator("#analyze-button").click()
                        expect(page.locator("#draft-form")).to_be_visible(timeout=20000)
                        page.locator("#enqueue-button").click()
                        expect(page.locator(".lane").nth(0)).to_contain_text("v2")
                        page.locator("#tab-settings").click()
                        expect(page.locator("#settings-form")).to_be_visible()
                        page.locator("#load-models").click()
                        expect(page.locator("#model-catalog-status")).to_contain_text(
                            "Моделей в каталоге: 2"
                        )
                        page.locator("#setting-context-soft_limit").fill("120")
                        page.locator("#setting-context-hard_limit").fill("200")
                        page.locator("#setting-context-max_compactions").fill("1")
                        page.wait_for_timeout(1400)
                        expect(page.locator("#setting-context-soft_limit")).to_have_value("120")
                        page.locator("#save-settings").click()
                        expect(page.locator("#settings-status")).to_contain_text(
                            "Настройки сохранены"
                        )
                        assert snapshot()["context"]["soft_limit"] == 120
                        page.set_viewport_size({"width": 375, "height": 812})
                        assert page.evaluate(
                            "document.documentElement.scrollWidth <= window.innerWidth"
                        )
                        assert not errors, errors
                        print(
                            "PASS: Chromium: live metric, fallback, lane transitions, preserved sections, warning filter, budget, history, usage, mobile width and no JS errors (fixture events)"
                        )
                    finally:
                        b.close()
            else:
                worker = run_worker()
                s = wait_for(live, "live pre-completion metrics")
                assert s["last_input"] is None
                assert (
                    s["activity_phase"] == "testing"
                    and s["last_action"] == "testing_started"
                    and s["last_activity_at"]
                )
                wait_for(
                    lambda: (x if (x := live()) and x.get("inactive_warning") else None),
                    "inactivity warning during active test",
                )
                zero_s = wait_for(zero, "zero compaction metric")
                assert zero_s["last_input"] == 100
                print(
                    "PASS: HTTP API publishes active input before completion and preserves last_input through zero compaction event"
                )
            if worker:
                stdout, stderr = worker.communicate(timeout=40)
                if worker.returncode:
                    raise RuntimeError(stdout + "\n" + stderr)
            data = snapshot()
            assert data["tasks"][0]["status"] == ("pending" if browser else "accepted")
            assert any(f["tokens"] >= f["budget"] for f in data["files"])
            s = next(x for x in data["sessions"] if x["key"] == "worker-0001")
            assert any(e["event"] == "native_compaction" for e in s["events"]) and any(
                e["event"] == "compact_observation"
                and e["before_input"] == 100
                and e["after_input"] == 95
                for e in s["events"]
            )
            assert (
                s["test_progress"]["passed"] == 5
                and s["test_progress"]["failed"] == 1
                and s["test_progress"]["runs_ok"] == 1
                and s["test_progress"]["runs_failed"] == 1
            )
            if not browser:
                assert data["tasks"][0].get("started_at") and data["tasks"][0].get(
                    "worker_finished_at"
                )
            assert any(e["event"] == "worker_completed" for e in data["activity_events"]) and any(
                e["event"] == "master_reviewed" for e in data["activity_events"]
            )
            print(
                "PASS: dashboard API fixture running → accepted, over budget, compaction history, real-time action/phase/activity age and inactivity, observed test counts, task timing, event log"
            )
        finally:
            if worker and worker.poll() is None:
                worker.terminate()
                worker.wait(timeout=5)
            server.terminate()
            server.wait(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true")
    check(parser.parse_args().browser)
