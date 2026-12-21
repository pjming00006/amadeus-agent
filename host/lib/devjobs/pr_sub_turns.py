"""PR subscription delivery (lib/devjobs/pr_subscriptions.py stores subscriptions and events): the FYI card,
one event turn at a time in the subscribing conversation, its prompt, and the owner's Revoke.

tick() (the bridge's main thread, after every SQS poll): a "new" subscription gets its FYI card ("📡 PR subscription
<id>", Revoke) in the chat root recorded for it, once root's copy reads back (`ra-turn verify sub`); only then is it
"active", and a card that can't go out ends it. An ended one's card gets its reason and loses Revoke. An active one
with a waiting event gets one "prsub" turn queued in root's chat (not while one of its turns is queued or running).
run() (a bridge worker, turn_core.handle): the event is taken off the record first (a crash after that loses it:
accepted), root's copy is read back again (the note, grant, chat and conversation come from it; a queued turn for
another chat is skipped), the PR is read from GitHub (its author, title, description and head now), and the
subscribing conversation resumes without tools. Only the bridge's separate review command gets a prsub record
with SUB/PR/HEAD, after a verified transition and an explicit request under pr.review.
A reply of exactly NO_UPDATE sends nothing; any other goes out labeled "📡 #N · <event>"
(a failed job's "🛠 Job <id> failed · 📡 #N", with Retry, as the wake bot checks it) and is indexed in that
conversation. If the session is gone, gone() sends a notice and ends the subscription. For a usage limit or a
provider error, failed() sends a notice and keeps the subscription active. A merged or closed PR's event (or a
--job binding's job that ended without a PR) is the last event. The subscription ends after it.
revoke() (bridge_buttons "revoke_pr_sub", owner only; the Lambda checked the card): ends it, root's copy too.
"""

import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import time
import types

import host_config  # same directory
import idle_stop
import named_profiles
from chat import chat_selection, conversations, unattended_turn
from chat.notice_format import BUTTON, notice
from chat.owner_notice import CommandButton, Origin
from devjobs import pr_sub_context, pr_subscriptions as core
from devjobs.dev_job_cards import review_rounds
from devjobs.dev_job_pr import format_review_reports
from devjobs.pr_sub_binding import GITHUB_LOGIN, SHA, agent_pr_problem, binding, lookup, pr_facts, waiting_branch
from ra_common import grants
from ra_common import signed as ra_signed
from tracing import turn_record

KIND, REVOKE = core.KIND, core.REVOKE
PROMPTS = pathlib.Path(__file__).resolve().parent.parent / "prompts"
PROMPT = PROMPTS / "pr-subscription.md"
FACTS = PROMPTS / "pr-subscription-facts.md"
DATA = PROMPTS / "pr-subscription-data.md"
DECISION = PROMPTS / "pr-subscription-decision.md"
PUSHES_SHOWN = 20  # more pushes than this: the first and last ten, the rest counted
TITLE_CHARS, BODY_CHARS, ERROR_CHARS = 300, 3000, 1500
EVENT_WORDS = {"push": "new commits", "ready": "ready for review", "merged": "merged",
               "closed": "closed without merging"}
JOB_WORDS = {"approved": "approved", "findings": "ended with findings left", "failed": "failed",
             "decision": "needs your decision"}
log = host_config.log


def tick(bridge, now=None):
    """After every SQS poll (Bridge.run): FYI cards for new subscriptions, card updates for ended ones, and one
    turn per subscription with a waiting event. Never raises."""
    if not bridge.owner:
        return
    try:
        _tick(bridge, int(now or time.time()))
    except Exception as e:  # noqa: BLE001
        log(f"PR subscriptions: {e!r}")


def _tick(bridge, now):
    with core.locked() as st:
        core.prune(st, now)
        for sub in st["subs"].values():
            if sub["status"] == "active" and "loop_id" not in sub:  # active before this feature shipped
                pr_sub_context.board(sub, sub.get("trace_id"))
        # Take notices before sending, like take_event. They need no agent turn or free session.
        outcomes = [(sub, ev) for sub in st["subs"].values() for ev in sub["events"] if ev.get("kind") == "decision"]
        for sub, ev in outcomes:
            sub["events"].remove(ev)
        subs = json.loads(json.dumps(st["subs"]))
    for sub, ev in outcomes:
        deliver_outcome(bridge, sub, ev)
    for sub in subs.values():
        if sub.get("status") == "ended" and (sub.get("card") or {}).get("open") and not sub["card"].get("close_failed"):
            close_card(bridge.notices, sub)
        elif pending := core.pending_end(sub["id"]):
            if pending[0] != "revoked":  # Revoke stays on the queue until confirmed
                core.end(sub["id"], *pending)
        elif sub.get("status") == "new":
            send_card(bridge, sub)
        elif sub.get("status") == "active" and sub.get("events"):
            queue_event(bridge, sub, now)


def chat_of(bridge, kept):
    """The chat root recorded for the subscription when the bridge may use it (lib/devjobs/job_failures.py
    can_use_origin), else None."""
    chat = str((kept.get("origin") or {}).get("chat_id") or "")
    ok = chat and core.job_failures().can_use_origin(bridge.notices, chat, bridge.owner, bridge.allowed)
    return chat if ok else None


def send_outcome(bridge, sub, ev, job, kept):
    """Return the failure reason and whether the dev chat can safely take over."""
    trace_id = ev["trace_id"]
    if not kept or not job or job["id"] not in sub.get("decisions", []):
        return "unverified", True
    number, _ = binding(sub, kept, trace_id, job)
    verified = dict(sub, repo=kept["repo"], bind=kept["bind"], full_name=kept["full_name"])
    if not number or number != core.bound_pr(sub) or not core.covers(verified, job):
        return "unverified", True
    chat = chat_of(bridge, kept)
    if not chat:
        return "chat_unavailable", True
    try:
        sent = bridge.notices.send_text(Origin(chat), ev["text"], trace_id=trace_id)
    except Exception:  # noqa: BLE001 (delivery could have succeeded)
        return "delivery_failed", False
    return (None, False) if sent.complete else ("delivery_failed", sent.failure is not None)


def deliver_outcome(bridge, sub, ev):
    """Fall back even when cancellation followed queueing."""
    sid, trace_id = sub["id"], ev.get("trace_id")
    if not (isinstance(ev.get("job"), str) and ra_signed.JOB_ID(ev["job"]) and isinstance(ev.get("text"), str)):
        core.trace("decision", "refused", "invalid_event", trace_id, sub=sid)
        return
    job = core.job_failures().load(ev["job"])
    default = (job or {}).get("chat_id")
    try:
        if core.live(sub):
            kept, _, _ = turn_record.verify_sub(sid, trace_id=trace_id)
            # With /devchat off, don't retry the same unavailable group as the job's default.
            if kept and str(default) == str(kept["origin"]["chat_id"]):
                default = bridge.owner
            reason, fallback_safe = send_outcome(bridge, sub, ev, job, kept)
        else:
            reason, fallback_safe = "subscription_ended", True
    except Exception:  # noqa: BLE001  (verification failed before sending)
        reason, fallback_safe = "delivery_failed", True
    core.trace("decision", "error" if reason else "ok", reason, trace_id, sub=sid, destination="subscription")
    if fallback_safe:
        fallback = {"id": ev["job"], "trace_id": trace_id, "chat_id": default}
        core.send_dev_outcome(fallback, bridge.notices, bridge.owner, ev["text"])
    if not reason:
        sub["origin"] = kept["origin"]
    core.note(sub, ev, "failed" if reason else "delivered", reason)


def card_text(sub, kept):
    what = ({"pr": "PR", "job": "Job", "branch": "Branch"}[next(iter(kept["bind"]))],
            f"#{kept['bind']['pr']}" if "pr" in kept["bind"] else next(iter(kept["bind"].values())))
    return notice(f"📡 PR subscription {kept['id']}", ("Repo", kept["repo"]), what,
                  ("PR", f"#{ra_signed.bound_pr(kept)}" if ra_signed.bound_pr(kept) and "pr" not in kept["bind"] else None),
                  ("Grant", grants.describe(kept.get("grants") or [])), ("Note", kept["note"]),
                  "This conversation gets PR updates, dev job progress and final results.",
                  "Revoke waits up to 24 hours without waking the host.",
                  "Only a closed card confirms cancellation. If it stays open, tap Revoke again.")


def send_card(bridge, sub):
    """The FYI card, in the chat root recorded: only once it is out does the subscription count (else it ends)."""
    sid, trace_id = sub["id"], sub.get("trace_id")
    kept, problem, refused = turn_record.verify_sub(sid, trace_id=trace_id)
    if problem and not refused:
        return  # root couldn't be asked: try on the next tick
    if kept:
        try:
            if core.repo_identity(kept["repo"]).lower() != kept["full_name"].lower():
                raise core.Refused("wrong_repo", "repository changed")
        except core.Refused:
            core.trace("card", "refused", "wrong_repo", trace_id, sub=sid)
            return core.end(sid, "unverified", trace_id)
        if "job" in kept["bind"] and not core.job_failures().load(kept["bind"]["job"]):
            return  # start --subscribe signs before queueing
        waiting = waiting_branch(kept)
        if (waiting or kept.get("initial") or ra_signed.bound_pr(kept)) and not kept.get("observed"):
            try:
                kept, facts, ended = core.resolve(sub, kept["repo"], core.github(kept["repo"]), trace_id)
            except Exception as e:  # noqa: BLE001
                core.trace("card", "error", "github_error", trace_id, sub=sid)
                if not (waiting and sub.get("pr")) or (isinstance(e, core.Refused) and e.reason != "not_setup"):
                    return  # no trusted baseline yet, try the next tick
                # The signed branch card can go out without a PR. Delivery will verify the worker
                # job separately so its failure or decision needn't wait for GitHub to recover.
                facts = ended = None
            if ended:
                core.trace("card", "refused", ended, trace_id, sub=sid)
                return core.end(sid, ended, trace_id)
            if not kept or (not facts and not waiting):
                return  # never activate an unverified match
            if facts and not sub.get("pr"):
                # Include a retry where root pinned the first match before the observation failed.
                for record, ev, step, reason in core.changed(kept, facts, None, "activation", trace_id):
                    core.note(record, ev, step, reason)
    chat = chat_of(bridge, kept) if kept else None
    sent = None
    if kept and chat:
        text = card_text(sub, kept)
        sent = bridge.notices.send_text(Origin(chat), text, buttons=[CommandButton(BUTTON["revoke"], core.REVOKE, sid)],
                                        trace_id=trace_id)
    if not (sent and sent.complete):
        reason = "unverified" if not kept else "card_failed"
        core.trace("card", "error", reason, trace_id, sub=sid)
        core.end(sid, reason, trace_id)
        return
    message = sent.messages[-1]
    with core.locked() as st:
        record = st["subs"].get(sid)
        if record and record.get("status") == "new":
            record.update(status="active", card={"chat_id": message.destination.chat_id if message.destination else chat,
                                                 "message_id": message.message_id, "text": text, "open": True})
            record.update(repo=kept["repo"], origin=kept["origin"])
            pr_sub_context.activate(st, record, trace_id)
    core.trace("card", "ok", None, trace_id, sub=sid)


def close_card(notices, sub):
    """Local state can request an edit, but only root can confirm the subscription ended and why."""
    sid, card = sub["id"], sub["card"]
    trace_id = card.get("close_trace") or sub.get("trace_id")
    kept, problem, _ = turn_record.verify_sub(sid, trace_id=trace_id, ended=True)
    ended = (kept or {}).get("ended") or {}
    confirmed = (not problem and kept and kept.get("id") == sid and ended.get("reason")
                 and kept.get("chat_id") == str(card.get("chat_id")))
    edited = False
    if confirmed:
        try:
            ref = notices.message_ref(Origin(card["chat_id"]), card["message_id"])
            edited = notices.edit_notice(ref, f"{card['text']}\n\n🗑 Ended: {ended['reason'].replace('_', ' ')}.")
        except Exception as e:  # noqa: BLE001
            log(f"PR subscription {sid}: card not updated: {e!r}")
    with core.locked() as st:
        record = st["subs"].get(sid)
        if record and record.get("card") == card:
            if confirmed:
                record["ended"] = ended
            if edited:
                record["card"]["open"] = False
            else:
                record["card"]["close_failed"] = True  # wait for the next tap, not every poll
    core.trace("card", "ok" if edited else "error", "closed" if edited else "edit_failed" if confirmed else "unverified",
               trace_id, sub=sid)


def mid_of(sid, ev):
    return f"{core.KIND}:{sid}:{ev['id']}"


def drop_event(sid, evid):
    with core.locked() as st:
        record = st["subs"].get(sid)
        if record:
            record["events"] = [e for e in record["events"] if e["id"] != evid]


def queue_event(bridge, sub, now):
    """One turn for the subscription's oldest waiting event (not one a decision turn takes), in the chat root
    recorded, unless one is queued or running already."""
    ev = next((e for e in sub["events"] if not e.get("decision_turn")), None)
    if ev is None:
        return
    mid = mid_of(sub["id"], ev)
    with bridge.cond:
        if mid in bridge.pending or mid in bridge.done:
            return
    kept, problem, refused = turn_record.verify_sub(sub["id"], trace_id=ev["trace_id"])
    if problem:
        if refused:
            core.trace("turn", "skipped", "unverified", ev["trace_id"], sub=sub["id"])
            core.end(sub["id"], "unverified", ev["trace_id"])
        return  # else root couldn't be asked: the next tick tries again
    if ev["kind"] == "ended":
        job = core.job_failures().load(kept["bind"].get("job")) if "job" in kept["bind"] else None
        if (not core.terminal_without_pr(kept, job) or ev.get("job") != job["id"]
                or core.job_result(job) or ev.get("reason") != "no_pr"):
            drop_event(sub["id"], ev["id"])
            core.trace("turn", "skipped", "unverified", ev["trace_id"], sub=sub["id"])
            return
    if not ev.get("noted"):  # a job's event: the worker can't have root note it
        core.note(sub, ev, "matched")
        with core.locked() as st:
            record = st["subs"].get(sub["id"])
            for e in (record or {}).get("events") or []:
                if e["id"] == ev["id"]:
                    e["noted"] = True
    if ev["kind"] == "ended":  # a --job binding whose job ended without a PR
        drop_event(sub["id"], ev["id"])
        core.trace("turn", "skipped", "no_pr", ev["trace_id"], sub=sub["id"])
        core.note(sub, ev, "skipped", "no_pr")
        return core.end(sub["id"], "no_pr", ev["trace_id"])
    chat = chat_of(bridge, kept)
    if not chat:
        drop_event(sub["id"], ev["id"])
        core.trace("turn", "skipped", "chat_unavailable", ev["trace_id"], sub=sub["id"])
        return gone(bridge.notices, bridge.owner, sub, ev)
    activity = bridge.activity()  # outside the lock: runs provider.sh
    with bridge.cond:
        bridge.enqueue(mid, {"handle": None, "sent": now * 1000,
                             "body": {"chat_id": chat, "user_id": bridge.owner, core.KIND: {"sub": sub["id"], "event": ev["id"]}}})
        bridge.mark(idle_stop.on_task_queued(bridge.marker, task_id(sub["id"]), activity, now))
    log(f"PR subscription {sub['id']}: {ev['kind']} turn queued")


def task_id(sid):
    return f"{core.KIND}-{sid}"


def task_of(body):
    """{"id"} of a queued event turn's body for the idle marker, or {}."""
    d = body.get(core.KIND)
    return {"id": task_id(d.get("sub"))} if isinstance(d, dict) else {}


def short_head(head):
    return head[:7] if SHA.fullmatch(str(head or "")) else "?"


def push_line(p):
    n = p.get("commits")
    who = f"job {p['job']}" if ra_signed.JOB_ID(str(p.get("job") or "")) else "a push"
    what = f"{n} commit{'s' if n != 1 else ''}" if isinstance(n, int) else "commits"
    return f"- {who}: {what}, {short_head(p.get('old'))} -> {short_head(p.get('new'))}"


def pushes_text(pushes):
    """Every push recorded since the last event (the first and last ten of more than PUSHES_SHOWN, the rest
    counted), with the totals."""
    if not pushes:
        return ""
    if len(pushes) <= PUSHES_SHOWN:
        lines = [push_line(p) for p in pushes]
    else:
        half = PUSHES_SHOWN // 2
        middle = pushes[half:-half]
        known = [p["commits"] for p in middle if isinstance(p.get("commits"), int)]
        lines = [*(push_line(p) for p in pushes[:half]),
                 f"- {len(middle)} more pushes ({sum(known)} commits"
                 + (f", {len(middle) - len(known)} uncounted" if len(known) < len(middle) else "") + ")",
                 *(push_line(p) for p in pushes[-half:])]
    counted = [p["commits"] for p in pushes if isinstance(p.get("commits"), int)]
    total = f"{len(pushes)} push{'es' if len(pushes) != 1 else ''}, {sum(counted)} commits" + (
        " counted" if len(counted) < len(pushes) else "")
    first, last = pushes[0].get("old"), pushes[-1].get("new")
    return (f"Pushes since the last event ({total}, {short_head(first)} -> {short_head(last)}):\n"
            + "\n".join(lines) + "\n")


def compare_link(url, old, new):
    m = re.match(r"(https://github\.com/[^/]+/[^/]+)/pull/\d+$", url or "")
    if m and old and new and old != new and SHA.fullmatch(old) and SHA.fullmatch(new):
        return f"{m[1]}/compare/{old}...{new}"
    return url or "-"


def first_old(ev):
    """The head before the first change this event reports: the oldest recorded push's, else the event's."""
    pushes = ev.get("pushes") or []
    return (pushes[0].get("old") if pushes else None) or ev.get("old")


def untrusted(text):
    return core.job_failures().untrusted(text)


def fill(path, values):
    return re.sub(r"\{([A-Z]+)\}", lambda m: values.get(m.group(1), m.group(0)), path.read_text())


def context(kept, sub, ev, pr=None, job=None, tag=None):
    """(facts, data, counts) shared by the event turn and a subscribed job's decision turn: the owner's note,
    repo, PR, event, head, author, compare range and pushes (lib/prompts/pr-subscription-facts.md); the PR's title
    and description, review findings and job errors as untrusted data (pr-subscription-data.md). pr: the PR as GitHub
    shows it now (its author, title and description), else what the subscription last saw."""
    tag = tag or secrets.token_hex(4)
    pr = pr or {}
    rec = sub.get("pr") or {}
    number = pr.get("number") or rec.get("number")
    url = pr.get("html_url") or rec.get("url") or ""
    author = str((pr.get("user") or {}).get("login") or rec.get("author") or "")
    head = ev.get("head") or (pr.get("head") or {}).get("sha") or "-"
    job_line = ""
    body = ""
    counts = {}
    if ev["kind"] in core.PROGRESS_EVENTS:
        job_line = f"Job: {ev['job']} (progress update)\n"
        if ev["kind"] == "dev_completed":
            body = f"Changes:\n{ev['summary']}\n\nRunner check: {ev['check']}"
            if ev.get("check_fix"):
                body += f"\nCheck fix: {ev['check_fix']}"
        else:
            body, counts = format_review_reports({"review_reports": [ev["report"]]})
    elif ev["kind"] == "job":
        words = JOB_WORDS.get(ev.get("result"), "ended")
        if ev.get("result") == "decision" and not ev.get("decision_turn"):
            words += "; its decision card, with the choices, is in another conversation"
        job_line = f"Job: {ev['job']} ({words})\n"
        if (job and ev["result"] in ("decision", "findings") and not job.get("review_only")
                and not job.get("sync") and job.get("round") == review_rounds(job)
                and job.get("verdict") in ("changes", "needs_decision")):
            job_line += "All review rounds used. Findings remain.\n"
        if job and ev.get("result") == "failed":
            body = f"Job {ev['job']} error:\n{str(job.get('error') or '-')[:ERROR_CHARS]}\n\n"
        if job:
            review, counts = format_review_reports(job)
            if review:
                body += f"Job {ev['job']} review:\n{review}\n\n"
                if pr.get("body"):
                    body += "PR description:\n"
    # A later fix may already have replaced the PR description.
    if ev["kind"] not in core.PROGRESS_EVENTS:
        body += str(pr.get("body") or "")[:BODY_CHARS]
    facts = fill(FACTS, {"SUB": kept["id"], "NOTE": kept["note"], "REPO": kept["repo"], "PR": str(number or "?"),
                         "EVENT": event_words(ev), "HEAD": head if SHA.fullmatch(head) else "-",
                         "AUTHOR": author if GITHUB_LOGIN.fullmatch(author) else "-",
                         "LINK": compare_link(url, first_old(ev), ev.get("head")), "JOB": job_line,
                         "PUSHES": pushes_text(ev.get("pushes"))})
    data = fill(DATA, {"TITLE": untrusted(str(pr.get("title") or rec.get("title") or "-")[:TITLE_CHARS]),
                       "BODY": untrusted(body or "-"), "TAG": tag})
    return facts, data, counts


def decision_context(kept, sub, ev, pr=None, job=None):
    """What a subscribed job's decision turn reads before the decision prompt (subscribed_decision)."""
    facts, data, counts = context(kept, sub, ev, pr, job)
    return fill(DECISION, {"FACTS": facts, "DATA": data}) + "\n", counts


def prompt(kept, sub, ev, may_review, pr=None, job=None, tag=None):
    """The event turn's prompt (lib/prompts/pr-subscription.md, with context())."""
    facts, data, counts = context(kept, sub, ev, pr, job, tag)
    review = (PROMPTS / "pr-subscription-review.md").read_text() if may_review else ""
    return fill(PROMPT, {"FACTS": facts, "DATA": data, "REVIEW": review}), counts


def take_event(sid, evid):
    """(record copy, event) with the event taken off the record (a crash after this loses it: accepted), or None."""
    with core.locked() as st:
        sub = st["subs"].get(sid)
        ev = next((e for e in (sub or {}).get("events") or [] if e.get("id") == evid), None)
        if not core.live(sub) or ev is None:
            return None
        sub["events"].remove(ev)
        return json.loads(json.dumps(sub)), ev


def take_decision(job_id):
    """For job_failures.run_decision: (root's copy of the subscription, the record, its decision event) when a live
    subscription waits to hold this job's decision turn, the event taken; else None."""
    with core.locked() as st:
        for sub in st["subs"].values():
            ev = next((e for e in sub.get("events") or [] if e.get("kind") == "job" and e.get("decision_turn")
                       and e.get("job") == job_id), None)
            if core.live(sub) and ev:
                sub["events"].remove(ev)
                sub.setdefault("decisions", []).append(job_id)
                record = json.loads(json.dumps(sub))
                break
        else:
            return None
    kept, problem, _ = turn_record.verify_sub(record["id"], trace_id=ev["trace_id"])
    if problem:
        core.trace("turn", "skipped", "unverified", ev["trace_id"], sub=record["id"])
        core.end(record["id"], "unverified", ev["trace_id"])
        return None, record, ev  # keep the decision card, with no provider call
    record["origin"] = kept["origin"]
    core.note(record, ev, "matched")
    return kept, record, ev


def current_pr(sub, kept, ev, job=None):
    """Return (verified subscription, live PR, lookup unavailable). Derive finality here, never from the queue."""
    invalid = None, None, False
    ev["last"] = ev["pr_closed"] = False
    try:
        if sub["repo"] != kept["repo"] or core.repo_identity(kept["repo"]).lower() != kept["full_name"].lower():
            return invalid
    except core.Refused:
        return invalid
    pin = kept.get("pin") or {}
    number = ra_signed.bound_pr(kept)
    candidate = False
    if ev["kind"] == "job" or ev["kind"] in core.PROGRESS_EVENTS:
        if (not job or job.get("id") != ev.get("job") or job.get("repo") != kept["repo"]
                or (job.get("expected_repo") or kept["full_name"]).lower() != kept["full_name"].lower()):
            return invalid
        if ev["kind"] in core.PROGRESS_EVENTS:
            if waiting_branch(kept) and not sub.get("pr"):
                # A hint on this delivery copy only. binding() checks the signed job and lookup()
                # checks uniqueness before this branch can take responsibility for a PR.
                candidate = True
                sub["pr"] = {"number": ev.get("pr"), "branch": job.get("branch"), "job": job["id"]}
            if (not core.job_pr(job) or ev.get("pr") != core.job_pr(job) or ev["pr"] != core.bound_pr(sub)
                    or not SHA.fullmatch(str(ev.get("head") or ""))):
                return invalid
        else:
            if ev.get("result") not in JOB_WORDS or ev["result"] != core.job_result(job):
                return invalid
            ev.update(pr_sub_context.job_summary(job))  # includes events queued before summaries were stored
            if core.terminal_without_pr(kept, job):
                if sub.get("pr"):
                    return invalid
                ev["last"] = True
                return kept, None, False
        if pin and not core.covers(dict(sub, bind=kept["bind"], full_name=kept["full_name"],
                                        pr={"number": number, "branch": pin["branch"]}), job):
            return invalid
    elif ev["kind"] in ("merged", "closed"):
        if kept.get("terminal") != {"state": ev["kind"], "trace_id": ev["trace_id"]}:
            return invalid
        ev["last"] = True
    elif ev["kind"] not in core.REVIEW_EVENTS:
        return invalid
    try:
        number, _ = binding(sub, kept, ev["trace_id"], job)
    except core.Refused:
        return invalid
    if not number or core.bound_pr(sub) != number:
        return invalid
    worker_match = waiting_branch(kept)
    if worker_match and not job:
        return invalid
    try:
        gh = core.github(kept["repo"])
        if gh.repo.lower() != kept["full_name"].lower():
            return invalid
        pr = lookup(kept, gh, number)
    except core.Refused as e:
        if e.reason != "not_setup":
            return invalid
        pr = None
    except Exception as e:  # noqa: BLE001  (transport, HTTP or token failure)
        log(f"PR subscription {sub['id']}: GitHub lookup failed ({type(e).__name__})")
        pr = None
    if pr is None:
        if worker_match:
            # The signed job and branch support a job notice, never a claim about the unverified PR.
            sub["pr"] = None
            ev["omit_pr_link"] = True
            return kept, None, True
        if pin or (job and kept["bind"].get("job") == job["id"] and core.job_pr(job) == core.bound_pr(sub)):
            return kept, None, True
        return invalid
    facts = pr_facts(pr, gh.repo)
    if facts["number"] != number or agent_pr_problem(dict(facts, state="open")):
        return invalid
    if job and not core.covers(dict(sub, bind=kept["bind"], full_name=kept["full_name"], pr=facts), job):
        return invalid
    ev["pr_closed"] = facts["state"] in ("merged", "closed")
    job_head = ev.get("head") if job else None
    if ev["kind"] == "job":
        job_head = job.get("finished_head") or job_head
    kept, _ = core.pinned(kept, facts, ev["trace_id"], job_head=job_head)
    if kept and candidate:
        with core.locked() as st:
            record = st["subs"].get(sub["id"])
            if core.live(record) and not record.get("pr"):
                core.adopt(record, facts, job_head)
                pr_sub_context.board(record, ev["trace_id"], ev)
    return (kept, dict(pr, html_url=facts["url"]), False) if kept else invalid


def may_use_review(kept, ev, pr):
    """The event may use pr.review: a new head or ready for review, the grant held, and GitHub shows that head on
    the open PR root knows (and, for ready, not a draft)."""
    head = (pr or {}).get("head") or {}
    return bool(ev["kind"] in core.REVIEW_EVENTS and pr and "pr.review" in grants.grants_of(kept, grants.SUBSCRIPTION)
                and ra_signed.eligible(kept, ev.get("head"), ev.get("trace_id"), ev["kind"])
                and (kept.get("pin") or {}).get("pr") == pr.get("number")
                and pr.get("number") == ra_signed.bound_pr(kept) and pr.get("state") == "open"
                and not pr.get("merged") and head.get("sha") == ev.get("head") and SHA.fullmatch(ev.get("head") or "")
                and (ev["kind"] != "ready" or not pr.get("draft")))


def request_review(kept, ev):
    """Only the bridge can run this fixed command. Register the child before releasing it to execute agent-dev."""
    trace_id, number = ev["trace_id"], ra_signed.bound_pr(kept)
    origin = kept["origin"]
    env = dict(os.environ, RA_TASK_KIND=KIND, RA_TASK_ID=f"{kept['id']}/{number}/{ev['head']}",
               RA_CHAT_ID=origin["chat_id"], RA_CONV_ID=origin["conv_id"], RA_AGENT=origin.get("agent", ""),
               RA_ACCOUNT=origin.get("account", ""), RA_PR_HEAD=ev["head"], RA_PR_REPO=kept["full_name"],
               RA_TRACE_ID=trace_id)
    cmd = [sys.executable, str(PROMPTS.parents[1] / "bin/agent-dev"), "start", "--repo", kept["repo"],
           "--continue", str(number), "--review-only"]
    try:
        # No PR or model text is interpreted as a command, stdin or option.
        with subprocess.Popen(["/bin/sh", "-c", 'read -r ok && exec "$@"', "review", *cmd],
                              env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as child:
            if turn_record.started(child, KIND, env=env):
                core.trace("action", "refused", "record_failed", trace_id, grant="pr.review", pr=number)
                return None
            try:
                out, _ = child.communicate("go\n", timeout=60)
            except subprocess.TimeoutExpired:
                child.kill()
                raise
            match = re.fullmatch(r"Queued job ([a-z0-9]{6}) to review PR #\d+\.", out.strip())
            return match[1] if child.returncode == 0 and match else None
    except (OSError, subprocess.TimeoutExpired):
        core.trace("action", "error", "launch_failed", trace_id, grant="pr.review", pr=number)
        return None


def failure_reason(session, limit, trace_turn):
    """chat_reply uses a limit object for both quota and structured provider outages."""
    if trace_turn.get("reason") == "session_gone":
        return "session_gone"
    if limit is not None:
        return "provider_error" if isinstance(limit, dict) and limit.get("unavailable") else "usage_limit"
    if not session or trace_turn.get("outcome") in ("error", "aborted", "refused"):
        return "provider_error"
    return None


def retry(ev):
    return core.job_failures().retry_buttons(ev["job"]) if ev["kind"] == "job" and ev.get("result") == "failed" else None


def label(ev, number):
    """Use the failed-job heading the Retry card verifier expects, even when the provider couldn't answer."""
    where = f"📡 {f'#{number}' if number else 'PR'}"
    if retry(ev):
        return f"🛠 Job {ev['job']} failed · {where}"
    return f"{where} · {event_words(ev)}"


def fallback_notice(notices, chat, sub, ev, reason, message, extra=None):
    number = core.bound_pr(sub)
    heading = label(ev, number) if retry(ev) else f"📡 {f'#{number}' if number else 'PR'} changed, {message}"
    text = notice(heading, ("Reason", message) if retry(ev) else None, ("Repo", sub["repo"]),
                  ("Event", event_words(ev)), ("Subscription", sub["id"]), extra)
    try:
        notices.send_text(Origin(str(chat)), text, buttons=retry(ev), trace_id=ev["trace_id"])
    except Exception as e:  # noqa: BLE001
        log(f"PR subscription {sub['id']}: notice not sent: {e!r}")
    core.note(sub, ev, "notice" if reason == "session_gone" else "failed", reason)


def gone(notices, chat, sub, ev):
    ended = core.end(sub["id"], "session_gone", ev["trace_id"])
    message = "session gone, subscription ended" if ended else "session gone, cancellation pending"
    fallback_notice(notices, chat, sub, ev, "session_gone", message)


def failed(notices, kept, sub, ev, reason):
    why = {"usage_limit": "usage limit", "github_error": "GitHub unavailable"}.get(reason, "provider error")
    extra = delivery_status(kept, ev)
    fallback_notice(notices, kept["origin"]["chat_id"], sub, ev, reason, f"not handled ({why})", extra)


def delivery_status(kept, ev):
    if ev.get("last"):
        return "This was the last event."
    return "The PR has closed." if kept.get("terminal") or ev.get("pr_closed") else "The subscription stays on."


def resumable(state, lock, chat_id, kept, agents):
    """(conv_id, dest, session, options, profile_id) of the subscribing conversation when it can be resumed as root
    recorded it (the same agent and account: job_failures.origin_identity), else None."""
    origin = kept.get("origin") or {}
    cid = origin.get("conv_id")
    with lock:
        conv = conversations.get(state.get(str(chat_id)) or {}, cid) if cid else None
        dest = chat_selection.current(conv) if conv else None
        if not dest or not conv.get("session") or conv.get("gateway_work") or \
                core.job_failures().origin_identity(conv, origin, agents) is None:
            return None
        session, profile_id = conv["session"], conv.get("profile_id")
    try:
        options = named_profiles.launch_options(profile_id, dest.agent)
    except ValueError:
        return None
    return cid, dest, session, options, profile_id


def event_words(ev):
    if ev["kind"] == "dev_completed":
        rnd = ev.get("round")
        if ev.get("stage") == "fix" and type(rnd) is int:
            return f"fix after review {rnd} published" if rnd else "fix for previous job published"
        return "initial changes published"
    if ev["kind"] == "review_completed":
        return f"review {ev['round']} completed" if type(ev.get("round")) is int else "review completed"
    if ev["kind"] == "job":
        return f"dev job {ev['job']} {JOB_WORDS.get(ev.get('result'), 'ended')}"
    if ev["kind"] == "ended":
        return "its job ended without a PR"
    return ", ".join(EVENT_WORDS[c] for c in ev.get("changes") or [ev["kind"]])


def subscribed_decision(tb, notices, agents, msg, job, prompt_text, trace, state, lock, allowed):
    """Resume a subscribed decision once, without profile fallback. Return None if no subscription takes it.
    Otherwise return the dispatch result (None for a digest) and the conversation, subscription, prompt,
    chat and event that job_failures.run_decision uses for the card and transcript."""
    taken = take_decision(job["id"])
    if not taken:
        return None
    kept, sub, ev = taken
    ev["last"] = False  # only current_pr can establish a terminal no-PR decision
    trace.update(origin_trace_id=trace["trace_id"], trace_id=ev["trace_id"])
    if not kept:
        return None, (None, sub, "", msg["chat_id"], ev)
    chat = str(kept["origin"]["chat_id"])
    available = core.job_failures().can_use_origin(notices, chat, msg.get("user_id"), allowed, cached=False)
    kept, pr, unavailable = current_pr(sub, kept, ev, job)
    if not kept:
        core.trace("turn", "skipped", "unverified", ev["trace_id"], sub=sub["id"])
        core.note(sub, ev, "skipped", "unverified")
        return None, (None, sub, "", msg["chat_id"], ev)
    origin = available and resumable(state, lock, chat, kept, agents)

    def session_gone():
        ended = core.end(sub["id"], "session_gone", ev["trace_id"])
        ev["notice"] = "Session gone. Subscription ended." if ended else "Session gone. Cancellation pending."
        ev["last"] = False  # already ending, including when root has to be asked again
        core.note(sub, ev, "notice", "session_gone")
        return None, (None, sub, "", chat if available else msg["user_id"], ev)

    if not origin:
        core.trace("turn", "skipped", "not_resumable", ev["trace_id"], sub=sub["id"])
        return session_gone()
    cid, dest, session, options, _ = origin
    if unavailable:
        core.trace("turn", "skipped", "github_error", ev["trace_id"], sub=sub["id"])
        core.note(sub, ev, "failed", "github_error")
        ev["notice"] = "Assessment skipped (GitHub unavailable). " + delivery_status(kept, ev)
        return None, (cid, sub, "", chat, ev)
    prefix, counts = decision_context(kept, sub, ev, pr, job)
    text = prefix + prompt_text
    core.trace("turn", "ok", "started", ev["trace_id"], sub=sub["id"], event="job", grant=False, **counts)
    reply = tb.run_agent(dest.agent, session, text, chat, msg.get("user_id"), account=dest.account,
                         trace=trace, task_kind=core.KIND, conv_id=cid, model=dest.alias, **options)
    if reason := failure_reason(reply[0], reply[2], trace):
        core.trace("turn", "error", reason, ev["trace_id"], sub=sub["id"])
        if reason == "session_gone":
            return session_gone()
        core.note(sub, ev, "failed", reason)
        ev["notice"] = f"Assessment skipped ({reason.replace('_', ' ')}). " + delivery_status(kept, ev)
        return None, (cid, sub, text, chat, ev)
    selected = types.SimpleNamespace(agent=dest.agent, candidate=types.SimpleNamespace(id=dest.ref.id),
                                     destination=types.SimpleNamespace(account=dest.account))
    return (selected, reply, trace), (cid, sub, text, chat, ev)


def run(tb, notices, agents, msg, state, lock):
    """The worker runs one event turn (turn_core.handle): resume the subscribing conversation."""
    d = msg.get(core.KIND) if isinstance(msg.get(core.KIND), dict) else {}
    taken = take_event(str(d.get("sub") or ""), str(d.get("event") or ""))
    if not taken:
        return log(f"PR subscription event {d.get('event')}: gone; not run")
    sub, ev = taken
    trace_id, owner = ev["trace_id"], msg.get("user_id")
    kept, problem, refused = turn_record.verify_sub(sub["id"], trace_id=trace_id)
    if problem:
        core.trace("turn", "skipped", "unverified" if refused else "root_unavailable", trace_id, sub=sub["id"])
        if refused:
            core.end(sub["id"], "unverified", trace_id)
        return log(f"PR subscription {sub['id']}: root's copy unavailable: {problem}")
    sub["origin"] = kept["origin"]
    chat_id = str(kept["origin"]["chat_id"])
    if str(msg.get("chat_id")) != chat_id:  # queued for another chat than root's: nothing goes there
        core.trace("turn", "skipped", "chat_mismatch", trace_id, sub=sub["id"])
        return core.note(sub, ev, "skipped", "chat_mismatch")
    job = core.job_failures().load(ev["job"]) if ev["kind"] == "job" or ev["kind"] in core.PROGRESS_EVENTS else None
    kept, pr, unavailable = current_pr(sub, kept, ev, job)
    if not kept:
        core.trace("turn", "skipped", "unverified", trace_id, sub=sub["id"])
        return core.note(sub, ev, "skipped", "unverified")
    origin = resumable(state, lock, chat_id, kept, agents)
    if not origin:
        core.trace("turn", "skipped", "not_resumable", trace_id, sub=sub["id"])
        return gone(notices, chat_id, sub, ev)
    if unavailable:
        core.trace("turn", "skipped", "github_error", trace_id, sub=sub["id"])
        failed(notices, kept, sub, ev, "github_error")
        if ev["last"]:
            core.end(sub["id"], ev["kind"], trace_id)
        return
    cid, dest, session, options, profile_id = origin
    may_review = may_use_review(kept, ev, pr)
    number = (pr or {}).get("number") or core.bound_pr(sub)
    text, counts = prompt(kept, sub, ev, may_review, pr, job)
    trace_turn = {"trace_id": trace_id, "entry": core.KIND, "task_id": task_id(sub["id"]), "attachments": 0}
    core.trace("turn", "ok", "started", trace_id, sub=sub["id"], event=ev["kind"], grant=may_review, **counts)
    new_session, reply, limit = tb.run_agent(dest.agent, session, text, chat_id, owner, account=dest.account,
                                             trace=trace_turn, task_kind=core.KIND, conv_id=cid, model=dest.alias,
                                             **options)

    def record(outcome=None, sent=None, conv_id=cid):
        unattended_turn.record_result(notices, chat_id, core.KIND, trace_turn, text, agent=dest.agent,
                                      profile_id=dest.ref.id, conv_id=conv_id, sent=sent, reply=reply, outcome=outcome)

    if reason := failure_reason(new_session, limit, trace_turn):
        record(trace_turn.get("outcome") if trace_turn.get("outcome") in ("aborted", "refused") else "error")
        core.trace("turn", "error", reason, trace_id, sub=sub["id"])
        if reason == "session_gone":
            return gone(notices, chat_id, sub, ev)
        failed(notices, kept, sub, ev, reason)
    elif (reply or "").strip() == core.NO_UPDATE:
        record("no_update")
        core.trace("turn", "ok", "no_update", trace_id, sub=sub["id"])
        core.note(sub, ev, "silent", "no_update")
    else:
        if (reply or "").strip() == "REQUEST_PR_REVIEW":
            if may_review:
                job_id = request_review(kept, ev)
                reply = f"Queued review job {job_id}." if job_id else "Couldn’t confirm a review job. Check /jobs."
            else:
                core.trace("action", "refused", "not_eligible", trace_id, grant="pr.review", pr=number)
                reply = "This event doesn’t allow a review job."
        heading = label(ev, number)
        buttons = retry(ev)
        sent = unattended_turn.send(tb, notices, chat_id, heading, None, dest.agent, reply, dest.account, buttons,
                                    owner, (core.KIND, sub["id"]), profile=dest.label, trace_id=trace_id)
        task = {"id": task_id(sub["id"]), "summary": heading.removeprefix("📡 "), "icon": "📡",
                "run_profile_id": profile_id}
        parked = unattended_turn.park_resumed(tb, state, lock, chat_id, cid, sent, task, dest.agent, dest.account,
                                              new_session, text, reply)
        record(sent=sent, conv_id=parked or cid)
        core.trace("turn", "ok" if sent.complete else "error", "delivered" if sent.complete else "delivery_failed", trace_id,
                   sub=sub["id"])
        core.note(sub, ev, "delivered" if sent.complete else "failed", None if sent.complete else "delivery_failed")
    if ev.get("last"):
        core.end(sub["id"], ev["kind"] if ev["kind"] in ("merged", "closed") else "no_pr", trace_id)


def revoke(body, notices):
    """Revoke on the FYI card: end the subscription. -> (outcome, reason) for the bridge's trace. Only on the card
    the bridge sent (its chat and message)."""
    sid = str(body.get("token") or "")
    sub = core.snapshot().get(sid) if core.ID.fullmatch(sid) else None
    card = (sub or {}).get("card") or {}
    if not sub or not card.get("message_id") or str(card.get("message_id")) != str(body.get("message_id")) \
            or str(card.get("chat_id")) != str(body.get("chat_id")):
        return "refused", "unknown"
    reply = core.end(sid, "revoked", body.get("trace_id"))
    if not reply:
        return "error", "end_unconfirmed"
    return "ok", "already_ended" if reply.get("already") else None
