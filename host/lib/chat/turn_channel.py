"""What a chat platform must do for the bridge to run agent turns on it."""

from contextlib import contextmanager
from contextvars import ContextVar, copy_context
import threading
import time
from dataclasses import dataclass, field
from typing import BinaryIO, NotRequired, Protocol, TypedDict

from chat.owner_notice import DirectTarget, NoticeChannel


@dataclass
class TurnDelivery:
    """Pre-commit notices and cleanup share cancellation and any outstanding delivery delay."""
    interrupted: threading.Event
    not_before: float = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def defer(self, deadline):
        with self._lock:
            self.not_before = max(self.not_before, deadline)

    def elapsed(self, deadline):
        with self._lock:
            if self.not_before <= deadline:
                self.not_before = 0

    def wait(self):
        """Wait off the poll thread. A concurrent refusal can extend this deadline."""
        while (deadline := self.not_before) > 0:
            remaining = deadline - time.monotonic()
            if remaining > 0 and self.interrupted.wait(remaining):
                return True
            self.elapsed(deadline)
        return self.interrupted.is_set()


delivery = ContextVar("turn_delivery", default=None)


# Inline controls and feature ticks must not sleep through the next queue poll.
polling = ContextVar("bridge_polling", default=False)


@contextmanager
def poll_thread():
    binding = polling.set(True)
    try:
        yield
    finally:
        polling.reset(binding)


def wait_for_readiness(check, interrupted):
    """Release a cancelled turn while an already issued readiness check finishes.
    Only the turn worker may launch a provider or change conversation state.
    """
    if interrupted is None:
        return check()
    if interrupted.is_set():
        return None
    done = threading.Event()
    results = []

    def prepare():
        try:
            results.append(check())
        except Exception as error:  # noqa: BLE001 (propagate on the turn worker)
            results.append(error)
        finally:
            done.set()

    threading.Thread(target=copy_context().run, args=(prepare,), daemon=True).start()
    while not done.wait(0.05):
        if interrupted.is_set():
            return None
    result = results[0]
    if isinstance(result, Exception):
        raise result
    return result


class ShownPart(TypedDict):
    """One delivered part as the chat shows it. The idle notice edits the last part, so it must be able to send the
    same text again (html: how edit_text has to send it). It is saved in the chat state."""

    id: str | int
    text: str
    html: bool
    buttons: NotRequired[bool]  # override requested state after incomplete delivery


@dataclass(frozen=True)
class Answer:
    """What arrived of an agent's answer. Empty when nothing did. process_truncated: the channel showed only the
    newest part of the process (chat_reply.capped_process)."""

    ids: list = field(default_factory=list)
    parts: list[ShownPart] = field(default_factory=list)
    process_truncated: bool = False


@dataclass(frozen=True)
class Process:
    """The earlier assistant messages of an owner chat turn that go with its final answer (chat_reply.Reply).

    texts: the kept messages, oldest first, Markdown. joined: the whole answer as one Markdown text (the
    process, then the final answer, with the same label and notes), which a channel without a collapsible block
    sends instead of the final answer, and which the transcript store keeps."""

    texts: tuple[str, ...]
    joined: str


class Preview(Protocol):
    """A single attempt. Updates are disposable. Only finalize may deliver an authoritative answer."""

    trace_id: str

    def start(self) -> None: ...
    def working(self, text: str) -> None: ...
    def progress(self, text: str) -> None: ...
    def answer_delta(self, text: str, *, message: int | None = None) -> None:
        """A numbered message may become progress if the model goes on to use a tool."""
        ...
    def invalidate(self, message: int) -> None:
        """Discard the matching pending snapshot and keep Stop available."""
        ...
    def matches(self, token: str, message_id) -> bool: ...
    def cancel(self) -> None: ...
    def pause(self) -> None:
        """Freeze provider updates while keeping Stop available."""
        ...
    def supersede(self) -> None:
        """Retire this control before the next attempt starts displaying updates."""
        ...
    def abort(self, reason: str) -> None: ...
    def resolved(self, reply: str) -> None: ...
    def finalize(self, destination: DirectTarget, text: str, **options) -> Answer | None: ...


class TurnChannel(NoticeChannel, Protocol):
    """The notice channel plus the two things only a turn needs: answers and incoming files.

    The entry point makes one and passes it along. Chat, message and file ids belong to the platform: turn code saves
    them and hands them back, and never reads them."""

    platform: str  # the platform of this channel's text_turn.Destination
    label: str  # the platform's name in messages to the owner
    download_limit: int  # bytes of the largest file download() can fetch

    def preview(self, destination: DirectTarget, *, reply_to, trace_id, started) -> Preview | None:
        """Optional. Channels without this method keep ordinary delivery."""
        ...

    def send_answer(self, destination: DirectTarget, text: str, *, reply_to=None, buttons=None,
                    process: Process | None = None) -> Answer:
        """Send the agent's Markdown in as many messages as it needs, the first one replying to reply_to. buttons
        (owner_notice.CommandButtons, lib/chat/bridge_buttons.py reply_buttons()) go on the last part only; a tap
        on one comes back to the bridge as {"command": <its command>}. process (None when there is none): the
        turn's earlier messages; a channel with a collapsible block shows them in one, collapsed, before text
        (the final answer, shown in full); any other channel sends process.joined instead of text."""
        ...

    def download(self, file_id: str, out: BinaryIO) -> int:
        """Write an incoming file to out -> its size. Raises ValueError (refused, or over download_limit) or OSError
        (network). The owner sees the error's text, so it holds no secret."""
        ...
