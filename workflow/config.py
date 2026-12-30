"""Configuration validation and model catalog; no model turns."""

import math
import tomllib
from pathlib import Path

VERSION = Path(__file__).with_name("VERSION").read_text(encoding="utf-8").strip()


def load_config(path):
    try:
        content = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        raise ValueError(f"Cannot read workflow.toml: {e}") from e
    return load_text(content)


def load_text(content):
    try:
        c = tomllib.loads(content)

        def number(section, key, low=1, high=None):
            v = c[section][key]
            if (
                type(v) not in (int, float)
                or not math.isfinite(v)
                or v < low
                or (high is not None and v > high)
            ):
                raise ValueError(f"[{section}].{key}: invalid number")

        def integer(section, key, low=1, high=None):
            number(section, key, low, high)
            if not isinstance(c[section][key], int):
                raise ValueError(f"[{section}].{key}: integer required")

        cmd = c["server"]["command"]
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) and x for x in cmd):
            raise ValueError("[server].command must be a nonempty string array")
        number("server", "timeout_seconds")
        for role in ("master", "worker"):
            for k in ("model", "effort"):
                if not isinstance(c[role][k], str):
                    raise ValueError(f"[{role}].{k} must be a string")
        for k in ("max_turns", "max_attempts", "escalation_after_failures"):
            integer("worker", k)
        for k in ("escalation_model", "escalation_effort"):
            if not isinstance(c["worker"][k], str):
                raise ValueError(f"worker.{k} must be a string")
        if not isinstance(c["worker"]["auto_retry_review"], bool):
            raise ValueError("worker.auto_retry_review must be boolean")
        for k in ("soft_limit", "hard_limit", "max_compactions", "native_auto_compact_limit"):
            integer("context", k, 0 if k in ("max_compactions", "native_auto_compact_limit") else 1)
        if c["context"]["hard_limit"] < c["context"]["soft_limit"]:
            raise ValueError("hard_limit < soft_limit")
        number("context", "min_reduction_percent", 0, 100)
        number("monitor", "refresh_seconds", 1)
        integer("monitor", "inactivity_warning_seconds", 1)
        number("monitor", "warning_percent", 1, 100)
        if not isinstance(c["monitor"]["encoding"], str):
            raise ValueError("monitor.encoding must be a string")
        integer("dashboard", "port", 1, 65535)
        for k in (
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
        ):
            integer("budgets", k)
        return c
    except (OSError, ValueError, TypeError, KeyError) as e:
        raise ValueError(f"Invalid workflow.toml: {e}") from e


def models(rpc):
    result = []
    cursor = None
    seen = set()
    while True:
        params = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = rpc.request("model/list", params)
        result.extend(page["data"])
        cursor = page.get("nextCursor")
        if not cursor:
            return result
        if cursor in seen:
            raise RuntimeError("model/list repeated pagination cursor")
        seen.add(cursor)


def model_id(m):
    return m.get("model") or m.get("id")


def efforts(m):
    return [x["reasoningEffort"] for x in m.get("supportedReasoningEfforts", [])]


def configured_model(catalog, cfg, role):
    wanted = cfg[role]["model"]
    effort = cfg[role]["effort"]
    found = (
        next((m for m in catalog if wanted in (m.get("model"), m.get("id"))), None)
        if wanted
        else next((m for m in catalog if m.get("isDefault")), None)
    )
    if not found:
        raise RuntimeError(
            f'{role}: configured model {wanted or "default"!r} is not available in model/list'
        )
    if effort and effort not in efforts(found):
        raise RuntimeError(
            f'{role}: effort {effort!r} is not supported by {model_id(found)}; available: {", ".join(efforts(found))}'
        )
    return model_id(found)
