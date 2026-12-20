"""An optional, lossy side channel for one interactive provider attempt. stdout remains authoritative."""

from contextlib import contextmanager
import socket
import threading
import time

import host_config
from chat import owner_notice, public_text, turn_channel
from tracing import tracing


def discard(turn, *, continuing=False):
    with turn.lock:
        preview, turn.preview = turn.preview, None
    if preview:
        try:
            deadline = preview.abort(turn.abort_reason if turn.aborted else "superseded")
            # Retire the writer. The turn retains its Stop control through the
            # cooldown, until the next attempt binds its own or the turn ends.
            if continuing and deadline:
                turn.interrupted.wait(max(0, deadline - time.monotonic()))
        except Exception:  # noqa: BLE001
            tracing.write_action("bridge", "bridge.preview", "error", "cleanup_failed", preview.trace_id)


@contextmanager
def interactive(turn, channel, msg):
    """Only ordinary inbound messages get here. Keep the setting across every fallback."""
    if turn.kind == "chat" and not msg.get("command") and getattr(channel, "preview", None):
        key = f"{channel.platform}_streaming"
        try:
            store, state = host_config.owner_settings_snapshot()
            if store.effective(key, state)[0] == "on":
                turn.preview_channel = channel
        except Exception:  # noqa: BLE001 (offline or unregistered platform: final answer only)
            pass
    binding = turn_channel.interruption.set(turn.interrupted if turn.preview_channel else None)
    try:
        yield
    finally:
        turn_channel.interruption.reset(binding)
        discard(turn)
        turn.preview_channel = turn.stop_control = None


def receive(reader, done, preview):
    """One datagram per public event. No backpressure on the provider or reads of its stderr."""
    answer = ""
    sent = sequence = 0
    with reader:
        reader.settimeout(0.2)
        while not done.is_set():
            try:
                frame = reader.recv(16384 + 16)
                if done.is_set():
                    return
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                kind, _, data = frame.partition(b" ")
                if kind == b"progress":
                    text = data.decode()
                    if text.strip() and len(text) <= 4096 and public_text.allowed(text):
                        preview.progress(text)
                elif kind == b"delta" and answer is not None:
                    # A gap permanently retires this answer stream. Independent completed
                    # progress messages are still useful.
                    index, _, payload = data.partition(b" ")
                    if index != str(sequence).encode() or not payload:
                        answer = None
                        continue
                    sequence += 1
                    answer += payload.decode()
                    if len(answer) > 4096 or not public_text.allowed(answer):
                        answer = None
                    elif public_text.allowed(answer, partial=True):
                        preview.answer_delta(answer[sent:])
                        sent = len(answer)
            except UnicodeDecodeError:
                answer = None
            except Exception:  # noqa: BLE001 (preview errors never affect the provider contract)
                tracing.write_action("bridge", "bridge.preview", "error", "bad_update", preview.trace_id)
                return


@contextmanager
def launch(turn, extra, trace_id):
    """Install a fresh writer only for this process group. A detached child cannot hold collect() open."""
    channel = getattr(turn, "preview_channel", None)
    extra["RA_PROGRESS_FD"] = None
    if not channel or turn.aborted:
        yield {}
        return
    discard(turn, continuing=True)
    if turn.aborted:
        yield {}
        return
    reader = writer = None
    done = threading.Event()
    try:
        options = {}
        try:
            reader, writer = socket.socketpair(type=socket.SOCK_DGRAM)
            writer.setblocking(False)
            body = turn.body or {}
            preview = channel.preview(owner_notice.Origin(body.get("chat_id", turn.key)),
                                      reply_to=body.get("message_id"), trace_id=trace_id,
                                      started=turn.started_at)
            if preview is not None:
                with turn.lock:
                    turn.preview = preview
                    turn.stop_control = preview.matches
                    if turn.aborted:
                        preview.cancel()
                threading.Thread(target=receive, args=(reader, done, preview), daemon=True).start()
                reader = None  # the receiver owns it now
                extra["RA_PROGRESS_FD"] = str(writer.fileno())
                options["pass_fds"] = (writer.fileno(),)
        except Exception:  # noqa: BLE001
            tracing.write_action("bridge", "bridge.preview", "error", "start_failed", trace_id)
        yield options
    finally:
        done.set()
        if writer:
            writer.close()
        if reader:
            reader.close()
