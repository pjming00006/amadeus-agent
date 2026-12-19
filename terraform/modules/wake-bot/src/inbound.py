"""Incoming chat events: what the wake bot's rules (inbound_rules.py) know about something that happened in a chat.

A platform's adapter (telegram_inbound.py is the only one) turns a verified request into one of these, or into None
for what the bot ignores. Button taps are not here yet: cards.Tap covers owner cards, and the host's own buttons still
reach handler.py as the platform sent them.

In every event, actor is the platform's user id as text ("" when it names nobody), destination a chats.Destination,
and file and message ids are opaque. date is the platform's time of the event in seconds. order is the platform's
increasing number for it (None if it gave none): date and order together put events in sequence.
"""

from dataclasses import dataclass

from chats import Destination


@dataclass(frozen=True)
class File:
    """A photo or document: what the host needs to download it, never the bytes."""
    kind: str  # "photo" or "document"
    file_id: str
    name: str | None = None
    mime: str | None = None
    size: int | None = None
    limit: int | None = None  # the most bytes the platform lets a bot download


@dataclass(frozen=True)
class Quote:
    """The message this one answers, as context only: a command is never read from it."""
    author: str  # "bot", "owner" (the sender's own message) or "other"
    name: str | None  # who wrote it, when author is "other"
    text: str
    partial: bool  # the sender picked this part of the text
    media: str | None  # a label such as "[photo]"
    message_id: object = None  # only for a message in the same chat
    leading_block_end: int | None = None  # character offset after a collapsed block above the answer


@dataclass(frozen=True)
class Message:
    actor: str
    destination: Destination
    text: str  # with a file, its caption
    message_id: object = None
    date: int | None = None
    order: int | None = None
    group: bool = False  # a group, not a private chat
    as_chat: bool = False  # posted under a group's or channel's identity, not the actor's own
    file: File | None = None
    album: str | None = None  # the same id on every file sent together
    replies: bool = False  # it answers or quotes a message, even one that left nothing to put in quote
    quote: Quote | None = None
    quoted_or_forwarded: bool = False


@dataclass(frozen=True)
class Reaction:
    """The actor's reactions to one message changed. now and before are short labels: what is there after the
    change, and what was there before it."""
    actor: str
    destination: Destination
    message_id: object
    date: int | None
    now: tuple = ()
    before: tuple = ()


@dataclass(frozen=True)
class Membership:
    """The bot's own place in a group changed."""
    actor: str
    destination: Destination
    date: int
    order: int
    present: bool  # the bot is in the group now
    can_pin: bool
    pin_changed: bool  # it was already there, and may pin now but not before, or the other way round


@dataclass(frozen=True)
class Moved:
    """A group has a new id. Only a claim that anyone could have sent: check it with chats.state(old)."""
    old: Destination
    new: Destination
    date: int | None = None
    order: int | None = None
