"""Subscription metadata for other conversations' Feed and the shared Open loops board.

Writers hold the Subscription lock, then the board lock. Keep delivery history separate from current
state: a slower event turn must never roll the board back to an older review or reopen a closed item.
"""

import time

import host_config
from board import store
from chat import chat_elsewhere
from devjobs.dev_job_pr import review_reports
from tracing import tracing

EVENTS = {"subscribed": "subscribed", "push": "new commits", "ready": "ready for review",
          "merged": "merged", "closed": "closed", "ended": "job ended without a PR"}
ENDINGS = {"merged": "merged", "closed": "closed", "revoked": "revoked", "cancelled": "cancelled",
           "session_gone": "session gone", "no_pr": "no PR", "unverified": "unverified"}
DECISIONS = {"continued": "continuation queued", "stopped": "stopped", "accepted": "accepted with follow-ups",
             "accepting": "acceptance pending", "accept_failed": "acceptance needs attention",
             "timeout": "decision timed out", "waiting": "waiting for decision"}
RESULTS = {"approved": "approved", "findings": "findings left", "decision": "waiting for decision",
           "failed": "job failed"}


def review_counts(job):
    """Only the round and finding count from the latest report. Older jobs have a digest."""
    reports, _ = review_reports(job)
    report = reports[-1] if reports else {}
    rnd = report.get("round", job.get("round"))
    findings = report.get("findings")
    return {"round": rnd if type(rnd) is int or rnd == "merge" else None,
            "findings": len(findings) if isinstance(findings, list) else None}


def words(event, *, board=False):
    kind = event.get("kind")
    if kind == "end":
        reason = ENDINGS.get(event.get("reason"))
        return f"{reason}, subscription ended" if reason else "subscription ended"
    if kind == "decision":
        return DECISIONS.get(event.get("decision"), "decision update")
    if kind == "job":
        result = event.get("result")
        outcome = RESULTS.get(result, "job ended")
        rnd, count = event.get("round"), event.get("findings")
        label = f"review round {rnd}" if type(rnd) is int else "merge review" if rnd == "merge" else "review"
        if type(count) is int and count > 0:
            findings = f"{count} finding{'s' if count != 1 else ''}"
            outcome = findings if result == "findings" else f"{findings}, {outcome}"
        return f"{label}: {outcome}" if rnd or count else outcome
    if board and kind == "push":
        return "new commits, not reviewed"
    return EVENTS.get(kind, "waiting for review")


def summary(item):
    number = item.get("pr")
    label = f"PR #{number}" if type(number) is int else f"Subscription {item['sub']}"
    return f"{label} {words(item)}"


def feed(state, sub, event):
    """Keep one bounded Feed entry per delivery. A confirmed close replaces its terminal delivery."""
    sid, trace_id = sub["id"], event.get("trace_id")
    now = time.time()
    origin = sub.get("origin") or {}
    item = {k: event[k] for k in ("kind", "reason", "decision", "result", "round", "findings") if k in event}
    item.update(at=now, noted=now, src="subscription", sub=sid, pr=(sub.get("pr") or {}).get("number"),
                chat=origin.get("chat_id"), conv=origin.get("conv_id"))
    terminal = item.get("reason") if item["kind"] == "end" else item["kind"]
    if terminal in ("merged", "closed"):
        item["key"] = f"{sid}:{terminal}"
    chat_elsewhere.add(state, item, trace_id)


def board(sub, trace_id, event=None, *, close=False):
    """Keep the board item by ID. A full board or an unavailable store never stops a Subscription."""
    sid, item_id = sub["id"], sub.get("loop_id")
    if close and not item_id:
        return
    action = "board.close" if close else "board.update" if item_id else "board.add"
    try:
        target = store.Board()
        if close:
            target.close(item_id, store.Settings(), subscription=sid)
        else:
            number = (sub.get("pr") or {}).get("number")
            pr = f"PR #{number}" if type(number) is int else "waiting for PR"
            if event:
                status = words(event, board=True)
            elif (sub.get("seen") or {}).get("draft"):
                status = "draft"
            else:
                status = "waiting for review" if number else ""
            if event and (event.get("result") == "decision" or event["kind"] == "decision"):
                sub["loop_decision"] = event["job"]
            else:
                sub.pop("loop_decision", None)
            text = f"{sub['repo']} {pr} {status} · Subscription {sid}"
            if item_id:
                target.update(item_id, store.Settings(), text=text, author="system", subscription=sid)
            else:
                sub["loop_id"] = None  # skip repeated attempts on every poll if the board is full
                space = f"chat:{sub['origin']['chat_id']}"
                item = target.add(text, "system", store.settings(), space=space, subscription=sid)
                sub["loop_id"] = item_id = item["id"]
    except Exception as exc:  # noqa: BLE001 (best effort, including the live-item cap)
        refused = isinstance(exc, store.Refused)
        reason = exc.reason if refused else type(exc).__name__
        host_config.log(f"Subscription {sid} {action} failed ({reason})")
        tracing.write_action("pr_sub", action, "refused" if refused else "error", reason, trace_id,
                             sub=sid, item=item_id)
        return
    tracing.write_action("pr_sub", action, "ok", None, trace_id, sub=sid, item=item_id)


def activate(state, sub, trace_id):
    feed(state, sub, {"kind": "subscribed", "trace_id": trace_id})
    board(sub, trace_id, sub["events"][-1] if sub["events"] else None)
