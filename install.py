#!/usr/bin/env python3
"""Install/upgrade a portable workflow without overwriting project-owned data."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import tempfile
import tomllib
from pathlib import Path

BASE = Path(__file__).resolve().parent
# The editable folder is visible in Finder. Released ZIPs retain the original layout.
SOURCE = BASE / "workflow" if (BASE / "workflow").is_dir() else BASE / ".workflow"
VERSION = (SOURCE / "VERSION").read_text(encoding="utf-8").strip()
MANIFEST = "VERSION.json"

# Only these program files are managed on upgrade. Configuration and project
# memory are initialized separately and belong to the user after installation.
PROGRAM_FILES = (
    ".gitignore",
    "VERSION",
    "activity.py",
    "budget.py",
    "config.py",
    "dashboard/app.js",
    "dashboard/index.html",
    "dashboard/style.css",
    "dashboard_server.py",
    "limits.py",
    "monitoring.py",
    "roles/master.md",
    "roles/worker.md",
    "rpc.py",
    "seed/DECISIONS.md",
    "seed/MASTER_STATE.md",
    "seed/PROJECT.md",
    "seed/TASK.md",
    "seed/TREE.md",
    "settings.py",
    "tests/fake_server.py",
    "usage.py",
    "wf.py",
)
MEMORY_FILES = ("PROJECT.md", "TREE.md", "DECISIONS.md", "MASTER_STATE.md")

START = "<!-- workflow-template:start -->"
END = "<!-- workflow-template:end -->"
BLOCK = """<!-- workflow-template:start -->
## Project workflow
- Read .workflow/PROJECT.md for context; consult TREE.md and DECISIONS.md when relevant.
- Master: plan, preserve compact memory, enqueue well-scoped tasks, independently review actual changes. Never send the full master conversation to workers.
- Worker: use only the assigned task and relevant project files. Maintain STATE.md and RESULT.md within the budget in workflow.toml.
- Change queue/status via the workflow CLI. Do not edit META.json by hand.
- Run `python .workflow/wf.py --help` for commands and `python .workflow/wf.py check-files` for budgets.
<!-- workflow-template:end -->"""


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def version_numbers(version: str) -> tuple[int, ...]:
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
        raise ValueError(f"Expected a version like 0.2.1, got {version!r}")
    return tuple(int(part) for part in version.split("."))


def template_files() -> dict[str, Path]:
    """Use clean seeds even if someone ran the CLI inside the unpacked template."""
    files = {name: SOURCE / name for name in (*PROGRAM_FILES, "workflow.toml")}
    for name in MEMORY_FILES:
        files[name] = SOURCE / "seed" / name
    return files


def programs():
    return {name: digest(SOURCE / name) for name in PROGRAM_FILES}


def atomic(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".wf-install-", dir=p.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def agents_content(p):
    if p.is_symlink():
        raise RuntimeError("AGENTS.md is a symlink; use --no-agents")
    old = p.read_text(encoding="utf-8") if p.exists() else ""
    if old.count(START) != old.count(END) or old.count(START) > 1:
        raise RuntimeError("Ambiguous workflow block in AGENTS.md")
    if START in old:
        start = old.index(START)
        end = old.index(END) + len(END)
        if end < start:
            raise RuntimeError("Invalid workflow block in AGENTS.md")
        return old[:start] + BLOCK + old[end:]
    return old + ("\n" if old and not old.endswith("\n") else "") + "\n" + BLOCK + "\n"


def merge_config(old, defaults):
    """Append missing flat keys to existing named tables; preserve user text/comments."""
    current = tomllib.loads(old)
    standard = tomllib.loads(defaults)

    def literal(v):
        if isinstance(v, bool):
            return str(v).lower()
        if isinstance(v, str):
            return json.dumps(v, ensure_ascii=False)
        if isinstance(v, list):
            return "[" + ", ".join(literal(x) for x in v) + "]"
        if isinstance(v, (int, float)):
            return str(v)
        raise ValueError("Unsupported new default type")

    for section, values in standard.items():
        if section not in current:
            old = (
                old.rstrip()
                + "\n\n["
                + section
                + "]\n"
                + "\n".join(f"{json.dumps(k)} = {literal(v)}" for k, v in values.items())
                + "\n"
            )
            continue
        missing = {k: v for k, v in values.items() if k not in current[section]}
        if not missing:
            continue
        header = re.search(r"^\s*\[" + re.escape(section) + r"\]\s*(?:#.*)?$", old, re.M)
        if not header:
            raise RuntimeError(f"Cannot safely merge [{section}]; add missing parameters manually")
        following = re.search(r"^\s*\[", old[header.end() :], re.M)
        pos = header.end() + following.start() if following else len(old)
        old = (
            old[:pos].rstrip()
            + "\n"
            + "\n".join(f"{json.dumps(k)} = {literal(v)}" for k, v in missing.items())
            + "\n\n"
            + old[pos:].lstrip("\n")
        )
    merged = tomllib.loads(old)
    for section, values in current.items():
        if isinstance(values, dict):
            if any(merged.get(section, {}).get(k) != v for k, v in values.items()):
                raise RuntimeError("Config merge changed an existing value")
        elif merged.get(section) != values:
            raise RuntimeError("Config merge changed an existing value")
    return old


@contextlib.contextmanager
def idle(dest):
    rt = dest / "runtime"
    rt.mkdir(exist_ok=True)
    held = []
    try:
        # Obtain the same locks used by v0.1 and v0.2; prevents starts during update.
        for name in ("work", "master", "queue"):
            p = rt / (name + ".lock")
            try:
                fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                raise RuntimeError(
                    f"Upgrade refused: active/stale {p.name}; verify manually"
                ) from None
            held.append(p)
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()))
        for p in (dest / "tasks").glob("*/META.json"):
            if json.loads(p.read_text(encoding="utf-8")).get("status") in {"running", "reviewing"}:
                raise RuntimeError(f"Upgrade refused: active task {p.parent.name}")
        for p in (rt / "sessions").glob("*.json"):
            if json.loads(p.read_text(encoding="utf-8")).get("active"):
                raise RuntimeError(f"Upgrade refused: active/stale session {p.stem}")
        yield
    finally:
        for p in reversed(held):
            p.unlink(missing_ok=True)


def changes(target, agents):
    dest = target / ".workflow"
    manifest = dest / MANIFEST
    if manifest.exists():
        installed = json.loads(manifest.read_text(encoding="utf-8"))
        version = installed["version"]
        baseline = installed["programs"]
        # Manifest-based upgrades started in 0.2.0. Never downgrade a newer installation.
        if not (0, 2, 0) <= version_numbers(version) <= version_numbers(VERSION):
            raise RuntimeError(f"Unsupported installed version {version}")
    else:
        version = "0.1 (legacy)"
        baseline = json.loads((BASE / "v01-manifest.json").read_text(encoding="utf-8"))
    result = {}
    conflicts = []
    for path, sha in programs().items():
        p = dest / path
        if p.is_symlink() or any(q.is_symlink() for q in p.parents if q.is_relative_to(dest)):
            conflicts.append(path)
            continue
        if p.exists() and digest(p) not in {sha, baseline.get(path)}:
            conflicts.append(path)
            continue
        if not p.exists() or digest(p) != sha:
            result[p] = (SOURCE / path).read_bytes()
    if conflicts:
        raise RuntimeError(
            "Local program changes; preserve/merge manually before upgrade (put custom role instructions in roles/*.local.md): "
            + ", ".join(conflicts)
        )
    config = dest / "workflow.toml"
    if config.is_symlink():
        raise RuntimeError("workflow.toml is a symlink")
    old = config.read_text(encoding="utf-8")
    merged = merge_config(old, (SOURCE / "workflow.toml").read_text(encoding="utf-8"))
    if old != merged:
        result[config] = merged.encode()
    if agents:
        p = target / "AGENTS.md"
        new = agents_content(p).encode()
        if not p.exists() or p.read_bytes() != new:
            result[p] = new
    result[manifest] = (
        json.dumps({"version": VERSION, "programs": programs()}, indent=2) + "\n"
    ).encode()
    return version, result


def install(target: Path, agents=True, upgrade=False, dry_run=False):
    target = target.resolve()
    dest = target / ".workflow"
    if dest.is_symlink():
        raise RuntimeError("Refusing symlinked .workflow")
    if not upgrade:
        if dest.exists():
            raise RuntimeError(f"Refusing to overwrite {dest}; use --upgrade")
        if dry_run:
            print("Would install", dest)
            return
        target.mkdir(parents=True, exist_ok=True)
        old_agents = target / "AGENTS.md"
        new_agents = agents_content(old_agents) if agents else None
        original_agents = old_agents.read_bytes() if agents and old_agents.exists() else None
        dest.mkdir()
        try:
            for name, source in template_files().items():
                output = dest / name
                output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, output)
            for name in ("runtime", "tasks"):
                (dest / name).mkdir()
            atomic(
                dest / MANIFEST,
                (
                    json.dumps({"version": VERSION, "programs": programs()}, indent=2) + "\n"
                ).encode(),
            )
            if agents:
                atomic(old_agents, new_agents.encode())
        except BaseException:
            if dest.exists():
                shutil.rmtree(dest)
            if agents:
                if original_agents is None:
                    old_agents.unlink(missing_ok=True)
                else:
                    atomic(old_agents, original_agents)
            raise
        print(
            f"Installed {VERSION}: {dest}\nNext: python .workflow/wf.py doctor; python .workflow/wf.py init"
        )
        return
    if not dest.is_dir():
        raise RuntimeError("No existing installation to upgrade")
    if dry_run:
        if any((dest / "runtime").glob("*.lock")):
            raise RuntimeError("Upgrade refused: existing lock(s)")
        version, planned = changes(target, agents)
        print(f"Dry run: {version} → {VERSION}")
        for p in planned:
            print("Would update", p.relative_to(target))
        return
    with idle(dest):
        version, planned = changes(target, agents)
        backup = target / (
            ".workflow-backup-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        )
        backup.mkdir()
        shutil.copytree(
            dest,
            backup / ".workflow",
            symlinks=True,
            ignore=shutil.ignore_patterns("*.lock", "__pycache__"),
        )
        if (target / "AGENTS.md").exists():
            shutil.copy2(target / "AGENTS.md", backup / "AGENTS.md", follow_symlinks=False)
        written = []
        try:
            for p, data in planned.items():
                atomic(p, data)
                written.append(p)
        except BaseException:
            for p in reversed(written):
                original = backup / p.relative_to(target)
                if original.exists():
                    atomic(p, original.read_bytes())
                else:
                    p.unlink(missing_ok=True)
            print("Rolled back changed files. Backup:", backup)
            raise
        print(f"Upgraded {version} → {VERSION}; backup: {backup}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("target", nargs="?", default=".")
    p.add_argument("--no-agents", action="store_true")
    p.add_argument("--upgrade", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    try:
        install(Path(a.target), not a.no_agents, a.upgrade, a.dry_run)
    except (OSError, ValueError, RuntimeError, KeyError) as e:
        p.exit(1, f"Error: {e}\n")
