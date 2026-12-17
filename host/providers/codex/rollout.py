"""The context window, size and model Codex used on a session's last turn, from its rollout file.

`codex exec --json` doesn't print the window; the session's rollout (<CODEX_HOME>/sessions/YYYY/MM/DD/
rollout-<time>-<session id>.jsonl) does, in its token_count events:
  {"type": "event_msg", "payload": {"type": "token_count", "info": {"model_context_window": 475000,
   "last_token_usage": {"input_tokens": ..., "cached_input_tokens": ...}, ...}}}
The newest one wins. last_token_usage is one model call (cached tokens are part of input_tokens), so its
input_tokens is the context size; the turn's usage sums every call of the turn, compaction calls included.
The model is in the turn_context event each turn starts with (exec --json has no model field), and the
turn's own tokens in its token_usage_record events (exec's turn.completed usage is the thread's running total):
  {"type": "turn_context", "payload": {"turn_id": "...", "model": "<model id>", ...}}
  {"type": "token_usage_record", "payload": {"turn_id": "...", "turn_token_usage": {"input_tokens": ...,
   "cached_input_tokens": ..., "output_tokens": ...}, "thread_token_usage": {...}}}
The newest turn wins (checked on real rollouts, Codex CLI 0.173.0).

Usage: python3 -I rollout.py CODEX_HOME SESSION_ID -> one JSON line {"context_window", "context_tokens",
"model", "turn_usage"} (null when unknown). Stdlib only; reads at most TAIL_MAX bytes of one file.
"""

import json
import pathlib
import re
import sys

SESSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z-]{7,63}")
TAIL = 1 << 20
TAIL_MAX = 32 << 20
MAX_TOKENS = 2**31
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}")
UNKNOWN = {"context_window": None, "context_tokens": None, "model": None, "turn_usage": None}


def count(value, minimum=0):
    return value if type(value) is int and minimum <= value <= MAX_TOKENS else None


def rollout_file(home, session):
    """The session's newest rollout file, or None."""
    if not SESSION.fullmatch(session or ""):
        return None
    try:
        files = list((pathlib.Path(home) / "sessions").rglob(f"rollout-*{session}.jsonl"))
        return max(files, key=lambda p: p.stat().st_mtime) if files else None
    except OSError:
        return None


def from_lines(lines):
    """{"context_window", "context_tokens"} from the newest token_count event in lines (oldest first)."""
    for line in reversed(lines):
        if not any(label in line for label in (b'"token_count"', b'"task_started"', b'"turn_started"')):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "event_msg":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("type") in ("task_started", "turn_started"):
            return {"context_window": None, "context_tokens": None}
        info = payload.get("info") if payload.get("type") == "token_count" else None
        if not isinstance(info, dict):
            continue
        last = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
        window = count(info.get("model_context_window"), 1024)
        return {"context_window": window, "context_tokens": count(last.get("input_tokens"))}
    return None


def turn_from_lines(lines):
    """(model, usage) of the newest turn in lines (oldest first): its turn_context's model, and the turn's own
    tokens from its newest token_usage_record (turn_token_usage; the exec stream's usage is the thread's running
    total). Either is None when unknown; (None, None) when no turn_context is in lines."""
    record = None
    for line in reversed(lines):
        is_record = b'"token_usage_record"' in line
        if not is_record and b'"turn_context"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        payload = event.get("payload") if isinstance(event, dict) else None
        if not isinstance(payload, dict):
            continue
        if event.get("type") == "token_usage_record" and record is None:
            record = payload
        elif event.get("type") == "turn_context":
            model = payload.get("model")
            model = model if isinstance(model, str) and MODEL.fullmatch(model) else None
            if record is None or record.get("turn_id") != payload.get("turn_id") or payload.get("turn_id") is None:
                return model, None
            used = record.get("turn_token_usage") if isinstance(record.get("turn_token_usage"), dict) else {}
            usage = {k: count(used.get(k)) for k in ("input_tokens", "cached_input_tokens", "output_tokens")}
            return model, (usage if None not in (usage["input_tokens"], usage["output_tokens"]) else None)
    return None, None


def observe(home, session):
    path = rollout_file(home, session)
    if path is None:
        return dict(UNKNOWN)
    turn = (None, None)
    size = TAIL
    try:
        with path.open("rb") as f:
            total = f.seek(0, 2)
            while True:
                start = max(0, total - size)
                f.seek(start)
                lines = f.read().splitlines()
                if start:
                    lines = lines[1:]  # a partial first line
                found = from_lines(lines)
                turn = turn_from_lines(lines)
                if (found and turn[0]) or not start or size >= TAIL_MAX:
                    break
                size *= 4
    except OSError:
        found = None
    return dict(found or UNKNOWN, model=turn[0], turn_usage=turn[1])


if __name__ == "__main__":
    print(json.dumps(observe(sys.argv[1], sys.argv[2]) if len(sys.argv) == 3 else UNKNOWN))
