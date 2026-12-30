"""Deterministic installer tests; optional --legacy-archive exercises actual v0.1 archive."""

import argparse
import json
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent


def run(legacy=None):
    with tempfile.TemporaryDirectory(prefix="wf-upgrade-") as tmp:
        project = Path(tmp) / "project"
        project.mkdir()
        agents = project / "AGENTS.md"
        agents.write_text("# User rules\nKeep this exact line.\n")

        def install(*args, ok=True):
            r = subprocess.run(
                [sys.executable, str(BASE / "install.py"), str(project), *args],
                capture_output=True,
                text=True,
            )
            if ok and r.returncode:
                raise AssertionError(r.stderr)
            if not ok and not r.returncode:
                raise AssertionError("Expected installer rejection")
            return r

        if legacy:
            with zipfile.ZipFile(legacy) as z:
                for name in z.namelist():
                    if "/.workflow/" not in name:
                        continue
                    rel = name.split("/.workflow/", 1)[1]
                    p = project / ".workflow" / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(z.read(name))
        else:
            install()
            (project / ".workflow/VERSION.json").unlink()
        wf = project / ".workflow"
        rt = wf / "runtime"
        rt.mkdir(exist_ok=True)
        task = wf / "tasks/0001"
        task.mkdir(parents=True, exist_ok=True)
        (task / "META.json").write_text(json.dumps({"id": "0001", "status": "accepted"}))
        (task / "RESULT.md").write_text("Result evidence")
        (task / "REVIEW.md").write_text("Review evidence")
        (wf / "PROJECT.md").write_text("# Existing project\nKeep project context.\n")
        (wf / "MASTER_STATE.md").write_text("Keep existing memory.")
        (rt / "sessions").mkdir(exist_ok=True)
        (rt / "sessions/master.json").write_text(json.dumps({"active": False, "saved": "history"}))
        (wf / "roles/master.local.md").write_text("Custom master extension")
        cfg = wf / "workflow.toml"
        cfg.write_text(
            cfg.read_text()
            .replace("soft_limit = 30000", "soft_limit = 27000")
            .replace("refresh_seconds = 3\n", "")
            + '\n[custom]\nname="keep"\n'
        )
        before = {
            p: p.read_bytes()
            for p in (
                task / "META.json",
                task / "RESULT.md",
                task / "REVIEW.md",
                wf / "PROJECT.md",
                wf / "MASTER_STATE.md",
                rt / "sessions/master.json",
                wf / "roles/master.local.md",
            )
        }
        cfg_before = cfg.read_bytes()
        assert install("--upgrade", "--dry-run").returncode == 0
        assert cfg.read_bytes() == cfg_before and not list(project.glob(".workflow-backup-*"))
        (rt / "work.lock").write_text("active/stale")
        assert "lock" in install("--upgrade", ok=False).stderr
        (rt / "work.lock").unlink()
        app = wf / "dashboard/app.js"
        original = app.read_bytes()
        app.write_bytes(original + b"\n/* local edit */\n")
        assert "Local program changes" in install("--upgrade", ok=False).stderr
        app.write_bytes(original)
        install("--upgrade")
        for p, data in before.items():
            assert p.read_bytes() == data, p
        c = tomllib.loads(cfg.read_text())
        assert (
            c["context"]["soft_limit"] == 27000
            and c["monitor"]["refresh_seconds"] == 3
            and c["custom"]["name"] == "keep"
        )
        assert "# User rules\nKeep this exact line." in agents.read_text()
        assert agents.read_text().count("<!-- workflow-template:start -->") == 1
        assert (
            json.loads((wf / "VERSION.json").read_text())["version"]
            == (wf / "VERSION").read_text().strip()
        )
        backup = list(project.glob(".workflow-backup-*"))
        assert (
            len(backup) == 1
            and (backup[0] / ".workflow/PROJECT.md").read_bytes() == before[wf / "PROJECT.md"]
        )
        # Upgrade is idempotent and preserves local state.
        install("--upgrade")
        assert all(p.read_bytes() == b for p, b in before.items())
        # Simulate a controlled failure after one changed file is written; rollback must restore it.
        import importlib.util

        spec = importlib.util.spec_from_file_location("workflow_installer", BASE / "install.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        (wf / "VERSION.json").unlink()
        app.unlink()
        old_agents = agents.read_bytes()
        real_atomic = mod.atomic
        calls = 0

        def fail_once(path, data):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected write failure")
            return real_atomic(path, data)

        mod.atomic = fail_once
        try:
            mod.install(project, upgrade=True)
        except OSError as err:
            assert str(err) == "injected write failure"
        else:
            raise AssertionError("Expected injected write failure")
        assert (
            not app.exists()
            and not (wf / "VERSION.json").exists()
            and agents.read_bytes() == old_agents
        )
        print("PASS: simulated write failure rolls back partial update")
        print(
            "PASS: upgrade, dry-run, local changes refused, active lock refused, config merge, user files/AGENTS/runtime preserved, backup and repeated upgrade"
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--legacy-archive", type=Path)
    run(p.parse_args().legacy_archive)
