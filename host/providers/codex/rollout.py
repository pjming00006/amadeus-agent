"""The context window and size Codex used on a session's last model call, from its rollout file.

`codex exec --json` doesn't print the window; the session's rollout (<CODEX_HOME>/sessions/YYYY/MM/DD/
rollout-<time>-<session id>.jsonl) does, in its token_count events:
  {"type": "event_msg", "payload": {"type": "token_count", "info": {"model_context_window": 475000,
   "last_token_usage": {"input_tokens": ..., "cached_input_tokens": ...}, ...}}}
The newest one wins. last_token_usage is one model call (cached tokens are part of input_tokens), so its
input_tokens is the context size; the turn's usage sums every call of the turn, compaction calls included.

Usage: python3 -I rollout.py CODEX_HOME SESSION_ID -> one JSON line {"context_window", "context_tokens"}
(null when unknown). Stdlib only; reads at most TAIL_MAX bytes of one file.
"""

import json
import pathlib
import re
import sys

SESSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z-]{7,63}")
TAIL = 1 << 20
TAIL_MAX = 32 << 20
MAX_TOKENS = 2**31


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


def observe(home, session):
    path = rollout_file(home, session)
    if path is None:
        return {"context_window": None, "context_tokens": None}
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
                if found or not start or size >= TAIL_MAX:
                    break
                size *= 4
    except OSError:
        found = None
    return found or {"context_window": None, "context_tokens": None}


if __name__ == "__main__":
    print(json.dumps(observe(sys.argv[1], sys.argv[2]) if len(sys.argv) == 3 else
                     {"context_window": None, "context_tokens": None}))
