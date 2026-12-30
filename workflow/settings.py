"""Whitelisted local dashboard settings, preserving unrelated TOML text and comments."""

import datetime as dt
import hashlib
import json
import re

from config import efforts, load_text, model_id, models
from rpc import RPC
from wf import CFG, IN_PROGRESS, ROOT, RT, WF, atomic, lock, log_event, metas, read

FIELDS = {
    "master": ("model", "effort"),
    "worker": (
        "model",
        "effort",
        "max_turns",
        "max_attempts",
        "auto_retry_review",
        "escalation_after_failures",
        "escalation_model",
        "escalation_effort",
    ),
    "context": (
        "soft_limit",
        "hard_limit",
        "native_auto_compact_limit",
        "max_compactions",
        "min_reduction_percent",
    ),
    "monitor": ("encoding", "refresh_seconds", "warning_percent", "inactivity_warning_seconds"),
    "budgets": (
        "AGENTS.md",
        "PROJECT.md",
        "TREE.md",
        "DECISIONS.md",
        "MASTER_STATE.md",
        "TASK.md",
        "REQUEST.md",
        "STATE.md",
        "RESULT.md",
        "REVIEW.md",
        "META.json",
        "workflow.toml",
        "master.md",
        "worker.md",
    ),
    "server": ("timeout_seconds",),
    "dashboard": ("port",),
}


def public(c):
    return {section: {k: c[section][k] for k in keys} for section, keys in FIELDS.items()}


def revision(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def get_settings():
    text = (WF / "workflow.toml").read_text(encoding="utf-8")
    c = load_text(text)
    return {"settings": public(c), "revision": revision(text)}


def comment_suffix(value):
    quote = None
    escaped = False
    for i, ch in enumerate(value):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "#":
            return " " + value[i:]
    return ""


def scalar(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if type(v) in (int, float):
        return repr(v)
    raise ValueError("Settings must be scalar values")


def patch(text, values):
    allowed = FIELDS
    if not isinstance(values, dict) or set(values) != set(allowed):
        raise ValueError("Invalid settings groups")
    for sec, keys in allowed.items():
        if not isinstance(values[sec], dict) or set(values[sec]) != set(keys):
            raise ValueError(f"Invalid keys in [{sec}]")
    section = None
    found = set()
    result = []
    for line in text.splitlines(keepends=True):
        heading = re.fullmatch(r"\s*\[([^\[\]]+)\]\s*(?:#.*)?\n?", line)
        if heading:
            section = heading.group(1).strip()
            result.append(line)
            continue
        edited = False
        if section in allowed:
            for k in allowed[section]:
                expr = (
                    r"^(\s*(?:"
                    + re.escape(json.dumps(k))
                    + "|"
                    + re.escape(k)
                    + r")\s*=\s*)([^\r\n]*)(\r?\n)?$"
                )
                m = re.match(expr, line)
                if m:
                    if (section, k) in found:
                        raise ValueError(f"Ambiguous setting {section}.{k}")
                    # Even unchanged settings must be safely recognized before writing.
                    result.append(
                        m.group(1)
                        + scalar(values[section][k])
                        + comment_suffix(m.group(2))
                        + (m.group(3) or "")
                    )
                    found.add((section, k))
                    edited = True
                    break
        if not edited:
            result.append(line)
    expected = {(s, k) for s, ks in allowed.items() for k in ks}
    if found != expected:
        raise ValueError(
            "Cannot safely edit nonstandard TOML layout; use a simple [section] / key = scalar layout"
        )
    return "".join(result)


def apply_settings(values, expected_revision):
    with lock("work"), lock("master"), lock("queue"):
        if any(m.get("status") in IN_PROGRESS for m in metas()):
            raise RuntimeError(
                "Busy or stale lock: active task; finish/recover before saving settings"
            )
        if any((read(p, {}) or {}).get("active") for p in (RT / "sessions").glob("*.json")):
            raise RuntimeError(
                "Busy or stale lock: active session; finish/recover before saving settings"
            )
        path = WF / "workflow.toml"
        if path.is_symlink():
            raise ValueError("Refusing to edit symlinked workflow.toml")
        old = path.read_text(encoding="utf-8")
        if revision(old) != expected_revision:
            raise ValueError("Settings changed on disk; reload before saving")
        old_cfg = load_text(old)
        patched = patch(old, values)
        new = load_text(patched)
        # Ensure nothing outside the whitelist changed semantically.
        for section, data in old_cfg.items():
            if isinstance(data, dict):
                for key, val in data.items():
                    if key not in FIELDS.get(section, ()) and new.get(section, {}).get(key) != val:
                        raise ValueError("Unrelated setting would change")
            elif new.get(section) != data:
                raise ValueError("Unrelated setting would change")
        if patched != old:
            backup = (
                RT
                / "config-backups"
                / dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%f-workflow.toml")
            )
            atomic(backup, old)
            atomic(path, patched)
            log_event("settings_saved")
        CFG.update(new)
        return {"settings": public(new), "revision": revision(patched)}


def catalog():
    with lock("work"), lock("master"):
        c = load_text((WF / "workflow.toml").read_text(encoding="utf-8"))
        with RPC(c["server"]["command"], ROOT, 30, RT / "server.log") as rpc:
            return [
                {
                    "id": model_id(m),
                    "name": m.get("displayName") or model_id(m),
                    "efforts": efforts(m),
                }
                for m in models(rpc)
            ]
