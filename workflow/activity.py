"""Compact durable activity journal; no prompts, command output or credentials."""

import datetime as dt
import json
import os
from pathlib import Path


def timestamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def append_event(runtime, event, **details):
    runtime = Path(runtime)
    row = {"time": timestamp(), "event": event, **details}
    data = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > 4096:
        raise ValueError("Activity event is too large")
    fd = os.open(runtime / "events.jsonl", os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def recent_events(runtime, limit=20):
    path = Path(runtime) / "events.jsonl"
    if not path.is_file():
        return []
    with path.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        start = max(0, size - 65536)
        f.seek(start)
        data = f.read()
    lines = data.splitlines()
    if start:
        lines = lines[1:]
    result = []
    for line in reversed(lines):
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                result.append(row)
        except (ValueError, TypeError):
            continue
        if len(result) >= limit:
            break
    return result
