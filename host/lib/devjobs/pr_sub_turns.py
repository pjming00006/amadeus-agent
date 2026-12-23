"""PR subscription delivery (lib/devjobs/pr_subscriptions.py stores subscriptions, lib/devjobs/pr_sub_feed.py reads
their facts from the activity log): the FYI card,
one event turn at a time in the subscribing conversation, its prompt, and the owner's Revoke.

tick() (the bridge's main thread, after every SQS poll): a "new" subscription gets its FYI card ("📡 PR subscription
<id>", Revoke) in the chat root recorded for it, once root's copy reads back (`ra-turn verify sub`); only then is it
"active", and a card that can't go out ends it. An ended one's card gets its reason and loses Revoke. An active one
with a fact to deliver gets one "prsub" turn queued in root's chat (not while one of its turns is queued or running).
run() (a bridge worker, turn_core.handle): the delivery counts one try first (one still pending after a restart is
queued again, at most pr_sub_feed.MAX_TRIES times) and its event is built from the facts; root's copy is read back
again (the note, grant, chat and conversation come from it; a queued turn for another chat is skipped), the PR is read from GitHub (its author, title, description and head now), and the
subscribing conversation resumes without tools. Only the bridge's separate review or extension command gets a
prsub record with SUB/PR/HEAD: after a verified transition and an explicit REQUEST_PR_REVIEW under pr.review, or
after a loop that ended with all rounds used and findings left and a first reply line "EXTEND_LOOP n" under
loop.extend (the rest of that reply goes to the owner).
A reply of exactly NO_UPDATE sends nothing; any other goes out labeled "📡 #N · <event>"
(a failed job's "🛠 Job <id> failed · 📡 #N", with Retry, as the wake bot checks it) and is indexed in that
conversation. If the session is gone, gone() sends a notice and ends the subscription. For a usage limit or a
provider error, failed() sends a notice and keeps the subscription active. A merged or closed PR's event (or a
--job binding's job that ended without a PR) is the last event. The subscription ends after it.
revoke() (bridge_buttons "revoke_pr_sub", owner only; the Lambda checked the card): ends it, root's copy too.
"""

import json
import os
import re
import subprocess
import sys
import time

import host_config  # same directory
import idle_stop
import named_profiles
from chat import chat_selection, conversations, unattended_turn
from chat.notice_format import BUTTON, notice
from chat.owner_notice import CommandButton, Origin
from devjobs import loop_content, pr_sub_context, pr_sub_feed as feed, pr_subscriptions as core
from devjobs.pr_sub_binding import (
    SHA, agent_pr_problem, binding, lookup, pr_facts, terminal_without_pr, waiting_branch,
)
from devjobs.pr_sub_prompt import JOB_WORDS, PROMPTS, event_words, prompt
from ra_common import grants
from ra_common import signed as ra_signed
from tracing import turn_record

KIND, REVOKE = core.KIND, core.REVOKE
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
        subs = json.loads(json.dumps(st["subs"]))
    for sub in subs.values():
        if sub.get("status") == "ended" and (sub.get("card") or {}).get("open") and not sub["card"].get("close_failed"):
            close_card(bridge.notices, sub)
        elif pending := core.pending_end(sub["id"]):
            if pending[0] != "revoked":  # Revoke stays on the queue until confirmed
                core.end(sub["id"], *pending)
        elif sub.get("status") == "new":
            send_card(bridge, sub)
        elif sub.get("status") == "active":
            queue_event(bridge, sub, now)


def chat_of(bridge, kept):
    """The chat root recorded for the subscription when the bridge may use it (lib/devjobs/job_failures.py
    can_use_origin), else None."""
    chat = str((kept.get("origin") or {}).get("chat_id") or "")
    ok = chat and core.job_failures().can_use_origin(bridge.notices, chat, bridge.owner, bridge.allowed)
    return chat if ok else None


def card_text(sub, kept):
    what = ({"pr": "PR", "job": "Job", "branch": "Branch"}[next(iter(kept["bind"]))],
            f"#{kept['bind']['pr']}" if "pr" in kept["bind"] else next(iter(kept["bind"].values())))
    return notice(f"📡 PR subscription {kept['id']}", ("Repo", kept["repo"]), what,
                  ("PR", f"#{ra_signed.bound_pr(kept)}" if ra_signed.bound_pr(kept) and "pr" not in kept["bind"] else None),
                  ("Grant", grants.describe(kept.get("grants") or [], kept)), ("Note", kept["note"]),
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
                # job separately so its failure needn't wait for GitHub to recover.
                facts = ended = None
            if ended:
                core.trace("card", "refused", ended, trace_id, sub=sid)
                return core.end(sid, ended, trace_id)
            if not kept or (not facts and not waiting):
                return  # never activate an unverified match
            if facts and not sub.get("pr"):
                # Include a retry where root pinned the first match before the observation failed.
                core.observe_one(kept, facts, trace_id)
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
    activated = None
    with core.locked() as st:
        record = st["subs"].get(sid)
        if record and record.get("status") == "new":
            record.update(status="active", card={"chat_id": message.destination.chat_id if message.destination else chat,
                                                 "message_id": message.message_id, "text": text, "open": True})
            record.update(repo=kept["repo"], origin=kept["origin"])
            pr_sub_context.board(record, trace_id)
            activated = json.loads(json.dumps(record))
    if activated:  # the start goes in the log (and so in the Feed); root marks it active for the ending
        core.note(activated, {"kind": "subscribed", "trace_id": trace_id}, "notice")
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


def mid_of(sid, delivery):
    return f"{core.KIND}:{sid}:{delivery['fact']}"


def queue_event(bridge, sub, now):
    """One turn for the subscription's next delivery (lib/devjobs/pr_sub_feed.py), in the chat root recorded,
    unless one is queued or running already. A --job subscription whose job ended without a PR (and without a
    result to deliver) ends."""
    sid = sub["id"]
    waiting = core.queued(sub)
    if waiting:
        with bridge.cond:
            if mid_of(sid, waiting) in bridge.pending or mid_of(sid, waiting) in bridge.done:
                return
    taken = feed.next_delivery(sid, now)
    if not taken:
        return end_without_pr(sub)
    sub, delivery = taken
    mid, trace_id = mid_of(sid, delivery), delivery["trace_id"]
    with bridge.cond:
        if mid in bridge.pending or mid in bridge.done:
            return
    kept, problem, refused = turn_record.verify_sub(sid, trace_id=trace_id)
    if problem:
        if refused:
            core.trace("turn", "skipped", "unverified", trace_id, sub=sid)
            core.end(sid, "unverified", trace_id)
        return  # else root couldn't be asked: the next tick tries again
    chat = chat_of(bridge, kept)
    if not chat:
        feed.finish(sid, delivery["fact"], "failed")
        core.trace("turn", "skipped", "chat_unavailable", trace_id, sub=sid)
        return gone(bridge.notices, bridge.owner, sub, feed.event_of(sub, None))
    activity = bridge.activity()  # outside the lock: runs provider.sh
    with bridge.cond:
        bridge.enqueue(mid, {"handle": None, "sent": now * 1000,
                             "body": {"chat_id": chat, "user_id": bridge.owner,
                                      core.KIND: {"sub": sid, "event": delivery["fact"]}}})
        bridge.mark(idle_stop.on_task_queued(bridge.marker, task_id(sid), activity, now))
    log(f"PR subscription {sid}: {delivery['kind']} turn queued")


def end_without_pr(sub):
    """A --job subscription whose job ended without a PR and with no result left to deliver ends (root checks the
    signed binding: a queued event never decides finality)."""
    if "job" not in sub["bind"] or sub.get("pr") or core.queued(sub):
        return
    job = core.job_failures().load(sub["bind"]["job"])
    if (not job or job.get("status") not in ("done", "cancelled", "failed") or core.job_pr(job)
            or (core.job_result(job) and job["id"] not in sub.get("jobs", []))):
        return
    checked = {"job": job["id"], "status": job["status"]}
    if sub.get("no_pr_checked") == checked:
        return
    trace_id = feed.trace_for(f"ended:{job['id']}", sub["id"])
    kept, problem, _ = turn_record.verify_sub(sub["id"], trace_id=trace_id)
    if problem:
        return  # retry next poll
    if not terminal_without_pr(kept, job):
        # Root can already have a PR binding even when the local record has none.
        with core.locked() as st:
            record = st["subs"].get(sub["id"])
            if core.live(record) and record["bind"].get("job") == job["id"]:
                record["no_pr_checked"] = checked
        return
    ev = {"kind": "ended", "trace_id": trace_id, "job": job["id"]}
    core.trace("matched", "ok", None, trace_id, sub=sub["id"], event="ended", pr=None)
    core.trace("turn", "skipped", "no_pr", trace_id, sub=sub["id"])
    core.note(sub, ev, "matched")
    core.note(sub, ev, "skipped", "no_pr")
    core.end(sub["id"], "no_pr", trace_id)


def task_id(sid):
    return f"{core.KIND}-{sid}"


def task_of(body):
    """{"id"} of a queued event turn's body for the idle marker, or {}."""
    d = body.get(core.KIND)
    return {"id": task_id(d.get("sub"))} if isinstance(d, dict) else {}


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
    gone_review = ev["kind"] == "review_completed" and job is None
    if gone_review:
        # The job's record is gone: its findings are unavailable (loop_content traces it), but the review is still
        # reported when the Subscription follows the PR it names.
        if not number or ev.get("pr") != number or ev["pr"] != core.bound_pr(sub):
            return invalid
    elif ev["kind"] == "job" or ev["kind"] in core.PROGRESS_EVENTS:
        if (not job or job.get("id") != ev.get("job") or job.get("repo") != kept["repo"]
                or not ra_signed.matches_job_repo(job, kept["full_name"])):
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
            if not ev.get("phase"):  # older activity lines have no finish snapshot
                ev.update(loop_content.summary(job))
            if terminal_without_pr(kept, job):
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
    elif ev["kind"] not in (*core.REVIEW_EVENTS, *core.OVERRIDE_EVENTS):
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
                record["pr"]["job"] = job["id"]  # its facts from before this match still count (pr_sub_feed)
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


def owner_controlled(job):
    """The owner stopped the job or changed its rounds while it ran (job_queue.apply_control marks the job), or did
    so on a job it continues as a lease handoff (continuation_of). Root refuses an extension then too
    (extend_owner_control), so the choice isn't offered."""
    seen = set()
    while isinstance(job, dict) and job.get("id") not in seen:
        if job.get("owner_control") or job.get("stop_after_round"):
            return True
        seen.add(job.get("id"))
        parent = job.get("continuation_of")
        job = core.job_failures().load(parent) if ra_signed.JOB_ID(str(parent or "")) else None
    return False


def may_extend(kept, ev, pr, job):
    """The event may use loop.extend: the final result of the internal dev loop on the PR root knows, ended with
    all rounds used and findings left (not approved, stopped, failed or review-only), no owner stop or rounds
    change on it, the grant held and not used, root's eligibility for this event (recorded when it was matched),
    and GitHub shows the PR open with the head the loop ended at. Root checks it again (ra_common/signed.py
    extend_grant)."""
    limit = kept.get(grants.EXTEND_ROUNDS)
    number = ra_signed.bound_pr(kept)
    return bool(ev["kind"] == "job" and ev.get("result") == "findings" and ev.get("phase") == "exhausted"
                and job and job.get("id") == ev.get("job") and ra_signed.JOB_ID(str(ev.get("job") or ""))
                and not job.get("review_only") and not job.get("sync") and not owner_controlled(job)
                and "loop.extend" in grants.grants_of(kept, grants.SUBSCRIPTION)
                and not kept.get("extended") and not kept.get("terminal") and type(limit) is int and limit >= 1
                and ev.get("head") not in (kept.get("extend_decided") or [])
                and pr and pr.get("number") == number and (kept.get("pin") or {}).get("pr") == number
                and core.job_pr(job) == number and pr.get("state") == "open" and not pr.get("merged")
                and SHA.fullmatch(str(ev.get("head") or "")) and (pr.get("head") or {}).get("sha") == ev["head"]
                and ra_signed.extend_eligible(kept, ev["job"], ev["head"], ev.get("trace_id")))


EXTEND_LINE = re.compile(r"EXTEND_LOOP ([0-9]{1,2})")


def extension_ask(reply, kept):
    """reply: the provider's final text before display cleanup (run_agent final_out). -> (n, the rest of the reply)
    when its first line, as it came (only a CRLF ending allowed), is exactly "EXTEND_LOOP n" with 1 <= n <= the
    grant's limit; (None, None) for any other reply (a normal message); ("malformed", None) when the reply starts
    with EXTEND_LOOP but isn't such a request (still sent as it is)."""
    first, newline, rest = (reply or "").partition("\n")
    match = EXTEND_LINE.fullmatch(first.removesuffix("\r") if newline else first)
    limit = kept.get(grants.EXTEND_ROUNDS)
    if match and type(limit) is int and 1 <= int(match[1]) <= limit:
        return int(match[1]), rest.strip()
    return ("malformed" if (reply or "").lstrip().startswith("EXTEND_LOOP") else None), None


def request_review(kept, ev):
    """Only the bridge can run this fixed command. Register the child before releasing it to execute agent-dev."""
    number = ra_signed.bound_pr(kept)
    return granted_command(kept, ev, "pr.review", ["start", "--repo", kept["repo"], "--continue", str(number),
                                                   "--review-only"], r"Queued job ([a-z0-9]{6}) to review PR #\d+\.")


def request_extend(kept, ev, rounds):
    """The fixed continuation of the loop whose last job is ev["job"], with `rounds` more rounds: its signed task,
    the dev routing default. -> the queued job's id, or None."""
    return granted_command(kept, ev, "loop.extend", ["continue", ev["job"], "--rounds", str(rounds)],
                           r"Queued job ([a-z0-9]{6}) to continue PR #\d+ for \d rounds?\.")


def granted_command(kept, ev, grant, args, answer):
    """Run agent-dev `args` under a prsub record SUB/PR/HEAD (root reads it: turn.sub_of()) with the subscription's
    chat and conversation; no PR or model text is a command, stdin or option. -> the job id `answer` names, or None."""
    trace_id, number = ev["trace_id"], ra_signed.bound_pr(kept)
    origin = kept["origin"]
    env = dict(os.environ, RA_TASK_KIND=KIND, RA_TASK_ID=f"{kept['id']}/{number}/{ev['head']}",
               RA_CHAT_ID=origin["chat_id"], RA_CONV_ID=origin["conv_id"], RA_AGENT=origin.get("agent", ""),
               RA_ACCOUNT=origin.get("account", ""), RA_PR_HEAD=ev["head"], RA_PR_REPO=kept["full_name"],
               RA_TRACE_ID=trace_id)
    cmd = [sys.executable, str(PROMPTS.parents[1] / "bin/agent-dev"), *args]
    try:
        # No PR or model text is interpreted as a command, stdin or option.
        with subprocess.Popen(["/bin/sh", "-c", 'read -r ok && exec "$@"', "review", *cmd],
                              env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as child:
            if turn_record.started(child, KIND, env=env):
                core.trace("action", "refused", "record_failed", trace_id, grant=grant, pr=number)
                return None
            try:
                out, _ = child.communicate("go\n", timeout=60)
            except subprocess.TimeoutExpired:
                child.kill()
                raise
            match = re.fullmatch(answer, out.strip())
            return match[1] if child.returncode == 0 and match else None
    except (OSError, subprocess.TimeoutExpired):
        core.trace("action", "error", "launch_failed", trace_id, grant=grant, pr=number)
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




def run(tb, notices, agents, msg, state, lock):
    """The worker runs one event turn (turn_core.handle): resume the subscribing conversation. The delivery ends
    delivered (a reply sent, or NO_UPDATE) or failed, whatever happens."""
    d = msg.get(core.KIND) if isinstance(msg.get(core.KIND), dict) else {}
    sid, fid = str(d.get("sub") or ""), str(d.get("event") or "")
    taken = feed.take(sid, fid)
    if not taken:
        return log(f"PR subscription event {fid}: gone; not run")
    outcome = "failed"
    try:
        outcome = _run(tb, notices, agents, msg, state, lock, *taken) or "failed"
    finally:
        feed.finish(sid, fid, outcome)


def _run(tb, notices, agents, msg, state, lock, sub, ev):
    """-> "delivered" when the conversation answered (a reply sent, or NO_UPDATE), else None."""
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
    extendable = may_extend(kept, ev, pr, job)
    number = (pr or {}).get("number") or core.bound_pr(sub)
    text, counts = prompt(kept, sub, ev, may_review, pr, job, may_extend=extendable,
                          overrides=loop_content.overrides(kept["repo"], number, trace_id=trace_id))
    trace_turn = {"trace_id": trace_id, "entry": core.KIND, "task_id": task_id(sub["id"]), "attachments": 0}
    core.trace("turn", "ok", "started", trace_id, sub=sub["id"], event=ev["kind"], grant=may_review,
               extend=extendable, **counts)
    final = {}  # the provider's own final text: EXTEND_LOOP is matched there, before display cleanup
    new_session, reply, limit = tb.run_agent(dest.agent, session, text, chat_id, owner, account=dest.account,
                                             trace=trace_turn, task_kind=core.KIND, conv_id=cid, model=dest.alias,
                                             final_out=final, **options)

    def record(outcome=None, sent=None, conv_id=cid):
        unattended_turn.record_result(notices, chat_id, core.KIND, trace_turn, text, agent=dest.agent,
                                      profile_id=dest.ref.id, conv_id=conv_id, sent=sent, reply=reply, outcome=outcome)

    outcome = None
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
        outcome = "delivered"
    else:
        rounds, rest = extension_ask(final.get("text"), kept)
        if (reply or "").strip() == "REQUEST_PR_REVIEW":
            if may_review:
                job_id = request_review(kept, ev)
                reply = f"Queued review job {job_id}." if job_id else "Couldn’t confirm a review job. Check /jobs."
            else:
                core.trace("action", "refused", "not_eligible", trace_id, grant="pr.review", pr=number)
                reply = "This event doesn’t allow a review job."
        elif rounds == "malformed":
            core.trace("action", "refused", "extend_malformed", trace_id, grant="loop.extend", pr=number)
        elif rounds:
            # The decision is bound to the head it was made on: GitHub must still show it when the bridge runs it.
            live = current_pr(sub, kept, dict(ev), job)[1] if extendable else None
            if extendable and (live or {}).get("head", {}).get("sha") != ev["head"]:
                core.trace("action", "refused", "head_changed", trace_id, grant="loop.extend", pr=number)
                head = "The PR changed after the loop ended, so the loop wasn’t extended."
            elif extendable:
                job_id = request_extend(kept, ev, rounds)
                head = (f"Queued job {job_id} to continue the loop for {rounds} more "
                        f"round{'s' if rounds != 1 else ''}." if job_id
                        else "Couldn’t confirm the loop extension. Check /jobs.")
            else:
                core.trace("action", "refused", "not_eligible", trace_id, grant="loop.extend", pr=number)
                head = "This event doesn’t allow extending the loop."
            reply = f"{head}\n\n{rest}" if rest else head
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
        outcome = "delivered" if sent.complete else None
    if ev.get("last"):
        core.end(sub["id"], ev["kind"] if ev["kind"] in ("merged", "closed") else "no_pr", trace_id)
    return outcome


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
