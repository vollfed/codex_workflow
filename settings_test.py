"""Deterministic settings and catalog HTTP API tests, no model calls."""

import copy
import json
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

from test_support import install_fixture


def run():
    with tempfile.TemporaryDirectory(prefix="wf-settings-") as tmp:
        project = Path(tmp) / "project"
        wf = install_fixture(project)
        config = wf / "workflow.toml"
        original = (
            config.read_text().replace(
                "soft_limit = 30000", "soft_limit = 30000 # preserve this comment"
            )
            + '\n[custom]\nname="keep # literal"\n'
        )
        config.write_text(original)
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

            def get(path):
                with urllib.request.urlopen(base + path, timeout=2) as r:
                    return json.load(r)

            for i in range(60):
                try:
                    s = get("/api/status")
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("No dashboard")

            def post(path, data, token=s["csrf_token"]):
                req = urllib.request.Request(
                    base + path,
                    data=json.dumps(data).encode(),
                    headers={
                        "Origin": base,
                        "Content-Type": "application/json",
                        "X-Workflow-CSRF": token,
                    },
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        return r.status, json.load(r)
                except urllib.error.HTTPError as e:
                    return e.code, json.load(e)

            settings = get("/api/settings")
            assert "command" not in settings["settings"]["server"]
            code, cat = post("/api/models", {})
            assert code == 200 and {m["id"] for m in cat["models"]} == {
                "fixture-master",
                "fixture-worker",
            }
            assert not (wf / "runtime/usage-audit.jsonl").exists()
            new = copy.deepcopy(settings)
            new["settings"]["context"]["soft_limit"] = 32000
            new["settings"]["context"]["hard_limit"] = 62000
            new["settings"]["context"]["max_compactions"] = 1
            new["settings"]["worker"]["max_attempts"] = 4
            new["settings"]["worker"]["escalation_after_failures"] = 3
            new["settings"]["monitor"]["refresh_seconds"] = 2
            new["settings"]["budgets"]["RESULT.md"] = 700
            bad = copy.deepcopy(new)
            bad["settings"]["context"]["hard_limit"] = 1
            assert post("/api/settings", bad)[0] == 400 and config.read_text() == original
            bad = copy.deepcopy(new)
            bad["settings"]["server"]["command"] = ["bad"]
            assert post("/api/settings", bad)[0] == 400
            assert post("/api/settings", new, token="wrong")[0] == 403
            (wf / "runtime/work.lock").write_text("fixture")
            assert post("/api/settings", new)[0] == 409
            (wf / "runtime/work.lock").unlink()
            code, res = post("/api/settings", new)
            assert code == 200, res
            c = tomllib.loads(config.read_text())
            assert (
                c["context"]["soft_limit"] == 32000
                and c["context"]["max_compactions"] == 1
                and c["worker"]["max_attempts"] == 4
                and c["monitor"]["refresh_seconds"] == 2
                and c["budgets"]["RESULT.md"] == 700
            )
            assert (
                c["server"]["command"] == tomllib.loads(original)["server"]["command"]
                and c["custom"]["name"] == "keep # literal"
                and "# preserve this comment" in config.read_text()
            )
            assert (
                get("/api/status")["context"]["soft_limit"] == 32000
                and get("/api/status")["refresh_seconds"] == 2
            )
            assert get("/api/settings") == res and res["revision"] != settings["revision"]
            assert (
                list((wf / "runtime/config-backups").glob("*workflow.toml"))[0].read_text()
                == original
            )
            assert post("/api/settings", new)[0] == 400, "Stale config revision must be rejected"
            assert not (wf / "runtime/usage-audit.jsonl").exists()
            print(
                "PASS: settings save, context/worker/budget/monitor changes visible immediately, original config backup, comments and unknown values preserved, invalid/stale/unsafe/active writes rejected, model catalog no LLM turn"
            )
        finally:
            p.terminate()
            p.wait(timeout=5)


if __name__ == "__main__":
    run()
