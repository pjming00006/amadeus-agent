"""Rules for incoming chat events (inbound.py): who is allowed, command or chat, what is queued for the host's bridge,
what wakes the host, what is recorded and what is refused. No platform field names here: the adapter already read the
request (telegram_inbound.py).

Every message queued here carries body(): the same fields for every platform plus "platform", the destination's.
Answers go out through the send port (cards.answer): a chat message's (the refusal, the file limit, the note that the
host is starting) to its own destination, so on its own platform; the slash commands still answer a bare chat id (a
Telegram chat). The command table is handler.COMMANDS.
"""

import re

import activity
import cards
import handler as h
import inbound
import reasoning_control
from commands import HELP
from ra_common import user_settings
from tgfmt import notice


def handle(event, headers):
    """One event (None: nothing the bot handles) -> the webhook's answer. headers: the verified request's, checked
    again before granting settings authority."""
    if isinstance(event, inbound.Message):
        return handle_message(event, headers)
    if isinstance(event, inbound.Reaction):
        return handle_reaction(event)
    if isinstance(event, inbound.Membership):
        return handle_membership(event)
    if isinstance(event, inbound.Moved):
        return handle_moved(event)
    return h.http(200, "ok")


def from_owner(event):
    """The owner, not just an allowed user."""
    from email_approval import is_owner
    return is_owner(event.actor)


def handle_message(event, headers):
    chat_id, user_id, text, file = event.destination.chat_id, event.actor, event.text, event.file
    if user_id not in h.ALLOWED_USER_IDS:
        if not file and h.command_name(text) == "settings":
            import telegram_settings
            telegram_settings.record("set" if len(text.split()) > 1 else "show", "refused", "system",
                                     reason="not_owner")
        print(f"rejected {event.destination.platform} user {user_id}")
        return cards.answer(event.destination, notice("⛔ Not authorized", ("Your Telegram user ID", user_id)))

    group_order = {"update_id": event.order} if event.group else {}
    if file:
        if file.limit and (file.size or 0) > file.limit:
            mb = 1024 * 1024
            return cards.answer(event.destination, notice("❌ File too big", ("Size", f"{file.size / mb:.1f} MB"),
                                                          ("Limit", f"{file.limit // mb} MB (bot downloads)"),
                                                          "Nothing was sent to the agent."))
        return forward_to_chat(event, **group_order)  # a caption is never a command
    if not event.quoted_or_forwarded and (control := reasoning_control.parse(text)):
        if from_owner(event) and not event.as_chat:
            return forward_command(event, control)
        activity.record("chat", "reasoning", "refused", actor=h.who(user_id), details={"reason": "not_owner"})
        return cards.answer(event.destination, notice("⛔ Owner only"))
    if text.startswith("/") and h.command_name(text) == "reasoning":
        return cards.answer(event.destination, notice("❌ Reasoning unchanged", "Send the command directly."))
    if not text.startswith("/"):
        # Only the authenticated intake can grant this provenance on the bridge queue.
        if (not (event.as_chat or event.quoted_or_forwarded or event.replies or event.quote)
                and (request := user_settings.owner_request(text, event.date, event.order)) and from_owner(event)):
            try:
                if cards.adapter(event.destination.platform).authentic_request(headers):
                    group_order["setting_request"] = request
            except Exception:  # noqa: BLE001 (chat still works, settings need a tap)
                pass
        return forward_to_chat(event, **group_order)  # chat: the agent answers, in order
    where, run = h.COMMANDS.get(h.command_name(text), (None, None))
    if where != h.BRIDGE:
        observe(event)
    if where == h.LAMBDA:
        if run is h.cmd_settings:
            if (event.as_chat or event.quoted_or_forwarded) and text.split()[1:2] == ["set"]:
                import telegram_settings
                telegram_settings.record("set", "refused", h.who(user_id), reason="indirect_command")
                return cards.answer(event.destination, notice("⛔ Settings unchanged", "Send the command directly."))
            return run(text, chat_id, user_id, event.date, event.order, headers)
        if run is h.cmd_peer:
            return run(text, chat_id, user_id, event.date, event.order)
        return run(text, chat_id, user_id)
    if where == h.BRIDGE:
        return forward_command(event)
    if where == h.BRIDGE_IF_UP:
        return host_report(event)
    return cards.answer(chat_id, h.UNKNOWN)


def body(event, **extra):
    """The queue message for the bridge about a chat message."""
    if event.group and not event.as_chat:
        extra["group_interaction"] = True
    return {"chat_id": event.destination.chat_id, "user_id": event.actor, "text": event.text,
            "message_id": event.message_id, "date": event.date, **extra, "platform": event.destination.platform}


def forward_to_chat(event, **extra):
    """Queue a chat message (and/or a file's metadata) for the host's bridge; wake the host if it's down."""
    if not h.CHAT_QUEUE_URL:
        return cards.answer(event.destination, HELP)
    file, quote = event.file, event.quote
    if file:
        extra["file"] = {"kind": file.kind, "file_id": file.file_id, "name": file.name, "mime": file.mime,
                         "size": file.size}
        if event.album:  # one file of an album: the bridge merges them into one turn
            extra["media_group_id"] = event.album
    if quote:  # message_id lets the bridge continue the conversation it belongs to (host/lib/chat/conversations.py)
        extra["reply_to"] = {"from": quote.author, "name": quote.name, "text": quote.text, "partial": quote.partial,
                             "media": quote.media, "message_id": quote.message_id}
        if quote.leading_block_end is not None:
            extra["reply_to"]["leading_block_end"] = quote.leading_block_end
    note = h.queue_for_bridge(body(event, **extra))
    return cards.answer(event.destination, note) if note else h.http(200, "ok")  # running: it replies


# Bridge commands that change something (or that the owner's rule wants seen), recorded here when the queue
# has them: the bridge runs as the agent's user, which may never write the activity log, so the Lambda records
# the command and the bridge carries it out ("started": it may still refuse, e.g. an account that can't be
# used, or a /stopjob for a job that's done). Metadata only, never the message text: /new's account word,
# /stopjob's job id, /chats' number, /devchat's word and chat id, /overview's word, whether text or a quote came
# along. /where, /jobs, /job, /chats (the list), a bare /devchat or /overview, /host and /usage only report, like
# /status, and aren't recorded.
STOPJOB_ID = re.compile(r"[a-z0-9]{6}")


def bridge_command_event(event, control=None):
    """(action, outcome, request_id, subject, details) for a recorded bridge command, else None."""
    name, words = h.command_name(event.text), event.text.split()[1:]
    if control:
        return "reasoning", "started", None, "conversation reasoning", {"mode": control["mode"]}
    if name == "new":
        return "new", "started", None, "new conversation", {"args": bool(words), "reply": event.replies}
    if name == "stopjob":
        jid = words[0].lower() if words and STOPJOB_ID.fullmatch(words[0].lower()) else None
        return "stopjob", "started", jid, "stop a dev job", {"args": bool(words)}
    if name == "here":
        return ("here", "started", None, "answer in the current conversation",
                {"with_message": bool(words), "reply": event.replies})
    if name == "chats" and words:
        pick = words[0] if words[0].isdigit() and len(words[0]) <= 3 else None
        return "go", "started", None, "switch conversation (/chats)", {"pick": pick}
    if name == "agent":
        return "agent", "noop", None, "agent report", {}
    if name == "devchat" and words and words[0].lower() in ("here", "off"):
        word = words[0].lower()
        return ("devchat", "started", None, "dev chat here" if word == "here" else "dev chat off",
                {"set": word, "chat": str(event.destination)})
    if name == "mailchat" and len(words) == 1 and words[0].lower() in ("here", "off"):
        return "mailchat", "started", None, "", {"set": words[0].lower()}
    if name == "overview" and words and words[0].lower() in ("on", "off"):
        word = words[0].lower()
        details = {"set": word}
        if event.group:
            details["chat"] = event.destination.chat_id
        return "overview", "started", None, f"pinned overview {word}", details
    return None


def forward_command(event, control=None):
    """Queue a bridge command and record changes when queued. /mailchat carries the event's order: the bridge orders
    routing changes by (date, update_id), as /peer does."""
    extra = {}
    name, user_id, chat_id = h.command_name(event.text), event.actor, event.destination.chat_id
    if name == "overview" and event.group:
        if not from_owner(event) or event.as_chat:
            activity.record("chat", "overview", "refused", actor=h.who(user_id), details={"reason": "not_owner"})
            return cards.answer(chat_id, notice("⛔ Owner only"))
        extra["update_id"] = event.order
    if name == "mailchat":
        if not from_owner(event):
            activity.record("chat", "mailchat", "refused", actor=h.who(user_id), details={"reason": "not_owner"})
            return cards.answer(chat_id, notice("⛔ Owner only"))
        if type(event.order) is int:
            extra["update_id"] = event.order
    if name in ("new", "here", "chats", "where", "agent", "stopjob"):
        extra["trace_id"] = activity.new_trace_id()
    if control:
        extra.update(reasoning=control, trace_id=activity.new_trace_id())
    recorded = bridge_command_event(event, control)
    if not recorded or not h.CHAT_QUEUE_URL:
        return forward_to_chat(event, **extra)
    action, outcome, rid, subject, details = recorded
    if name == "overview" and event.group:
        extra["trace_id"] = activity.new_trace_id()
    if extra.get("trace_id"):
        details["trace_id"] = extra["trace_id"]
    try:
        reply = forward_to_chat(event, **extra)
    except Exception as e:
        activity.record("chat", action, "failed", rid, h.who(user_id), subject,
                        dict(details, reason=e.__class__.__name__))
        raise
    activity.record("chat", action, outcome, rid, h.who(user_id), subject, details)
    return reply


def host_report(event):
    """/host, /usage: the bridge on the host answers them (it reads /proc and the agents'
    logins there), but only a running host can. Don't queue them or wake the host just
    to report on it."""
    chat_id = event.destination.chat_id
    if not h.CHAT_QUEUE_URL:
        return cards.answer(chat_id, notice("⚠️ Telegram chat isn't set up", "The host can't report. Try /status."))
    state = h.instance()["State"]["Name"]
    if state != "running":
        cmd = event.text.split()[0].split("@")[0]  # as typed (not command_name: keeps its case)
        hint = f"Try {cmd} in a minute." if state == "pending" else "Send /wake to start it."
        return cards.answer(chat_id, notice(f"{h.STATE_EMOJI.get(state, '⚪')} Host {state}",
                                            ("Host", h.HOST_LABEL), hint))
    h.send_to_bridge(body(event))
    return h.http(200, "ok")  # the bridge replies within seconds, even mid agent turn


def observe(event):
    """Some commands finish in the Lambda; pass their owner interaction in a group on without waking."""
    if h.CHAT_QUEUE_URL and event.group and not event.as_chat and from_owner(event):
        h.queue_observation({"chat_id": event.destination.chat_id, "user_id": event.actor, "date": event.date,
                             "update_id": event.order, "platform": event.destination.platform})


def handle_reaction(event):
    """An allowed user reacted to (or un-reacted) a message in their private chat with the bot or in a group: queue
    it for the bridge (lib/chat/chat_reactions.py), which keeps it for the next turn of that chat's conversation.
    Groups count like messages do: an allowed user's (the bridge ignores a chat it doesn't know). Never wakes the
    host and never answers; while the host is off it waits in the queue (retention: 1 day). Anyone else's is dropped
    silently."""
    if event.actor in h.ALLOWED_USER_IDS and h.CHAT_QUEUE_URL:
        h.send_to_bridge({"chat_id": event.destination.chat_id, "user_id": event.actor,
                          "message_id": event.message_id, "date": event.date,
                          "reaction": {"message_id": event.message_id, "emoji": list(event.now),
                                       "old": list(event.before), "date": event.date},
                          "platform": event.destination.platform})
    return h.http(200, "ok")


def handle_membership(event):
    """The bot was added to or removed from a group, or its rights there changed. Someone else adding it counts for
    nothing; their removing it, or changing whether it may pin, does. 503 when it couldn't be queued: the platform
    sends it again."""
    if not h.CHAT_QUEUE_URL or (not from_owner(event) and event.present and not event.pin_changed):
        return h.http(200, "ok")
    queued = h.queue_group_event("membership", {"chat_id": event.destination.chat_id, "user_id": event.actor,
                                                "present": event.present, "date": event.date,
                                                "update_id": event.order, "platform": event.destination.platform},
                                 present=event.present, can_pin=event.can_pin)
    return h.http(200, "ok") if queued else h.http(503, "try again")


def handle_moved(event):
    """A group has a new id: the bridge's group state follows, then its tasks (tasks.py confirms the claim first).
    503 when it couldn't be queued: the platform sends it again, and the tasks move then."""
    if h.CHAT_QUEUE_URL and not h.queue_group_event(
            "migration", {"old": event.old.chat_id, "new": event.new.chat_id, "date": event.date,
                          "update_id": event.order, "platform": event.new.platform}, migrated=True):
        return h.http(503, "try again")
    import tasks
    tasks.chat_migrated(event.old, event.new)
    return h.http(200, "ok")
