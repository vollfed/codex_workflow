"""Observed cumulative token counters. Never add nested cached/reasoning twice."""

import time

KEYS = ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens", "totalTokens")


def clean(values):
    return {k: max(0, int(values.get(k, 0) or 0)) for k in KEYS}


def zero():
    return clean({})


def add(a, b):
    return {k: a.get(k, 0) + b.get(k, 0) for k in KEYS}


def record(thread, total, turn_id, stage, model, task_id=None, resumed=False, observed_at=None):
    prior = clean(thread.get("total", {}))
    current = clean(total)
    if "usage_records" not in thread:
        thread["usage_records"] = []
        if any(prior.values()):
            thread["usage_records"].append(
                dict(
                    turn_id=None,
                    stage="legacy",
                    model=thread.get("model") or model,
                    task_id=None,
                    usage=prior,
                )
            )
    # Detect a new counter epoch only on resume with a different turn and a
    # consistent decrease. Replayed/out-of-order lower values stay uncounted.
    regressed = any(current[k] < prior[k] for k in KEYS)
    reset = (
        regressed
        and resumed
        and turn_id != thread.get("turn_id")
        and all(current[k] <= prior[k] for k in KEYS)
        and any(current.values())
    )
    if reset:
        delta = current
        thread["counter_resets"] = thread.get("counter_resets", 0) + 1
    elif regressed:
        thread["counter_regressions"] = thread.get("counter_regressions", 0) + 1
        return False
    else:
        delta = {k: current[k] - prior[k] for k in KEYS}
    thread["total"] = current
    if not any(delta.values()):
        return True
    # A single turn can straddle a reset. Keep each nonzero increment independently.
    if "token_samples" not in thread and any(prior.values()):
        thread["undated_usage"] = True
    at = int(time.time()) if observed_at is None else observed_at
    samples = thread.setdefault("token_samples", [])
    samples.append([at, delta["totalTokens"]])
    if samples[0][0] < at - 7 * 86400:
        thread["token_samples"] = [item for item in samples if item[0] >= at - 7 * 86400]
    records = thread["usage_records"]
    key = dict(turn_id=turn_id, stage=stage, model=model, task_id=task_id)
    row = next((x for x in reversed(records) if all(x.get(k) == v for k, v in key.items())), None)
    if row is None:
        row = dict(**key, usage=zero())
        records.append(row)
    row["usage"] = add(row["usage"], delta)
    return True


def rows(sessions):
    for session in sessions:
        for tid, t in session.get("threads", {}).items():
            records = t.get("usage_records")
            if records is None and t.get("total"):
                records = [
                    dict(
                        turn_id=None,
                        stage="legacy",
                        model=t.get("model") or "unknown",
                        task_id=None,
                        usage=clean(t["total"]),
                    )
                ]
            for rec in records or []:
                role = session.get("role", "unknown")
                key = session.get("key", "unknown")
                yield dict(
                    **rec,
                    role=role,
                    session=key,
                    thread_id=tid,
                    task_id_display=rec.get("task_id")
                    or (key.removeprefix("worker-") if role == "worker" else None),
                )


def totals(records):
    total = zero()
    for row in records:
        total = add(total, row["usage"])
    return total
