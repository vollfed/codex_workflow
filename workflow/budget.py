"""Local approximation; never model billing or subscription limits."""

import math
import re
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=4)
def encoding(name):
    try:
        import tiktoken

        return tiktoken.get_encoding(name)
    except Exception:
        return None


def count(text, name):
    enc = encoding(name)
    return (
        len(enc.encode(text, disallowed_special=()))
        if enc
        else math.ceil(len(text.encode("utf-8")) / 4)
    )


@lru_cache(maxsize=512)
def measure(path, size, mtime, name):
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    sections = []
    for c in re.split(r"(?m)^(?=#{1,6}\s)", text):
        if c.strip():
            first = c.splitlines()[0][:100]
            sections.append(
                dict(
                    name=first.lstrip("# ").strip() if first.startswith("#") else "(preamble)",
                    tokens=count(c, name),
                )
            )
    return dict(
        tokens=count(text, name),
        bytes=size,
        sections=sorted(sections, key=lambda x: -x["tokens"])[:8],
    )


def file_rows(root, wf, cfg):
    paths = [
        root / "AGENTS.md",
        wf / "workflow.toml",
        *wf.glob("*.md"),
        *(wf / "roles").glob("*.md"),
        *(wf / "tasks").glob("[0-9]*/*.md"),
        *(wf / "tasks").glob("[0-9]*/META.json"),
    ]
    result = []
    for p in paths:
        if (
            p.name not in cfg["budgets"]
            or not p.is_file()
            or p.is_symlink()
            or not p.resolve().is_relative_to(root)
        ):
            continue
        try:
            st = p.stat()
            result.append(
                dict(
                    path=p.relative_to(root).as_posix(),
                    budget=cfg["budgets"][p.name],
                    **measure(str(p), st.st_size, st.st_mtime_ns, cfg["monitor"]["encoding"]),
                )
            )
        except (OSError, ValueError):
            continue
    return sorted(result, key=lambda f: -f["tokens"] / f["budget"])
