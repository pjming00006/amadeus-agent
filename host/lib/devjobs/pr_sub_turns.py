"""PR subscription delivery (lib/devjobs/pr_subscriptions.py is the store, the binding and the events): the FYI card,
one event turn at a time in the subscribing conversation, and the owner's Revoke.

tick() (the bridge's main thread, after every SQS poll): a "new" subscription gets its FYI card ("📡 PR subscription
<id>", Revoke) in the subscribing chat once root's copy reads back (`ra-turn verify sub`); only then is it "active",
and a card that can't go out ends it. An ended one's card gets its reason and loses Revoke. An active one with a
waiting event gets one "prsub" turn queued in its chat (not while one of its turns is queued or running).
run() (a bridge worker, turn_core.handle): the event is taken off the record first (a crash after that loses it:
accepted), root's copy is read back again (the note, grant and conversation come from it), the subscribing
conversation is resumed with lib/prompts/pr-subscription.md as root's read-only "prsub" turn, recorded with
"SUB/PR" when the event may use pr.review (a new head or ready for review, with the grant). NO_UPDATE sends nothing;
any other reply goes out labeled "📡 #N · <event>" (a failed job's with Retry) and is indexed in that conversation.
Not resumable: pr_subscriptions.gone() (one notice, then it ends). A merged or closed PR's event (or a --job
binding's job that ended without a PR) is the last: the subscription ends after it.
revoke() (bridge_buttons "revoke_pr_sub", owner only; the Lambda checked the card): ends it, root's copy too.
"""

import json
import re
import secrets
import time

import host_config  # same directory
import idle_stop
from chat import unattended_turn
from chat.notice_format import BUTTON, notice
from chat.owner_notice import CommandButton, Origin
from devjobs import pr_subscriptions as core
from ra_common import grants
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
        subs = json.loads(json.dumps(st["subs"]))
    for sub in subs.values():
        if sub.get("status") == "new":
            send_card(bridge, sub)
        elif sub.get("status") == "ended" and (sub.get("card") or {}).get("open"):
            close_card(bridge.notices, sub)
        elif sub.get("status") == "active" and sub.get("events"):
            queue_event(bridge, sub, now)


def chat_of(bridge, sub):
    """The subscribing chat when the bridge may use it (lib/devjobs/job_failures.py can_use_origin), else None."""
    chat = str((sub.get("origin") or {}).get("chat_id") or "")
    ok = chat and core.job_failures().can_use_origin(bridge.notices, chat, bridge.owner, bridge.allowed)
    return chat if ok else None


def card_text(sub, kept):
    what = ({"pr": "PR", "job": "Job", "branch": "Branch"}[next(iter(kept["bind"]))],
            f"#{kept['bind']['pr']}" if "pr" in kept["bind"] else next(iter(kept["bind"].values())))
    return notice(f"📡 PR subscription {kept['id']}", ("Repo", kept["repo"]), what,
                  ("PR", f"#{core.bound_pr(sub)}" if core.bound_pr(sub) and "pr" not in kept["bind"] else None),
                  ("Grant", grants.describe(kept.get("grants") or [])), ("Note", kept["note"]),
                  "New commits, ready for review, merged or closed, and dev job results come back into this "
                  "conversation, which decides whether to act.", "Revoke ends it.")


def send_card(bridge, sub):
    """The FYI card: only once it is out does the subscription count (else it ends)."""
    sid, trace_id = sub["id"], sub.get("trace_id")
    kept, problem, refused = turn_record.verify_sub(sid, trace_id=trace_id)
    if problem and not refused:
        return  # root couldn't be asked: try on the next tick
    chat = chat_of(bridge, sub) if kept else None
    sent = None
    if kept and chat:
        text = card_text(sub, kept)
        sent = bridge.notices.send_text(Origin(chat), text, buttons=[CommandButton(BUTTON["revoke"], core.REVOKE, sid)],
                                        trace_id=trace_id)
    if not (sent and sent.ids):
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
    core.trace("card", "ok", None, trace_id, sub=sid)


def close_card(notices, sub):
    """An ended subscription's card: its reason appended, the Revoke button gone (best effort, once)."""
    card, reason = sub.get("card") or {}, (sub.get("ended") or {}).get("reason") or "ended"
    try:
        ref = notices.message_ref(Origin(card["chat_id"]), card["message_id"])
        notices.edit_notice(ref, f"{card['text']}\n\n🗑 Ended: {reason.replace('_', ' ')}.")
    except Exception as e:  # noqa: BLE001
        log(f"PR subscription {sub['id']}: card not updated: {e!r}")
    with core.locked() as st:
        record = st["subs"].get(sub["id"])
        if record:
            record.setdefault("card", {})["open"] = False


def mid_of(sid, ev):
    return f"{core.KIND}:{sid}:{ev['id']}"


def queue_event(bridge, sub, now):
    """One turn for the subscription's oldest waiting event, unless one is queued or running already."""
    ev = next((e for e in sub["events"] if not (e.get("kind") == "job" and e.get("result") == "decision")), None)
    if ev is None:
        return
    mid = mid_of(sub["id"], ev)
    with bridge.cond:
        if mid in bridge.pending or mid in bridge.done:
            return
    if ev["kind"] == "ended":  # a --job binding whose job ended without a PR
        with core.locked() as st:
            record = st["subs"].get(sub["id"])
            if record:
                record["events"] = [e for e in record["events"] if e["id"] != ev["id"]]
        core.trace("turn", "skipped", ev.get("reason") or "ended", ev["trace_id"], sub=sub["id"])
        return core.end(sub["id"], ev.get("reason") or "no_pr", ev["trace_id"])
    chat = chat_of(bridge, sub)
    if not chat:
        core.trace("turn", "skipped", "chat_unavailable", ev["trace_id"], sub=sub["id"])
        return core.gone(bridge.notices, bridge.owner, sub, ev)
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


def untrusted(text):
    return core.job_failures().untrusted(text)


def compare_link(sub, ev):
    url = (sub.get("pr") or {}).get("url") or ""
    old, new = ev.get("old"), ev.get("head")
    m = re.match(r"(https://github\.com/[^/]+/[^/]+)/pull/\d+$", url)
    if m and old and new and old != new and core.SHA.fullmatch(old) and core.SHA.fullmatch(new):
        return f"{m[1]}/compare/{old}...{new}"
    return url or "-"


def event_words(ev):
    if ev["kind"] == "job":
        return f"dev job {ev['job']} {core.JOB_WORDS.get(ev.get('result'), 'ended')}"
    return ", ".join(core.EVENT_WORDS[c] for c in ev.get("changes") or [ev["kind"]])


def review_line(kept, sub, ev, may_review):
    if may_review:
        return (f"The owner granted pr.review: if their words call for it, you may run `agent-dev start --repo "
                f"{kept['repo']} --continue {core.bound_pr(sub)} --review-only` once (nothing else; root refuses "
                "anything more). Never start a review for a push the owner didn't ask to have reviewed.")
    return "Don't start, continue or cancel dev jobs here: suggest it to the owner instead."


def prompt(kept, sub, ev, may_review, tag=None, job=None):
    """The event turn's prompt (lib/prompts/pr-subscription.md)."""
    tag = tag or secrets.token_hex(4)
    pr = sub.get("pr") or {}
    body = ""
    job_line = ""
    if ev["kind"] == "job":
        job_line = f"Job: {ev['job']} ({core.JOB_WORDS.get(ev.get('result'), 'ended')})\n"
        if job and ev.get("result") == "failed":
            body = f"Job {ev['job']} error:\n{str(job.get('error') or '-')[:core.ERROR_CHARS]}\n\n"
    body += str(ev.get("body") or "")[:core.BODY_CHARS]
    values = {"SUB": kept["id"], "NOTE": kept["note"], "REPO": kept["repo"], "PR": str(pr.get("number") or "?"),
              "EVENT": event_words(ev), "HEAD": ev.get("head") or "-", "AUTHOR": pr.get("author") or "-",
              "LINK": compare_link(sub, ev), "JOB": job_line, "PUSHES": core.pushes_text(ev.get("pushes")),
              "REVIEW": review_line(kept, sub, ev, may_review),
              "TITLE": untrusted(str(pr.get("title") or "-")[:core.TITLE_CHARS]), "BODY": untrusted(body or "-"),
              "TAG": tag}
    return re.sub(r"\{([A-Z]+)\}", lambda m: values.get(m.group(1), m.group(0)), core.PROMPT.read_text())


def take_event(sid, evid):
    """(record copy, event) with the event taken off the record (a crash after this loses it: accepted), or None."""
    with core.locked() as st:
        sub = st["subs"].get(sid)
        ev = next((e for e in (sub or {}).get("events") or [] if e.get("id") == evid), None)
        if not core.live(sub) or ev is None:
            return None
        sub["events"].remove(ev)
        return json.loads(json.dumps(sub)), ev


def pr_body(sub):
    """The PR's description from GitHub now (best effort, "" when it can't be read)."""
    number = core.bound_pr(sub)
    if not number:
        return ""
    try:
        return str(core.github(sub["repo"]).get_pr(number).get("body") or "")
    except Exception:  # noqa: BLE001
        return ""


def run(tb, notices, agents, msg, state, lock):
    """The worker runs one event turn (turn_core.handle): resume the subscribing conversation."""
    d = msg.get(core.KIND) if isinstance(msg.get(core.KIND), dict) else {}
    taken = take_event(str(d.get("sub") or ""), str(d.get("event") or ""))
    if not taken:
        return log(f"PR subscription event {d.get('event')}: gone; not run")
    sub, ev = taken
    trace_id, chat_id, owner = ev["trace_id"], msg["chat_id"], msg.get("user_id")
    kept, problem, refused = turn_record.verify_sub(sub["id"], trace_id=trace_id)
    if problem:
        core.trace("turn", "skipped", "unverified" if refused else "root_unavailable", trace_id, sub=sub["id"])
        if refused:
            core.end(sub["id"], "unverified", trace_id)
        return log(f"PR subscription {sub['id']}: root's copy unavailable: {problem}")
    origin = core.resumable(state, lock, chat_id, kept, agents)
    if not origin:
        core.trace("turn", "skipped", "not_resumable", trace_id, sub=sub["id"])
        return core.gone(notices, chat_id, sub, ev, owner)
    cid, dest, session, options, profile_id = origin
    job = None
    if ev["kind"] == "job":
        job = core.job_failures().load(ev["job"])
    else:
        ev = dict(ev, body=pr_body(sub))
    may_review = (ev["kind"] in core.REVIEW_EVENTS and core.bound_pr(sub) is not None
                  and "pr.review" in grants.grants_of(kept, grants.SUBSCRIPTION))
    text = prompt(kept, sub, ev, may_review, job=job)
    trace_turn = {"trace_id": trace_id, "entry": core.KIND, "task_id": task_id(sub["id"]), "attachments": 0}
    if may_review:
        trace_turn["sub_turn"] = f"{sub['id']}/{core.bound_pr(sub)}"  # root: this turn may use pr.review
    core.trace("turn", "ok", "started", trace_id, sub=sub["id"], event=ev["kind"], grant=may_review)
    new_session, reply, limit = tb.run_agent(dest.agent, session, text, chat_id, owner, account=dest.account,
                                             trace=trace_turn, task_kind=core.KIND, conv_id=cid, model=dest.alias,
                                             **options)

    def record(outcome=None, sent=None, conv_id=cid):
        unattended_turn.record_result(notices, chat_id, core.KIND, trace_turn, text, agent=dest.agent,
                                      profile_id=dest.ref.id, conv_id=conv_id, sent=sent, reply=reply, outcome=outcome)

    if limit is not None or trace_turn.get("outcome") == "error" or not new_session:
        record(trace_turn.get("outcome") if trace_turn.get("outcome") in ("aborted", "refused") else "error")
        core.trace("turn", "skipped", "resume_failed", trace_id, sub=sub["id"])
        return core.gone(notices, chat_id, sub, ev, owner)
    if tb.no_update(reply):
        record("no_update")
        core.trace("turn", "ok", "no_update", trace_id, sub=sub["id"])
    else:
        number = core.bound_pr(sub)
        label = f"📡 {f'#{number}' if number else 'PR'} · {event_words(ev)}"
        buttons = core.job_failures().retry_buttons(ev["job"]) if ev["kind"] == "job" and ev.get("result") == "failed" else None
        sent = unattended_turn.send(tb, notices, chat_id, label, None, dest.agent, reply, dest.account, buttons,
                                    owner, (core.KIND, sub["id"]), profile=dest.label, trace_id=trace_id)
        task = {"id": task_id(sub["id"]), "summary": label.removeprefix("📡 "), "icon": "📡",
                "run_profile_id": profile_id}
        parked = unattended_turn.park_resumed(tb, state, lock, chat_id, cid, sent, task, dest.agent, dest.account,
                                              new_session, text, reply)
        record(sent=sent, conv_id=parked or cid)
        core.trace("turn", "ok" if sent.ids else "error", "delivered" if sent.ids else "delivery_failed", trace_id,
              sub=sub["id"])
    if ev.get("last"):
        core.end(sub["id"], ev["kind"] if ev["kind"] in ("merged", "closed") else "no_pr", trace_id)


def revoke(body, notices):
    """Revoke on the FYI card: end the subscription. -> (outcome, reason) for the bridge's trace."""
    sid = str(body.get("token") or "")
    sub = core.snapshot().get(sid) if core.ID.fullmatch(sid) else None
    card = (sub or {}).get("card") or {}
    if not sub or str(card.get("message_id")) != str(body.get("message_id") or card.get("message_id")):
        return "refused", "unknown"
    if not core.live(sub):
        return "ok", "already_ended"
    core.end(sid, "revoked", body.get("trace_id"))
    return "ok", None
