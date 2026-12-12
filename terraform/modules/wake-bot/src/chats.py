"""Task destinations and chat lookups: the wake bot's platform-neutral port for the chats tasks deliver to.

Model:
  Destination  platform + chat_id. The chat id is opaque: only the platform's adapter interprets it. Two
               destinations are equal when platform and id text are (42 and "42" are the same chat); str() is the
               id's text, for records and answers.
  State        what the platform says about a chat now: title, reachable (True, False, or None when the platform
               couldn't be asked), moved_to (the Destination that replaced it, if any) and error (the platform's
               refusal text).

Stored form: a task keeps {"platform", "chat_id"} (to_stored / from_stored). chat_id has the platform's own value and
type. A task stored before "platform" existed has none, which means DEFAULT_PLATFORM.

Port (this module's functions; one adapter today, telegram_chats.py, in ADAPTERS): parse a chat id, private, title,
owner_chats, owner_in and state. The adapter is picked by platform: parse's and owner_chats' argument (a request's
"platform", none: DEFAULT_PLATFORM), a destination's own platform for the rest. A platform with no adapter has no
chats: parse and owner_chats give none, and the lookups answer as for a chat nobody can reach (not private, no
title, owner not in it, State with reachable None and an error), so it is refused, never sent to another platform.
Lookups never raise for a platform refusal. What to do with the answers (which tasks move, what
is recorded or refused) stays in tasks.py. The message that a group has a new id comes in as inbound.Moved.
"""

from dataclasses import dataclass
import importlib

DEFAULT_PLATFORM = "telegram"
ADAPTERS = {"telegram": "telegram_chats"}  # platform -> adapter module, imported lazily (it imports handler and this)


@dataclass(frozen=True, eq=False)
class Destination:
    platform: str
    chat_id: object

    def __str__(self):
        return "" if self.chat_id is None else str(self.chat_id)

    def __eq__(self, other):
        if not isinstance(other, Destination):
            return NotImplemented
        return (self.platform, str(self)) == (other.platform, str(other))

    def __hash__(self):
        return hash((self.platform, str(self)))


@dataclass(frozen=True)
class State:
    title: str | None = None
    reachable: bool | None = None
    moved_to: Destination | None = None
    error: str | None = None


def from_stored(task):
    """Where a stored task delivers."""
    return Destination(task.get("platform") or DEFAULT_PLATFORM, task.get("chat_id"))


def to_stored(destination):
    """The task fields that keep a destination."""
    return {"platform": destination.platform, "chat_id": destination.chat_id}


def adapter(platform):
    """The adapter module for a platform, or None when there is none."""
    name = ADAPTERS.get(platform) if isinstance(platform, str) else None
    return importlib.import_module(name) if name else None


def supported(platform):
    """There is an adapter for this platform."""
    return adapter(platform) is not None


def parse(value, platform=DEFAULT_PLATFORM):
    """A chat id from a request, command or tap on that platform -> Destination, or None when it isn't a well-formed
    id or the platform has no adapter."""
    a = adapter(platform)
    return a.parse(value) if a else None


def private(destination):
    """A one-person chat with the bot, not a group."""
    a = adapter(destination.platform)
    return a.private(destination) if a else False


def title(destination):
    """A group's title; None for a private chat or when the platform doesn't say."""
    a = adapter(destination.platform)
    return a.title(destination) if a else None


def owner_chats(platform=DEFAULT_PLATFORM):
    """The allowlisted users' private chats with the bot on that platform."""
    a = adapter(platform)
    return a.owner_chats() if a else []


def owner_in(destination):
    """An allowlisted user can read this chat: their own private chat, or a group the platform says they're in."""
    a = adapter(destination.platform)
    return a.owner_in(destination) if a else False


def state(destination, *, follow=True):
    """The chat's State. follow=False: don't look for a replacement (moved_to stays None)."""
    a = adapter(destination.platform)
    if a is None:
        return State(error=f"no chat adapter for platform {str(destination.platform)[:40]!r}")
    return a.state(destination, follow=follow)
