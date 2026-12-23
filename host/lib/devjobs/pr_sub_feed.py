"""The PR Subscription Feed's reading side: a Subscription consumes the loop's facts from the activity log
(lib/devjobs/loop_facts.py, ra_common/loop_events.py) instead of keeping copies of events.

A subscription record keeps only where it is in the log and the one delivery it works on:
  "cursor":   {"ts", "fact"}  the last fact it handled (matching or not); the next read starts after it
  "delivery": {"fact", "facts", "state": pending | running | delivered | failed, "tries", "trace_id", ...}  the event it
              delivers now: the facts it groups and what the subscription counted for it (the head before it, the
              pushes it reports, whether it is the last one); the facts themselves are read again for the turn
  plus its binding and push accounting (pr, seen, shas, pushes, jobs) and, from its match, "bound_at" (the log's
  position then: facts before it are the baseline), "baseline" (the matching scan's facts) and "replay" (a ready PR
  opened after the subscription or a merge or close the match saw: delivered first).

Matching: a PR fact or an owner override's fact by repo and the pinned PR (after bound_at); a job fact
(dev_completed, review_completed, the job's `job finish` line) through the job: the job the subscription was set for, or the PR the job works on (its
record, or the job_pr link when the record is gone), as pr_subscriptions.covers() checks; one from before the match
only for the job that made it. An outside review's fact names its own record, which has a job record's shape
(lib/devjobs/outside_review.py). Facts with the same
producer trace (one scan) for one PR make one event: merged / closed / ready / push, in that order, with every change.
A push while a job runs on the PR (the fact's "job") is noted as suppressed and reported with the next event.

advance() (the bridge, under the subscription lock) moves the cursor to the next deliverable fact and records the
delivery; pr_sub_turns queues one turn for it, take() counts the try and builds the event from the facts and the
delivery, finish() marks it delivered or failed. A delivery still pending after a restart is queued again, at most
MAX_TRIES times. Facts read twice are one fact (their id), and a delivered job result is never delivered again
(its id in "jobs").
"""

import json
import time

from devjobs import loop_content, loop_facts
from devjobs import pr_subscriptions as core
from ra_common import loop_events
from tracing import tracing

MAX_TRIES = 3
PR_FACTS = loop_events.PR_FACTS
PROGRESS = ("dev_completed", "review_completed")
REPLAY_WAIT = 3600  # a replayed fact root hasn't written yet is waited for this long, then left out
DELIVERY_FIELDS = ("kind", "job", "pr", "changes", "head", "old", "pushes", "last", "result", "round", "stage",
                   "outcome", "findings", "reviewed_head", "phase", "override", "decisions")


def trace_for(fid, sub_id):
    """The event's trace id: from its fact and the subscription (the bridge's observation used the same one)."""
    return loop_events.event_trace(fid, sub_id)


def cursor_of(sub):
    c = sub.get("cursor")
    if isinstance(c, dict) and isinstance(c.get("ts"), str):
        return c
    return {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(sub.get("created") or time.time())), "fact": None}


def bound_ts(sub):
    pos = sub.get("bound_at")
    return pos["ts"] if isinstance(pos, dict) and isinstance(pos.get("ts"), str) else None


def since_of(sub):
    """Where to start reading the log for `sub`: its cursor, or earlier for a replayed fact."""
    ts = cursor_of(sub)["ts"]
    if sub.get("replay"):
        start = loop_facts.parse_ts(bound_ts(sub) or ts).timestamp() - 7 * 86400
        ts = min(ts, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start)))
    return ts


def after(facts, cursor):
    """The facts after the cursor, in log order."""
    ids = [f["id"] for f in facts]
    if cursor.get("fact") in ids:
        return facts[ids.index(cursor["fact"]) + 1:]
    if cursor.get("fact"):
        return [f for f in facts if f["ts"] > cursor["ts"]]
    return [f for f in facts if f["ts"] >= cursor["ts"]]


def before_bind(sub, f, order):
    """f came before the subscription's match (its "bound_at" position in the log; order: fact id -> index)."""
    pos = sub.get("bound_at")
    if not isinstance(pos, dict):
        return False
    if pos.get("fact") in order:
        return order[f["id"]] <= order[pos["fact"]]
    return f["ts"] < (pos.get("ts") or "")


def matches(sub, f, job, links, order):
    """Does fact f concern subscription `sub`?"""
    if f.get("repo") != sub.get("repo"):
        return False
    kind = f["kind"]
    if kind in PR_FACTS or kind in core.OVERRIDE_EVENTS:
        return (bool(core.bound_pr(sub)) and f["pr"] == core.bound_pr(sub) and not before_bind(sub, f, order)
                and f["id"] not in (sub.get("baseline") or []))
    # Final reports belong to the finish delivery, even across separate polls or a delayed repair.
    if kind == "job_pr" or f.get("review_status") in ("final_published", "final_local"):
        return False
    if before_bind(sub, f, order) and f.get("job") not in (sub["bind"].get("job"), (sub.get("pr") or {}).get("job")):
        return False  # the match came later: only the job that made it reports what it did before
    if job:
        if (kind == "job_finish" and job.get("status") == "failed"
                and core.job_failures().load_done().get(job["id"], {}).get("reporting")):
            return False  # The bridge already took the investigation or sent the limit notice.
        return core.covers(sub, job, progress=kind in PROGRESS)
    # The job's record is gone: only its review can still be reported (as findings unavailable), by the PR it
    # names or its job_pr link.
    pr = f.get("pr") or links.get(f.get("job"))
    return kind == "review_completed" and bool(pr) and pr == core.bound_pr(sub)


def unread_finish(sub, job):
    """Can the Feed still take this job's result? Check the same log positions as advance() without moving them."""
    facts = loop_facts.read(since_of(sub))
    for f in after(facts, cursor_of(sub)):
        if f["kind"] == "job_finish" and f["job"] == job["id"]:
            order = {fact["id"]: i for i, fact in enumerate(facts)}
            return matches(sub, f, job, {}, order)  # job links are only used for missing records
    return False


def pr_event(sub, group, effects, replayed=()):
    """The event a group of one observation's PR facts makes for `sub`, with its accounting (module docstring)."""
    seen = sub.setdefault("seen", {}) or {}
    old, changes, new_pushes = seen.get("head"), [], []
    for f in group:
        kind = PR_FACTS[f["kind"]]
        if kind == "push":
            head = f["head"]
            if head in sub["shas"]:
                continue
            sub["shas"].append(head)
            push = {"job": f.get("job"), "commits": core.commit_count(sub["repo"], seen.get("head"), head),
                    "old": seen.get("head"), "new": head}
            seen["head"] = head
            if f.get("job"):
                sub["pushes"].append(push)
                effects.append(("suppressed", {"kind": "push", "trace_id": trace_for(f["id"], sub["id"]),
                                               "job": f["job"], "origin": f.get("trace_id")}))
            else:
                changes.append("push")
                new_pushes.append(push)
        elif kind == "ready":
            if not f.get("opened") or f["id"] in replayed:
                changes.append("ready")
                seen["draft"] = False
        else:
            if seen.get("state") == "open":
                changes.append(kind)
            seen["state"] = kind
    if not changes:
        return None
    kind = next(k for k in core.PR_ORDER if k in changes)
    primary = next(f for f in group if PR_FACTS[f["kind"]] == kind)
    pushes, sub["pushes"] = sub["pushes"] + new_pushes, []
    return {"fact": primary["id"], "facts": [f["id"] for f in group], "kind": kind, "changes": changes,
            "head": group[-1]["head"], "old": old, "pushes": pushes, "last": kind in ("merged", "closed"),
            "origin": primary.get("trace_id")}


def progress_event(sub, f, job):
    if job is None and f["kind"] == "dev_completed":
        return None
    had_pr = bool(sub.get("pr"))
    if job:
        old, pushes = core.record_job_head(sub, job, f["head"])
    else:
        old, pushes = (sub.get("seen") or {}).get("head"), []
    if sub.get("pr") and not had_pr:
        sub["bound_at"] = {"ts": f["ts"], "fact": f["id"]}
    ev = {"fact": f["id"], "facts": [f["id"]], "kind": f["kind"], "job": f["job"], "pr": f["pr"], "head": f["head"],
          "old": old, "pushes": pushes, "round": f.get("round"), "origin": f.get("trace_id")}
    if f["kind"] == "dev_completed":
        ev["stage"] = "dev" if f.get("round") is None else "fix"
    else:
        verdict = f.get("verdict")
        ev.update(outcome=verdict.replace("_", " ") if verdict else "unknown", findings=f.get("findings"))
    return ev


def override_event(sub, f):
    """An owner override recorded or applied: ids and counts. The turn reads the text (loop_content.overrides)."""
    head = (sub.get("seen") or {}).get("head")
    return {"fact": f["id"], "facts": [f["id"]], "kind": f["kind"], "job": f.get("job"), "pr": f["pr"], "head": head,
            "old": head, "pushes": [], "override": f["override"], "decisions": f["decisions"],
            "origin": f.get("trace_id")}


def finish_summary(f):
    return {"outcome": (f.get("verdict") or "unknown").replace("_", " "), "round": f.get("round"),
            "findings": f.get("findings"), "phase": f["phase"], "reviewed_head": f.get("reviewed_head")}


def job_event(sub, f, job):
    if job is None or job["id"] in sub.get("jobs", []):
        return None
    result = core.job_result(job)
    if not result:
        return None
    head = f.get("head") if f.get("phase") else (
        job["finished_head"] if "finished_head" in job else core.branch_head(job))
    had_pr = bool(sub.get("pr"))
    old, pushes = core.record_job_head(sub, job, head)
    if sub.get("pr") and not had_pr:
        sub["bound_at"] = {"ts": f["ts"], "fact": f["id"]}
    no_pr = not sub.get("pr") and sub["bind"].get("job") == job.get("id") and job.get("status") in ("done", "failed")
    sub.setdefault("jobs", []).append(job["id"])
    return {"fact": f["id"], "facts": [f["id"]], "kind": "job", "result": result, "job": job["id"],
            "head": head or old, "old": old, "pushes": pushes, "last": no_pr, "origin": f.get("trace_id"),
            **(finish_summary(f) if f.get("phase") else loop_content.summary(job))}


def advance(sub, facts, effects, now=None):
    """Move `sub` to its next delivery (module docstring): the cursor past every fact handled, the delivery recorded.
    effects: (step, event) pairs to note once the lock is released. -> the delivery, or None."""
    if core.queued(sub):
        return sub["delivery"]
    now = int(now or time.time())
    jobs = {}

    def job_of(jid):
        if jid not in jobs:
            jobs[jid] = loop_content.load(jid) if jid else None
        return jobs[jid]

    ev = None
    if sub.get("replay"):
        group = [f for f in facts if f["id"] in sub["replay"]]
        bound = loop_facts.parse_ts(bound_ts(sub) or cursor_of(sub)["ts"]).timestamp()
        if len(group) == len(sub["replay"]) or now - bound > REPLAY_WAIT:
            replayed, sub["replay"] = sub["replay"], []
            ev = pr_event(sub, group, effects, replayed) if group else None
    todo = after(facts, cursor_of(sub)) if ev is None else []
    links = {f["job"]: f["pr"] for f in facts if f["kind"] == "job_pr"}
    order = {f["id"]: i for i, f in enumerate(facts)}
    i = 0
    while ev is None and i < len(todo):
        f = todo[i]
        i += 1
        sub["cursor"] = {"ts": f["ts"], "fact": f["id"]}
        job = job_of(f.get("job")) if f["kind"] in (*PROGRESS, "job_finish") else None
        if not matches(sub, f, job, links, order):
            continue
        if f["kind"] in PR_FACTS:
            group = [f]
            while (i < len(todo) and todo[i]["kind"] in PR_FACTS and f.get("trace_id")
                   and todo[i].get("trace_id") == f["trace_id"] and matches(sub, todo[i], None, links, order)):
                group.append(todo[i])
                sub["cursor"] = {"ts": todo[i]["ts"], "fact": todo[i]["id"]}
                i += 1
            ev = pr_event(sub, group, effects)
        elif f["kind"] in core.OVERRIDE_EVENTS:
            ev = override_event(sub, f)
        elif f["kind"] in PROGRESS:
            ev = progress_event(sub, f, job)
        else:
            ev = job_event(sub, f, job)
    if ev is None:
        return None
    since = min((f["ts"] for f in facts if f["id"] in ev["facts"]), default=cursor_of(sub)["ts"])
    at = int(loop_facts.parse_ts(next((f["ts"] for f in facts if f["id"] == ev["fact"]), since)).timestamp())
    ev.update(trace_id=trace_for(ev["fact"], sub["id"]), at=at)  # at: when it happened
    sub["delivery"] = dict({k: ev.get(k) for k in DELIVERY_FIELDS}, fact=ev["fact"], facts=ev["facts"],
                           ts=since, trace_id=ev["trace_id"], at=at, state="pending", tries=0)
    effects.append(("matched", dict(event_of(sub, None), origin=ev.get("origin"))))
    return sub["delivery"]


def event_of(sub, facts):
    """The event for the subscription's delivery: the facts it groups (read again from the log; facts None: as the
    delivery recorded them) and what the subscription counted. None when its fact is gone from the log."""
    d = sub.get("delivery") or {}
    ev = {k: d.get(k) for k in DELIVERY_FIELDS if d.get(k) is not None or k in ("old", "head")}
    ev.update(id=d.get("fact"), trace_id=d.get("trace_id"), at=d.get("at"), pushes=d.get("pushes") or [],
              last=bool(d.get("last")))
    if facts is None:
        return ev
    by_id = {f["id"]: f for f in facts}
    primary = by_id.get(d.get("fact"))
    if primary is None or primary.get("repo") not in (None, sub.get("repo")) or (
            primary["kind"] in (*PR_FACTS, *core.OVERRIDE_EVENTS) and primary["pr"] != core.bound_pr(sub)):
        return None  # gone, or (the record is the agent's to write) a fact about another PR
    if primary["kind"] in PR_FACTS:
        ev.update(kind=PR_FACTS[primary["kind"]], head=by_id.get((d.get("facts") or [None])[-1], primary)["head"])
    elif primary["kind"] in core.OVERRIDE_EVENTS:
        ev.update({k: primary.get(k) for k in ("kind", "job", "pr", "override", "decisions")})
    elif primary["kind"] in PROGRESS:
        ev.update(kind=primary["kind"], job=primary["job"], pr=primary["pr"], head=primary["head"],
                  round=primary.get("round"))
        if primary["kind"] == "review_completed":
            verdict = primary.get("verdict")
            ev.update(outcome=verdict.replace("_", " ") if verdict else "unknown", findings=primary.get("findings"))
    else:
        ev.update(kind="job", job=primary["job"])
        if primary.get("phase"):
            ev.update(finish_summary(primary), head=primary.get("head"))
    return ev


def apply(sub, effects):
    """Note and trace what advance() did (outside the lock): matched, and pushes kept for the next event."""
    for step, ev in effects:
        core.trace("received", "ok", None, ev["trace_id"], trigger="fact",
                   origin_trace_id=tracing.valid_trace_id(ev.get("origin")))
        core.trace("matched", "ok", None, ev["trace_id"], sub=sub["id"], event=ev["kind"], pr=core.bound_pr(sub))
        if step == "suppressed":
            core.trace("turn", "skipped", "job_running", ev["trace_id"], sub=sub["id"], job_id=ev.get("job"))
            core.note(sub, ev, "suppressed", "job_running")
        else:
            core.note(sub, ev, "matched")


def next_delivery(sid, now=None):
    """The bridge: read the log after the subscription's cursor and move it to its next delivery.
    -> (record copy, delivery) or None. Never raises for the log (an unreadable one gives nothing new)."""
    sub = core.snapshot().get(sid)
    if not core.live(sub) or sub.get("status") != "active":
        return None
    facts = [] if core.queued(sub) else loop_facts.read(since_of(sub))
    if not core.queued(sub) and not sub.get("replay") and not after(facts, cursor_of(sub)):
        return None  # nothing new in the log
    effects = []
    with core.locked() as st:
        rec = st["subs"].get(sid)
        if not core.live(rec) or rec.get("status") != "active":
            return None
        delivery = advance(rec, facts, effects, now)
        record = json.loads(json.dumps(rec))
    apply(record, effects)
    return (record, record["delivery"]) if delivery else None


def preview(sub, facts, now=None):
    """Every event `sub` would deliver from these facts, in order, on a copy (nothing noted, nothing changed)."""
    sub = json.loads(json.dumps(sub))
    out = []
    while advance(sub, facts, [], now):
        out.append(event_of(sub, facts))
        sub["delivery"]["state"] = "delivered"
    return out


def pending_of(sub, now=None):
    """The events `sub` hasn't delivered yet: its pending delivery, then what the log holds for it (none once it
    ended)."""
    if sub.get("status") == "ended":
        return []
    return preview(sub, loop_facts.read(since_of(sub)), now)


def pending(sid, now=None):
    sub = core.snapshot().get(sid)
    return pending_of(sub, now) if sub else []


def take(sid, fid):
    """The worker takes the delivery of fact `fid`: one more try counted. -> (record copy, event) or None (gone,
    delivered, or out of tries: then marked failed)."""
    with core.locked() as st:
        sub = st["subs"].get(sid)
        d = core.queued(sub)
        if not core.live(sub) or not d or d.get("fact") != fid:
            return None
        if d.get("tries", 0) >= MAX_TRIES:
            d["state"] = "failed"
            core.trace("turn", "skipped", "retries", d.get("trace_id"), sub=sid)
            return None
        d.update(tries=d.get("tries", 0) + 1, state="running")
        record = json.loads(json.dumps(sub))
    ev = event_of(record, loop_facts.read(d.get("ts") or cursor_of(record)["ts"]))
    if ev is None:  # the fact is gone from the log (or can't be read): nothing to build the turn from
        finish(sid, fid, "failed")
        core.trace("turn", "skipped", "no_fact", d.get("trace_id"), sub=sid)
        return None
    return record, ev


def finish(sid, fid, state):
    """The delivery of fact `fid` ended: delivered or failed. The next one can start."""
    with core.locked() as st:
        sub = st["subs"].get(sid)
        d = (sub or {}).get("delivery") or {}
        if d.get("fact") == fid and d.get("state") in ("pending", "running"):
            d["state"] = state
