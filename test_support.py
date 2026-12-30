"""Install a temporary project and require the local fake server before any test turn."""

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path


def install_fixture(project: Path) -> Path:
    installer = Path(__file__).with_name("install.py")
    subprocess.run([sys.executable, installer, project], check=True)
    workflow = project / ".workflow"
    config = workflow / "workflow.toml"
    command = [sys.executable, str(workflow / "tests/fake_server.py")]
    text = config.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^command\s*=.*$", lambda _: "command = " + json.dumps(command), text)
    text = text.replace("gpt-6.3-astra", "fixture-master").replace("gpt-6-luna", "fixture-worker")
    if tomllib.loads(text)["server"]["command"] != command:
        raise RuntimeError("Cannot configure the fake server. Stopping before any model calls.")
    config.write_text(text, encoding="utf-8")
    return workflow
