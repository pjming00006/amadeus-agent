"""Telegram chat conversations for the chat bridge (lib/chat/telegram_bridge.py): which conversation a
message belongs to, so replying to an old message continues that message's conversation.

Chat state (one entry per Telegram chat in telegram-chats.json):

  top-level CONV_KEYS   the CURRENT conversation, inline (the shape the bridge has always used,
                        so "agent"/"account"/"session"/"history"/"stalled" mean "this chat now"):
                        conv_id, agent, account, session, title, created, last_active, last_reply
                        (epoch of the agent's last reply), history, stalled, ctx ({"tokens", "cost"}
                        of the last turn, lib/chat/chat_idle.py), context_nudge (last threshold reached),
                        previous_summary (quoted on the first turn after a summary handoff), model (the
                        alias /new <agent> <model> picked, lib/chat/chat_selection.py; absent: the default)
  "convs"               the other conversations, parked: {conv_id: {the same CONV_KEYS}}. /new,
                        "Continue with", a reply-switch park the current one here; scheduled task
                        runs register theirs here (never current until the owner replies to them); a
                        failed job's investigation adds its turn to the queuing one (add_turn)
  "msgs"                message index: {str(telegram message_id): [conv_id, epoch(, excerpt)]} for every
                        message that is part of a conversation (the owner's chat messages, agent
                        replies incl. every part of a split one, task results). The bot's messages carry
                        the start of the reply (excerpt) for owner reactions (lib/chat/chat_reactions.py). Not indexed:
                        commands' answers, notices, buttons (fallback offer, idle notice, switch
                        notice), dev-job/deploy/email messages: replying to those stays put
  "switch"              the last reply-switch, for its "stay" button (chat:stay:<id>)
  "carry"               a quote waiting for the owner's next message: {"reply": reply_to, "conv_id", "sent"}.
                        A bare /new or /here sent as a reply keeps it (carry); the next chat message in
                        that conversation gets it as its own reply_to, with "here" so it never switches
                        (take_carry, from switch_for_reply). Used once; any /new (start_new) drops an unused one
  "reactions"           the owner's emoji reactions waiting for their conversation's next turn (lib/chat/chat_reactions.py)
  "new_at", "owner_sent", "idle"   chat-level watermarks (/new; the owner's latest chat message's
                        SentTimestamp; the idle or size notice, lib/chat/chat_idle.py)
  "reply_msg"           the last part of the current conversation's latest answered reply, as sent:
                        {"conv", "reply" (its last_reply), "id", "text", "html"}: the idle notice is
                        appended to it (lib/chat/chat_idle.py). Set only for chat replies (no buttons of their own)

A chat from before conversations existed is migrated on first use (ensure): it becomes the current
conversation with a new conv_id. Pruning: index entries older than MSG_DAYS or beyond MSG_MAX per
chat go; a parked conversation no index entry points at any more can't be reached and goes too.

Pure functions on the chat dict: the bridge holds its state lock and saves.
"""

import re
import secrets
import time
from datetime import datetime

import accounts  # same directory
import host_config  # same directory
from chat import chat_selection
from chat.telegram_format import BUTTON, notice

CONV_KEYS = ("profile_id", "conv_id", "agent", "account", "session", "title", "created", "last_active", "last_reply",
             "history", "stalled", "ctx", "context_nudge", "previous_summary", "model")
TITLE_CHARS = 40
MSG_DAYS = 30
MSG_MAX = 400
UNTITLED = "earlier conversation"
# A resumed session the provider can't find any more (claude: "No conversation found with session
# ID", codex: "no rollout found"); only checked on error replies.
RESUME_ERROR = re.compile(r"no conversation found|no rollout found|session[^\n]{0,40}(?:not found|expired)|"
                          r"could not (?:find|resume)|thread[^\n]{0,40}not found", re.I)
STAY_LABEL = BUTTON["stay"]


def now():
    return int(time.time())


def new_id():
    return secrets.token_hex(4)


def title_for(text):
    """The first TITLE_CHARS of the owner's message, on one line (a quote prefix dropped)."""
    text = str(text or "").strip()
    if text.startswith("[Replying to") and "\n\n" in text:
        text = text.split("\n\n", 1)[1]
    text = " ".join(text.split())
    return text if len(text) <= TITLE_CHARS else text[:TITLE_CHARS].rstrip() + "…"


def task_title(task, t=None, tz=None):
    """"⏰ <task summary> <MM/DD>" for a scheduled run's conversation (task "icon" instead of ⏰: 📨 for a
    forwarded-email turn)."""
    what = " ".join(str(task.get("summary") or task.get("id") or "task").split())[:TITLE_CHARS]
    return f"{task.get('icon') or '⏰'} {what} {stamp(t, tz, '%m/%d')}"


def stamp(t, tz=None, fmt="%m/%d %H:%M"):
    return datetime.fromtimestamp(t or now(), host_config.zone(tz or "UTC")).strftime(fmt)


def ensure(chat, default_agent, t=None):
    """Give the chat's current conversation an id (migrating an old single-session chat) and an
    agent. -> chat."""
    chat.setdefault("agent", default_agent)
    chat.setdefault("session", None)
    if not chat.get("conv_id"):
        t = t or now()
        chat["conv_id"] = new_id()
        chat.setdefault("created", t)
        chat.setdefault("last_active", t)
        if not chat.get("title") and chat.get("session"):
            first = next((h.get("text") for h in chat.get("history") or [] if h.get("role") == "user"), None)
            chat["title"] = title_for(first) or UNTITLED
    return chat


def current(chat):
    return {k: chat[k] for k in CONV_KEYS if k in chat}


def nonempty(conv):
    return bool((conv or {}).get("session") or (conv or {}).get("history"))


def get(chat, conv_id):
    if conv_id and conv_id == chat.get("conv_id"):
        return current(chat)
    return (chat.get("convs") or {}).get(conv_id)


def park(chat, keep_empty=False):
    """Move the current conversation into "convs" (dropped when it's empty). -> True if kept."""
    conv = current(chat)
    for k in CONV_KEYS:
        chat.pop(k, None)
    if conv.get("conv_id") and (keep_empty or nonempty(conv)):
        chat.setdefault("convs", {})[conv["conv_id"]] = conv
        return True
    return False


def start_new(chat, agent, account, t=None, **fields):
    """Park the current conversation and start an empty one. -> True if the old one was kept."""
    kept = park(chat)
    t = t or now()
    chat.update(conv_id=new_id(), agent=agent, account=account, session=None, created=t, last_active=t, **fields)
    chat.pop("switch", None)
    chat.pop("carry", None)
    return kept


def activate(chat, conv_id):
    """Make a parked conversation current (the current one is parked). -> the previous conv_id."""
    prev = chat.get("conv_id")
    target = (chat.get("convs") or {}).pop(conv_id)
    park(chat, keep_empty=True)  # an empty one too: the stay button may go back to it
    chat.update(target)
    return prev


EXCERPT_CHARS = 60


def excerpt(text, limit=EXCERPT_CHARS):
    """The start of a message on one line, cut to limit chars (with …), or None when empty."""
    text = " ".join(str(text or "").split())
    return (text if len(text) <= limit else text[:limit].rstrip() + "…") or None


def index(chat, message_ids, conv_id, t=None, text=None):
    """Index message_ids under conv_id. text: the bot's reply they carry (its excerpt is kept for reactions)."""
    t = t or now()
    msgs = chat.setdefault("msgs", {})
    short = excerpt(text)
    for mid in message_ids or ():
        if mid:
            msgs[str(mid)] = [conv_id, t, short] if short else [conv_id, t]
    prune(chat, t)


def entry_of(chat, message_id):
    """The index entry of message_id -> (conv_id, epoch, excerpt or None), or None."""
    entry = (chat.get("msgs") or {}).get(str(message_id)) if message_id else None
    if not isinstance(entry, list) or len(entry) < 2:
        return None
    return entry[0], entry[1], entry[2] if len(entry) > 2 else None


def conv_of(chat, message_id):
    entry = (chat.get("msgs") or {}).get(str(message_id)) if message_id else None
    return entry[0] if isinstance(entry, list) and entry else None


def prune(chat, t=None):
    """Drop index entries older than MSG_DAYS or beyond the newest MSG_MAX, then the parked
    conversations nothing points at (except the one a "stay" button would go back to)."""
    t = t or now()
    msgs = {k: v for k, v in (chat.get("msgs") or {}).items()
            if isinstance(v, list) and len(v) in (2, 3) and t - (v[1] or 0) <= MSG_DAYS * 86400}
    if len(msgs) > MSG_MAX:
        msgs = dict(sorted(msgs.items(), key=lambda kv: (kv[1][1], int(kv[0]) if kv[0].isdigit() else 0))[-MSG_MAX:])
    chat["msgs"] = msgs
    imported = chat.get("migrated_convs") or {}
    if imported:
        imported = {cid: expires for cid, expires in imported.items() if t < expires}
        if imported:
            chat["migrated_convs"] = imported
        else:
            chat.pop("migrated_convs", None)
    keep = {v[0] for v in msgs.values()} | {(chat.get("switch") or {}).get("from")} | set(imported)
    if chat.get("convs"):
        chat["convs"] = {c: v for c, v in chat["convs"].items() if c in keep}


def label(conv, default_agent=None):
    """Compact agent label."""
    agent = (conv or {}).get("agent") or default_agent or "?"
    account = (conv or {}).get("account")
    return agent if not account or account == "main" else f"{agent}/{account}"


def _agent_line(target, prev):
    name = destination_label(target)
    before = destination_label(prev) if prev else name
    return name + f" (was {before})" if before != name else name


def destination_label(conv, default_agent=None):
    agent = conv.get("agent") or default_agent or "?"
    return chat_selection.destination_label(agent, conv.get("account") or accounts.DEFAULT, conv.get("model"))


def title(conv):
    return (conv or {}).get("title") or ("new conversation" if not nonempty(conv) else UNTITLED)


def route(chat, reply, here, agents, check=None, *, defer_preflight=False):
    """Where an owner message replying to `reply` runs. -> (plan, conv_id, reason):
    ("stay", None, None)        current conversation, as before (not a reply, /here, the replied-to
                                message is in the current conversation or not indexed)
    ("switch", conv_id, None)   continue the replied-to message's conversation
    ("fallback", conv_id, why)  it's another conversation, but it can't be continued here
    check(target) raises ValueError when the saved launch binding can't be used. Ordered routing
    selects the saved conversation and checks its destination at dispatch."""
    mid = reply.get("message_id") if isinstance(reply, dict) else None
    cid = conv_of(chat, mid)
    if here or not cid or cid == chat.get("conv_id") or cid not in (chat.get("convs") or {}):
        return "stay", None, None
    if defer_preflight:
        return "switch", cid, None
    target = chat["convs"][cid]
    agent = target.get("agent")
    if agent not in agents:
        return "fallback", cid, f"its agent {agent} isn't available here"
    if not target.get("session"):
        return "fallback", cid, "it has no session to resume"
    if check:
        try:
            check(target)
        except ValueError as e:
            return "fallback", cid, f"{label(target)} can't be used now ({e})"
    return "switch", cid, None


def carry(chat, reply, sent=0):
    """Keep `reply` (a reply_to dict) for the owner's next message in the current conversation."""
    chat["carry"] = {"reply": reply, "conv_id": chat.get("conv_id"), "sent": sent or 0}


def take_carry(chat, msg, sent=0):
    """The next owner chat message uses the carried quote (once): msg (changed in place, so the bridge's
    prompt quotes it) gets it as "reply_to", with "here" (the quoted message must not switch
    conversations). -> True if it did. Dropped unused when the message is a reply itself (its own
    quote and routing win) or the chat is in another conversation now. A message sent before the
    carry doesn't take it."""
    kept = chat.get("carry")
    if not isinstance(kept, dict) or (sent and sent < (kept.get("sent") or 0)):
        return False
    chat.pop("carry")
    if msg.get("reply_to") or kept.get("conv_id") != chat.get("conv_id") or not isinstance(kept.get("reply"), dict):
        return False
    msg.update(reply_to=kept["reply"], here=True)
    return True


def resume_failed(agent, reply):
    """An error reply saying the resumed session is gone (expired or deleted transcript)."""
    reply = str(reply or "")
    return reply.startswith((f"{agent} error:", f"{agent} failed")) and bool(RESUME_ERROR.search(reply))


def switch_notice(target, prev, tz=None):
    """The notice sent before a switched turn runs (with the STAY_LABEL button)."""
    when = stamp(target.get("last_active") or target.get("created"), tz)
    return notice("↩️ Switched conversation", ("Conversation", quoted(title(target))), ("Last active", when),
                  ("Agent", _agent_line(target, prev)),
                  ("Model", target.get("model")),
                  prev and nonempty(prev) and (f"Your previous conversation {quoted(title(prev))} is kept: "
                                               "reply to any of its messages to go back."))


def fallback_notice(target, current_conv, why):
    return notice("↪️ Not switched", ("Conversation", quoted(title(target))), ("Reason", why),
                  f"Answering in {quoted(title(current_conv))}, with the quoted message as context.")


def stay_notice(back, rerun=True, later=False):
    """After a stay tap (or a turn that couldn't run where it switched to): back = the title now current.
    rerun: the message is answered there again; later: once it's ready (its file is still downloading)."""
    what = ("I'll answer your message there once it's ready." if later else
            "Answering your message here." if rerun else None)
    return notice("↩️ Back to previous conversation", ("Conversation", quoted(back)), what)


def went_back_notice(left, back, why, rerun=True):
    """The switched-to conversation couldn't take the turn (usage limit, session gone): back in `back`."""
    return notice("↪️ Back to previous conversation", ("Conversation", quoted(back)),
                  ("Reason", f"{quoted(left)}: {why}"), rerun and "Answering your message here.")


def quoted(text):
    return f'"{text}"'


def where_report(chat, tz=None, default_agent=None):
    conv = current(chat)
    agent = destination_label(conv, default_agent)
    lines = ["💬 Current conversation", f"Conversation: {quoted(title(conv))}", f"Agent: {agent}",
             *([f"Model: {conv['model']}"] if conv.get("model") else []),
             f"Started: {stamp(conv.get('created'), tz)}" if conv.get("created") else "Started: -",
             f"Last active: {stamp(conv.get('last_active'), tz)}" if conv.get("last_active") else "Last active: -"]
    others = len(chat.get("convs") or {})
    if others:
        lines.append(f"{others} other conversation{'s' if others > 1 else ''}: reply to one of their messages "
                     "to go back (/here <text> stays here).")
    return "\n".join(lines)


def begin_switch(chat, prev, sent, message_id):
    """Remember a reply-switch for its stay button. -> the button's id."""
    sw_id = str(int(sent or 0) or now())[-12:]
    chat["switch"] = {"id": sw_id, "from": prev, "to": chat.get("conv_id"), "sent": sent or 0,
                      "message_id": message_id}
    return sw_id


def stay_check(chat, token, newer_message):
    """A "stay" tap: the switch it belongs to, or None when the button is out of date (another
    switch since, the owner sent another message, /new, or nothing to go back to)."""
    sw = chat.get("switch") or {}
    if (not sw or str(sw.get("id")) != str(token) or chat.get("conv_id") != sw.get("to") or newer_message
            or (chat.get("owner_sent") or 0) > (sw.get("sent") or 0)
            or sw.get("from") not in (chat.get("convs") or {})):
        return None
    return sw


def switch_for_reply(chat, msg, sent, agents, tz=None, check=None, *, defer_preflight=False):
    """Route an owner message (route) and, for "switch", make that conversation current.
    -> (switch id or None, (notice, buttons) or None)."""
    chat["owner_sent"] = max(chat.get("owner_sent") or 0, sent or 0)
    take_carry(chat, msg, sent)
    plan, cid, why = route(chat, msg.get("reply_to"), msg.get("here"), agents, check,
                           defer_preflight=defer_preflight)
    if plan == "fallback":
        return None, (fallback_notice(chat["convs"][cid], chat, why), None)
    if plan != "switch":
        return None, None
    prev = current(chat)
    activate(chat, cid)
    sw = begin_switch(chat, prev.get("conv_id"), sent, msg.get("message_id"))
    return sw, (switch_notice(current(chat), prev, tz), [(STAY_LABEL, f"chat:stay:{sw}")])


def keep_prompt(chat, sw, text, brief, images, need, message=None, *, saved_files=(), reply_to=None):
    """Keep the switched turn's prompt for the stay button's re-run (text None: the message won't
    run, e.g. its file couldn't be received). A stay tap that came while the prompt was still being
    prepared ("stay" set by request_stay) is honoured now: back to the previous conversation.
    -> (title left, title now current) when it went back, else None."""
    cur = chat.get("switch") or {}
    if cur.get("id") != sw:
        return None
    if cur.get("stay"):
        return go_back(chat, sw)
    if text is None:
        cur["no_turn"] = True  # a later tap just goes back
    else:
        cur.update(prompt=text, brief=brief, images=list(images or ()), need=need, message=message)
        if saved_files:
            cur.update(saved_files=list(saved_files), reply_to=reply_to)
    return None


def request_stay(chat, sw):
    """A stay tap before the switched turn's prompt is ready (its file is still downloading): the
    bridge goes back as soon as it is (keep_prompt), and runs it there. -> the previous title."""
    sw["stay"] = True
    return title((chat.get("convs") or {}).get(sw.get("from")) or {})


def go_back(chat, sw):
    """Undo reply-switch sw (the conversation can't take the turn, or "stay" was tapped).
    -> (title left, title now current), or None when sw isn't the chat's switch any more."""
    cur = chat.get("switch") or {}
    if cur.get("id") != sw or cur.get("from") not in (chat.get("convs") or {}):
        return None
    left = title(current(chat))
    activate(chat, cur["from"])
    chat.pop("switch", None)
    return left, title(current(chat))


def record(chat, default_agent, first_text, ctx=None, t=None):
    """After a turn: the title (the owner's first message), last_active, and for an answered turn
    last_reply + ctx (lib/chat/chat_idle.py). -> conv_id."""
    t = t or now()
    ensure(chat, default_agent, t)
    if not chat.get("title"):
        chat["title"] = title_for(first_text) or None
    chat["last_active"] = t
    if ctx is not None:  # ms, so two replies within a second start two idle periods; strictly
        # increasing, so two replies in the same ms (instant fake provider in tests) still do
        stamp = max(round(time.time(), 3), round((chat.get("last_reply") or 0) + 0.001, 3))
        chat["last_reply"], chat["ctx"] = stamp, ctx
    return chat["conv_id"]


def reply_sent(chat, conv_id, parts):
    """A chat reply of conv_id went out (parts: Telegram.send(sent=...)): keep its last part for the idle notice,
    if conv_id is still current. Only after record() set its last_reply."""
    if parts and conv_id and chat.get("conv_id") == conv_id and chat.get("last_reply"):
        last = parts[-1]
        chat["reply_msg"] = {"conv": conv_id, "reply": chat["last_reply"], "id": last.get("id"),
                             "text": last.get("text"), "html": bool(last.get("html"))}


def save_reply(state, key, lock, save, conv, ids, reply=None, parts=None):
    """Index sent or received messages, and keep the last sent reply part for a conversation notice."""
    ids = [i for i in ids if i]
    if ids:
        with lock:
            chat = state.setdefault(key, {})
            index(chat, ids, conv, text=reply)
            if parts:
                reply_sent(chat, conv, parts)
            save(state)


def commit_turn(state, key, turn, initial_chat, session, account, what, update, save):
    """Commit the session and its state together, unless /new superseded the turn."""
    with turn.lock:
        if turn.aborted:
            host_config.log(f"chat {key}: {what} stopped by /new; nothing sent or saved")
            return False
        turn.committed = True
        chat = state.setdefault(key, initial_chat)
        if session:
            chat["session"], chat["account"] = session, account
        update(chat)
        save(state)
    return True


def add_task(chat, task, agent, account, session, prompt, reply, message_ids, tz=None, t=None, model=None):
    """A scheduled run's result: a parked conversation (current only once the owner replies to it)."""
    from chat.chat_history import remember
    t = t or now()
    conv = {"conv_id": new_id(), "agent": agent, "account": account, "session": session,
            "title": task_title(task, t, tz), "created": t, "last_active": t, "last_reply": t}
    if model:
        conv["model"] = model
    if task.get("run_profile_id"):
        conv["profile_id"] = task["run_profile_id"]
    remember(conv, "user", prompt)
    remember(conv, "assistant", reply, agent)
    chat.setdefault("convs", {})[conv["conv_id"]] = conv
    index(chat, message_ids, conv["conv_id"], t, reply)
    return conv["conv_id"]


def add_turn(chat, conv_id, session, prompt, reply, agent, message_ids, t=None):
    """An unattended turn resumed conversation conv_id (current or parked; lib/devjobs/job_failures.py): its session,
    history and last activity, and its messages indexed there. It stays current or parked as it was.
    -> conv_id, or None when that conversation is gone."""
    from chat.chat_history import remember
    t = t or now()
    conv = chat if conv_id and chat.get("conv_id") == conv_id else (chat.get("convs") or {}).get(conv_id)
    if not conv_id or conv is None:
        return None
    if session:
        conv["session"] = session
    conv["last_active"] = t
    conv["last_reply"] = max(round(time.time(), 3), round((conv.get("last_reply") or 0) + 0.001, 3))  # as record()
    remember(conv, "user", prompt)
    remember(conv, "assistant", reply, agent)
    index(chat, message_ids, conv_id, t, reply)
    return conv_id


# --- /chats: the recent conversations, numbered, and switching by number or tap ------------------
# "/chats" lists the RECENT_MAX newest conversations (current + parked, empty ones left out) by last
# activity, each with its first prompt cut to SHORT_CHARS, and a button per number. The numbers are
# remembered ("recent"), so "/chats 2" means number 2 of the list the owner last saw, even if another
# conversation was active since. Buttons carry the conversation id itself (chat:go:<conv_id>).

RECENT_MAX = 5
SHORT_CHARS = 15


def recent(chat, n=RECENT_MAX):
    """The n most recently active non-empty conversations, newest first. -> [conv]."""
    convs = [current(chat)] + list((chat.get("convs") or {}).values())
    convs = [c for c in convs if c.get("conv_id") and nonempty(c)]
    return sorted(convs, key=lambda c: c.get("last_active") or c.get("created") or 0, reverse=True)[:n]


def short_title(conv):
    text = title(conv).rstrip("…")
    return text if len(text) <= SHORT_CHARS else text[:SHORT_CHARS].rstrip() + "…"


def chats_report(chat, tz=None, default_agent=None, *, menu=False):
    """The recent list and buttons. Only /chats remembers the numbering and shows other agents."""
    convs = recent(chat)
    if not menu:
        chat["recent"] = [c["conv_id"] for c in convs]
    if not convs:
        return notice("💬 Recent conversations", "None yet: just send a message."), None
    cur, lines = chat.get("conv_id"), []
    for i, c in enumerate(convs, 1):
        who = label(c, default_agent)
        fields = [f"{i}. {short_title(c)}", stamp(c.get("last_active") or c.get("created"), tz)]
        if not menu and who != (default_agent or who):
            fields.append(who)
        if not menu and c.get("model"):
            fields.append(c["model"])
        lines.append(" · ".join(fields) + (" ← current" if c["conv_id"] == cur else ""))
    buttons = [(str(i), f"chat:go:{c['conv_id']}") for i, c in enumerate(convs, 1)]
    hint = "Tap a number to switch." if menu else "Tap a number (or send /chats 2) to switch."
    return notice("💬 Recent conversations", *lines, hint), buttons


def pick_recent(chat, number):
    """"/chats <number>" -> the conv_id it stood for in the last list (a fresh list when none was
    shown yet), or None."""
    ids = chat.get("recent") or [c["conv_id"] for c in recent(chat)]
    return ids[number - 1] if 1 <= number <= len(ids) else None


def go_to(chat, conv_id, agents, check=None):
    """Make conversation conv_id current (/chats). The current one is parked (dropped if empty).
    check(target) raises ValueError when the saved launch binding can't be used.
    -> (target conv, None) when switched or already current, else (target or None, why not)."""
    if conv_id and conv_id == chat.get("conv_id"):
        return current(chat), None
    target = (chat.get("convs") or {}).get(conv_id)
    if not target:
        return None, "that conversation is gone (older than 30 days)"
    agent = target.get("agent")
    if agent not in agents:
        return target, f"its agent {agent} isn't available here"
    if not target.get("session"):
        return target, "it has no session to resume"
    if check:
        try:
            check(target)
        except ValueError as e:
            return target, f"{label(target)} can't be used now ({e})"
    chat["convs"].pop(conv_id)
    park(chat)
    chat.update(target)
    chat.pop("switch", None)  # an older reply-switch's stay button is out of date now
    return target, None


def went_notice(target, prev, tz=None):
    when = stamp(target.get("last_active") or target.get("created"), tz)
    return notice("↩️ Switched conversation", ("Conversation", quoted(title(target))), ("Last active", when),
                  ("Agent", _agent_line(target, prev)),
                  ("Model", target.get("model")),
                  "Your next message continues it. /chats to go back.")
