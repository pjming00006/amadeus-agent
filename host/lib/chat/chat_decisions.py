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

How they arrive, three ways into the same ingest() (its "seen" dedupe means each event is one line, whichever
way came first):
- push (receive): the wake-bot Lambda also queues every REMOTE_SOURCES event it records (activity.py push())
  on the chat queue as {"activity_event": ev}, the path reactions use; the bridge's main thread takes it at
  once. Never wakes the host: while it's off the event waits in the queue. An owner decision whose request the
  bridge doesn't know yet (its proposal not read) forces a read of the Lambda's half first.
- poll (tick, main thread, after every SQS poll): this host's half every LOCAL_EVERY s (local files), the
  Lambda's half every REMOTE_EVERY s, only the REMOTE_SOURCES objects, from the last read on (OVERLAP back,
  at most KEEP). The deployer's deploy result is written to S3 by CodeBuild, so it isn't pushed.
- catch_up (a chat turn's worker, before it takes its conversation's lines): a read of both halves when the
  Lambda's half is older than FRESH s, waiting at most FRESH_WAIT s for it.
Reads and pushes share one lock (_lock), so the state file is never written by two threads at once.
Taps only the Lambda sees (peer taps, non-owner /mailchat and failed or refused Stop requests) make no
line: the bridge writes one trace event per event (tap_trace), from the push or from the log read (the
Lambda's half is read for these sources too), whichever comes first ("traced" in the state dedupes).

Each decision becomes one context line in the conversation's pending lines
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
pending lines and lib/prompts/decision-wake.md (a chat that's gone by then: lib/chat/chat_delivery.py sends the reply to the
owner's private chat). At most WAKE_PER_DAY in 24 h and one per conversation per
WAKE_GAP; when limited, or the conversation can't be resumed, the line just waits for the next turn. The
turn can't approve anything: approvals are only the owner's taps.

State (DONE, the agent user's): {"local", "remote": epoch read up to, "seen": {event: epoch},
"reqs": {key: request}, "pending_moves": {key: {event id: decision}}, "wakes": [[epoch, conv_id]],
"elsewhere": [digest items]}; a first run starts from now
(no old backlog). Every new event read here also goes to lib/chat/chat_elsewhere.py's note() for the
"[Feed since …]" line other conversations get.
"""

import json
import pathlib
import re
import sys
import threading
import time
import unicodedata
from collections import deque
from datetime import datetime, timezone

import named_profiles
from chat import chat_delivery, chat_elsewhere, chat_kind, chat_selection
from chat import chat_reactions, owner_notice, turn_channel
from chat.notice_format import notice
from chat import conversations
import host_config  # same directory
import idle_stop  # same directory
from tracing import tracing
from chat import unattended_turn

_ROOTLIB = str(pathlib.Path(__file__).resolve().parent.parent.parent / "rootlib")
if _ROOTLIB not in sys.path:
    sys.path.append(_ROOTLIB)
from ra_common import activity, activity_event, loop_events, user_settings  # noqa: E402

DONE = pathlib.Path.home() / ".local/state/remote-agent/decisions.json"
PROMPT = pathlib.Path(__file__).resolve().parent.parent / "prompts/decision-wake.md"
KIND = "decision"          # RA_TASK_KIND, trace entry, pending-message key
KEEP = 7 * 86400           # catch up at most this far back; requests and seen events kept as long
OVERLAP = 600              # re-read this much before the last read (late writes; "seen" dedupes)
LOCAL_EVERY, REMOTE_EVERY = 15, 300
FRESH, FRESH_WAIT = 30, 5  # catch_up: read first when the Lambda's half is older than FRESH s; wait at most FRESH_WAIT
PUSH_KEY = "activity_event"  # the Lambda's pushed event on the chat queue (wake-bot activity.py push())
REMOTE_SOURCES = ("task", "followup", "repo", "deploy", "job")  # the Lambda's own decisions (and deploy results)
# Taps and refusals only the Lambda sees:
# traced once by the bridge (tap_trace), from the push or from the log read, whichever comes first ("traced").
TRACED_SOURCES = ("peer", "chat")
DECIDED = ("approved", "confirmed", "discarded", "cancelled", "expired", "sent", "done", "failed", "started")
NOT_DECISIONS = ("deliver", "move_chat", "fire", "dispatch", "wake", "notify", "cancel_intent")
FINAL = tuple(o for o in DECIDED if o not in ("approved", "started"))
WAKE_PER_DAY, WAKE_GAP = 6, 600
SUBJECT_CHARS = 80
NOUNS = {"email": "email draft", "drive": "Drive share", "calendar": "calendar change", "app": "app request",
         "repo": "repo request", "task": "task", "followup": "follow-up", "deploy": "deploy"}
KEY_NAME = re.compile(r"events/(\d{4})/(\d{2})/(\d{2})/(\d{6})-([a-z]+)-[^/]*\.json")
log = host_config.log
_lock = threading.Lock()  # one reader/writer of DONE at a time: main thread (tick, receive) and workers (catch_up)
_bridge = []  # the running Bridge (start()), for catch_up from a worker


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
    for k, empty in (("seen", {}), ("reqs", {}), ("wakes", []), ("traced", {}), ("pending_moves", {})):
        if not isinstance(st.get(k), type(empty)):
            st[k] = empty
    return st


def save(st, now, path=None):
    """Write the state, without anything older than KEEP."""
    st["seen"] = {k: v for k, v in st["seen"].items() if now - (v or 0) <= KEEP + OVERLAP}
    st["traced"] = {k: v for k, v in st["traced"].items() if type(v) is int and now - v <= KEEP + OVERLAP}
    st["reqs"] = {k: v for k, v in st["reqs"].items() if isinstance(v, dict) and now - (v.get("at") or 0) <= KEEP}
    for key, decisions in list(st["pending_moves"].items()):
        recent = {eid: ev for eid, ev in decisions.items() if now - epoch(ev["ts"]) <= KEEP}
        if recent:
            st["pending_moves"][key] = recent
        else:
            del st["pending_moves"][key]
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
        return bool(m) and m[5] in REMOTE_SOURCES + TRACED_SOURCES and "".join(m.groups()[:4]) >= floor
    return keep


def s3_client():
    return host_config.aws_client("s3")


def task_cancelled(kind, task_id, since):
    """Check for a durable cancellation intent or a legacy cancellation. None means unavailable."""
    if not _bridge:
        return False
    bucket = _bridge[0].activity_bucket
    if not bucket:
        return None
    floor = since.strftime("%H%M%S")
    suffix = re.compile(rf"\d{{6}}-{kind}-(?:cancel-intent|cancelled)-{re.escape(task_id)}-[0-9a-f]{{8}}\.json")
    try:
        pages = s3_client().get_paginator("list_objects_v2")
        for day in activity.days(since):
            prefix = f"events/{day:%Y/%m/%d}/"
            start = prefix + floor if day == since.date() else prefix
            for page in pages.paginate(Bucket=bucket, Prefix=prefix, StartAfter=start):
                if any(suffix.fullmatch(obj["Key"].removeprefix(prefix)) for obj in page.get("Contents", ())):
                    return True
    except Exception:  # noqa: BLE001 (S3 permissions, network, invalid response)
        return None
    return False


def read_events(bridge, st, now, local=True, remote=False):
    """New events from either half of the log (problems only logged)."""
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
    return events


# --- Events -> requests ----------------------------------------------------------------------------------

def origin_of(details):
    o = {k: str(details[k]) for k in ("conv", "chat", "account") if details.get(k)}
    return o if o.get("conv") or o.get("chat") else None


def card_origins(card, pr=None):
    """The conversations behind a PR conflicts card (lib/devjobs/pr_sync.py, imported lazily: dev_jobs is heavy)."""
    try:
        from devjobs import pr_sync
        return pr_sync.card_origins(card, pr)
    except Exception as e:  # noqa: BLE001
        log(f"decisions: PR card {card}: {e!r}")
        return []


def reason_of(ev):
    d = ev["details"]
    why = d.get("reason") or d.get("stage") or d.get("error")
    return conversations.excerpt(why, 60) if why and ev["outcome"] in ("failed", "refused") else None


def event_id(ev):
    fields = [str(ev.get(k)) for k in ("ts", "source", "action", "request_id", "outcome", "actor")]
    if ev["source"] == "chat" and ev["action"] == "stop_reply":
        fields.append(str(ev["details"].get("trace_id")))
    if card_id := ev["details"].get("card_id"):
        fields.append(str(card_id))
    if loop := loop_events.event_key(ev):  # two Subscription events in one second
        fields.append(loop)
    return "|".join(fields)


def move_card(ev):
    card_id = ev["details"].get("card_id")
    if ev["action"] == "move" and isinstance(card_id, str) and re.fullmatch(r"-?[0-9]{1,20}:[0-9]{1,20}", card_id):
        return card_id
    return None


def request_key(ev):
    key = f"{ev['source']}:{ev['request_id']}"
    card_id = move_card(ev)
    return f"{key}:{card_id}" if card_id else key


def origin_trace(st, ev):
    details = ev["details"]
    req = st["reqs"].get(request_key(ev), {})
    return (tracing.valid_trace_id(details.get("origin_trace_id"))
            or tracing.valid_trace_id(req.get("origin_trace_id"))
            or (tracing.valid_trace_id(details.get("trace_id")) if ev["actor"] == "agent" else None))


def origin_for(st, ev):
    """Where an event's request came from: the agent's own event says so; the owner's tap takes its request's
    origin (st["reqs"]). -> {"conv", "chat"} or None."""
    if ev["actor"] == "agent":
        return origin_of(ev["details"])
    req = st["reqs"].get(request_key(ev)) if ev["request_id"] else None
    return origin_of(req) if isinstance(req, dict) else None


def ingest(st, ev):
    """Note one event. -> [(request key, request, wake?)] for each line to (re)attach, usually none."""
    eid = event_id(ev)
    if eid in st["seen"]:
        return []
    at = epoch(ev["ts"])
    st["seen"][eid] = at
    src, rid, act, d = ev["source"], ev["request_id"], ev["action"], ev["details"]
    if ev["actor"] == "agent":
        o = origin_of(d) if rid and ev["outcome"] in ("proposed", "started") else None
        trace_id = tracing.valid_trace_id(d.get("trace_id"))
        if rid and ev["outcome"] in ("proposed", "started") and (o or trace_id):
            st["reqs"][request_key(ev)] = dict(o or {}, notify=d.get("notify") is True, subject=ev["subject"], at=at,
                                              source=src, rid=rid, parts=[], origin_trace_id=trace_id)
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
        key = request_key(ev)
        req = st["reqs"].get(key)
        reqs = [(key, req)] if rid and req and (req.get("conv") or req.get("chat")) else []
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
    _bridge[:] = [bridge]
    tick(bridge, force_remote=True)


def tick(bridge, now=None, force_remote=False):
    """Read new decisions and attach them (Bridge.run, after each SQS poll; at start with force_remote).
    bridge.owner None: off. Never raises."""
    if not bridge.owner:
        return
    try:
        with _lock:  # a test's fixed clock is also its "noted"; else _tick stamps it after the read
            _tick(bridge, int(now or time.time()), force_remote, None if now is None else float(now))
    except Exception as e:  # noqa: BLE001
        log(f"decisions: {e!r}")


def catch_up(state=None, bridge=None, now=None, wait=None):
    """A chat turn is about to take its lines (worker thread): when the Lambda's half was read more than FRESH s
    ago, read both halves first (a tap a moment ago may not be in yet), waiting at most FRESH_WAIT s: a slow S3
    never holds the turn up for long (the read goes on in the background). -> "fresh", "read", "timeout" or
    "off". state: the turn's chat state (only the bridge holding it is read for). Never raises."""
    bridge = bridge or (_bridge[0] if _bridge else None)
    if not bridge or not getattr(bridge, "owner", None) or (state is not None and bridge.state is not state):
        return "off"
    given, now = now, int(now or time.time())  # tick gets the caller's clock: None stamps "noted" after its read
    last = bridge.__dict__.get("decisions_read") or {}
    if now - (last.get("remote") or 0) < FRESH:
        return "fresh"
    reader = threading.Thread(target=tick, args=(bridge, given), kwargs={"force_remote": True}, daemon=True)
    reader.start()
    reader.join(FRESH_WAIT if wait is None else wait)
    outcome = "timeout" if reader.is_alive() else "read"
    tracing.write_action("bridge", "decision.catch_up", "error" if outcome == "timeout" else "ok",
                         "timeout" if outcome == "timeout" else None, tracing.new_trace_id())
    if outcome == "timeout":
        log(f"decisions: catch-up read still running after {FRESH_WAIT if wait is None else wait} s; the turn goes on")
    return outcome


def tap_kind(ev):
    """Taps handled entirely by the Lambda. Queued Stop requests get their trace at dispatch."""
    if ev["source"] == "peer" and ev["details"].get("tap") is True:
        return "peer"
    if ev["source"] == "chat" and ev["action"] == "mailchat" and ev["outcome"] == "refused":
        return "mailchat"
    if ev["source"] == "chat" and ev["action"] == "stop_reply" and ev["outcome"] in ("refused", "failed"):
        return "stop_reply"
    return None


def tap_trace(st, ev, trace=None):
    """The bridge's trace event for a tap_kind() event, once per event (st["traced"] by event_id): the push and
    the log read both call this. -> written now?"""
    kind, eid = tap_kind(ev), event_id(ev)
    if kind is None or eid in st["traced"]:
        return False
    st["traced"][eid] = epoch(ev["ts"])
    trace = trace or tracing.new_trace_id()
    if kind == "peer":
        action = ev["action"] if ev["action"] in ("process", "hold", "ignore") else "unknown"
        outcome = {"refused": "refused", "failed": "error"}.get(ev["outcome"], "ok")
        tracing.write_action("bridge", "peer.tap", outcome, None, trace, button=action,
                             request_id=ev["request_id"])
    elif kind == "stop_reply":
        reason = ev["details"].get("reason")
        if reason not in ("not_allowed", "wrong_card", "not_setup", "queue_failed"):
            reason = "unknown"
        tracing.write_action("bridge", "bridge.stop_reply", "error" if ev["outcome"] == "failed" else "refused",
                             reason, tracing.valid_trace_id(ev["details"].get("trace_id")) or trace)
    else:
        tracing.write_action("bridge", "mailchat.command", "refused", "not_owner", trace)
    return True


def traced_taps(st, events):
    """Trace the taps among events read from the log (tap_trace); -> the rest, for apply()."""
    rest = []
    for ev in events:
        if tap_kind(ev):
            tap_trace(st, ev)
        else:
            rest.append(ev)
    return rest


def receive(bridge, body, now=None):
    """Main thread: one event the Lambda pushed (body[PUSH_KEY]; the SQS message is already deleted) -> the same
    line the poll would make, at once. A malformed event or a source we don't read is dropped; an owner's
    decision on a request the bridge hasn't seen yet forces a read of the Lambda's half (its proposal is there).
    -> lines attached (count). Never raises."""
    trace = tracing.new_trace_id()
    ev = activity_event.check(body.get(PUSH_KEY))
    if ev and tap_kind(ev):
        now = int(now or time.time())
        try:
            with _lock:
                st = load(now)
                if tap_trace(st, ev, trace):
                    save(st, now)
        except Exception as e:  # noqa: BLE001
            log(f"decisions: pushed tap: {e!r}")
        return 0
    if not bridge.owner or not ev or ev["source"] not in REMOTE_SOURCES:
        tracing.write_action("bridge", "decision.push", "refused", "off" if not bridge.owner else "bad_event", trace)
        return log("decisions: pushed event dropped (malformed, or not one we read)") or 0
    clock = None if now is None else float(now)  # the Feed's "noted": stamped after any log read below
    now = int(now or time.time())
    meta = {"source": ev["source"], "request_id": ev["request_id"],
            "decision_trace_id": tracing.valid_trace_id(ev["details"].get("trace_id"))}
    if card_id := move_card(ev):
        meta["card_id"] = card_id
    try:
        with _lock:
            st = load(now)
            if (ev["actor"] != "agent" and ev["source"] not in ("job", "deploy") and ev["request_id"]
                    and ev["outcome"] in DECIDED and ev["action"] not in NOT_DECISIONS
                    and request_key(ev) not in st["reqs"]):
                events = read_events(bridge, st, now, local=True, remote=True)  # its proposal, from the log
                bridge.__dict__.setdefault("decisions_read", {"local": 0, "remote": 0}).update(local=now, remote=now)
            else:
                events = []
            noted = time.time() if clock is None else clock  # later than any turn's read that missed these
            kept = apply(bridge, st, traced_taps(st, events) + [dict(ev, push_trace_id=trace)], now, noted)
            meta["origin_trace_id"] = origin_trace(st, ev)
            save(st, now)
    except Exception as e:  # noqa: BLE001
        tracing.write_action("bridge", "decision.push", "error", "apply_failed", trace, **meta)
        log(f"decisions: pushed event: {e!r}")
        return 0
    tracing.write_action("bridge", "decision.push", "ok", None, trace, lines=kept, **meta)
    return kept


def _tick(bridge, now, force_remote, noted=None):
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
    # The Feed's "noted", stamped after the read (the S3 one can take seconds): a turn whose for_turn() ran
    # during the read set its watermark earlier, so these items stay newer than it and show in its next turn.
    apply(bridge, st, traced_taps(st, events), now, time.time() if noted is None else noted)
    save(st, now)


def apply(bridge, st, events, now, noted=None):
    """Attach each event's line to its conversation; queue the turns asked for. -> lines attached (count).
    noted: when the bridge saw them, for the Feed (a float, like chat_elsewhere's watermark; default now)."""
    wakes, kept = [], 0
    pending_moves = st.setdefault("pending_moves", {})
    # S3 keys have a random suffix. Same-second proposals must precede their taps.
    waiting = deque(sorted(events, key=lambda ev: (ev["ts"], ev["outcome"] != "proposed")))
    while waiting:
        ev = waiting.popleft()
        eid, card_id, req_key = event_id(ev), move_card(ev), request_key(ev)
        new, shown = eid not in st["seen"], []
        if (new and card_id and ev["request_id"] and ev["actor"] != "agent"
                and ev["outcome"] in DECIDED and req_key not in st["reqs"]):
            # A later read or push may bring the proposal after this tap leaves the read overlap.
            pending = pending_moves.setdefault(req_key, {})
            first = pending.setdefault(eid, ev)
            if "push_trace_id" in ev and "push_trace_id" not in first:
                pending[eid] = ev
            continue
        if new and req_key in pending_moves:
            deferred = pending_moves[req_key].pop(eid, {})
            push_trace = tracing.valid_trace_id(deferred.get("push_trace_id"))
            if push_trace and (origin := origin_trace(st, ev)):
                tracing.write_action("bridge", "decision.reconcile", "ok", None, push_trace,
                                     source=ev["source"], request_id=ev["request_id"], card_id=card_id,
                                     origin_trace_id=origin)
        for key, req, wake in ingest(st, ev):
            line = line_of(req, bridge.tb.timezone_name(), now)
            with bridge.lock:
                where = target(bridge, req)
                if not where:
                    log(f"decisions: {key}: no chat for it, dropped")
                    continue
                chat_reactions.add_line(bridge.state[where[0]], where[1], f"{KIND}:{key}",
                                        line, now)
                bridge.tb.save_state(bridge.state)
            kept += 1
            shown.append(where[1])
            log(f"decisions: {key} {req['parts'][-1][1]}: kept for conversation {where[1]}")
            if wake:
                wakes.append((where, key))
        if new:  # the other conversations' digest (lib/chat/chat_elsewhere.py): never raises
            chat_elsewhere.note(st, ev, origin_for(st, ev), shown, epoch(ev["ts"]), now if noted is None else noted)
        if card_id and ev["outcome"] == "proposed" and req_key in st["reqs"]:
            decisions = pending_moves.get(req_key, {})
            waiting.extendleft(reversed(sorted(decisions.values(), key=lambda ev: ev["ts"])))
    for where, key in wakes:
        queue_wake(bridge, st, where, key, now)
    if events:
        from chat import overview  # the pinned overview: a task, repo or approval may have changed
        overview.poke(bridge, events)
    return kept


@turn_channel.poll_thread()  # Also called under the decisions lock at startup and on catch-up threads.
def queue_wake(bridge, st, where, key, now):
    """One turn in the conversation, within the limits (else its line just waits). -> queued?"""
    chat_key, conv = where
    recent = [w for w in st["wakes"] if now - w[0] < 86400]
    limit = host_config.operational_limit("decision_wakes", 0)
    gap = max((when + WAKE_GAP for when, cid in recent if cid == conv and now - when < WAKE_GAP), default=None)
    if len(recent) >= limit or gap:
        log(f"decisions: {key}: wake limit reached, the line waits for conversation {conv}'s next turn")
        trace_id = st["reqs"].get(key, {}).get("origin_trace_id")
        tracing.write_action("bridge", "decision.wake", "refused", "limit_reached", trace_id)
        if now - st.get("wake_notice_at", 0) >= 86400:
            day_reset = user_settings.rolling_reset([w[0] for w in recent], limit)
            reset = max((t for t in (day_reset, gap) if t is not None), default=None) if limit else None
            text = notice("⏳ Decision wake paused", ("Limit", f"{limit} per rolling 24 h and one per conversation every 10 min"),
                          ("Resets", user_settings.local_reset(reset, host_config.zone(bridge.tb.timezone_name()))),
                          "The decision will be included in the conversation’s next turn.")
            if bridge.notices.send_text(owner_notice.Private(bridge.owner), text, trace_id=trace_id).may_have_arrived:
                st["wake_notice_at"] = now
        return False
    asked = str(st["reqs"][key].get("chat") or "")
    fallback = (chat_delivery.Fallback(asked, "check_failed")
                if chat_kind.is_group(asked) and chat_key == str(bridge.owner) else None)
    st["wakes"] = recent + [[now, conv]]
    seen_activity = bridge.activity()  # outside the lock: runs provider.sh
    with bridge.cond:
        bridge.enqueue(f"{KIND}:{key}:{now}", {"handle": None, "sent": now * 1000,
                                               "body": {"chat_id": chat_key, "user_id": bridge.owner,
                                                        "delivery_fallback": fallback,
                                                        KIND: {"conv_id": conv, "key": key,
                                                               "origin_trace_id": st["reqs"][key].get("origin_trace_id")}}})
        bridge.mark(idle_stop.on_task_queued(bridge.marker, task_id(conv), seen_activity, now))
    log(f"decisions: {key}: turn queued in conversation {conv}")
    return True


def task_id(conv):
    return f"{KIND}-{conv}"


def task_of(body):
    """{"id"} of a queued decision turn's body for the idle marker, or {}."""
    d = body.get(KIND)
    return {"id": task_id(d.get("conv_id"))} if isinstance(d, dict) else {}


def run(tb, notices, agents, msg, state, lock):
    """The worker runs one decision turn (turn_core.handle): resume the conversation with its pending
    lines. Not resumable (gone, no session, agent unavailable): the lines stay for its next turn."""
    d = msg.get(KIND) if isinstance(msg.get(KIND), dict) else {}
    chat_id, cid, key = msg["chat_id"], d.get("conv_id"), str(msg["chat_id"])
    tz_name = tb.timezone_name()
    with lock:
        chat = state.get(key) or {}
        conv = conversations.get(chat, cid) if cid else None
        dest = chat_selection.current(conv) if conv else None
        if not dest or not conv.get("session") or conv.get("gateway_work") or dest.agent not in agents:
            return log(f"decisions: conversation {cid} can't be resumed; its lines wait for its next turn")
        agent, account, model, session = dest.agent, dest.account, dest.alias, conv["session"]
        try:
            options = named_profiles.launch_options(conv.get("profile_id"), agent)
        except ValueError:
            return log(f"decisions: conversation {cid}'s profile is unavailable; its lines wait")
        lines = chat_reactions.take(chat, cid, tz_name)
        if not lines:
            return log(f"decisions: conversation {cid} already got its lines")
        tb.save_state(state)
    text = chat_reactions.with_lines(PROMPT.read_text().strip(), lines)
    trace = {"trace_id": tracing.new_trace_id(), "entry": KIND, "task_id": task_id(cid), "attachments": 0,
             "origin_trace_id": tracing.valid_trace_id(d.get("origin_trace_id"))}
    new_session, reply, limit = tb.run_agent(agent, session, text, chat_id, msg.get("user_id"), account=account,
                                             trace=trace, task_kind=KIND, conv_id=cid, model=model, **options)

    def record(outcome=None, sent=None, conv_id=cid):
        unattended_turn.record_result(notices, chat_id, KIND, trace, text, agent=agent, profile_id=dest.ref.id,
                                      conv_id=conv_id, sent=sent, reply=reply, outcome=outcome)

    if limit is not None or trace.get("outcome") == "error" or not new_session:
        with lock:  # put the lines back for the conversation's next turn
            for i, ln in enumerate(lines):
                chat_reactions.add_line(state.setdefault(key, {}), cid, f"{KIND}:again:{i}:{ln[:40]}", ln)
            tb.save_state(state)
        record(trace.get("outcome") if trace.get("outcome") in ("aborted", "refused") else "error")
        return log(f"decisions: turn in conversation {cid} didn't run ({'usage limit' if limit else 'error'})")
    if tb.no_update(reply):
        record("no_update")
        return log(f"decisions: conversation {cid}: {tb.NO_UPDATE}, nothing sent")
    sent = unattended_turn.send(tb, notices, chat_id, "🔔 After your decision", None, agent, reply, account,
                                owner=msg.get("user_id"), what=(KIND, cid), profile=dest.label, trace_id=trace["trace_id"],
                                fallback=msg.get("delivery_fallback"))
    task = {"id": task_id(cid), "summary": "After your decision", "icon": "🔔", "run_profile_id": conv.get("profile_id")}
    parked = unattended_turn.park_resumed(tb, state, lock, key, cid, sent, task, agent, account, new_session, text, reply)
    record(sent=sent, conv_id=parked or cid)
