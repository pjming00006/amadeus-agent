"""Subscription wording for the Feed and the shared Open loops board, and the board's item.

The Feed reads Subscription items from the activity log (ra_common/loop_events.py feed_item()) and words them with
summary(). Board writers hold the Subscription lock, then the board lock. Keep delivery history separate from
current state: a slower event turn must never roll the board back to an older review or reopen a closed item.
"""

import host_config
from board import store
from devjobs import dev_job_cards, loop_content
from ra_common import loop_events
from tracing import tracing

EVENTS = {"subscribed": "subscribed", "push": "new commits", "ready": "ready for review",
          "merged": "merged", "closed": "closed", "ended": "job ended without a PR"}
ENDINGS = {"merged": "merged", "closed": "closed", "revoked": "revoked", "cancelled": "cancelled",
           "session_gone": "session gone", "no_pr": "no PR", "unverified": "unverified"}


def result_head(job):
    """A failed fix can still carry the previous round's review commit."""
    if job.get("status") == "failed":
        return job.get("finished_head")
    if job.get("verdict") in ("clean", "needs attention"):
        return job.get("finished_head") or job.get("review_commit") or job.get("initial_head")
    return job.get("review_commit") or job.get("finished_head")


def newest_waiting(sub):
    """The newest event the subscription hasn't delivered: what the log holds for it, else its delivery
    (lib/devjobs/pr_sub_feed.py). Never raises."""
    from devjobs import pr_sub_feed  # lazily: it imports pr_subscriptions
    try:
        # An owner override says nothing about where the PR stands, so the board never shows one.
        waiting = [ev for ev in pr_sub_feed.pending_of(sub) if ev["kind"] not in loop_events.OVERRIDE_FACTS]
    except Exception as e:  # noqa: BLE001 (the board's text only)
        host_config.log(f"Subscription {sub.get('id')}: waiting events not read ({type(e).__name__})")
        waiting = []
    return waiting[-1] if waiting else None


def initial_event(sub):
    """Recover a consumed result only for the PR and head the Subscription currently sees."""
    from devjobs import pr_subscriptions as core

    queued = newest_waiting(sub)
    seen = sub.get("seen") or {}
    head = seen.get("head")
    if not head or not core.bound_pr(sub) or seen.get("state") in ("merged", "closed"):
        return queued
    applicable = (job for job in core.dev_jobs().list_jobs()
                  if result_head(job) == head and core.covers(sub, job) and core.job_result(job))
    latest = max(applicable, key=lambda j: (j.get("finished") or "", j.get("created") or ""), default=None)
    if not latest:
        return queued
    if queued and queued.get("job") != latest["id"] and queued["at"] >= core.job_failures().finished_at(latest):
        return queued
    return {"kind": "job", "job": latest["id"], **loop_content.summary(latest)}


def words(event, *, board=False):
    kind = event.get("kind")
    if kind == "end":
        reason = ENDINGS.get(event.get("reason"))
        return f"{reason}, subscription ended" if reason else "subscription ended"
    if kind == "dev_completed":
        return "development step published"
    if kind in ("job", "review_completed"):
        result = event.get("outcome")
        outcome = dev_job_cards.result_words(event)
        if result == "failed":
            outcome = "job failed"
        rnd, count = event.get("round"), event.get("findings")
        label = f"review round {rnd}" if type(rnd) is int else {
            "merge": "merge review", loop_events.OUTSIDE: "outside review (self-reported)"}.get(rnd, "review")
        if (rnd or count) and outcome == "review approved":
            outcome = "approved"  # the round label already says review
        if type(count) is int and count > 0:
            findings = f"{count} finding{'s' if count != 1 else ''}"
            outcome = findings if outcome == "findings left" else f"{findings}, {outcome}"
        if event.get("reviewed_head") and result in ("approve", "changes"):
            outcome += f" at {dev_job_cards.short_head(event['reviewed_head'])}"
        return f"{label}: {outcome}" if rnd or count else outcome
    if board and kind == "push":
        return "new commits, not reviewed"
    return EVENTS.get(kind, "waiting for review")


def summary(item):
    number = item.get("pr")
    label = f"PR #{number}" if type(number) is int else f"Subscription {item['sub']}"
    return f"{label} {words(item)}"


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
            if event is None:
                event = initial_event(sub)
            number = (sub.get("pr") or {}).get("number")
            pr = f"PR #{number}" if type(number) is int else "waiting for PR"
            if event:
                status = words(event, board=True)
            elif (sub.get("seen") or {}).get("draft"):
                status = "draft"
            else:
                status = "waiting for review" if number else ""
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
