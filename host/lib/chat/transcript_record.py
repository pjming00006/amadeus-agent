"""Best-effort append of a finished turn, through the protected host writer."""

import os
import subprocess

from chat import channel_platform, chat_kind
from ra_common import transcript_format
from ra_common.activity_event import now_ts
from tracing import tracing

TIMEOUT = 5


def reply_outcome(trace, *, limited=False, delivered=False):
    if limited or trace.get("outcome") == "limited":
        return "refused"
    if trace.get("outcome") in ("error", "aborted", "refused"):
        return trace["outcome"]
    return "ok" if delivered else "delivery_failed"


def delivered_text(parts, fallback, process=None):
    """Use continuous text when the adapter provides it. None signals incomplete delivery. process
    (turn_channel.Process): an answer with earlier messages keeps its joined text (the final answer and the kept
    earlier messages, as a channel without a collapsible block sends it), whatever the channel showed."""
    if not parts:
        return process.joined if process else fallback
    if "transcript_text" in parts[0]:
        text = parts[0]["transcript_text"]
        return process.joined if process and text is not None else text
    return process.joined if process else "\n".join(part["text"] for part in parts)


def _append(payload, trace_id):
    result = subprocess.run(["sudo", "-n", "/usr/local/bin/ra-transcript", "append"],
                            input=payload, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=dict(os.environ, RA_TRACE_ID=trace_id), timeout=TIMEOUT, check=False)
    return result.returncode


def record(channel, chat_id, kind, trace, user_text, *, agent=None, profile_id=None, conv_id=None,
           reply_text="", outcome, paths=(), attachment_count=0):
    """Append one record. The channel, its state and its reply are independent of the append result."""
    trace_id = tracing.valid_trace_id(trace.get("trace_id")) or tracing.new_trace_id()
    platform = channel_platform(channel)
    kind = "mail" if kind == "peer_mail" else kind
    try:
        chat_id = str(chat_id)
        if outcome == "ok" and reply_text is None:
            outcome = "delivery_failed"
        data = {
            "v": 1, "ts": now_ts(), "platform": platform, "chat_id": chat_id, "kind": kind,
            "chat_kind": chat_kind.classify(platform, chat_id),
            "conv_id": conv_id or "", "agent": agent or "", "profile_id": profile_id or "", "trace_id": trace_id,
            "user_text": user_text, "reply_text": reply_text if outcome == "ok" else "",
            "outcome": outcome, "attachments": {"count": max(attachment_count, len(paths)), "paths": list(paths)},
        }
        payload = transcript_format.encode(data)
        if len(payload) > transcript_format.INPUT_BYTES:
            # Scrub the full text before making any cuts. The root writer still scrubs every record.
            transcript_format.scrub_text(data)
            payload = transcript_format.capped(data)
        reason = "helper_failed" if _append(payload, trace_id) else None
    except subprocess.TimeoutExpired:
        reason = "timeout"
    except OSError:
        reason = "helper_unavailable"
    except (TypeError, ValueError):
        reason = "invalid_record"
    tracing.write_action("bridge", "bridge.transcript", "error" if reason else "ok", reason, trace_id)
