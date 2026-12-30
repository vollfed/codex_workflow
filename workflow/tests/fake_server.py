"""Deterministic protocol fixture, NOT a real model or Codex account."""

import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

root = Path.cwd()
state_path = root / ".workflow/runtime/fixture-threads.json"
threads = json.loads(state_path.read_text()) if state_path.exists() else {}
MODELS = ("fixture-master", "fixture-worker")


def persist():
    state_path.write_text(json.dumps(threads))


def pause():
    time.sleep(float(os.environ.get("WF_FIXTURE_DELAY_SECONDS", "0")))


def send(msg):
    print(json.dumps(msg), flush=True)


def response(rid, result):
    send({"id": rid, "result": result})


def notify(method, thread, **params):
    send({"method": method, "params": {"threadId": thread, **params}})


def usage(thread, turn, input_):
    last = {
        "inputTokens": input_,
        "cachedInputTokens": input_ // 2,
        "outputTokens": 10,
        "reasoningOutputTokens": 3,
        "totalTokens": input_ + 10,
    }
    total = threads[thread].setdefault("total", {})
    for k, v in last.items():
        total[k] = total.get(k, 0) + v
    persist()
    notify(
        "thread/tokenUsage/updated",
        thread,
        turnId=turn,
        tokenUsage={"last": last, "total": total, "modelContextWindow": 100000},
    )
    # Repeat the same counters; totals must not be added twice.
    notify(
        "thread/tokenUsage/updated",
        thread,
        turnId=turn,
        tokenUsage={"last": last, "total": total, "modelContextWindow": 100000},
    )
    pause()


def turn_done(thread, turn):
    notify("turn/completed", thread, turn={"id": turn, "status": "completed", "items": []})


for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    p = msg.get("params", {})
    if method == "initialize":
        response(rid, {"userAgent": "fake"})
    elif method == "initialized":
        pass
    elif method == "account/rateLimits/read":
        now = int(time.time())
        response(
            rid,
            {
                "rateLimits": {
                    "limitId": "codex",
                    "primary": {
                        "usedPercent": 25,
                        "windowDurationMins": 300,
                        "resetsAt": now + 600,
                    },
                    "secondary": {
                        "usedPercent": 60,
                        "windowDurationMins": 10080,
                        "resetsAt": now + 3600,
                    },
                }
            },
        )
        send(
            {
                "method": "account/rateLimits/updated",
                "params": {
                    "rateLimits": {
                        "primary": {
                            "usedPercent": 26,
                            "windowDurationMins": 300,
                            "resetsAt": now + 600,
                        }
                    }
                },
            }
        )
    elif method == "model/list":
        response(
            rid,
            {
                "data": [
                    {
                        "id": m,
                        "model": m,
                        "displayName": m,
                        "isDefault": i == 0,
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "medium", "description": "fixture only"}
                        ],
                    }
                    for i, m in enumerate(MODELS)
                ],
                "nextCursor": None,
            },
        )
    elif method in ("thread/start", "thread/resume"):
        thread = p.get("threadId") or str(uuid.uuid4())
        if method == "thread/start":
            assert p["model"] in MODELS and p["config"]["model_reasoning_effort"] == "medium"
            threads[thread] = {"model": p["model"], "effort": "medium", "total": {}}
            persist()
        response(
            rid,
            {
                "thread": {"id": thread},
                "model": threads[thread]["model"],
                "reasoningEffort": threads[thread]["effort"],
                "sandbox": {
                    "type": "readOnly" if p.get("sandbox") == "read-only" else "workspaceWrite"
                },
            },
        )
    elif method == "thread/compact/start":
        th = p["threadId"]
        turn = str(uuid.uuid4())
        response(rid, {})
        notify("item/started", th, turnId=turn, item={"type": "contextCompaction", "id": "c"})
        notify("item/completed", th, turnId=turn, item={"type": "contextCompaction", "id": "c"})
        notify(
            "thread/tokenUsage/updated",
            th,
            turnId=turn,
            tokenUsage={
                "last": {
                    k: 0
                    for k in (
                        "inputTokens",
                        "cachedInputTokens",
                        "outputTokens",
                        "reasoningOutputTokens",
                        "totalTokens",
                    )
                },
                "total": threads[th]["total"],
                "modelContextWindow": 100000,
            },
        )
        pause()
        turn_done(th, turn)
    elif method == "turn/start":
        th = p["threadId"]
        turn = str(uuid.uuid4())
        prompt = p["input"][0]["text"]
        assert p["model"] == threads[th]["model"] and p["effort"] == threads[th]["effort"]
        with (root / ".workflow/runtime/fixture-prompts.jsonl").open("a") as log:
            log.write(
                json.dumps(
                    {"thread_id": th, "model": p["model"], "prompt": prompt}, ensure_ascii=False
                )
                + "\n"
            )
        response(rid, {"turn": {"id": turn, "status": "inProgress", "items": []}})
        schema = p.get("outputSchema", {}).get("properties", {})
        if "status" in schema or "verdict" in schema:
            id_ = re.search(r"\.workflow/tasks/(\d+)/", prompt).group(1)
            failkey = (
                "WF_FIXTURE_FAIL_WORKER_IDS" if "status" in schema else "WF_FIXTURE_FAIL_REVIEW_IDS"
            )
            if id_ in os.environ.get(failkey, "").split(","):
                notify(
                    "turn/completed",
                    th,
                    turn={
                        "id": turn,
                        "status": "failed",
                        "error": {"message": "fixture protocol/API failure"},
                        "items": [],
                    },
                )
                continue
        if "status" in schema:
            id_ = re.search(r"\.workflow/tasks/(\d+)/", prompt).group(1)
            task = root / ".workflow" / "tasks" / id_
            state = task / "STATE.md"
            content = state.read_text()
            step = int(re.search(r"step=(\d+)", content).group(1)) + 1 if "step=" in content else 1
            state.write_text(f"# State\nstep={step}\n")
            if step >= 3:
                (root / f"implemented-{id_}.txt").write_text("implementation fixture")
                (task / "RESULT.md").write_text(
                    "# Result\nFixture file written. Fixture verification done.\n"
                )
            result = json.dumps(
                {"status": "done" if step >= 3 else "continue", "summary": f"fixture step {step}"}
            )
            testing = step in (1, 3)
            cmd = {
                "type": "commandExecution",
                "id": "test-" + str(step),
                "command": "python -m pytest",
                "status": "inProgress",
                "exitCode": None,
                "aggregatedOutput": None,
            }
            if testing:
                notify("item/started", th, turnId=turn, item=cmd)
            usage(th, turn, {1: 100, 2: 95}.get(step, 20))
            if testing:
                output = "=== 2 passed, 1 failed ===" if step == 1 else "=== 3 passed ==="
                notify(
                    "item/completed",
                    th,
                    turnId=turn,
                    item={
                        **cmd,
                        "status": "failed" if step == 1 else "completed",
                        "exitCode": 1 if step == 1 else 0,
                        "aggregatedOutput": output,
                    },
                )
        elif "verdict" in schema:
            id_ = re.search(r"\.workflow/tasks/(\d+)/", prompt).group(1)
            review_path = root / ".workflow/runtime/fixture-reviews.json"
            reviews = json.loads(review_path.read_text()) if review_path.exists() else {}
            reviews[id_] = reviews.get(id_, 0) + 1
            review_path.write_text(json.dumps(reviews))
            reject = reviews[id_] <= int(os.environ.get("WF_FIXTURE_REWORKS", "0")) and (
                not os.environ.get("WF_FIXTURE_REWORK_IDS")
                or id_ in os.environ["WF_FIXTURE_REWORK_IDS"].split(",")
            )
            verdict = "rework" if reject else "accept"
            (root / ".workflow" / "tasks" / id_ / "REVIEW.md").write_text(
                f"# Review\nFixture {verdict}.\n"
            )
            (root / ".workflow" / "MASTER_STATE.md").write_text(
                "# State\nFixture review complete.\n"
            )
            result = json.dumps({"verdict": verdict, "summary": "fixture review " + verdict})
            usage(th, turn, 20)
        elif "questions" in schema:
            result = json.dumps(
                {
                    "title": "Draft fixture task",
                    "body": "# Objective\nFixture only.\n# Scope\nTemporary project.\n# Acceptance\nFile exists.\n# Verify\nCheck it exists.",
                    "priority": 10,
                    "depends_on": [],
                    "questions": ["Fixture clarification"],
                }
            )
            usage(th, turn, 20)
        elif "PROJECT.md" in schema:
            result = json.dumps(
                {
                    n: f"# {n}\nFixture initialization; no real repository inspection."
                    for n in schema
                }
            )
            usage(th, turn, 20)
        else:
            (root / ".workflow" / "MASTER_STATE.md").write_text(
                "# State\nFixture master initialized.\n"
            )
            result = "Fixture master ready."
            notify("item/agentMessage/delta", th, turnId=turn, itemId="pre", delta="Preparing ")
            notify("item/agentMessage/delta", th, turnId=turn, itemId="pre", delta="fixture.")
            notify(
                "item/completed",
                th,
                turnId=turn,
                item={"type": "agentMessage", "id": "pre", "text": "Preparing fixture."},
            )
            usage(th, turn, 20)
        notify(
            "item/completed",
            th,
            turnId=turn,
            item={"type": "agentMessage", "id": "m", "text": result},
        )
        turn_done(th, turn)
    else:
        send({"id": rid, "error": {"code": -32601, "message": "unknown method"}})
