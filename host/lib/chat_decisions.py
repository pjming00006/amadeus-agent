"""The owner's decisions on the agent's requests reach the conversation that made the request.

When the owner taps Confirm/Cancel on a task, Cancel on a follow-up, Send/Discard on an email, Share/Discard,
Approve/Discard (calendar, ra-app), Create/Discard (repo), Sync/Ignore on a PR conflicts card, or a deploy
finishes (incl. a rollback), the conversation that asked must not go on from stale state.

Source: the owner's activity log (ra_common/activity.py, docs/ARCHITECTURE.md "Activity log"), which already
records every tap and its outcome. The agent's own request event carries where it came from: the root tools
add origin() from RA_CONV_ID / RA_CHAT_ID / RA_ACCOUNT (kept through sudo) to "proposed"; the Lambda adds
the same for agent-tasks create/followup (tasks.request_origin). A PR card's taps go to the conversation
that queued the PR's dev job (pr_sync.card_origins). A deploy has no agent request: the owner's /deploy, its
result and any rollback (one request: the commit's full SHA) go to the owner's chat's current conversation.

tick(bridge) (main thread, after every SQS poll): this host's half every LOCAL_EVERY s (local files), the
Lambda's half every REMOTE_EVERY s, only the REMOTE_SOURCES objects, from the last read on (OVERLAP back,
at most KEEP). Each decision becomes one context line in the conversation's pending lines
(chat_reactions.add_line: per-conversation cap, 7-day expiry, prepended to its next turn), e.g.

    [19:49 owner cancelled task t4b6a: 'One time: tonight 22:00 check the hotel reply']
    [19:55 owner approved email draft d1e2f3a4b5c6: 'to hotel@example.com: Late check-in' → sent]

A request's later events (approved, then sent) replace its pending line; an event is handled once (DONE
"seen", by its fields). No turn, no message, nothing woken: passive by default. The origin chat is used when
the bridge knows it (target(): it has a conversation there, a group too); an unknown chat means the owner's
private chat. An origin conversation that's gone (or unknown, e.g. a scheduled run's request) means the chat's
current one; no known chat at all: dropped quietly.

Opt-in active: a request recorded with "notify": true (`ra-repo request --notify-agent`,
`ra-app --notify-agent ...`) and a failed deploy or a rollback queue ONE turn (KIND) once the decision is
final (not just "approved": the result decides). The turn resumes the origin conversation with its
pending lines and lib/decision-wake.md (a chat that's gone by then: lib/chat_delivery.py sends the reply to the
owner's private chat). At most WAKE_PER_DAY in 24 h and one per conversation per
WAKE_GAP; when limited, or the conversation can't be resumed, the line just waits for the next turn. The
turn can't approve anything: approvals are only the owner's taps.

State (DONE, the agent user's): {"local", "remote": epoch read up to, "seen": {event: epoch},
"reqs": {key: request}, "wakes": [[epoch, conv_id]]}; a first run starts from now (no old backlog).
"""

import json
import pathlib
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone

import accounts  # same directory
import chat_reactions  # same directory
import conversations  # same directory
import host_config  # same directory
import idle_stop  # same directory
import tracing  # same directory
import unattended_turn  # same directory

_ROOTLIB = str(pathlib.Path(__file__).resolve().parent.parent / "rootlib")
if _ROOTLIB not in sys.path:
    sys.path.append(_ROOTLIB)
from ra_common import activity  # noqa: E402

DONE = pathlib.Path.home() / ".local/state/remote-agent/decisions.json"
PROMPT = pathlib.Path(__file__).resolve().parent / "decision-wake.md"
KIND = "decision"          # RA_TASK_KIND, trace entry, pending-message key
KEEP = 7 * 86400           # catch up at most this far back; requests and seen events kept as long
OVERLAP = 600              # re-read this much before the last read (late writes; "seen" dedupes)
LOCAL_EVERY, REMOTE_EVERY = 15, 300
REMOTE_SOURCES = ("task", "followup", "repo", "deploy", "job")  # the Lambda's own decisions (and deploy results)
DECIDED = ("approved", "confirmed", "discarded", "cancelled", "expired", "sent", "done", "failed", "started")
NOT_DECISIONS = ("deliver", "move_chat")  # a task's chat gone or moved (tasks.chat_gone_request): no line
FINAL = tuple(o for o in DECIDED if o not in ("approved", "started"))
WAKE_PER_DAY, WAKE_GAP = 6, 600
SUBJECT_CHARS = 80
NOUNS = {"email": "email draft", "drive": "Drive share", "calendar": "calendar change", "app": "app request",
         "repo": "repo request", "task": "task", "followup": "follow-up", "deploy": "deploy"}
KEY_NAME = re.compile(r"events/(\d{4})/(\d{2})/(\d{2})/(\d{6})-([a-z]+)-[^/]*\.json")
log = host_config.log


def epoch(ts):
    return int(datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def load(now, path=None):
    """The decision state; a missing or unreadable file starts from now."""
    try:
        st = json.loads((path or DONE).read_text())
        if not isinstance(st, dict):
            raise ValueError
    except (OSError, ValueError):
        st = {"local": now, "remote": now}
    for k, empty in (("seen", {}), ("reqs", {}), ("wakes", [])):
        if not isinstance(st.get(k), type(empty)):
            st[k] = empty
    return st


def save(st, now, path=None):
    """Write the state, without anything older than KEEP."""
    st["seen"] = {k: v for k, v in st["seen"].items() if now - (v or 0) <= KEEP + OVERLAP}
    st["reqs"] = {k: v for k, v in st["reqs"].items() if isinstance(v, dict) and now - (v.get("at") or 0) <= KEEP}
    st["wakes"] = [w for w in st["wakes"] if isinstance(w, list) and now - (w[0] or 0) <= 86400]
    host_config.write_json(path or DONE, st)


# --- Reading the log -----------------------------------------------------------------------------------

def since_of(st, which, now):
    return datetime.fromtimestamp(max(int(st.get(which) or now) - OVERLAP, now - KEEP), timezone.utc)


def wanted_key(since):
    """read_remote's filter: a source we act on, written at or after since (by the object's name)."""
    floor = since.strftime("%Y%m%d%H%M%S")

    def keep(key):
        m = KEY_NAME.fullmatch(key)
        return bool(m) and m[5] in REMOTE_SOURCES and "".join(m.groups()[:4]) >= floor
    return keep


def s3_client():
    return host_config.aws_client("s3")


def read_events(bridge, st, now, local=True, remote=False):
    """New events of either half, oldest first (problems only logged)."""
    problems, events = [], []
    if local:
        events += activity.read_local(since_of(st, "local", now), problems=problems)
        st["local"] = now
    bucket = getattr(bridge, "activity_bucket", None)
    if remote and bucket:
        since = since_of(st, "remote", now)
        events += activity.read_remote(s3_client(), bucket, since, problems, keep=wanted_key(since))
        st["remote"] = now
    for p in problems:
        log(f"decisions: {p}")
    return sorted(events, key=lambda ev: ev["ts"])


# --- Events -> requests ----------------------------------------------------------------------------------

def origin_of(details):
    o = {k: str(details[k]) for k in ("conv", "chat", "account") if details.get(k)}
    return o if o.get("conv") or o.get("chat") else None


def card_origins(card, pr=None):
    """The conversations behind a PR conflicts card (lib/pr_sync.py, imported lazily: dev_jobs is heavy)."""
    try:
        import pr_sync  # same directory
        return pr_sync.card_origins(card, pr)
    except Exception as e:  # noqa: BLE001
        log(f"decisions: PR card {card}: {e!r}")
        return []


def reason_of(ev):
    d = ev["details"]
    why = d.get("reason") or d.get("stage") or d.get("error")
    return conversations.excerpt(why, 60) if why and ev["outcome"] in ("failed", "refused") else None


def ingest(st, ev):
    """Note one event. -> [(request key, request, wake?)] for each line to (re)attach, usually none."""
    eid = "|".join(str(ev.get(k)) for k in ("ts", "source", "action", "request_id", "outcome", "actor"))
    if eid in st["seen"]:
        return []
    at = epoch(ev["ts"])
    st["seen"][eid] = at
    src, rid, act, d = ev["source"], ev["request_id"], ev["action"], ev["details"]
    if ev["actor"] == "agent":
        o = origin_of(d) if rid and ev["outcome"] in ("proposed", "started") else None
        if o:
            st["reqs"][f"{src}:{rid}"] = dict(o, notify=d.get("notify") is True, subject=ev["subject"], at=at,
                                             source=src, rid=rid, parts=[])
        return []
    if ev["outcome"] not in DECIDED or act in NOT_DECISIONS:
        return []
    if src == "job":  # a PR conflicts card: Sync (started) or Ignore (discarded), for each job's conversation
        if act not in ("sync", "ignore") or not rid:
            return []
        pr = d.get("pr") if str(d.get("pr") or "").isdigit() else None
        reqs = []
        for o in card_origins(rid, int(pr) if pr else None):
            key = f"job:{rid}:{o.get('conv') or o.get('chat')}"
            reqs.append((key, st["reqs"].setdefault(key, dict(o, notify=False, subject="", at=at, source=src,
                                                              rid=rid, prs=o.get("prs"), parts=[]))))
    elif src == "deploy":
        # The owner's /deploy (Lambda), the build's result and the host's rollback share the commit's full SHA
        # as request id, so they fold into one line: "owner started deploy abc1234 → done".
        if act not in ("result", "rollback") and not (act == "deploy" and ev["actor"] == "owner"):
            return []
        key = f"deploy:{rid or act + ':' + ev['ts']}"
        reqs = [(key, st["reqs"].setdefault(key, {"notify": False, "subject": ev["subject"], "at": at,
                                                  "source": src, "rid": rid, "action": act, "parts": []}))]
    else:
        key = f"{src}:{rid}"
        reqs = [(key, st["reqs"][key])] if rid and key in st["reqs"] else []
    out = []
    for key, req in reqs:
        part = [ev["actor"], ev["outcome"], reason_of(ev), act]
        if any(p[:2] == part[:2] for p in req["parts"]):
            continue
        req["parts"].append(part)
        req["subject"] = req.get("subject") or ev["subject"]
        req["last"] = at
        alarm = src == "deploy" and act != "deploy" and (ev["outcome"] == "failed" or act == "rollback")
        wake = not req.get("woken") and ev["outcome"] in FINAL and (req.get("notify") or alarm)
        if wake:
            req["woken"] = True
        out.append((key, req, wake))
    return out


# Brackets become parentheses and quotes go: an agent-written subject can't close the line's quote or bracket
# and forge a "[... owner approved ...]" line of its own.
UNQUOTABLE = str.maketrans({"[": "(", "]": ")", "'": None, '"': None, "`": None, "\u2018": None, "\u2019": None,
                            "\u201c": None, "\u201d": None, "\u00ab": None, "\u00bb": None})


def plain(text, limit=SUBJECT_CHARS):
    """Text the agent may have written (a subject, a result's detail) made safe inside a context line: one line
    (newlines and other control or invisible characters become spaces), no brackets or quotes, cut to limit."""
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c for c in str(text or ""))
    return conversations.excerpt(text.translate(UNQUOTABLE), limit)


def line_of(req, tz=None, now=None):
    """The request's context line: "[19:55 owner approved email draft d1e2: 'to x@y: Hi' → sent]". Everything
    from the log that the agent could have written goes through plain()."""
    src, rid, parts = req.get("source"), plain(req.get("rid"), 64), req.get("parts") or []
    when = chat_reactions.when(req.get("last") or req.get("at"), tz, now)
    owner = next((p for p in parts if p[0] == "owner"), None)
    rest = [p for p in parts if p is not owner]
    results = ", ".join((plain(p[1], 40) or "") + (f" ({plain(p[2])})" if p[2] else "") for p in rest)
    if src == "job":
        prs = ", ".join(f"#{plain(n, 10)}" for n in req.get("prs") or [])
        what = (f"owner tapped Sync on the PR conflicts card{' for ' + prs if prs else ''}: a sync job is queued"
                if owner and owner[3] == "sync" else
                f"owner tapped Ignore on the PR conflicts card{' for ' + prs if prs else ''}: no sync job")
        return f"[{when} {what}]"
    if src == "deploy":
        ident = f"deploy {rid[:7]}" if rid else f"deploy {req.get('action') or ''}".strip()
    else:
        ident = f"{NOUNS.get(src, src)} {rid}"
    head = f"owner {plain(owner[1], 40)} {ident}" if owner else ident
    subject = plain(req.get("subject"))
    if src == "deploy" and rid and (subject or "").startswith(rid[:7]):
        subject = None  # "abc1234 now": the ident says it
    return f"[{when} {head}" + (f": '{subject}'" if subject else "") + (f" → {results}" if results else "") + "]"


# --- The bridge ----------------------------------------------------------------------------------------

def known(bridge, key):
    """The chat's state when the bridge knows it: it has a conversation, so an allowlisted user talked there
    (handle() ignores everyone else) or a task delivered there. Else None."""
    chat = bridge.state.get(str(key)) if key else None
    return chat if isinstance(chat, dict) and chat.get("conv_id") else None


def target(bridge, req):
    """(chat key, conversation id) for a request's line, or None (no such chat: dropped). Caller holds the
    lock. The request's chat when the bridge knows it (a private chat or a group, known()); an unknown chat:
    the owner's private chat. An unknown or gone conversation: the chat's current one."""
    key = str(req.get("chat") or "")
    chat = known(bridge, key)
    if chat is None:
        key = str(bridge.owner)
        chat = known(bridge, key)
    if chat is None:
        return None
    conv = req.get("conv")
    if not conv or (conv != chat.get("conv_id") and conv not in (chat.get("convs") or {})):
        conv = chat["conv_id"]
    return key, conv


def start(bridge, cfg):
    """At bridge start: where the Lambda's half is, then read both halves at once."""
    bridge.activity_bucket = (cfg or {}).get("activity_bucket")
    tick(bridge, force_remote=True)


def tick(bridge, now=None, force_remote=False):
    """Read new decisions and attach them (Bridge.run, after each SQS poll; at start with force_remote).
    bridge.owner None: off. Never raises."""
    if not bridge.owner:
        return
    try:
        _tick(bridge, int(now or time.time()), force_remote)
    except Exception as e:  # noqa: BLE001
        log(f"decisions: {e!r}")


def _tick(bridge, now, force_remote):
    last = bridge.__dict__.setdefault("decisions_read", {"local": 0, "remote": 0})
    local = now - last["local"] >= LOCAL_EVERY
    remote = force_remote or now - last["remote"] >= REMOTE_EVERY
    if not (local or remote):
        return
    st = load(now)
    events = read_events(bridge, st, now, local or remote, remote)
    last["local"] = now
    if remote:
        last["remote"] = now
    apply(bridge, st, events, now)
    save(st, now)


def apply(bridge, st, events, now):
    """Attach each event's line to its conversation; queue the turns asked for."""
    wakes = []
    for ev in events:
        for key, req, wake in ingest(st, ev):
            with bridge.lock:
                where = target(bridge, req)
                if not where:
                    log(f"decisions: {key}: no chat for it, dropped")
                    continue
                chat_reactions.add_line(bridge.state[where[0]], where[1], f"{KIND}:{key}",
                                        line_of(req, bridge.tb.TIMEZONE, now), now)
                bridge.tb.save_state(bridge.state)
            log(f"decisions: {key} {req['parts'][-1][1]}: kept for conversation {where[1]}")
            if wake:
                wakes.append((where, key))
    for where, key in wakes:
        queue_wake(bridge, st, where, key, now)


def queue_wake(bridge, st, where, key, now):
    """One turn in the conversation, within the limits (else its line just waits). -> queued?"""
    chat_key, conv = where
    recent = [w for w in st["wakes"] if now - w[0] < 86400]
    if len(recent) >= WAKE_PER_DAY or any(w[1] == conv and now - w[0] < WAKE_GAP for w in recent):
        log(f"decisions: {key}: wake limit reached, the line waits for conversation {conv}'s next turn")
        return False
    st["wakes"] = recent + [[now, conv]]
    seen_activity = bridge.activity()  # outside the lock: runs provider.sh
    with bridge.cond:
        bridge.pending[f"{KIND}:{key}:{now}"] = {"handle": None, "sent": now * 1000,
                                                 "body": {"chat_id": chat_key, "user_id": bridge.owner,
                                                          KIND: {"conv_id": conv, "key": key}}}
        bridge.mark(idle_stop.on_task_queued(bridge.marker, task_id(conv), seen_activity, now))
        bridge.cond.notify()
    log(f"decisions: {key}: turn queued in conversation {conv}")
    return True


def task_id(conv):
    return f"{KIND}-{conv}"


def task_of(body):
    """{"id"} of a queued decision turn's body for the idle marker, or {}."""
    d = body.get(KIND)
    return {"id": task_id(d.get("conv_id"))} if isinstance(d, dict) else {}


def run(tb, tg, agents, msg, state, lock):
    """The worker runs one decision turn (telegram_bridge.handle): resume the conversation with its pending
    lines. Not resumable (gone, no session, agent unavailable): the lines stay for its next turn."""
    d = msg.get(KIND) if isinstance(msg.get(KIND), dict) else {}
    chat_id, cid, key = msg["chat_id"], d.get("conv_id"), str(msg["chat_id"])
    with lock:
        chat = state.get(key) or {}
        conv = conversations.get(chat, cid) if cid else None
        if not conv or not conv.get("session") or conv.get("agent") not in agents:
            return log(f"decisions: conversation {cid} can't be resumed; its lines wait for its next turn")
        agent, account, session = conv["agent"], conv.get("account") or accounts.DEFAULT, conv["session"]
        lines = chat_reactions.take(chat, cid, tb.TIMEZONE)
        if not lines:
            return log(f"decisions: conversation {cid} already got its lines")
        tb.save_state(state)
    text = chat_reactions.with_lines(PROMPT.read_text().strip(), lines)
    trace = {"trace_id": tracing.new_trace_id(), "entry": KIND, "task_id": task_id(cid), "attachments": 0}
    new_session, reply, limit = tb.run_agent(agent, session, text, chat_id, msg.get("user_id"), account=account,
                                             trace=trace, task_kind=KIND, conv_id=cid)
    if limit is not None or trace.get("outcome") == "error" or not new_session:
        with lock:  # put the lines back for the conversation's next turn
            for i, ln in enumerate(lines):
                chat_reactions.add_line(state.setdefault(key, {}), cid, f"{KIND}:again:{i}:{ln[:40]}", ln)
            tb.save_state(state)
        return log(f"decisions: turn in conversation {cid} didn't run ({'usage limit' if limit else 'error'})")
    if tb.no_update(reply):
        return log(f"decisions: conversation {cid}: {tb.NO_UPDATE}, nothing sent")
    sent = unattended_turn.send(tb, tg, chat_id, "🔔 After your decision", None, agent, reply, account,
                                owner=msg.get("user_id"), what=(KIND, cid))
    unattended_turn.park_resumed(tb, state, lock, key, cid, sent, {"id": task_id(cid), "summary": "After your decision",
                                                                   "icon": "🔔"}, agent, account, new_session, text, reply)
