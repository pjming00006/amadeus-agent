"""An optional, lossy side channel for one interactive provider attempt. stdout remains authoritative."""

from contextlib import contextmanager
import html
import re
import socket
import threading
import time

import host_config
from chat import chat_reply, owner_notice
from ra_common import transcript_scrub
from tracing import tracing

# Reject control messages even inside public text. Only the provider adapter may select public fields.
CONTROL = re.compile(
    r"<\||</?(?:think(?:ing)?|analysis|reasoning|tool(?:_call|_result|_use)?|system|debug|developer|prompt|function_calls)\b"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY", re.I)
PRIVATE = re.compile(
    r"NO_UPDATE|\[(?:Now|Chat|Context):"
    r"|(?:^|\n)\s*(?:\[?debug\b|traceback|API Error|system prompt|developer message|tool (?:input|output))"
    r"|^\s*[\[{][\s\S]*[\x22'](?:role|type)[\x22']\s*:"
    r"|\bBearer\b(?=\s|<|\x60|\*)|\bsk-[\w-]{10,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", re.I)

# Reject the assignment before the value arrives. The transcript scrubber can
# also recognize an AWS secret with just whitespace between the name and value.
ASSIGNMENT = re.compile(
    r"\baws_secret(?:_access_key)?\b"
    r"|(?:(?:api|access|private)[_ -]?key|password|passwd|secret(?:[_ -]?(?:access[_ -]?)?key)?|token|authorization)"
    r"""\\?["']?\s*[:=]""", re.I)

# Hold even a split prefix, and digits up to and including a possible card group separator.
# Never release a suffix after dropping a delta (it could be the body of a reasoning block or a key).
TOKEN_STARTS = ("github_pat_", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "sk-", "xox", "AKIA", "ASIA", "AIza", "ya29.")
PARTIAL_STARTS = sorted({re.escape(token[:i]) for token in TOKEN_STARTS for i in range(1, len(token))})
PENDING = re.compile(
    rf"(?:<[^>]*|\[[^\]]*|(?<![a-z0-9])(?:{'|'.join(PARTIAL_STARTS)})"
    rf"|(?:{'|'.join(map(re.escape, TOKEN_STARTS))})[\w-]*"
    r"|\d[ -]?|\d{6,16}:[\w-]*|-----BEGIN [A-Z0-9 ]*|\bNO_\w*)\Z", re.I)


def candidates(text):
    plain = re.sub(transcript_scrub.MARKUP, "", html.unescape(text), flags=re.I)
    return (text, plain) if plain != text else (text,)


def unsafe(text):
    return (ASSIGNMENT.search(text) or PRIVATE.search(text) or chat_reply.usage_limit(text)
            or transcript_scrub.scrub_counted(text)[1])


def discard(turn, *, continuing=False):
    with turn.lock:
        preview, turn.preview = turn.preview, None
    if preview:
        try:
            deadline = preview.abort(turn.abort_reason if turn.aborted else "superseded")
            # Retire the text and Stop token immediately. Only the turn worker waits,
            # before it can issue a limit/switch notice or open the next preview.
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
    try:
        yield
    finally:
        discard(turn)
        turn.preview_channel = None


def receive(reader, done, preview):
    """One datagram per public event. No backpressure on the provider or reads of its stderr."""
    answer = ""
    sent = 0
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
                if not text:
                    continue
                if kind == b"delta":
                    answer += text
                    if len(answer) > 4096:
                        return
                    text = answer
                elif kind != b"progress":
                    continue
                forms = candidates(text)
                if any(CONTROL.search(value) for value in forms):
                    return  # a later block may still belong to this control sequence
                if any(unsafe(value) for value in forms):
                    if kind == b"delta":
                        return
                    continue
                if kind == b"progress":
                    preview.progress(text)
                elif not any(PENDING.search(value) for value in forms):
                    preview.answer_delta(answer[sent:])
                    sent = len(answer)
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
