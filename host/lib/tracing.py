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
  /srv/agent/traces/tools/YYYY-MM-DD.jsonl    written as the agent user: one tool event per tool call
                                              (providers/claude/tool_hook.py, providers/codex/tool_trace.py
                                              build them with tool_event() below)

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
import shlex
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


# ---- tool events (one per tool call; Claude hooks, Codex exec --json items) --------------------

TOOL_KINDS = ("shell", "file", "mcp", "web", "agent", "other")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,39}")
TOOL_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,99}")
TOOL_USE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
EXT = re.compile(r"[a-z0-9]{1,10}")
# Programs run by path from these dirs are named (python3, git); any other path is "(path)": a script's
# name could be a file name, which the privacy rule keeps out.
SYSTEM_BIN = re.compile(r"(/usr(/local)?)?/s?bin|/opt/remote-agent/bin|/srv/agent/home/\.local/bin|(.*/)?\.venv/bin")
SEPARATORS = {"|", "||", "&&", ";", "&", "|&", ";;", "(", ")", "{", "}", "!"}
REDIRECTS = {">", ">>", "<", "<<", "<<<", ">&", "<&", "&>", "&>>", ">|", "<>"}
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.S)
SHELLS = {"bash", "sh", "zsh", "dash"}
# Prefixes that run the next word: skipped (with their options) to find the program itself.
WRAPPERS = {"sudo", "env", "command", "exec", "nohup", "time", "nice", "timeout", "stdbuf", "xargs", "ionice"}
WRAPPER_ARG_OPTS = {"sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U"}, "nice": {"-n"},
                    "timeout": {"-s", "-k", "--signal", "--kill-after"}, "env": {"-u", "-C", "-S"},
                    "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-s"}, "ionice": {"-c", "-n"}}
# Leading words that say little about what a command does: `cd x && make test` is "make".
SETUP = {"cd", "pushd", "popd", "export", "set", "source", ".", "true", ":", "unset", "local"}


def _program_name(word):
    """The program a command word runs, if it is safe to name: "git", "python3"; "(path)" for a path
    outside the system bin dirs, "(other)" for anything else ($VAR, quotes, odd characters)."""
    if "/" in word:
        head, _, base = word.rpartition("/")
        if not SYSTEM_BIN.fullmatch(head):
            return "(path)"
        word = base
    return word if NAME.fullmatch(word) else "(other)"


HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until"}  # prefixes: the next word is the program


def _lines(command):
    """The command with heredoc bodies and comment lines dropped and line breaks as `;`."""
    lines, out, ends = command.replace("\\\n", " ").split("\n"), [], []
    for line in lines:
        if ends:
            if line.strip() == ends[0]:
                ends.pop(0)
            continue
        if line.lstrip().startswith("#"):
            continue
        out.append(line)
        ends = [m.group(2) for m in HEREDOC.finditer(line)]
    return " ;\n".join(out)


def _tokens(command):
    command = _lines(command)
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:  # unbalanced quotes
        return command.split()


def shell_programs(command, limit=10, _depth=0):
    """Program names of each simple command in a shell command line, in order (at most limit).
    Only names, never arguments: `sudo ra-email --to a@b.c` -> ["ra-email"]; `bash -lc '...'` (Codex's
    wrapper) is unwrapped; `X=1 timeout 5 git push` -> ["git"]. Heuristic, not a shell parser."""
    if not isinstance(command, str) or not command.strip():
        return []
    progs, segment, skip_next = [], [], False

    def finish():
        words = list(segment)
        segment.clear()
        while words:
            w = words.pop(0)
            if ASSIGNMENT.fullmatch(w) or w in KEYWORDS:
                continue
            base = w.rpartition("/")[2]
            if base in WRAPPERS:
                opts = WRAPPER_ARG_OPTS.get(base, set())
                while words and (words[0].startswith("-") or (base == "env" and ASSIGNMENT.fullmatch(words[0]))):
                    o = words.pop(0)
                    if o in opts and words:
                        words.pop(0)
                if base == "timeout" and words:
                    words.pop(0)  # the duration
                continue
            if base in SHELLS and _depth < 2:
                for i, a in enumerate(words):
                    if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
                        if i + 1 < len(words):
                            progs.extend(shell_programs(words[i + 1], limit, _depth + 1))
                            return
                        break
            progs.append(_program_name(w))
            return

    for tok in _tokens(command):
        if skip_next:
            skip_next = False
            continue
        if tok in SEPARATORS:
            finish()
        elif tok in REDIRECTS:
            skip_next = True
            if segment and segment[-1].isdigit():
                segment.pop()  # 2>/dev/null
        else:
            segment.append(tok)
    finish()
    return progs[:limit]


def main_program(programs):
    """The first program that isn't setup (cd, export, ...), else the first one, else None."""
    return next((p for p in programs if p not in SETUP), programs[0] if programs else None)


def path_meta(path):
    """{"ext", "depth"} of a file path: lowercase extension if it is short and plain, number of path
    components. Never the name or the directories."""
    if not isinstance(path, str) or not path:
        return {"ext": None, "depth": None}
    parts = [p for p in path.split("/") if p not in ("", ".")]
    name = parts[-1] if parts else ""
    ext = name.rpartition(".")[2].lower() if "." in name.lstrip(".") else ""
    return {"ext": ext if EXT.fullmatch(ext) else None, "depth": len(parts)}


def exts_of(paths, limit=10):
    return sorted({e for e in (path_meta(p)["ext"] for p in paths) if e})[:limit]


def safe_name(value, pattern=NAME):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def chars(value):
    """Size of a tool's input or response in characters (JSON for non-strings), never the text."""
    if value is None:
        return None
    if isinstance(value, str):
        return len(value)
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:  # noqa: BLE001
        return None


def mcp_parts(tool_name):
    """("server", "tool") of an MCP tool name mcp__<server>__<tool>, else (None, None)."""
    if isinstance(tool_name, str) and tool_name.startswith("mcp__"):
        server, sep, tool = tool_name[5:].partition("__")
        if sep:
            return safe_name(server, TOOL_NAME), safe_name(tool, TOOL_NAME)
    return None, None


def tool_event(provider, tool_name, kind, outcome, *, session_id=None, tool_use_id=None, duration_ms=None,
               reason=None, input_chars=None, response_chars=None, meta=None, trace_id=None, t=None):
    """The tool event (schema v1), written once a tool call has finished. meta holds names, counts and
    sizes only (see shell_programs, path_meta); unknown values stay null."""
    return {
        "v": V, "ts": stamp(t), "trace_id": valid_trace_id(trace_id if trace_id is not None else current_trace_id()),
        "type": "tool", "provider": provider, "session_id": _str(session_id),
        "tool_use_id": safe_name(tool_use_id, TOOL_USE_ID), "tool_name": safe_name(tool_name, TOOL_NAME) or "(other)",
        "kind": kind if kind in TOOL_KINDS else "other", "duration_ms": _int(duration_ms),
        "outcome": "ok" if outcome == "ok" else "error", "reason": _str(reason, 40),
        "input_chars": _int(input_chars), "response_chars": _int(response_chars),
        "meta": meta if isinstance(meta, dict) else {},
    }


def write_tool(*args, **kwargs):
    """tool_event(...) appended to tools/. Never raises."""
    try:
        event = tool_event(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        print(f"tracing: warning: couldn't build a tool event ({e.__class__.__name__}: {e})", file=sys.stderr)
        return False
    return append("tools", event)


# ---- retention ----------------------------------------------------------------------------------

PENDING = "tools/.pending"  # Claude's PreToolUse start times, one file per tool_use_id (tool_hook.py)
PENDING_MAX_AGE = 24 * 3600


def prune(base=None, keep_days=KEEP_DAYS, today=None):
    """Delete <base>/{turns,actions,tools}/YYYY-MM-DD.jsonl older than keep_days (by the name's date),
    and start markers in tools/.pending older than a day (calls that never finished, e.g. denied).
    Returns the removed paths. Other files are left alone."""
    base = pathlib.Path(base or base_dir())
    today = today or now().date()
    cutoff = today - datetime.timedelta(days=keep_days)
    removed = []
    pending = base / PENDING
    if pending.is_dir() and not pending.is_symlink():
        for p in pending.iterdir():
            try:
                st = p.lstat()
                if time.time() - st.st_mtime > PENDING_MAX_AGE:
                    p.unlink()
                    removed.append(p)
            except OSError:
                continue
    for kind in ("turns", "actions", "tools"):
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
