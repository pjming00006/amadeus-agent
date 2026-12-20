"""An optional, lossy side channel for one interactive provider attempt. stdout remains authoritative."""

from contextlib import contextmanager
import re
import socket
import threading

import host_config
from chat import chat_reply, owner_notice
from tracing import tracing

# Reject control messages even inside public text. Only the provider adapter may select public fields.
PRIVATE = re.compile(
    r"NO_UPDATE|<\|[^>]*\||</?(?:think(?:ing)?|analysis|reasoning|tool(?:_call|_result)?|system|debug)\b"
    r"|(?:^|\n)\s*(?:\[?debug\b|traceback|API Error|system prompt|developer message|tool (?:input|output))"
    r"|</?(?:system-reminder|developer|prompt|tool_use|function_calls)\b|^\s*[\[{].*[\x22'](?:role|type)[\x22']\s*:"
    r"|(?:api[_ -]?key|password|secret|token|authorization)\s*[:=]|\bBearer\s+|\bsk-[\w-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", re.I)


def discard(turn):
    with turn.lock:
        preview, turn.preview = turn.preview, None
    if preview:
        try:
            preview.abort()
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
    try:
        yield
    finally:
        discard(turn)
        turn.preview_channel = None


def receive(reader, done, preview):
    """One datagram per public event. No backpressure on the provider or reads of its stderr."""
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
                text = data.decode()
                if not text or PRIVATE.search(text) or chat_reply.NOW_LINE.match(text) or chat_reply.usage_limit(text):
                    continue
                if kind == b"progress":
                    preview.progress(text)
                elif kind == b"delta":
                    preview.answer_delta(text)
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
    discard(turn)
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
