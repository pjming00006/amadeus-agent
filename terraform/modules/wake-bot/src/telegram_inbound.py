"""Telegram adapter for incoming chat events (inbound.py): a verified webhook update -> one neutral event.

It owns Telegram's update field names, chat types, the rule that a group's id is negative, the reaction and media
types, and the bot download limit. It only reads the update: who is allowed and what happens next is inbound_rules.py.

Updates that give no event: voice, video, stickers, edits and other messages without text, photo or document; an
anonymous reaction or one in a channel or in a private chat that isn't the reactor's own; the bot's membership
outside groups; a migration message without two group ids. Button taps (callback_query) go to telegram_bot.py.
"""

import inbound
import tgfmt
from chats import Destination

PLATFORM = "telegram"
DOWNLOAD_LIMIT = 20 * 1024 * 1024  # Bot API getFile refuses bigger files
GROUP_TYPES = ("group", "supergroup")
REACTIONS_MAX = 5  # Telegram allows up to 3 per user (Premium); anything past this is dropped
REPLY_TEXT_MAX = 4000  # Telegram caps a message at 4096 chars; the bridge shortens it further for the agent
MEDIA_KINDS = ("photo", "video", "animation", "audio", "voice", "video_note", "sticker", "location", "poll",
               "contact")
BOT_STATUSES = ("administrator", "member", "restricted", "left", "kicked")


def group_id(cid):
    return type(cid) is int and cid < 0


def group_chat(chat):
    return isinstance(chat, dict) and chat.get("type") in GROUP_TYPES and group_id(chat.get("id"))


def parse(update):
    """A verified update -> inbound.Message, Reaction, Membership or Moved, or None for one the bot ignores."""
    order = update.get("update_id")
    if update.get("message_reaction"):
        return reaction(update["message_reaction"])
    if update.get("my_chat_member"):
        return membership(update["my_chat_member"], order)
    msg = update.get("message") or {}
    if msg.get("migrate_to_chat_id") or msg.get("migrate_from_chat_id"):
        return moved(msg, order)
    return message(msg, order)


def message(msg, order=None):
    chat, file = msg.get("chat"), file_of(msg)
    chat_id = (chat or {}).get("id")
    raw = msg.get("caption" if file else "text") or ""
    text = raw.strip()
    if not chat_id or not (text or file):
        return None
    return inbound.Message(
        actor=str((msg.get("from") or {}).get("id", "")), destination=Destination(PLATFORM, chat_id), text=text,
        message_id=msg.get("message_id"), date=msg.get("date"), order=order, group=group_chat(chat),
        as_chat=bool(msg.get("sender_chat")), file=file,
        album=str(msg["media_group_id"]) if msg.get("media_group_id") else None,
        replies=bool(msg.get("reply_to_message") or msg.get("external_reply") or msg.get("quote")),
        quote=quote_of(msg),
        quoted_or_forwarded=bool(msg.get("forward_origin") or msg.get("forward_date") or msg.get("via_bot")
                                 or any(e.get("type") in ("blockquote", "expandable_blockquote", "code", "pre")
                                        and e.get("offset", 0) <= len(raw) - len(raw.lstrip())
                                        for e in msg.get("entities") or [])))


def file_of(msg):
    """A photo or document in the message -> inbound.File, else None. A photo comes in several sizes: take the
    largest. Voice, video, stickers etc. aren't handled yet."""
    photos = [p for p in msg.get("photo") or [] if isinstance(p, dict) and p.get("file_id")]
    if photos:
        p = max(photos, key=lambda p: (p.get("file_size") or 0, (p.get("width") or 0) * (p.get("height") or 0)))
        return inbound.File("photo", p["file_id"], None, "image/jpeg", p.get("file_size"), DOWNLOAD_LIMIT)
    doc = msg.get("document")
    if isinstance(doc, dict) and doc.get("file_id"):
        return inbound.File("document", doc["file_id"], doc.get("file_name"), doc.get("mime_type"),
                            doc.get("file_size"), DOWNLOAD_LIMIT)
    return None


def leading_block_end(source, text):
    """Convert the expandable block just below the title from UTF-16 units to a character offset."""
    if not source.get("entities") or text != source.get("text"):
        return None
    start = tgfmt.size(text.partition("\n")[0]) + 1
    for entity in source["entities"]:
        if (entity.get("type") == "expandable_blockquote" and entity.get("offset") == start
                and isinstance(length := entity.get("length"), int) and length > 0):
            return len(text.encode("utf-16-le")[:2 * (start + length)].decode("utf-16-le", "ignore"))
    return None


def quote_of(msg):
    """The message this one replies to or quotes -> inbound.Quote, or None.
    The text is the quote when Telegram sends one (partial only if the sender picked it: is_manual), else the
    replied-to message's text or caption. A forwarded message counts as its origin's ("other"). media describes a
    photo/file/etc. ("[photo]", "[file: a.pdf]"). external_reply (a message from another chat) carries no text: only
    a selected quote and its media, and no message id."""
    inner = msg.get("reply_to_message")
    external = msg.get("external_reply")
    quote = msg.get("quote") if isinstance(msg.get("quote"), dict) else {}
    message_id = None
    if isinstance(inner, dict) and not inner.get("forum_topic_created"):
        source, message_id = inner, inner.get("message_id")
        sender = inner.get("from") or {}
        author = ("other" if inner.get("forward_origin") else "bot" if sender.get("is_bot") else
                  "owner" if str(sender.get("id", "")) == str((msg.get("from") or {}).get("id", "")) else "other")
        name = None if author != "other" else (origin_name(inner.get("forward_origin"))
                                               or sender.get("first_name") or sender.get("username"))
    elif isinstance(external, dict):
        source, author, name = external, "other", origin_name(external.get("origin"))
    else:
        return None
    text = (quote.get("text") or "").strip()
    partial = bool(text and quote.get("is_manual"))
    if not text:
        text = (source.get("text") or source.get("caption") or "").strip()
    doc = source.get("document")
    media = (f"[file: {doc.get('file_name') or 'unnamed'}]" if isinstance(doc, dict) else
             next((f"[{k.replace('_', ' ')}]" for k in MEDIA_KINDS if source.get(k)), None))
    if not text and not media:
        return None
    block_end = leading_block_end(source, text) if author == "bot" and not partial else None
    return inbound.Quote(author, name, text[:REPLY_TEXT_MAX], partial, media,
                         message_id if isinstance(message_id, int) else None, block_end)


def origin_name(origin):
    """A MessageOrigin (forward_origin / external_reply.origin) -> who wrote it, or None."""
    if not isinstance(origin, dict):
        return None
    user = origin.get("sender_user") or {}
    return (user.get("first_name") or user.get("username") or origin.get("sender_user_name")
            or (origin.get("chat") or origin.get("sender_chat") or {}).get("title"))


def reaction_labels(reactions):
    """A list of ReactionType -> short labels: the emoji itself, "[custom emoji]" (its picture isn't in the
    update), "[paid ⭐]"."""
    out = []
    for r in reactions if isinstance(reactions, list) else []:
        kind = r.get("type") if isinstance(r, dict) else None
        label = (r.get("emoji") if kind == "emoji" else "[custom emoji]" if kind == "custom_emoji" else
                 "[paid ⭐]" if kind == "paid" else None)
        if isinstance(label, str) and label.strip():
            out.append(label.strip()[:16])
    return tuple(out[:REACTIONS_MAX])


def reaction(r):
    """A user's reaction in their private chat with the bot or in a group. Telegram sends group ones only while the
    bot is an administrator there. An anonymous one has actor_chat and no user."""
    chat, user = r.get("chat") or {}, r.get("user") or {}
    actor, mid = str(user.get("id", "")), r.get("message_id")
    own = chat.get("type") == "private" and str(chat.get("id")) == actor
    if not (own or group_chat(chat)) or r.get("actor_chat") or not isinstance(mid, int):
        return None
    return inbound.Reaction(actor, Destination(PLATFORM, chat["id"]), mid, r.get("date"),
                            reaction_labels(r.get("new_reaction")), reaction_labels(r.get("old_reaction")))


def membership(change, order):
    """The bot's own membership in a group (my_chat_member)."""
    chat = change.get("chat")
    after, before = change.get("new_chat_member") or {}, change.get("old_chat_member") or {}
    bot, old_bot = after.get("user") or {}, before.get("user") or {}
    status = after.get("status")
    if (not group_chat(chat) or type(order) is not int or type(change.get("date")) is not int
            or bot.get("is_bot") is not True or type(bot.get("id")) is not int or old_bot.get("id") != bot["id"]
            or status not in BOT_STATUSES):
        return None
    can_pin = status == "administrator" and after.get("can_pin_messages") is True
    could_pin = before.get("status") == "administrator" and before.get("can_pin_messages") is True
    return inbound.Membership(
        actor=str((change.get("from") or {}).get("id", "")), destination=Destination(PLATFORM, chat["id"]),
        date=change["date"], order=order,
        present=status not in ("left", "kicked") and (status != "restricted" or after.get("is_member") is True),
        can_pin=can_pin,
        pin_changed=before.get("status") in ("administrator", "member", "restricted") and could_pin != can_pin)


def moved(msg, order=None):
    """A group became a supergroup: a service message with migrate_to_chat_id in the old group, and one with
    migrate_from_chat_id in the new one (either or both may come). -> inbound.Moved, or None."""
    chat = msg.get("chat")
    if not group_chat(chat):
        return None
    old, new = ((chat["id"], msg.get("migrate_to_chat_id")) if chat["type"] == "group" else
                (msg.get("migrate_from_chat_id"), chat["id"]))
    if not (group_id(old) and group_id(new) and old != new):
        return None
    return inbound.Moved(Destination(PLATFORM, old), Destination(PLATFORM, new), msg.get("date"), order)
