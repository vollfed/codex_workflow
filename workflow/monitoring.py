"""Conservative summaries of observed agent events. No raw tool output is persisted."""

import re

TEST_COMMAND = re.compile(
    r"(?:\bpytest\b|\bunittest\b|\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test\b|\b(?:jest|vitest|ctest|rspec)\b|\b(?:cargo|go|dotnet|swift|mvn|gradle|make|xcodebuild|playwright)\s+(?:[^\s]+\s+)?test\b|\bnode\s+--test\b|\bpython\S*\s+[^\s]*test[^\s]*\.py\b)",
    re.I,
)
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def is_test_command(command):
    return bool(TEST_COMMAND.search(command or ""))


def test_counts(command, output):
    """Return recognized executed test counts or None; never infer counts from exit code."""
    if not is_test_command(command) or not isinstance(output, str):
        return None
    clean = ANSI.sub("", output)
    lines = clean.splitlines()
    if "unittest" in command:
        m = re.search(r"Ran\s+(\d+)\s+tests?\s+in", clean)
        verdict = re.search(r"(?m)^\s*(OK|FAILED)(?:\s*\(([^)]*)\))?\s*$", clean)
        if m and verdict:
            vals = dict(
                (k, int(v))
                for k, v in re.findall(
                    r"(failures|errors|skipped|expected failures|unexpected successes)=(\d+)",
                    verdict.group(2) or "",
                )
            )
            fail = (
                vals.get("failures", 0)
                + vals.get("errors", 0)
                + vals.get("unexpected successes", 0)
            )
            skip = vals.get("skipped", 0) + vals.get("expected failures", 0)
            if verdict.group(1) == "FAILED" and fail == 0:
                return None
            return {
                "passed": max(0, int(m.group(1)) - fail - skip),
                "failed": fail,
                "skipped": skip,
            }
    for line in reversed(lines[-100:]):
        low = line.lower().strip()
        # Jest/Vitest/cargo/.NET/pytest/ctest aggregate summary, not individual test log lines.
        if not (
            re.search(
                r"^\s*(tests?:|tests\s+|test result:|passed!|failed!|=+\s*\d|\d+\s+(?:passed|failed|skipped|errors?)\b)",
                low,
            )
            or re.search(r"\d+% tests passed, \d+ tests failed out of \d+", low)
        ):
            continue
        ctest = re.search(r"\d+% tests passed,\s*(\d+) tests failed out of (\d+)", low)
        if ctest:
            return {"passed": int(ctest[2]) - int(ctest[1]), "failed": int(ctest[1]), "skipped": 0}
        vals = {}
        for n, k in re.findall(r"\b(\d+)\s+(passed|failed|skipped|errors?)\b", low):
            vals[k] = int(n)
        for k, n in re.findall(r"\b(passed|failed|skipped|errors?)\s*:\s*(\d+)\b", low):
            vals[k] = int(n)
        if not any(k in vals for k in ("passed", "failed", "error", "errors")):
            continue
        return {
            "passed": vals.get("passed", 0),
            "failed": vals.get("failed", 0) + vals.get("error", 0) + vals.get("errors", 0),
            "skipped": vals.get("skipped", 0),
        }
    return None


def item_phase(item):
    kind = item.get("type", "unknown")
    if kind == "commandExecution":
        return "testing" if is_test_command(item.get("command", "")) else "command"
    return {
        "fileChange": "editing",
        "reasoning": "reasoning",
        "plan": "planning",
        "agentMessage": "responding",
        "mcpToolCall": "tool",
        "dynamicToolCall": "tool",
        "functionCallOutput": "tool",
        "webSearch": "research",
        "contextCompaction": "compaction",
        "imageView": "tool",
        "enteredReviewMode": "review",
        "exitedReviewMode": "review",
        "userMessage": "turn",
    }.get(kind, "tool")


def record_test(s, thread_id, item):
    if item.get("type") != "commandExecution" or not is_test_command(item.get("command", "")):
        return False
    key = thread_id + ":" + str(item.get("id", ""))
    tests = s.setdefault(
        "test_progress",
        {
            "runs_ok": 0,
            "runs_failed": 0,
            "runs_unknown": 0,
            "passed": 0,
            "failed": 0,
            "skipped": 0,
            "unparsed": 0,
            "seen": [],
        },
    )
    if key in tests["seen"]:
        return False
    tests["seen"].append(key)
    code = item.get("exitCode")
    status = item.get("status")
    if code == 0:
        tests["runs_ok"] += 1
    elif isinstance(code, int) or status == "failed":
        tests["runs_failed"] += 1
    else:
        tests["runs_unknown"] += 1
    counts = test_counts(item.get("command", ""), item.get("aggregatedOutput"))
    if counts:
        for k in ("passed", "failed", "skipped"):
            tests[k] += counts[k]
    else:
        tests["unparsed"] += 1
    tests["last"] = {"exit_code": code, "counts": counts, "status": status}
    return True
