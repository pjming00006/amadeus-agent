"""Proactive agent turns for forwarded email with an owner's note, or the owner's own email to the bot (the
chat bridge's side), and ra-mail's heads-ups about refused mail.

`ra-mail archive` (root, systemd remote-agent-mail-archive.timer) archives each new verified email into
~/mail/archive/ and, when one or more of them carry an owner's note (kind "forward": the text above the
forward; kind "direct": the owner's own email, their text above any quoted reply; kind "bcc": the owner's
email to someone else with the bot Bcc'd, only their "Bot:" lines), writes ONE spool file per run into
SPOOL (root:agent 0750, files 0640: the agent can read them but not write one, so it can't forge an
"owner's note"). The bridge checks SPOOL after every SQS poll (tick) and runs each new file as one agent
turn in the owner's chat (the first allowlisted Telegram user) through lib/chat/unattended_turn.py, like a
job routing (lib/job_routes.py), fresh
conversation, labeled reply, usage-limit fallback (none for a routed turn),
the task idle clock (lib/idle_stop.py: not owner activity). Unlike a task: no failure emails and not in
the weekly task report (trace entries "mail" and "peer_mail").

Spool file: {"v": 1, "id": "<time>-<hex>", "created": epoch,
             "forwards": [{"id", "received", "note", "path", "kind"}]}
Heads-up file <time>-<hex>.notice.json: {"v": 1, "id", "created", "notice": "refused", "email": Gmail id,
             "received": epoch or null, "reason": fixed text}: a message claiming to be from the owner was
             refused (ra-mail: at most 3 a day, each id once). Sent as a notice to the owner, never a turn.
Limits (ra-mail): one file per archive run (all noted forwards of that run in one turn), at most
TURNS_PER_DAY a day, each forward at most once. Here: a file is run at most once (DONE, recorded when the
worker takes it, before the turn: a crash mid-turn doesn't replay it), files older than MAX_AGE are
skipped, at most MAX_FORWARDS forwards go into one prompt.
"""

import datetime
import json
import pathlib
import re
import secrets
import threading
import time
from typing import TYPE_CHECKING

import accounts  # same directory
import host_config  # same directory
import idle_stop  # same directory
import job_routes  # same directory
from chat import chat_selection
import named_profiles
import route_dispatch
from tracing import tracing
from chat import chat_delivery, chat_kind, conversations, dev_chat, unattended_turn
from chat.chat_reply import model_refusal
from devjobs.job_failures import untrusted
from peer_keyboard import PEER_BUTTONS, RESUME_BUTTONS
from chat.notice_format import Detailed, notice

if TYPE_CHECKING:
    from chat.telegram_notices import TelegramNotices

SPOOL = pathlib.Path("/srv/agent/mail-turns")
CHAT = pathlib.Path.home() / ".local/state/remote-agent/mail-chat.json"
DONE = pathlib.Path.home() / ".local/state/remote-agent/mail-turns.json"
PROMPT = pathlib.Path(__file__).resolve().parent.parent / "prompts/mail-turn.md"
NAME = re.compile(r"([0-9]{1,12})-[0-9a-f]{8}(?:[0-9a-f]{4}\.peer)?\.json")
CARD_NAME = re.compile(r"([0-9]{1,12})-[0-9a-f]{12}\.card\.json")
REQUEST = re.compile(r"[0-9a-f]{12}")
RULE_NAME = re.compile(r"[a-z][a-z0-9-]{0,23}")
PEER_PROMPT = PROMPT.with_name("peer-mail-turn.md")
RESUME_PROMPT = PROMPT.with_name("peer-mail-resume.md")
CONV_ID = re.compile(r"[0-9a-f]{8}")
CHAT_ID = re.compile(r"-?[0-9]{1,20}")
ACCOUNT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_EMAIL = 20000  # characters of a resumed reply's email.md put into the prompt (the rest: read the file)
NOTICE_NAME = re.compile(r"([0-9]{1,12})-[0-9a-f]{8}\.notice\.json")
MSG_ID = re.compile(r"[0-9A-Za-z]{1,64}")
MAX_AGE = 3 * 86400       # an older file (the bridge was down that long) is skipped, not run
MAX_FORWARDS = 10
MAX_NOTE = 2000
MAX_FILE = 64 * 1024
DONE_KEEP = 30 * 86400
LABEL = "📨 Forwarded email"
PEER_LABEL = "📨 Correspondent email"
RESUME_LABEL = "📨 Correspondent reply"
DIRECT_LABEL = "📨 Email from you"
log = host_config.log


def group():
    try:
        value = str(json.loads(CHAT.read_text())["chat_id"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return chat_kind.saved_group_id(value)


def private_group(notices: "TelegramNotices", chat, owner):
    return notices.groups.private_group_failure(chat, owner) is None


def route(notices: "TelegramNotices", chat, owner):
    if not chat or str(chat) == str(owner):
        return owner, None
    reason = notices.groups.private_group_failure(chat, owner)
    return (owner, chat_delivery.Fallback(str(chat), reason)) if reason else (chat, None)


def target(notices, owner):
    return route(notices, group(), owner)


# /mailchat here|off run on their own threads (here waits on Telegram's membership checks), so the routing
# change is ordered: each command takes a generation under ROUTING_LOCK, a here commits only if no later
# command started meanwhile, and a command older (by the Lambda's (date, update id)) than the newest one
# seen is refused as superseded.
ROUTING_LOCK = threading.Lock()
_routing = {"gen": 0, "order": None}


def _start_change(order):
    """-> this command's generation, or None when a newer /mailchat change was already seen."""
    with ROUTING_LOCK:
        if order is not None and _routing["order"] is not None and tuple(order) <= _routing["order"]:
            return None
        _routing["gen"] += 1
        if order is not None:
            _routing["order"] = tuple(order)
        return _routing["gen"]


def _superseded(trace_id, what):
    tracing.write_action("bridge", what, "refused", "superseded", trace_id=trace_id)
    return notice("❌ Mail chat not changed", "A newer /mailchat command came first. Send this one again.")


def command(notices, owner, chat, text, order=None):
    words = text.lower().split()[1:] or ["status"]
    trace_id = tracing.new_trace_id()
    if words == ["here"]:
        gen = _start_change(order)
        if gen is None:
            return _superseded(trace_id, "mailchat.set")
        if not chat_kind.is_group(chat) or not private_group(notices, chat, owner):
            tracing.write_action("bridge", "mailchat.set", "refused", "not_private_group", trace_id=trace_id)
            return notice("❌ Mail chat not set", "Use /mailchat here in a group with just you and the bot.")
        with ROUTING_LOCK:
            if _routing["gen"] != gen:
                return _superseded(trace_id, "mailchat.set")
            host_config.write_json(CHAT, {"chat_id": str(chat)})
        tracing.write_action("bridge", "mailchat.set", "ok", None, trace_id=trace_id)
        return notice("✅ Mail chat set", "Mail cards, notices, turns and their replies come here.")
    if words == ["off"]:
        if _start_change(order) is None:
            return _superseded(trace_id, "mailchat.off")
        with ROUTING_LOCK:
            CHAT.unlink(missing_ok=True)
        tracing.write_action("bridge", "mailchat.off", "ok", None, trace_id=trace_id)
        return notice("✅ Mail chat off", "Mail goes to your private chat.")
    if words == ["status"]:
        tracing.write_action("bridge", "mailchat.status", "ok", None, trace_id=trace_id)
        return notice("📨 Mail chat", ("Chat", group() or "Private chat"))
    tracing.write_action("bridge", "mailchat.command", "refused", "bad_option", trace_id=trace_id)
    return notice("❓ Unknown /mailchat option", "Use /mailchat here, /mailchat off or /mailchat status.")


def load_done(path=None):
    try:
        v = json.loads(pathlib.Path(path or DONE).read_text())
    except (OSError, ValueError):
        return {}
    return {k: t for k, t in v.items() if isinstance(k, str) and type(t) is int} if isinstance(v, dict) else {}


def mark_done(name, now=None, path=None):
    now = int(now or time.time())
    done = {k: t for k, t in load_done(path).items() if t > now - DONE_KEEP}
    done[name] = now
    host_config.write_json(path or DONE, done)


def parse(text):
    """The spool file's batch, cleaned, or None when it isn't one."""
    try:
        v = json.loads(text)
    except ValueError:
        return None
    if isinstance(v, dict) and v.get("v") == 1 and isinstance(v.get("peer"), dict):
        peer = v["peer"]
        if (REQUEST.fullmatch(str(peer.get("request"))) and MSG_ID.fullmatch(str(peer.get("id")))
                and RULE_NAME.fullmatch(str(peer.get("name")))
                and isinstance(peer.get("path"), str) and pathlib.Path(peer["path"]).is_absolute()):
            if "resume" in peer:
                resume, fallback = clean_resume(peer.get("resume")), clean_card(peer.get("fallback"))
                if not resume or not fallback or not REQUEST.fullmatch(str(resume.get("draft"))):
                    return None
                peer = dict(peer, resume=resume, fallback=fallback)
            return {"id": peer["request"], "peer": peer}
        return None
    if not isinstance(v, dict) or v.get("v") != 1 or not isinstance(v.get("forwards"), list):
        return None
    forwards = []
    for f in v["forwards"][:MAX_FORWARDS]:
        if not isinstance(f, dict) or not MSG_ID.fullmatch(str(f.get("id"))):
            continue
        note = str(f.get("note") or "").strip()[:MAX_NOTE]
        if note:
            forwards.append({"id": f["id"], "note": note, "received": str(f.get("received") or "")[:40],
                             "path": str(f.get("path") or "")[:300],
                             "kind": f["kind"] if f.get("kind") in ("direct", "bcc") else "forward"})
    return {"id": str(v.get("id") or "")[:40], "forwards": forwards} if forwards else None


def clean_resume(r):
    """A card's or turn's "resume" ({"chat", "conv", "account", "agent"} (+ "draft")), well-formed, or None."""
    if not isinstance(r, dict) or not (CHAT_ID.fullmatch(str(r.get("chat"))) and CONV_ID.fullmatch(str(r.get("conv")))
                                       and ACCOUNT.fullmatch(str(r.get("account")))):
        return None
    out = {k: str(r[k]) for k in ("chat", "conv", "account") if k in r}
    if ACCOUNT.fullmatch(str(r.get("agent"))):
        out["agent"] = str(r["agent"])
    if REQUEST.fullmatch(str(r.get("draft"))):
        out["draft"] = str(r["draft"])
    return out


def clean_card(card):
    """ra-mail's card ({"id", "hash", "text"}, optional "resume" and "fallback"), or None."""
    try:
        valid = (REQUEST.fullmatch(card["id"]) and re.fullmatch(r"[0-9a-f]{32}", card["hash"])
                 and isinstance(card["text"], str))
    except (KeyError, TypeError):
        valid = False
    if not valid:
        return None
    out = {"id": card["id"], "hash": card["hash"], "text": card["text"]}
    if card.get("resume") is not None:
        resume = clean_resume(card["resume"])
        if not resume or not isinstance(card.get("fallback"), str):
            return None
        out.update(resume=resume, fallback=card["fallback"])
    return out


def card_buttons(card, letters):
    return [(label, f"peer:{verb}:{card['id']}:{card['hash']}") for row in letters for verb, label in row]


def resume_problem(notices: "TelegramNotices", state, lock, owner, resume, agents):
    """None when the conversation a matched reply would go back to can take it now, else a fixed reason code:
    its chat must be the owner's private chat or a group the owner is still in, and the conversation must still
    be there with a session on the same agent and account. -> (reason, conversation)."""
    chat = str(resume.get("chat"))
    if not chat_kind.is_group(chat):
        if chat != str(owner):
            return "not_owner_chat", None
    elif dev_chat.owner_in(notices.groups, chat, owner, follow_migration=False, cached=False) is not True:
        return "owner_not_in_chat", None
    if state is None or lock is None:
        return "no_state", None
    with lock:
        conv = conversations.get(state.get(chat) or {}, resume["conv"])
        conv = dict(conv) if conv else None
    if not conv:
        return "conversation_gone", None
    if not conv.get("session"):
        return "no_session", None
    agent, account = chat_selection.chat_agent(conv), chat_selection.resume_account(conv) or accounts.default()
    if agent not in agents or (resume.get("agent") and agent != resume["agent"]):
        return "agent_changed", None
    if account != resume.get("account"):
        return "account_changed", None
    return None, conv


REASONS = {"not_owner_chat": "that chat isn't your private chat", "owner_not_in_chat": "you're not in that group",
           "no_state": "the chat state isn't available", "conversation_gone": "that conversation is gone",
           "no_session": "that conversation has no session to resume", "agent_changed": "its profile is unavailable",
           "account_changed": "its profile login changed", "not_run": "the turn couldn't run there"}


def send_fallback(notices, owner, card, reason, what, trace_id=None, at="dispatch", *, detail=None):
    """The original conversation can't take a matched reply: say so in the mail chat and show ra-mail's fallback
    card (New Conversation, Later, Ignore; nothing from that conversation). -> sent?"""
    tracing.write_action("bridge", "peer.fallback", "refused", reason, trace_id=trace_id, at=at)
    chat, fallback = target(notices, owner)
    chat_delivery.send(notices, chat, notice("⚠️ Original conversation unavailable", ("Request", card["id"]),
                                        ("Reason", detail or REASONS.get(reason, reason)),
                                        "Tap New Conversation to handle it fresh."),
                       owner, what, check_migration=private_group, fallback=fallback, trace_id=trace_id)
    return bool(chat_delivery.send(notices, chat, Detailed.restore(card["text"]), owner, what, exact=True, check_migration=private_group, title=False,
                                   fallback=fallback, trace_id=trace_id, buttons=card_buttons(card, PEER_BUTTONS)).ids)


def spooled(pattern, now, spool, done_path):
    """[(name, text)] of spool files matching pattern, not done, not older than MAX_AGE; oldest first."""
    try:
        names = sorted(p.name for p in pathlib.Path(spool or SPOOL).iterdir())
    except OSError:
        return []
    done, out = load_done(done_path), []
    for name in names:
        m = pattern.fullmatch(name)
        if not m or name in done or int(m.group(1)) < now - (7 * 86400 if pattern is CARD_NAME else MAX_AGE):
            continue
        try:
            out.append((name, (pathlib.Path(spool or SPOOL) / name).read_text(encoding="utf-8")[:MAX_FILE]))
        except (OSError, UnicodeDecodeError):
            continue
    return out


def notice_text(text, tz="UTC"):
    """The owner's heads-up for a refused message (a heads-up spool file), or None when it isn't one."""
    try:
        v = json.loads(text)
    except ValueError:
        return None
    if not isinstance(v, dict) or v.get("v") != 1:
        return None
    kind = v.get("notice")
    when = None
    if type(v.get("received")) is int:
        dt = datetime.datetime.fromtimestamp(v["received"], host_config.zone(tz))
        when = f"{dt:%a %b} {dt.day} {dt:%H:%M %Z}"
    if kind == "quota" and type(v.get("limit")) is int:
        title = {"automatic_mail": "Automatic mail paused", "mail_refusals": "Mail alerts paused"}.get(v.get("scope"))
        if title:
            from ra_common import user_settings
            reset = v.get("reset")
            return notice(f"⏳ {title}", ("Limit", f"{v['limit']} per rolling 24 h"),
                          ("Resets", user_settings.local_reset(reset, host_config.zone(tz))
                           if type(reset) in (int, float) else None))
    if kind == "archived":
        return f"📥 Archived: {v.get('subject') or '(no subject)'}"
    if kind == "dropped":
        sender = v.get("sender") or "unknown sender"
        reason = {"not_in_rules": "sender not in rules", "peer_off": "correspondent off",
                  "rule_drop": "receive rule drops mail", "too_large": "size limit",
                  "scope": "freshness or signed header check failed", "replay": "email already received",
                  "unreadable": "couldn't be read"}.get(v.get("code"), "signature failed")
        return f"❌ Dropped · {when or 'time unavailable'} · {reason} · {sender} (unverified)"
    if kind == "more_dropped" and type(v.get("count")) is int:
        return f"❌ +{v['count']} more dropped today"
    if kind == "budget":
        return notice("⏳ Mail budget reached", ("From", v.get("name")), "Archived and waiting for an inbox slot.")
    if kind == "loop":
        return notice("⏳ Mail thread paused", ("Thread", v.get("thread")), f"Send /peer resume {v.get('thread')}.")
    if kind != "refused" or not MSG_ID.fullmatch(str(v.get("email"))):
        return None
    return notice("❌ Email refused", "A message claiming to be from you was refused. Nothing in it was read.",
                  ("Reason", " ".join(str(v.get("reason") or "not verified").split())[:100]),
                  ("Email", v["email"]), ("Received", when),
                  "It may be spoofed. If you sent it, ask the agent to run `sudo ra-mail refused`.")


def send_notices(bridge, now):
    """A lost acknowledgement must not post another copy on the next tick."""
    def finish(name, sent):
        if sent.may_have_arrived:
            mark_done(name, now)
        if sent.may_have_arrived and not sent.complete:
            tracing.write_action("bridge", "mailchat.notice", "error", "delivery_unconfirmed",
                                 tracing.current_trace_id() or tracing.new_trace_id())

    notices = spooled(NOTICE_NAME, now, None, None)
    cards = spooled(CARD_NAME, now, None, None)
    if not notices and not cards:
        return
    owner = bridge.owner
    tz = host_config.owner_tz_name() if notices else None
    for name, text in notices:
        body = notice_text(text, tz)
        if body and json.loads(text).get("group_only") and not group():
            body = None
        if not body:
            mark_done(name, now)
        else:
            if json.loads(text).get("notice") == "quota":
                chat, fallback = owner, None
            else:
                chat, fallback = target(bridge.notices, owner)
            sent = chat_delivery.send(bridge.notices, chat, body, owner, ("mail", name.split(".", 1)[0]),
                                      check_migration=private_group, fallback=fallback)
            finish(name, sent)
    for name, text in cards:
        try:
            card = clean_card(json.loads(text)["card"])
        except (ValueError, KeyError, TypeError):
            card = None
        if not card:
            mark_done(name, now)
            continue
        chat, fallback = target(bridge.notices, owner)
        preview, letters = card["text"], PEER_BUTTONS
        if card.get("resume"):
            why, _conv = resume_problem(bridge.notices, getattr(bridge, "state", None), getattr(bridge, "lock", None),
                                        owner, card["resume"], bridge.tb.chat_agents() if hasattr(bridge, "tb") else ())
            if why:  # shown without Resume: the owner picks New Conversation explicitly
                tracing.write_action("bridge", "peer.fallback", "refused", why, at="card")
                preview = card["fallback"]
            else:
                letters = RESUME_BUTTONS
        sent = chat_delivery.send(bridge.notices, chat, Detailed.restore(preview), owner, ("mail", card["id"]), exact=True,
                                  check_migration=private_group, fallback=fallback, title=False, buttons=card_buttons(card, letters))
        finish(name, sent)


def waiting(now=None, spool=None, done_path=None):
    """[(name, batch)] of spool files not run yet, oldest first."""
    now = int(now or time.time())
    out = []
    for name, text in spooled(NAME, now, spool, done_path):
        batch = parse(text)
        if batch:
            out.append((name, batch))
        else:
            log(f"mail turn {name}: not a valid spool file, skipped")
            mark_done(name, now, done_path)
    return out


def quote(text):
    return "\n".join("  > " + line for line in text.splitlines() or [""])


def prompt(batch):
    """The agent's prompt (lib/prompts/mail-turn.md filled in)."""
    if batch.get("peer"):
        peer = batch["peer"]
        if peer.get("resume"):
            return resume_prompt(peer)
        return PEER_PROMPT.read_text().replace("{PATH}", peer["path"]).replace("{NAME}", peer["name"])
    fw = batch["forwards"]
    kinds = {"direct": "the owner's own email to the bot", "forward": "forwarded",
             "bcc": "the owner's email to someone else, the bot Bcc'd; the note is their \"Bot:\" lines"}
    items = "\n\n".join(f"- Email {f['id']} ({kinds[f['kind']]}"
                        + (f", received {f['received']}" if f["received"] else "")
                        + f"), archived at {f['path']}\n  Owner's note:\n{quote(f['note'])}" for f in fw)
    n = len(fw)
    return (PROMPT.read_text().replace("{COUNT}", f"{n} email{'s' * (n != 1)}")
            .replace("{THEM}", "them" if n != 1 else "it").replace("{FORWARDS}", items))


def resume_prompt(peer, tag=None, now=None):
    """The resumed conversation's prompt (lib/prompts/peer-mail-resume.md): the owner's tap as its own line, the
    reply's archived text in an untrusted-data block with a fresh tag."""
    tag = tag or secrets.token_hex(4)
    try:
        text = (pathlib.Path(peer["path"]) / "email.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = "(the archived email couldn't be read)"
    if len(text) > MAX_EMAIL:
        text = text[:MAX_EMAIL] + f"\n[... cut: read {peer['path']}/email.md for the rest]"
    tapped = peer.get("tapped") if type(peer.get("tapped")) is int else None  # ra-mail: the tap's time
    when = datetime.datetime.fromtimestamp(int(now or tapped or time.time()), datetime.timezone.utc)
    values = {"NAME": peer["name"], "DRAFT": peer["resume"]["draft"], "PATH": peer["path"],
              "REQUEST": peer["request"], "TAP": f"{when:%Y-%m-%d %H:%M} UTC", "TAG": tag, "EMAIL": untrusted(text)}
    return re.sub(r"\{([A-Z]+)\}", lambda m: values.get(m.group(1), m.group(0)), RESUME_PROMPT.read_text())


def task(batch):
    """The task-like dict the bridge's conversation index and trace use."""
    if batch.get("peer"):
        return {"id": f"mail-{batch['id']}", "icon": "📨",
                "summary": "Correspondent reply" if batch["peer"].get("resume") else "Correspondent email"}
    n = len(batch["forwards"])
    return {"id": f"mail-{batch['id']}", "icon": "📨",
            "summary": ("Email from you" if label(batch) == DIRECT_LABEL else "Forwarded email") + (f" ×{n}" if n > 1 else "")}


def label(batch):
    """The turn's title: "📨 Email from you" when every email in it is the owner's own, else forwarded."""
    if batch.get("peer"):
        return RESUME_LABEL if batch["peer"].get("resume") else PEER_LABEL
    return DIRECT_LABEL if all(f["kind"] in ("direct", "bcc") for f in batch["forwards"]) else LABEL


# --- In the bridge ------------------------------------------------------------------------------

def tick(bridge, now=None):
    """Queue the spooled turns not queued yet (Bridge.run, after each SQS poll). The idle marker gets a
    task, like a scheduled run. bridge.owner None (no allowlisted user): off."""
    if not bridge.owner:
        return
    now = int(now or time.time())
    send_notices(bridge, now)
    for name, batch in waiting(now):
        mid = f"mail:{name}"
        with bridge.cond:
            if mid in bridge.pending or mid in bridge.done:
                continue
        resume = (batch.get("peer") or {}).get("resume")
        # A matched reply runs in its conversation's own chat, i.e. that chat's turn queue (run() checks it again).
        chat, fallback = (resume["chat"], None) if resume else target(bridge.notices, bridge.owner)
        activity = bridge.activity()  # outside the lock: runs provider.sh
        with bridge.cond:
            bridge.enqueue(mid, {"handle": None, "sent": now * 1000, "mail_name": name,
                                 "body": {"chat_id": chat, "user_id": bridge.owner, "mail": batch,
                                          "delivery_fallback": fallback}})
            bridge.mark(idle_stop.on_task_queued(bridge.marker, task(batch)["id"], activity, now))
        log(f"forwarded-email turn {name} queued ({len(batch.get('forwards') or [batch])} email(s))")


def taken(item):
    """The worker took a pending item: a spooled one is recorded as done before it runs."""
    if item.get("mail_name"):
        try:
            mark_done(item["mail_name"])
        except OSError as e:
            log(f"couldn't record forwarded-email turn {item['mail_name']} as done: {e!r}")


class Run:
    """unattended_turn's bookkeeping for a forwarded-email turn: a "❌ Not run" notice, no emails."""

    def __init__(self, batch, owner=None, fallback=None):
        self.owner, self.delivery_fallback = owner, fallback
        self.what = ("mail", f"mail-{batch.get('id') or 'turn'}")
        self.emails = ("Email", ", ".join(f["id"] for f in batch.get("forwards", [batch.get("peer")])))
        self.fallback_note = None

    def reply_route(self, notices, chat):
        if self.owner and not self.delivery_fallback:
            return route(notices, chat, self.owner)
        return chat, self.delivery_fallback

    def not_run(self, notices, chat_id, label, reason, *extra, trace=None):
        chat, fallback = self.reply_route(notices, chat_id)
        chat_delivery.send(notices, chat, notice(label, "❌ Not run", ("Reason", reason), self.emails, *extra,
                                "The emails are archived in ~/mail/archive/: ask about them in chat."),
                           self.owner, self.what, check_migration=private_group, fallback=fallback,
                           trace_id=(trace or {}).get("trace_id"))

    check_migration = staticmethod(private_group)

    def use_fallback(self, agent, account, trace):
        return dict(trace, fallback=True)

    def finished(self, trace):
        pass


def resume(tb, notices, agents, msg, state, lock):
    """A matched reply, on the owner's Resume Conversation tap: checked again here (resume_problem), then one
    turn in that conversation on its own session, agent and account (a peer_mail turn: root records it with
    that conversation, ra-email proposes only). Anything that stops it: the fallback notice and card in the
    mail chat, nothing from the conversation in them."""
    peer = msg["mail"]["peer"]
    r, owner, rid = peer["resume"], msg.get("user_id"), peer["request"]
    what = ("mail", rid)
    trace = {"trace_id": tracing.new_trace_id(), "entry": "peer_mail", "task_id": f"mail-{msg['mail']['id']}",
             "attachments": 0}
    why, conv = resume_problem(notices, state, lock, owner, r, agents)
    if why:
        log(f"correspondent reply {rid}: conversation {r['conv']} can't take it ({why}); fallback card")
        return send_fallback(notices, owner, peer["fallback"], why, what, trace["trace_id"])
    dest = chat_selection.current(conv)
    if dest is None or conv.get("gateway_work"):
        return send_fallback(notices, owner, peer["fallback"], "not_run", what, trace["trace_id"])
    agent, account, session, chat_id = dest.agent, dest.account, conv["session"], r["chat"]
    try:
        options = named_profiles.launch_options(conv.get("profile_id"), agent)
    except ValueError:
        return send_fallback(notices, owner, peer["fallback"], "not_run", what, trace["trace_id"])
    text = prompt(msg["mail"])
    new_session, reply, limit = tb.run_agent(agent, session, text, chat_id, owner, account=account, trace=trace,
                                             task_kind="peer_mail", conv_id=r["conv"], model=dest.alias, **options)

    def record(outcome=None, sent=None, conv_id=r["conv"]):
        unattended_turn.record_result(notices, chat_id, "mail", trace, text, agent=agent, profile_id=dest.ref.id,
                                      conv_id=conv_id, sent=sent, reply=reply, outcome=outcome)

    if trace.get("reason") == "model_refused" and dest.alias:
        record("refused")
        return send_fallback(notices, owner, peer["fallback"], "model_refused", what, trace["trace_id"],
                             detail=model_refusal(dest.alias))
    if limit is not None or trace.get("outcome") == "error" or not new_session:
        record(trace.get("outcome") if trace.get("outcome") in ("aborted", "refused") else "error")
        log(f"correspondent reply {rid}: conversation {r['conv']} didn't run ({'usage limit' if limit else 'error'})")
        return send_fallback(notices, owner, peer["fallback"], "not_run", what, trace["trace_id"])
    tracing.write_action("bridge", "peer.resume", "ok", None, trace_id=trace["trace_id"],
                         rule=peer["name"], private=not chat_kind.is_group_text(chat_id))
    if tb.no_update(reply):
        record("no_update")
        return log(f"correspondent reply {rid}: {tb.NO_UPDATE}, nothing sent")
    sent = unattended_turn.send(tb, notices, chat_id, f"{RESUME_LABEL} · {peer['name']}", None, agent, reply, account,
                                owner=owner, what=what, trace_id=trace["trace_id"])
    result_task = dict(task(msg["mail"]), run_profile_id=conv.get("profile_id"))
    parked = unattended_turn.park_resumed(tb, state, lock, chat_id, r["conv"], sent, result_task, agent, account,
                                         new_session, text, reply)
    record(sent=sent, conv_id=parked or r["conv"])


def run(tb, notices, agents, msg, state=None, lock=None):
    """Dispatch a new email turn or resume a correspondent reply on its recorded route."""
    batch = msg["mail"]
    owner = msg.get("user_id")
    if (batch.get("peer") or {}).get("resume"):
        return resume(tb, notices, agents, msg, state, lock)
    r = Run(batch, owner, msg.get("delivery_fallback"))
    chat, r.delivery_fallback = r.reply_route(notices, msg["chat_id"])
    msg = dict(msg, chat_id=chat)
    t = task(batch)
    kind = "peer_mail" if batch.get("peer") else "mail"  # RA_TASK_KIND: root records both (ra_common/turn.py)
    trace = {"trace_id": tracing.new_trace_id(), "entry": kind, "task_id": t["id"], "attachments": 0}
    try:
        candidates = route_dispatch.plan("email", tb.default_agent())
    except job_routes.RouteError as e:
        job_routes.record(None, "error", "rules_unreadable", trace["trace_id"], task_id=t["id"])
        result = r.not_run(notices, msg["chat_id"], label(batch), f"the routing rules can't be read ({e})", trace=trace)
        unattended_turn.record_result(notices, chat, kind, trace, prompt(batch), outcome="error")
        return result
    return unattended_turn.run(tb, notices, agents, msg, r, label(batch), prompt(batch), trace, t,
                               kind, state, lock, candidates=candidates)
