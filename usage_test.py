"""Deterministic cumulative accounting cases (not real account usage)."""

import sys

from install import SOURCE

sys.path.insert(0, str(SOURCE))
from limits import merge_limits, project_windows
from usage import record, rows, totals


def value(i, o):
    return {
        "inputTokens": i,
        "cachedInputTokens": i // 2,
        "outputTokens": o,
        "reasoningOutputTokens": o // 2,
        "totalTokens": i + o,
    }


t = {}
assert record(t, value(100, 10), "a", "planning", "master")
assert record(t, value(100, 10), "a", "planning", "master")
assert record(t, value(120, 12), "a", "planning", "master")
t["turn_id"] = "a"
assert record(t, value(150, 16), "b", "review", "master", "0001")
assert len(t["usage_records"]) == 2
s = {"key": "master", "role": "master", "threads": {"thread": t}}
assert totals(list(rows([s]))) == value(150, 16)
t["turn_id"] = "b"
assert not record(t, value(0, 0), "compaction", "compaction", "master")
assert totals(list(rows([s]))) == value(150, 16)
assert record(t, value(20, 4), "c", "planning", "master", resumed=True)
assert totals(list(rows([s]))) == {k: value(150, 16)[k] + value(20, 4)[k] for k in value(20, 4)}
assert t["counter_resets"] == 1 and t["counter_regressions"] == 1
legacy = {"total": value(50, 10), "model": "old"}
assert record(legacy, value(60, 12), "new", "planning", "old")
assert legacy["usage_records"][0]["stage"] == "legacy" and legacy["usage_records"][1][
    "usage"
] == value(10, 2)
print(
    "PASS: identical events, increments, per-turn attribution, legacy baseline, zero/regression and resume counter epoch"
)

# Window accounting must split even a single turn crossing a reset.

boundary = 1800000000
limits, events = merge_limits(
    {},
    {
        "rateLimits": {
            "primary": {"windowDurationMins": 10080, "resetsAt": boundary + 500, "usedPercent": 70},
            "secondary": {"windowDurationMins": 300, "resetsAt": boundary, "usedPercent": 99},
        }
    },
    boundary - 5,
)
assert not events
thread = {}
sessions = [{"threads": {"a": thread}}]
for at, tokens in [(boundary - 1, 100), (boundary, 120), (boundary + 1, 120)]:
    record(thread, value(tokens, 0), "turn", "review", "master", observed_at=at)
pending = project_windows(limits, sessions, boundary + 1)
assert pending["five_hours"]["tokens"] == 20
assert pending["five_hours"]["used_percent"] is None
assert pending["week"]["tokens"] == 120
update = {"rateLimits": {"secondary": {"usedPercent": 2, "resetsAt": boundary + 18000}}}
limits, events = merge_limits(limits, update, boundary + 2)
assert events == [("five_hours", boundary)]
assert limits["week"]["observed_at"] == boundary - 5
assert merge_limits(limits, update, boundary + 3)[1] == []
assert project_windows(limits, sessions, boundary + 3)["five_hours"]["tokens"] == 20
assert project_windows({}, sessions, boundary + 3) == {}
assert merge_limits(limits, {"rateLimits": {"limitId": "other"}}, boundary + 4)[0] == limits
limits, events = merge_limits(
    limits,
    {"rateLimits": {"primary": {"resetsAt": boundary + 500 + 604800, "usedPercent": 0}}},
    boundary + 501,
)
assert events == [("week", boundary + 500)]
windows = project_windows(limits, sessions, boundary + 501)
assert windows["week"]["tokens"] == 0 and windows["five_hours"]["tokens"] == 20
legacy_sessions = [{"threads": {"old": {"total": value(500, 0)}}}]
assert not project_windows(limits, legacy_sessions, boundary + 501)["week"]["partial"]
new_install = dict(limits, tracking_since=boundary + 501)
partial_window = project_windows(new_install, legacy_sessions, boundary + 501)["week"]
assert partial_window["partial"] and partial_window["tokens"] == 0
print("PASS: independent quota resets, sparse updates, deduplication, legacy history")
