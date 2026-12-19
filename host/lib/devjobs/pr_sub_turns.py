"""PR subscription delivery (lib/devjobs/pr_subscriptions.py is the store, the binding and the events): the FYI card,
one event turn at a time in the subscribing conversation, its prompt, and the owner's Revoke.

tick() (the bridge's main thread, after every SQS poll): a "new" subscription gets its FYI card ("📡 PR subscription
<id>", Revoke) in the chat root recorded for it, once root's copy reads back (`ra-turn verify sub`); only then is it
"active", and a card that can't go out ends it. An ended one's card gets its reason and loses Revoke. An active one
with a waiting event gets one "prsub" turn queued in root's chat (not while one of its turns is queued or running).
run() (a bridge worker, turn_core.handle): the event is taken off the record first (a crash after that loses it:
accepted), root's copy is read back again (the note, grant, chat and conversation come from it; a queued turn for
another chat is skipped), the PR is read from GitHub (its author, title, description and head now), and the
subscribing conversation is resumed with lib/prompts/pr-subscription.md as root's read-only "prsub" turn, recorded
with "SUB/PR/HEAD" when the event may use pr.review (a new head or ready for review that GitHub still shows on the PR
root knows, with the grant). A reply of exactly NO_UPDATE sends nothing; any other goes out labeled "📡 #N · <event>"
(a failed job's "🛠 Job <id> failed · 📡 #N", with Retry, as the wake bot checks it) and is indexed in that
conversation. Not resumable: pr_subscriptions.gone() (one notice, then it ends). A usage limit or a provider error:
pr_subscriptions.failed() (one notice; it stays). A merged or closed PR's event (or a --job binding's job that ended
without a PR) is the last: the subscription ends after it.
revoke() (bridge_buttons "revoke_pr_sub", owner only; the Lambda checked the card): ends it, root's copy too.
"""

import json
import pathlib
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
                  ("PR", f"#{core.bound_pr(sub)}" if core.bound_pr(sub) and "pr" not in kept["bind"] else None),
                  ("Grant", grants.describe(kept.get("grants") or [])), ("Note", kept["note"]),
                  "New commits, ready for review, merged or closed, and dev job results come back into this "
                  "conversation, which decides whether to act.", "Revoke ends it.")


def send_card(bridge, sub):
    """The FYI card, in the chat root recorded: only once it is out does the subscription count (else it ends)."""
    sid, trace_id = sub["id"], sub.get("trace_id")
    kept, problem, refused = turn_record.verify_sub(sid, trace_id=trace_id)
    if problem and not refused:
        return  # root couldn't be asked: try on the next tick
    chat = chat_of(bridge, kept) if kept else None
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
    if not ev.get("noted"):  # a job's event: the worker can't have root note it
        core.note(sub, ev, "matched")
        with core.locked() as st:
            record = st["subs"].get(sub["id"])
            for e in (record or {}).get("events") or []:
                if e["id"] == ev["id"]:
                    e["noted"] = True
    if ev["kind"] == "ended":  # a --job binding whose job ended without a PR
        drop_event(sub["id"], ev["id"])
        core.trace("turn", "skipped", ev.get("reason") or "ended", ev["trace_id"], sub=sub["id"])
        core.note(sub, ev, "skipped", ev.get("reason") or "no_pr")
        return core.end(sub["id"], ev.get("reason") or "no_pr", ev["trace_id"])
    chat = chat_of(bridge, kept)
    if not chat:
        drop_event(sub["id"], ev["id"])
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


def push_line(p):
    n = p.get("commits")
    who = f"job {p['job']}" if p.get("job") else "a push"
    what = f"{n} commit{'s' if n != 1 else ''}" if isinstance(n, int) else "commits"
    return f"- {who}: {what}, {(p.get('old') or '?')[:7]} -> {(p.get('new') or '?')[:7]}"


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
    return (f"Pushes since the last event ({total}, {(first or '?')[:7]} -> {(last or '?')[:7]}):\n"
            + "\n".join(lines) + "\n")


def compare_link(url, old, new):
    m = re.match(r"(https://github\.com/[^/]+/[^/]+)/pull/\d+$", url or "")
    if m and old and new and old != new and core.SHA.fullmatch(old) and core.SHA.fullmatch(new):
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
    """(facts, data) of an event, shared by the event turn and a subscribed job's decision turn: the owner's note,
    repo, PR, event, head, author, compare range and pushes (lib/prompts/pr-subscription-facts.md); the PR's title
    and description, and a failed job's error, as untrusted data (pr-subscription-data.md). pr: the PR as GitHub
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
    if ev["kind"] == "job":
        words = core.JOB_WORDS.get(ev.get("result"), "ended")
        if ev.get("result") == "decision" and not ev.get("decision_turn"):
            words += "; its decision card, with the choices, is in another conversation"
        job_line = f"Job: {ev['job']} ({words})\n"
        if job and ev.get("result") == "failed":
            body = f"Job {ev['job']} error:\n{str(job.get('error') or '-')[:ERROR_CHARS]}\n\n"
    body += str(pr.get("body") or "")[:BODY_CHARS]
    facts = fill(FACTS, {"SUB": kept["id"], "NOTE": kept["note"], "REPO": kept["repo"], "PR": str(number or "?"),
                         "EVENT": core.event_words(ev), "HEAD": head,
                         "AUTHOR": author if core.GITHUB_LOGIN.fullmatch(author) else "-",
                         "LINK": compare_link(url, first_old(ev), ev.get("head")), "JOB": job_line,
                         "PUSHES": pushes_text(ev.get("pushes"))})
    data = fill(DATA, {"TITLE": untrusted(str(pr.get("title") or rec.get("title") or "-")[:TITLE_CHARS]),
                       "BODY": untrusted(body or "-"), "TAG": tag})
    return facts, data


def decision_context(kept, sub, ev, pr=None):
    """What a subscribed job's decision turn reads before the decision prompt (job_failures.subscribed_decision)."""
    facts, data = context(kept, sub, ev, pr)
    return fill(DECISION, {"FACTS": facts, "DATA": data})


def review_line(kept, number, may_review):
    if may_review:
        return (f"The owner granted pr.review: if their words call for it, you may run `agent-dev start --repo "
                f"{kept['repo']} --continue {number} --review-only` once (nothing else; root refuses anything more). "
                "Never start a review for a push the owner didn't ask to have reviewed.")
    return "Don't start, continue or cancel dev jobs here: suggest it to the owner instead."


def prompt(kept, sub, ev, may_review, pr=None, job=None, tag=None):
    """The event turn's prompt (lib/prompts/pr-subscription.md, with context())."""
    facts, data = context(kept, sub, ev, pr, job, tag)
    number = (pr or {}).get("number") or core.bound_pr(sub)
    return fill(PROMPT, {"FACTS": facts, "DATA": data, "REVIEW": review_line(kept, number, may_review)})


def take_event(sid, evid):
    """(record copy, event) with the event taken off the record (a crash after this loses it: accepted), or None."""
    with core.locked() as st:
        sub = st["subs"].get(sid)
        ev = next((e for e in (sub or {}).get("events") or [] if e.get("id") == evid), None)
        if not core.live(sub) or ev is None:
            return None
        sub["events"].remove(ev)
        return json.loads(json.dumps(sub)), ev


def current_pr(sub, kept, trace_id):
    """(root's copy, the PR as GitHub shows it now or None): the PR root knows (pinned now when only the record had
    found it), else the record's. Best effort: GitHub down leaves None."""
    number = ra_signed.bound_pr(kept) or core.bound_pr(sub)
    if not number:
        return kept, None
    try:
        gh = core.github(sub["repo"])
        pr = gh.get_pr(number)
        facts = core.pr_facts(pr, gh.repo)
    except Exception as e:  # noqa: BLE001
        log(f"PR subscription {sub['id']}: PR #{number} not read: {e!r}")
        return kept, None
    if ra_signed.bound_pr(kept) is None and not core.agent_pr_problem(dict(facts, state="open")):
        kept = core.pinned(kept, facts, trace_id) or kept
    return kept, pr


def may_use_review(kept, ev, pr):
    """The event may use pr.review: a new head or ready for review, the grant held, and GitHub shows that head on
    the open PR root knows (and, for ready, not a draft)."""
    head = (pr or {}).get("head") or {}
    return bool(ev["kind"] in core.REVIEW_EVENTS and pr and "pr.review" in grants.grants_of(kept, grants.SUBSCRIPTION)
                and pr.get("number") == ra_signed.bound_pr(kept) and pr.get("state") == "open"
                and not pr.get("merged") and head.get("sha") == ev.get("head") and core.SHA.fullmatch(ev.get("head") or "")
                and (ev["kind"] != "ready" or not pr.get("draft")))


def label(ev, number):
    """A reply's first line: a failed job's as job_failures labels it (the wake bot's Retry check reads it)."""
    where = f"📡 {f'#{number}' if number else 'PR'}"
    if ev["kind"] == "job" and ev.get("result") == "failed":
        return f"🛠 Job {ev['job']} failed · {where}"
    return f"{where} · {core.event_words(ev)}"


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
    chat_id = str(kept["origin"]["chat_id"])
    if str(msg.get("chat_id")) != chat_id:  # queued for another chat than root's: nothing goes there
        core.trace("turn", "skipped", "chat_mismatch", trace_id, sub=sub["id"])
        return core.note(sub, ev, "skipped", "chat_mismatch")
    origin = core.resumable(state, lock, chat_id, kept, agents)
    if not origin:
        core.trace("turn", "skipped", "not_resumable", trace_id, sub=sub["id"])
        return core.gone(notices, chat_id, sub, ev)
    cid, dest, session, options, profile_id = origin
    kept, pr = current_pr(sub, kept, trace_id)
    job = core.job_failures().load(ev["job"]) if ev["kind"] == "job" else None
    may_review = may_use_review(kept, ev, pr)
    number = (pr or {}).get("number") or core.bound_pr(sub)
    text = prompt(kept, sub, ev, may_review, pr, job)
    trace_turn = {"trace_id": trace_id, "entry": core.KIND, "task_id": task_id(sub["id"]), "attachments": 0}
    if may_review:
        trace_turn["sub_turn"] = f"{sub['id']}/{number}/{ev['head']}"  # root: this turn may use pr.review
    core.trace("turn", "ok", "started", trace_id, sub=sub["id"], event=ev["kind"], grant=may_review)
    new_session, reply, limit = tb.run_agent(dest.agent, session, text, chat_id, owner, account=dest.account,
                                             trace=trace_turn, task_kind=core.KIND, conv_id=cid, model=dest.alias,
                                             **options)

    def record(outcome=None, sent=None, conv_id=cid):
        unattended_turn.record_result(notices, chat_id, core.KIND, trace_turn, text, agent=dest.agent,
                                      profile_id=dest.ref.id, conv_id=conv_id, sent=sent, reply=reply, outcome=outcome)

    if limit is not None or trace_turn.get("outcome") == "error" or not new_session:
        record(trace_turn.get("outcome") if trace_turn.get("outcome") in ("aborted", "refused") else "error")
        reason = "usage_limit" if limit is not None else "provider_error"
        core.trace("turn", "error", reason, trace_id, sub=sub["id"])
        core.failed(notices, kept, sub, ev, reason)
    elif (reply or "").strip() == core.NO_UPDATE:
        record("no_update")
        core.trace("turn", "ok", "no_update", trace_id, sub=sub["id"])
        core.note(sub, ev, "silent", "no_update")
    else:
        heading = label(ev, number)
        buttons = core.job_failures().retry_buttons(ev["job"]) if ev["kind"] == "job" and ev.get("result") == "failed" else None
        sent = unattended_turn.send(tb, notices, chat_id, heading, None, dest.agent, reply, dest.account, buttons,
                                    owner, (core.KIND, sub["id"]), profile=dest.label, trace_id=trace_id)
        task = {"id": task_id(sub["id"]), "summary": heading.removeprefix("📡 "), "icon": "📡",
                "run_profile_id": profile_id}
        parked = unattended_turn.park_resumed(tb, state, lock, chat_id, cid, sent, task, dest.agent, dest.account,
                                              new_session, text, reply)
        record(sent=sent, conv_id=parked or cid)
        core.trace("turn", "ok" if sent.ids else "error", "delivered" if sent.ids else "delivery_failed", trace_id,
                   sub=sub["id"])
        core.note(sub, ev, "delivered" if sent.ids else "failed", None if sent.ids else "delivery_failed")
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
    if not core.live(sub):
        return "ok", "already_ended"
    core.end(sid, "revoked", body.get("trace_id"))
    return "ok", None
