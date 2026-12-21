"""An optional, lossy side channel for one interactive provider attempt. stdout remains authoritative."""

from contextlib import contextmanager
import socket
import threading

import host_config
from chat import owner_notice, public_text, turn_channel
from tracing import tracing


def retire(turn, preview):
    if preview:
        try:
            preview.abort(turn.abort_reason if turn.aborted else "superseded")
        except Exception:  # noqa: BLE001
            tracing.write_action("bridge", "bridge.preview", "error", "cleanup_failed", preview.trace_id)


def discard(turn, *, continuing=False):
    with turn.lock:
        preview, turn.preview = turn.preview, None
        if not continuing:
            control, turn.stop_control = turn.stop_control, None
    if not continuing:
        retire(turn, control)
    elif preview:
        # Only freeze updates. Keep the visible control until another attempt
        # takes over, including during preflight and the switch notice.
        try:
            preview.pause()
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
    binding = turn_channel.delivery.set(turn_channel.TurnDelivery(turn.interrupted))
    try:
        yield
    finally:
        discard(turn)
        turn_channel.delivery.reset(binding)
        turn.preview_channel = None


def receive(reader, done, preview):
    """One datagram per public event. No backpressure on the provider or reads of its stderr."""
    answer = partial = ""
    message = 0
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
                    if text != partial and text.strip() and len(text) <= 4096 and public_text.allowed(text):
                        preview.progress(text)
                elif kind == b"clear" and partial and data == str(message).encode():
                    preview.invalidate(message)
                    message, partial = message + 1, ""
                elif kind == b"partial":
                    # Snapshots survive a lost datagram. A fresh message starts a new
                    # answer candidate, even if it shares a prefix with the last one.
                    number, _, payload = data.partition(b" ")
                    if not number.isdigit() or len(number) > 3 or int(number) < message:
                        continue
                    text = payload.decode()
                    prefix = partial if int(number) == message else ""
                    if (text.strip() and len(text) <= 4096 and text.startswith(prefix) and text != prefix
                            and public_text.allowed(text, partial=True)):
                        message, partial = int(number), text
                        preview.answer_delta(text[len(prefix):], message=message)
                elif kind == b"delta" and answer is not None:
                    # A gap permanently retires this answer stream. Independent completed
                    # progress messages are still useful.
                    index, _, payload = data.partition(b" ")
                    if index != str(sequence).encode() or not payload:
                        answer = None
                        continue
                    sequence += 1
                    answer += payload.decode()
                    if len(answer) > 4096 or public_text.blocked(answer):
                        answer = None
                    elif public_text.ready(answer, partial=True):
                        preview.answer_delta(answer[sent:])
                        sent = len(answer)
            except UnicodeDecodeError:
                answer = None
            except Exception:  # noqa: BLE001 (preview errors never affect the provider contract)
                tracing.write_action("bridge", "bridge.preview", "error", "bad_update", preview.trace_id)
                return


def open_preview(turn, trace_id):
    """Bind Stop before a slow login or model readiness check."""
    if not turn.preview_channel or turn.aborted:
        return None
    try:
        body = turn.body or {}
        preview = turn.preview_channel.preview(owner_notice.Origin(body.get("chat_id", turn.key)),
                                               reply_to=body.get("message_id"), trace_id=trace_id,
                                               started=turn.started_at)
        if preview is None:
            return None

        def activate():
            # Keep the old token valid during cleanup, including flood waits.
            # The new writer can already collect the latest provider update.
            if old:
                try:
                    old.supersede()
                except Exception:  # noqa: BLE001
                    tracing.write_action("bridge", "bridge.preview", "error", "cleanup_failed", old.trace_id)
            with turn.lock:
                turn.stop_control = preview
                if turn.aborted:
                    preview.cancel()
                else:
                    preview.start()

        with turn.lock:
            old, turn.preview = turn.stop_control, preview
        if old:
            handover = threading.Thread(target=activate, daemon=True)
            handover.start()
            turn.handover = handover
        else:
            activate()
        return preview
    except Exception:  # noqa: BLE001
        tracing.write_action("bridge", "bridge.preview", "error", "start_failed", trace_id)
        return None


@contextmanager
def launch(turn, extra, trace_id):
    """Install a fresh writer only for this process group. A detached child cannot hold collect() open."""
    channel = getattr(turn, "preview_channel", None)
    extra["RA_PROGRESS_FD"] = None
    if not channel or turn.aborted:
        yield {}
        return
    reader = writer = None
    done = threading.Event()
    try:
        options = {}
        try:
            reader, writer = socket.socketpair(type=socket.SOCK_DGRAM)
            writer.setblocking(False)
            preview = turn.preview or open_preview(turn, trace_id)
            if preview is not None and not turn.aborted:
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
        # The caller parses and publishes retry eligibility inside this scope.
        # Only delivery waits for cleanup. Stop still interrupts the old control.
        if turn.handover:
            turn.handover.join()
            turn.handover = None
