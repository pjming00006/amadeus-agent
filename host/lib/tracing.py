#!/usr/bin/env python3
"""Agent tracing (schema v1, docs/ARCHITECTURE.md "Tracing"): trace ids and the agent-written events.

Every request (a Telegram chat turn, a scheduled task run, a dev job) gets a trace id ("t_" + 16 hex).
The bridge / dev-job runner export it to provider_chat as RA_TRACE_ID, so whatever the agent runs
inherits it; sudoers keeps it for the root ra-* tools (env_keep), which write their own action events.

Files (one JSON object per line, file name = the America/Los_Angeles date):
  /srv/agent/traces/turns/YYYY-MM-DD.jsonl    written as the agent user (this module): turn events,
                                              tg-send's action events. The agent could edit these.
  /srv/agent/traces/actions/YYYY-MM-DD.jsonl  written by root only (ra-email, ra-mail, ra-drive carry
                                              their own copy of the writer: they run as `python3 -I`)

Metadata only, never content: no message text, email bodies, subjects, file names or full addresses.
Writing an event never raises: a failure prints one warning to stderr.

Stdlib only and runnable with `python3 -I` (agentctl runs `tracing.py prune` as root).
RA_TRACES overrides the base directory (tests); the root tools ignore it.
"""

import argparse
import datetime
import json
import os
import pathlib
import re
import secrets
import sys
import time

V = 1
BASE = pathlib.Path("/srv/agent/traces")
TZ = "America/Los_Angeles"
KEEP_DAYS = 90
TRACE_ID = re.compile(r"t_[0-9a-f]{8,32}")
DAY_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl")
OUTCOMES = ("ok", "error", "limited", "aborted")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def new_trace_id():
    return "t_" + secrets.token_hex(8)


def valid_trace_id(value):
    """The id if it looks like one of ours, else None (RA_TRACE_ID comes from the agent's environment)."""
    value = value if isinstance(value, str) else ""
    return value if TRACE_ID.fullmatch(value) else None


def current_trace_id(environ=None):
    return valid_trace_id((os.environ if environ is None else environ).get("RA_TRACE_ID"))


def base_dir():
    return pathlib.Path(os.environ.get("RA_TRACES") or BASE)


def now():
    """Local time in TZ (with its offset); the system's local time if the zone data is missing."""
    try:
        import zoneinfo
        return datetime.datetime.now(zoneinfo.ZoneInfo(TZ))
    except Exception:  # noqa: BLE001
        return datetime.datetime.now().astimezone()


def stamp(t=None):
    return (t or now()).isoformat(timespec="milliseconds")


def append(kind, event, t=None):
    """Append one event to <base>/<kind>/<date>.jsonl. Never raises; returns True when written."""
    try:
        t = t or now()
        d = base_dir() / kind
        d.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(event, ensure_ascii=True, separators=(",", ":"), default=str) + "\n").encode()
        fd = os.open(d / f"{t:%Y-%m-%d}.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o644)
        try:
            os.write(fd, line)  # one write on O_APPEND: lines from concurrent writers don't interleave
        finally:
            os.close(fd)
        return True
    except Exception as e:  # noqa: BLE001 (tracing must never break the caller)
        print(f"tracing: warning: couldn't write a {kind} event ({e.__class__.__name__}: {e})", file=sys.stderr)
        return False


# ---- turn events (one per provider_chat call) ---------------------------------------------------

def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def _str(v, limit=200):
    return v[:limit] if isinstance(v, str) and v else None


def metrics_from_reply(stdout):
    """provider_chat's "metrics" object from its JSON line (the last line starting with "{"), or {}.
    The provider.sh maps its CLI's own result onto these keys (providers/claude claude_chat_json,
    providers/codex codex_parse)."""
    for line in reversed((stdout or "").strip().splitlines()):
        if line.startswith("{"):
            try:
                out = json.loads(line)
            except ValueError:
                return {}
            m = out.get("metrics") if isinstance(out, dict) else None
            return m if isinstance(m, dict) else {}
    return {}


def turn_event(trace_id, entry, provider, outcome, metrics=None, *, session_id=None, account=None, fallback=False,
               message_chars=None, attachments=0, wall_ms=None, reason=None, role=None, round=None, task_id=None,
               job_id=None, t=None):
    """The turn event (schema v1). metrics: metrics_from_reply(); unknown values stay null."""
    m = metrics if isinstance(metrics, dict) else {}
    usage = m.get("usage") if isinstance(m.get("usage"), dict) else {}
    return {
        "v": V, "ts": stamp(t), "trace_id": valid_trace_id(trace_id), "type": "turn",
        "entry": entry, "role": role, "round": _int(round), "task_id": _str(task_id, 64), "job_id": _str(job_id, 64),
        "provider": provider, "account": account, "model": _str(m.get("model")),
        "session_id": _str(session_id or m.get("session_id")),
        "duration_ms": _int(m.get("duration_ms")), "wall_ms": _int(wall_ms), "num_turns": _int(m.get("num_turns")),
        "total_cost_usd": _num(m.get("total_cost_usd")),
        "usage": {k: _int(usage.get(k)) for k in USAGE_KEYS},
        "outcome": outcome if outcome in OUTCOMES else "error", "reason": _str(reason, 40),
        "fallback": bool(fallback), "message_chars": _int(message_chars), "attachments": _int(attachments) or 0,
    }


def reply_failed(stdout):
    """True unless provider_chat's JSON line reports success (no line, bad JSON or "error" set)."""
    lines = [ln for ln in (stdout or "").strip().splitlines() if ln.startswith("{")]
    try:
        out = json.loads(lines[-1]) if lines else None
    except ValueError:
        return True
    return not isinstance(out, dict) or bool(out.get("error"))


def reply_outcome(stdout, limited):
    """(outcome, reason) of a provider_chat call that ran to the end."""
    if limited:
        return "limited", None
    return ("error", "provider_error") if reply_failed(stdout) else ("ok", None)


def write_bridge_turn(trace, session_id, outcome, reason, stdout, started):
    """The chat bridge's turn event. trace: {trace_id, entry, provider, account, fallback, attachments,
    message_chars, task_id}; started: time.monotonic() before the call."""
    trace = trace if isinstance(trace, dict) else {}
    return write_turn(trace.get("trace_id"), trace.get("entry") or "telegram", trace.get("provider"), outcome,
                      metrics_from_reply(stdout), session_id=session_id, account=trace.get("account"),
                      fallback=bool(trace.get("fallback")), message_chars=trace.get("message_chars"),
                      attachments=trace.get("attachments") or 0, reason=reason, task_id=trace.get("task_id"),
                      wall_ms=int((time.monotonic() - started) * 1000))


def write_turn(*args, **kwargs):
    """turn_event(...) appended to turns/. Never raises."""
    try:
        event = turn_event(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        print(f"tracing: warning: couldn't build a turn event ({e.__class__.__name__}: {e})", file=sys.stderr)
        return False
    return append("turns", event)


# ---- agent-side action events (tg-send; root tools write their own) ------------------------------

def write_action(tool, action, outcome, reason=None, **meta):
    """An action event written as the agent user (to turns/, so it can be forged: "writer": "agent")."""
    return append("turns", {"v": V, "ts": stamp(), "trace_id": current_trace_id(), "type": "action",
                            "writer": "agent", "tool": tool, "action": action, "outcome": outcome,
                            "reason": reason, "meta": meta})


# ---- retention ----------------------------------------------------------------------------------

def prune(base=None, keep_days=KEEP_DAYS, today=None):
    """Delete <base>/{turns,actions}/YYYY-MM-DD.jsonl older than keep_days (by the name's date).
    Returns the removed paths. Other files are left alone."""
    base = pathlib.Path(base or base_dir())
    today = today or now().date()
    cutoff = today - datetime.timedelta(days=keep_days)
    removed = []
    for kind in ("turns", "actions"):
        d = base / kind
        if not d.is_dir():
            continue
        for p in d.iterdir():
            m = DAY_FILE.fullmatch(p.name)
            if not m or not p.is_file() or p.is_symlink():
                continue
            try:
                day = datetime.date.fromisoformat(m.group(1))
            except ValueError:
                continue
            if day < cutoff:
                try:
                    p.unlink()
                    removed.append(p)
                except OSError as e:
                    print(f"tracing: warning: couldn't remove {p} ({e})", file=sys.stderr)
    return removed


def main(argv=None):
    p = argparse.ArgumentParser(prog="tracing.py", description="agent trace files")
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("prune", help=f"delete daily trace files older than {KEEP_DAYS} days")
    pr.add_argument("--base", default=str(BASE))
    pr.add_argument("--keep-days", type=int, default=KEEP_DAYS)
    sub.add_parser("new-id", help="print a new trace id")
    args = p.parse_args(argv)
    if args.cmd == "new-id":
        print(new_trace_id())
        return 0
    for path in prune(args.base, max(args.keep_days, 1)):
        print(f"removed {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
