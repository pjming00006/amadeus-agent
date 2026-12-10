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

Port (this module's functions; one adapter today, telegram_chats.py): parse a chat id, private, title, owner_chats,
owner_in, state, and parse_move. Lookups never raise for a platform refusal. What to do with the answers (which
tasks move, what is recorded or refused) stays in tasks.py.
"""

from dataclasses import dataclass

DEFAULT_PLATFORM = "telegram"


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


def _adapter():
    import telegram_chats  # the only adapter; imported lazily (it imports handler and this module)
    return telegram_chats


def parse(value):
    """A chat id from a request, command or tap -> Destination, or None when it isn't a well-formed id."""
    return _adapter().parse(value)


def private(destination):
    """A one-person chat with the bot, not a group."""
    return _adapter().private(destination)


def title(destination):
    """A group's title; None for a private chat or when the platform doesn't say."""
    return _adapter().title(destination)


def owner_chats():
    """The allowlisted users' private chats with the bot."""
    return _adapter().owner_chats()


def owner_in(destination):
    """An allowlisted user can read this chat: their own private chat, or a group the platform says they're in."""
    return _adapter().owner_in(destination)


def state(destination, *, follow=True):
    """The chat's State. follow=False: don't look for a replacement (moved_to stays None)."""
    return _adapter().state(destination, follow=follow)


def parse_move(message):
    """The platform's "this group has a new id" message -> (old, new) destinations, or None. Only a claim: check it
    with state(old)."""
    return _adapter().parse_move(message)
