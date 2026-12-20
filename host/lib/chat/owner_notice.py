"""Synchronous host notices addressed to logical destinations."""

from dataclasses import dataclass
from threading import Event
from typing import TYPE_CHECKING, Protocol

from chat import DEFAULT_PLATFORM, configured_notice_adapter
from chat.text_turn import Destination, MessageRef

if TYPE_CHECKING:
    from chat.chat_delivery import Fallback


class DeliveryError(Exception):
    """The channel could not be configured or refused the delivery."""


@dataclass(frozen=True)
class Private:
    """The configured owner when no private destination is given."""

    owner: str | int | None


@dataclass(frozen=True)
class Origin:
    """A turn's channel destination or a chat reference from existing host state."""

    chat: Destination | str | int


@dataclass(frozen=True)
class Dev:
    default: str | int | None
    owner: str | int | None
    job_id: str


@dataclass(frozen=True)
class NamedGroup:
    title: str
    owner: str | int


@dataclass(frozen=True)
class CommandButton:
    """A card button that sends a neutral command and its token to the bridge."""
    label: str
    command: str
    token: str


@dataclass(frozen=True)
class SendFailure:
    reason: str
    code: str
    moved_to: str | None


@dataclass(frozen=True)
class Delivery:
    ids: list | None
    destination: Destination | None = None
    failure: SendFailure | None = None
    failed: bool = False
    reason: str | None = None
    moved_to: str | None = None
    fell_back: bool = False
    asked: str = ""
    fallback: "Fallback | None" = None
    parts: tuple = ()  # delivered message payloads when the adapter supplies them
    unconfirmed: bool = False  # a send may have landed, never replay it
    retry_after: int = 0

    @property
    def may_have_arrived(self):
        """Never replay an uncertain send or a sequence with confirmed parts."""
        return self.unconfirmed or bool(self.ids)

    @property
    def complete(self):
        """All parts confirmed. A partial delivery still has IDs for indexing."""
        return bool(self.ids) and not self.failed

    @property
    def messages(self):
        return tuple(MessageRef(self.destination, str(mid)) for mid in self.ids or ())

    @property
    def chat_id(self):
        return self.destination.chat_id if self.destination else ""


@dataclass(frozen=True)
class CardResult:
    """The exact outcome of one card send or edit (a single, unsplit, silent message), e.g. to pin it."""

    ok: bool
    message: MessageRef | None
    moved_to: int | None
    missing: bool
    definitively_refused: bool
    recheck_permission: bool
    description: str | None


NoticeTarget = Private | Origin | Dev | NamedGroup
DirectTarget = Private | Origin


class NoticeChannel(Protocol):
    """A channel resolves logical destinations and returns scoped references for later edits."""

    def send_text(self, destination: NoticeTarget, text: str, *, trace_id=None, reply_to=None,
                  buttons=None, markdown=False, silent=False, title=None) -> Delivery: ...

    # A None edit result withholds a replacement send (unknown outcome or cooldown).
    def edit_notice(self, message: MessageRef, text: str) -> bool | None: ...

    def finish_card(self, message: MessageRef, text: str, footer: str, *, presentation=None) -> bool | None: ...

    def edit_text(self, destination: DirectTarget, message_id, text: str, *, html=False, buttons=None) -> bool | None: ...

    # Set a sent message's buttons, its text untouched: None removes them; CommandButtons (one row, or rows of them)
    # replace them.
    def edit_buttons(self, destination: DirectTarget, message_id, buttons=None) -> bool: ...

    # A card the caller keeps (and may pin): one unsplit, silent message, no link previews, and the exact result.
    # markdown=True: the text is Markdown (**bold**, md_escape()'d literal text); otherwise plain text whose first
    # line is the title, shown bold. edit_card(buttons=None) on a plain card removes its buttons.
    def send_card(self, destination: DirectTarget, text: str, *, markdown=False) -> CardResult: ...

    def edit_card(self, destination: DirectTarget, message_id, text: str, *, markdown=False,
                  buttons=None) -> CardResult: ...

    # The whole Markdown card as this platform draws it (no cut at the message limit), e.g. to compare it with a
    # card saved in that form.
    def render_card(self, text: str) -> str: ...

    def typing_while(self, destination: DirectTarget, stop: Event) -> None: ...

    def message_ref(self, destination: DirectTarget, message_id) -> MessageRef: ...

    def send_file(self, destination: DirectTarget, name: str, data: bytes, *, caption=None, meta=None) -> str: ...

    # Some callers select a dev route before queuing a turn or inspecting an existing card.
    def dev_route(self, default, owner) -> tuple[str | int | None, "Fallback | None"]: ...

    def send_dev(self, chat, text: str, owner, what, fallback=None, *, trace_id=None, reply_to=None,
                 buttons=None, markdown=False, silent=False, title=None) -> Delivery: ...


def worker_channel() -> tuple[NoticeChannel | None, str | None]:
    """Return the configured notice sender and default private chat, if available."""
    return configured_notice_adapter().worker_channel()


def send_file(destination: DirectTarget, name: str, data: bytes, *, caption=None, meta=None,
              platform=DEFAULT_PLATFORM) -> str:
    """Send file bytes already cleared by the caller's file policy, through that chat platform's adapter."""
    adapter = configured_notice_adapter(platform)
    if adapter is None:  # never another platform's chat instead
        raise DeliveryError(f"no notice adapter for chat platform {platform!r}")
    return adapter.send_configured_file(destination, name, data, caption=caption, meta=meta)
