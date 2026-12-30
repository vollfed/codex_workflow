"""Codex quota boundaries and the project's observed token deltas, in Unix seconds."""

DURATIONS = {300: "five_hours", 10080: "week"}


def merge_limits(previous, payload, now):
    """Merge sparse notifications, ignoring unrelated model-specific limits."""
    result = previous.copy()
    resets = []
    buckets = payload.get("rateLimitsByLimitId") or {}
    snapshot = buckets.get("codex") or payload.get("rateLimits") or {}
    if snapshot.get("limitId") not in (None, "codex"):
        return result, resets

    for slot in ("primary", "secondary"):
        window = snapshot.get(slot) or {}
        if not window:
            continue
        minutes = window.get("windowDurationMins")
        if minutes is None:
            minutes = next(
                (n for n, key in DURATIONS.items() if previous.get(key, {}).get("slot") == slot),
                None,
            )
        if minutes not in DURATIONS:
            continue
        key = DURATIONS[minutes]
        old = previous.get(key, {})
        end = window.get("resetsAt") or old.get("resets_at")
        if not isinstance(end, int) or end <= now or end > now + minutes * 60 + 120:
            continue
        prior_end = old.get("resets_at")
        start = min(now, end - minutes * 60)
        # A change in the predicted deadline alone is not evidence of a reset.
        if prior_end and prior_end <= now:
            resets.append((key, prior_end))
            start = max(start, prior_end)
        elif prior_end and abs(prior_end - end) <= 120:
            # Do not move the start past the first request due to rounding or clock skew.
            start = old["starts_at"]

        percent = window.get("usedPercent")
        if percent is None and prior_end == end:
            percent = old.get("used_percent")
        result.setdefault("tracking_since", now)
        result[key] = dict(
            slot=slot,
            starts_at=start,
            resets_at=end,
            observed_at=now,
            used_percent=percent if isinstance(percent, int) else None,
        )
    return result, resets


def project_windows(limits, sessions, now):
    """Never infer another scheduled period once the last known boundary is stale."""
    samples = []
    legacy = False
    for session in sessions:
        for thread in session.get("threads", {}).values():
            samples.extend(thread.get("token_samples", []))
            if thread.get("undated_usage") or (
                "token_samples" not in thread and thread.get("total")
            ):
                legacy = True

    windows = {}
    for minutes, key in DURATIONS.items():
        limit = limits.get(key)
        if not limit:
            continue
        start = limit["starts_at"]
        if now >= limit["resets_at"]:
            # The dashboard can stay open while no agent is connected.
            start = limit["resets_at"]
            if now >= start + minutes * 60:
                continue
            limit = dict(limit, starts_at=start, resets_at=None, used_percent=None)
        tokens = sum(delta for at, delta in samples if start <= at <= now)
        partial = legacy and start < limits.get("tracking_since", now)
        windows[key] = dict(limit, tokens=tokens, partial=partial)
    return windows
