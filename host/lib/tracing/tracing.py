#!/usr/bin/env python3
"""Agent tracing (schema v1, docs/ARCHITECTURE.md "Tracing"): trace ids and the agent-written events.

Every request (a Telegram chat turn, a scheduled task run, a dev job) gets a trace id ("t_" + 16 hex).
The bridge / dev-job runner export it to provider_chat as RA_TRACE_ID, so whatever the agent runs
inherits it; sudoers keeps it for the root ra-* tools (env_keep), which write their own action events.

Files (one JSON object per line, file name = the owner's local date):
  /srv/agent/traces/turns/YYYY-MM-DD.jsonl    written as the agent user (this module): turn events,
                                              tg-send's action events. The agent could edit these.
  /srv/agent/traces/actions/YYYY-MM-DD.jsonl  written by root only (ra-email, ra-mail, ra-drive, ra-repo, ra-app carry
                                              their own copy of the writer: they run as `python3 -I`)
  /srv/agent/traces/tools/YYYY-MM-DD.jsonl    written as the agent user: one tool event per tool call
                                              (providers/claude/tool_hook.py, providers/codex/tool_trace.py
                                              build them with tool_event() below), denied and unfinished
                                              calls included; tools/.pending holds Claude's start markers
  /srv/agent/traces/models/YYYY-MM-DD.jsonl   written by the model gateway (lib/gateway/gateway_hooks.py, egress.py;
                                              root:ra-gateway 2775): one model_call event per request, egress
                                              refusals

Metadata only, never content: no message text, email bodies, subjects, file names or full addresses.
Writing an event never raises: a failure prints one warning to stderr.

Stdlib only and runnable with `python3 -I` (agentctl runs `tracing.py prune` as root).
RA_TRACES overrides the base directory (tests); the root tools ignore it.
"""

import argparse
import datetime
import errno
import json
import os
import pathlib
import re
import secrets
import stat
import sys
import time
import zoneinfo

if __name__ == "__main__":
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))  # python3 -I leaves it out
from host_config import owner_tz  # noqa: E402
from trace_id import valid_trace_id  # noqa: E402

V = 1
BASE = pathlib.Path("/srv/agent/traces")
KEEP_DAYS = 90
DAY_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl")
OUTCOMES = ("ok", "error", "limited", "aborted")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def new_trace_id():
    return "t_" + secrets.token_hex(8)


def current_trace_id(environ=None):
    return valid_trace_id((os.environ if environ is None else environ).get("RA_TRACE_ID"))


def current_attempt_id():
    return valid_trace_id(os.environ.get("RA_ATTEMPT_ID"))


def base_dir():
    return pathlib.Path(os.environ.get("RA_TRACES") or BASE)


def now():
    """Local time in the installed owner zone, with its offset."""
    try:
        return datetime.datetime.now(zoneinfo.ZoneInfo(owner_tz.installed()))
    except zoneinfo.ZoneInfoNotFoundError:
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
                     0o664 if kind == "models" else 0o644)
        try:
            os.write(fd, line)  # one write on O_APPEND: lines from concurrent writers don't interleave
        finally:
            os.close(fd)
        return True
    except Exception as e:  # noqa: BLE001 (tracing must never break the caller)
        print(f"tracing: warning: couldn't write a {kind} event ({e.__class__.__name__}: {e})", file=sys.stderr)
        return False


def repair_model_files(traces):
    """Grant the shared group append access to legacy daily files without following links."""
    group = traces.stat().st_gid
    for path in traces.iterdir():
        if not DAY_FILE.fullmatch(path.name):
            continue
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o644:
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as e:
            if e.errno in (errno.ENOENT, errno.ELOOP):
                continue  # pruned or replaced with a symlink before open
            raise
        try:
            info = os.fstat(fd)
            if (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o644
                    and info.st_gid == group and info.st_nlink == 1):
                os.fchmod(fd, 0o664)
        finally:
            os.close(fd)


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


def turn_event(trace_id, entry, provider, outcome, metrics=None, *, resumed=None, session_id=None, account=None, fallback=False,
               message_chars=None, attachments=0, wall_ms=None, reason=None, role=None, round=None, task_id=None,
               job_id=None, queue_ms=None, slot_wait_ms=None, concurrency=None, t=None, origin_trace_id=None,
               execution=None, requested_model=None, sandbox=None):
    """The turn event (schema v1). metrics: metrics_from_reply(); unknown values stay null. queue_ms,
    slot_wait_ms, concurrency: the chat bridge's scheduling (Bridge.next_message); null for dev jobs."""
    m = metrics if isinstance(metrics, dict) else {}
    usage = m.get("usage") if isinstance(m.get("usage"), dict) else {}
    event = {
        "v": V, "ts": stamp(t), "trace_id": valid_trace_id(trace_id), "type": "turn",
        "entry": entry, "role": role, "round": _int(round), "task_id": _str(task_id, 64), "job_id": _str(job_id, 64),
        "provider": provider, "account": account, "model": _str(m.get("model")),
        "session_id": _str(session_id or m.get("session_id")),
        "resumed": resumed if isinstance(resumed, bool) else None,
        "duration_ms": _int(m.get("duration_ms")), "wall_ms": _int(wall_ms), "num_turns": _int(m.get("num_turns")),
        "total_cost_usd": _num(m.get("total_cost_usd")),
        "usage": {k: _int(usage.get(k)) for k in USAGE_KEYS},
        "outcome": outcome if outcome in OUTCOMES else "error", "reason": _str(reason, 40),
        "fallback": bool(fallback), "message_chars": _int(message_chars), "attachments": _int(attachments) or 0,
        "queue_ms": _int(queue_ms), "slot_wait_ms": _int(slot_wait_ms), "concurrency": _int(concurrency),
    }
    from tracing import turn_cost  # cost_kind, cost_status too; lazily: the gateway units don't load it
    event.update(turn_cost.for_metrics(provider, event["model"], m, event["usage"], t or now()))
    if execution:
        event.update(execution=execution, attempt_id=execution["attempt_id"],
                     execution_config_id=execution["execution_config_id"], destination_id=execution["destination_id"])
    if isinstance(requested_model, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", requested_model):
        event["requested_model"] = requested_model
    if sandbox in ("read-only", "workspace-write", "danger-full-access"):
        event["sandbox"] = sandbox
    if origin := valid_trace_id(origin_trace_id):
        event["origin_trace_id"] = origin
    return event


def reply_failed(stdout):
    """True unless provider_chat's JSON line reports success (no line, bad JSON or "error" set)."""
    lines = [ln for ln in (stdout or "").strip().splitlines() if ln.startswith("{")]
    try:
        out = json.loads(lines[-1]) if lines else None
    except ValueError:
        return True
    return not isinstance(out, dict) or bool(out.get("error"))


def reply_failure_reason(stdout):
    """An explicit launch failure reason from provider_chat's JSON line."""
    lines = [ln for ln in (stdout or "").strip().splitlines() if ln.startswith("{")]
    try:
        out = json.loads(lines[-1]) if lines else None
    except ValueError:
        return None
    if isinstance(out, dict):
        if out.get("session_gone") is True and out.get("error"):
            return "session_gone"
        if out.get("model_refused"):
            return "model_refused"
        if out.get("unavailable"):
            return "unavailable"


def reply_outcome(stdout, limited):
    """(outcome, reason) of a provider_chat call that ran to the end. Its model unreachable ("unavailable",
    lib/chat/chat_reply.py): error, reason unavailable (the fallback's turn is the next event)."""
    if reason := reply_failure_reason(stdout):
        return "error", reason
    if limited:
        return "limited", None
    return ("error", "provider_error") if reply_failed(stdout) else ("ok", None)


def write_bridge_turn(trace, session_id, outcome, reason, stdout, started):
    """The chat bridge's turn event. trace: {trace_id, entry, provider, account, fallback, attachments,
    message_chars, task_id, queue_ms, slot_wait_ms, concurrency, resumed}; started: monotonic time before the call."""
    trace = trace if isinstance(trace, dict) else {}
    return write_turn(trace.get("trace_id"), trace.get("entry") or "telegram", trace.get("provider"), outcome,
                      metrics_from_reply(stdout), resumed=trace.get("resumed"), session_id=session_id,
                      account=trace.get("account"),
                      fallback=bool(trace.get("fallback")), message_chars=trace.get("message_chars"),
                      attachments=trace.get("attachments") or 0, reason=reason, task_id=trace.get("task_id"),
                      queue_ms=trace.get("queue_ms"), slot_wait_ms=trace.get("slot_wait_ms"),
                      concurrency=trace.get("concurrency"), wall_ms=int((time.monotonic() - started) * 1000),
                      origin_trace_id=trace.get("origin_trace_id"), execution=trace.get("execution"),
                      requested_model=trace.get("requested_model"), sandbox=trace.get("sandbox"))


def write_turn(*args, **kwargs):
    """turn_event(...) appended to turns/. Never raises."""
    try:
        event = turn_event(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        print(f"tracing: warning: couldn't build a turn event ({e.__class__.__name__}: {e})", file=sys.stderr)
        return False
    return append("turns", event)


# ---- agent-side action events (tg-send; root tools write their own) ------------------------------

ACTION_OUTCOMES = ("ok", "pending_approval", "refused", "error")


def write_action(tool, action, outcome, reason=None, trace_id=None, **meta):
    """An action event written as the agent user (to turns/, so it can be forged: "writer": "agent").
    trace_id: the caller's own (e.g. lib/devjobs/pr_sync.py's scans; the bridge's own commands make a new one), else
    RA_TRACE_ID."""
    return append("turns", {"v": V, "ts": stamp(), "trace_id": valid_trace_id(trace_id) or current_trace_id(),
                            "type": "action",
                            "writer": "agent", "tool": tool, "action": action, "outcome": outcome,
                            "reason": reason, "meta": meta})


# ---- tool events (one per tool call; Claude hooks, Codex exec --json items) --------------------

TOOL_KINDS = ("shell", "file", "mcp", "web", "agent", "other")
# ok / error: the call ran. denied: it never ran (reason: classifier = auto mode's classifier,
# permission = a permission prompt nobody approved or Codex's approval policy declined it, blocked = a deny
# rule or another hook stopped it before any prompt). unfinished: it started and no result ever came
# (session killed or ended mid-call; reason unfinished).
TOOL_OUTCOMES = ("ok", "error", "denied", "unfinished")
TOOL_REASONS = ("interrupted", "classifier", "permission", "blocked", "unfinished")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,39}")
TOOL_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,99}")
TOOL_USE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
EXT = re.compile(r"[a-z0-9]{1,10}")
# Programs run by path from these dirs are named (python3, git); any other path is "(path)": a script's
# name could be a file name, which the privacy rule keeps out.
SYSTEM_BIN = re.compile(r"(/usr(/local)?)?/s?bin|/opt/remote-agent/bin|/srv/agent/home/\.local/bin|(.*/)?\.venv/bin")
# Shell operators, longest first (so `);` is `)` then `;`). Only ever matched outside quotes.
OPERATORS = ("<<<", "<<-", "&>>", "||", "&&", ";;", "|&", ">>", ">|", ">&", "<<", "<&", "<>", "&>",
             "|", "&", ";", "(", ")", "\n", ">", "<")
SEPARATORS = {"||", "&&", ";;", "|&", "|", "&", ";", "(", ")"}
OP_CHARS = set("|&;()<>\n")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=", re.S)
SHELLS = {"bash", "sh", "zsh", "dash"}
# Words that start or end a compound command: skipped at the start of a command, never a program.
KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "esac", "!", "{", "}", "in"}
# Shell builtins (not on PATH) and this repo's own tools (on PATH on the host, maybe not in CI).
BUILTINS = {"cd", "echo", "printf", "export", "set", "unset", "local", "source", ".", ":", "true", "false",
            "test", "read", "eval", "exit", "return", "pwd", "type", "alias", "unalias", "wait", "kill", "trap",
            "shift", "ulimit", "umask", "jobs", "fg", "bg", "history", "declare", "typeset", "readonly", "let",
            "for", "case", "select", "function", "mapfile", "readarray", "getopts", "hash", "builtin", "pushd",
            "popd", "dirs", "shopt", "disown", "command", "exec", "time"}
OWN_TOOLS = {"agentctl", "agent-tasks", "agent-dev", "deploy-logs", "tg-send", "ra-email", "ra-mail", "ra-drive",
             "ra-calendar", "ra-repo", "ra-app", "ra-github", "ra-homeline", "ra-gpu", "ra-sleep", "ra-sandbox"}
ALIASES = {"[": "test", "[[": "test"}
# Prefixes that run the next word: (options without a value, options with one). Any other option
# makes the command "(other)": guessing could record its value as the program.
WRAPPERS = {
    "sudo": ({"-E", "-H", "-n", "-S", "-i", "-s", "-k", "-K", "-b", "-P", "-A", "-l", "-v", "--preserve-env",
              "--set-home", "--non-interactive", "--stdin", "--login", "--shell", "--background", "--askpass"},
             {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "--user", "--group", "--chdir", "--host",
              "--prompt", "--role", "--type", "--other-user", "--close-from", "--command-timeout"}),
    "env": ({"-i", "-0", "-v", "--ignore-environment", "--null", "--debug"}, {"-u", "-C", "--unset", "--chdir"}),
    "command": ({"-p"}, set()),
    "exec": ({"-c", "-l"}, {"-a"}),
    "nohup": (set(), set()),
    "time": ({"-p", "-v", "-a", "--portability", "--verbose", "--append"}, {"-o", "-f", "--output", "--format"}),
    "nice": (set(), {"-n", "--adjustment"}),
    "timeout": ({"--preserve-status", "--foreground", "-v", "--verbose"}, {"-s", "-k", "--signal", "--kill-after"}),
    "stdbuf": (set(), {"-i", "-o", "-e", "--input", "--output", "--error"}),
    "xargs": ({"-0", "-r", "-t", "-p", "-x", "-o", "--null", "--no-run-if-empty", "--verbose", "--interactive",
               "--exit", "--open-tty"},
              {"-a", "-E", "-I", "-L", "-n", "-P", "-s", "-d", "--arg-file", "--delimiter", "--max-args",
               "--max-procs", "--max-lines", "--replace", "--eof", "--max-chars", "--process-slot-var"}),
    "ionice": ({"-t", "--ignore"}, {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"}),
}
# Leading words that say little about what a command does: `cd x && make test` is "make".
SETUP = {"cd", "pushd", "popd", "export", "set", "source", ".", "true", ":", "unset", "local"}
OTHER = "(other)"


class _Unparsable(ValueError):
    pass


def _program_name(word):
    """The program a command word runs, if it is safe to name: a builtin, one of our tools or a program
    on PATH ("git", "python3"); "(path)" for a path outside the system bin dirs; "(other)" for anything
    else ($VAR, a function, an argument the parser mistook for a command)."""
    import shutil
    word = ALIASES.get(word, word)
    if "/" in word:
        head, _, base = word.rpartition("/")
        if not SYSTEM_BIN.fullmatch(head):
            return "(path)"
        return base if NAME.fullmatch(base) else OTHER
    if word in BUILTINS or word in OWN_TOOLS:
        return word
    return word if NAME.fullmatch(word) and shutil.which(word) else OTHER


def _closing(s, i, opener, closer):
    """Index after the `closer` matching s[i] == opener, skipping quoted text."""
    depth, n = 0, len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise _Unparsable("quote")
            i = j + 1
            continue
        if c == '"':
            i = _dquote(s, i + 1)[1]
            continue
        if c == "`":
            i = _backtick(s, i + 1)
            continue
        if c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise _Unparsable("unbalanced")


def _backtick(s, i):
    while i < len(s):
        if s[i] == "\\":
            i += 2
        elif s[i] == "`":
            return i + 1
        else:
            i += 1
    raise _Unparsable("backtick")


def _dquote(s, i):
    """(value, index after the closing quote) of a double-quoted string starting after its quote."""
    out, n = [], len(s)
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt != "\n":
                out.append(nxt if nxt in '"\\$`' else c + nxt)
            i += 2
        elif c == '"':
            return "".join(out), i + 1
        elif c == "$" and s[i + 1:i + 2] in ("(", "{"):
            j = _closing(s, i + 1, s[i + 1], ")" if s[i + 1] == "(" else "}")
            out.append(s[i:j])
            i = j
        elif c == "`":
            j = _backtick(s, i + 1)
            out.append(s[i:j])
            i = j
        else:
            out.append(c)
            i += 1
    raise _Unparsable("quote")


def _word(s, i):
    """(value with quotes removed, index after the word, quoted?) of the word starting at s[i]."""
    out, n, quoted = [], len(s), False
    while i < n:
        c = s[i]
        if c in " \t" or c in OP_CHARS:
            if c == "(" and ASSIGNMENT.fullmatch("".join(out)):  # array: names=(a b)
                j = _closing(s, i, "(", ")")
                out.append(s[i:j])
                i = j
                continue
            break
        if c == "\\":
            if s[i + 1:i + 2] not in ("", "\n"):
                out.append(s[i + 1])
            quoted = True
            i += 2
        elif c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise _Unparsable("quote")
            out.append(s[i + 1:j])
            quoted, i = True, j + 1
        elif c == "$" and s[i + 1:i + 2] == "'":  # $'ANSI-C'
            j = i + 2
            while j < n and s[j] != "'":
                j += 2 if s[j] == "\\" else 1
            if j >= n:
                raise _Unparsable("quote")
            out.append(s[i + 2:j])
            quoted, i = True, j + 1
        elif c == '"' or (c == "$" and s[i + 1:i + 2] == '"'):
            value, i = _dquote(s, i + (1 if c == '"' else 2))
            out.append(value)
            quoted = True
        elif c == "$" and s[i + 1:i + 2] in ("(", "{"):
            j = _closing(s, i + 1, s[i + 1], ")" if s[i + 1] == "(" else "}")
            out.append(s[i:j])
            i = j
        elif c == "`":
            j = _backtick(s, i + 1)
            out.append(s[i:j])
            i = j
        else:
            out.append(c)
            i += 1
    return "".join(out), i, quoted


def _skip_heredoc(s, i, delim, strip_tabs):
    """Index after the heredoc body starting at s[i] (the line after the command), i.e. after the
    line that is exactly the delimiter; the end of the text if there is none."""
    n = len(s)
    while i < n:
        j = s.find("\n", i)
        line = s[i:] if j < 0 else s[i:j]
        if (line.lstrip("\t") if strip_tabs else line) == delim:
            return n if j < 0 else j + 1
        if j < 0:
            return n
        i = j + 1
    return n


def _scan(s):
    """Shell tokens: ("op", operator) or ("word", value, quoted). Quote-aware: operators, comments and
    heredoc markers count only outside quotes; heredoc bodies are dropped. Raises _Unparsable."""
    toks, i, n, heredocs, want_delim = [], 0, len(s), [], None
    while i < n:
        c = s[i]
        if c in " \t":
            i += 1
            continue
        if c == "\\" and s[i + 1:i + 2] == "\n":
            i += 2
            continue
        if c == "#":  # a comment starts only where a word could
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        op = next((o for o in OPERATORS if s.startswith(o, i)), None) if c in OP_CHARS else None
        if op:
            if want_delim:
                raise _Unparsable("heredoc delimiter")
            i += len(op)
            if op == "\n":
                toks.append(("op", ";"))
                for delim, strip_tabs in heredocs:
                    i = _skip_heredoc(s, i, delim, strip_tabs)
                heredocs = []
            else:
                toks.append(("op", op))
                if op in ("<<", "<<-"):
                    want_delim = op
            continue
        value, j, quoted = _word(s, i)
        if want_delim:
            if not value:
                raise _Unparsable("heredoc delimiter")
            heredocs.append((value, want_delim == "<<-"))
            want_delim = None
        elif not quoted and value.isdigit() and s[j:j + 1] in ("<", ">"):
            i = j  # an fd number: 2>/dev/null
            continue
        toks.append(("word", value, quoted))
        i = j
    if want_delim:
        raise _Unparsable("heredoc delimiter")
    return toks


def _unwrap(base, words):
    """The words after a wrapper's options, or None if an option isn't one we know."""
    noarg, witharg = WRAPPERS[base]
    while words:
        w = words[0]
        if w == "--":
            words.pop(0)
            break
        if base == "env" and ASSIGNMENT.match(w):
            words.pop(0)
            continue
        if not w.startswith("-") or w == "-":
            break
        words.pop(0)
        if w in noarg:
            continue
        if w in witharg:
            if not words:
                return None
            words.pop(0)
            continue
        if w.startswith("--") and "=" in w and w.split("=", 1)[0] in noarg | witharg:
            continue
        if not w.startswith("--") and len(w) > 2 and w[:2] in witharg:  # -uagent, -oL
            continue
        return None
    if base == "timeout":
        if not words:
            return None
        words.pop(0)  # the duration
    return words


def _segment_programs(words, depth):
    """The program(s) of one simple command (a list of (value, quoted) words)."""
    i = 0
    while i < len(words):
        w, quoted = words[i]
        if (not quoted and w in KEYWORDS) or ASSIGNMENT.match(w):
            i += 1
            continue
        base = w.rpartition("/")[2]
        if base in WRAPPERS and (base not in BUILTINS or not quoted):
            rest = _unwrap(base, [v for v, _ in words[i + 1:]])
            if rest is None:
                return [OTHER]
            if not rest:
                return [_program_name(w)]
            words, i = [(v, True) for v in rest], 0  # treated as quoted: no keywords after a wrapper
            continue
        if base in SHELLS and depth < 2:
            rest = [v for v, _ in words[i + 1:]]
            for j, a in enumerate(rest):
                if not a.startswith("-") or a.startswith("--") or a == "-":
                    break
                if "c" in a[1:]:
                    return _programs(rest[j + 1], depth + 1) if j + 1 < len(rest) else [_program_name(w)]
        return [_program_name(w)]
    return []


def _programs(command, depth=0):
    try:
        toks = _scan(command)
    except _Unparsable:
        return [OTHER]  # fail closed: never guess where commands start in text we can't parse
    progs, words, skip_target = [], [], False
    for t in toks + [("op", ";")]:
        if t[0] == "op":
            if t[1] in SEPARATORS or t[1] == ";":
                progs.extend(_segment_programs(words, depth))
                words, skip_target = [], False
            else:
                skip_target = True  # a redirection: its target word is not part of the command
            continue
        if skip_target:
            skip_target = False
            continue
        words.append((t[1], t[2]))
    return progs


def shell_programs(command, limit=10):
    """Program names of each simple command in a shell command line, in order (at most limit).
    Only names, never arguments: `sudo ra-email --to a@b.c` -> ["ra-email"]; `bash -lc '...'` (Codex's
    wrapper) is unwrapped; `X=1 timeout 5 git push` -> ["git"]. A small quote-aware scanner, not a full
    shell parser: text it can't parse is ["(other)"], and a name that isn't a builtin, one of our tools or
    on PATH is "(other)", so a mistaken argument is never written down."""
    if not isinstance(command, str) or not command.strip():
        return []
    return _programs(command)[:limit]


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
               reason=None, input_chars=None, response_chars=None, meta=None, trace_id=None, t=None, attempt_id=None):
    """The tool event (schema v1), written once a tool call has finished, was denied or was given up on
    (outcome: TOOL_OUTCOMES). meta holds names, counts and sizes only (see shell_programs, path_meta);
    unknown values stay null."""
    attempt = valid_trace_id(attempt_id) if attempt_id is not None else current_attempt_id()
    return {
        **({"attempt_id": attempt} if attempt else {}),
        "v": V, "ts": stamp(t), "trace_id": valid_trace_id(trace_id if trace_id is not None else current_trace_id()),
        "type": "tool", "provider": provider, "session_id": _str(session_id),
        "tool_use_id": safe_name(tool_use_id, TOOL_USE_ID), "tool_name": safe_name(tool_name, TOOL_NAME) or "(other)",
        "kind": kind if kind in TOOL_KINDS else "other", "duration_ms": _int(duration_ms),
        "outcome": outcome if outcome in TOOL_OUTCOMES else "error",
        "reason": reason if reason in TOOL_REASONS else None,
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

PENDING = "tools/.pending"  # Claude's PreToolUse start markers, one file per tool_use_id (tool_markers.py)
PENDING_MAX_AGE = 24 * 3600  # root's prune deletes markers this old, whatever they hold


def _open_dir(name, dir_fd=None):
    """fd of directory `name` (relative to dir_fd), never through a symlink; None if it isn't one."""
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        return None


def _prune_dir(fd, label, old, removed):
    """Unlink the regular files in the open directory fd for which old(name, stat) is true. Only
    fd-relative calls: prune runs as root on agent-owned dirs, and the agent could swap a dir for a
    symlink between a check and an unlink by path."""
    for name in os.listdir(fd):
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(st.st_mode) and old(name, st):
                os.unlink(name, dir_fd=fd)
                removed.append(pathlib.Path(label) / name)
        except OSError as e:
            print(f"tracing: warning: couldn't remove {label}/{name} ({e})", file=sys.stderr)


def prune(base=None, keep_days=KEEP_DAYS, today=None):
    """Delete <base>/{turns,actions,tools,models}/YYYY-MM-DD.jsonl older than keep_days (by the name's date),
    and start markers in tools/.pending older than a day (`flush-pending`, run as the agent first, has
    already turned them into "unfinished" events; these are the ones it couldn't).
    Returns the removed paths. Other files, symlinks and anything reached through a symlink are left alone."""
    base = pathlib.Path(base or base_dir())
    today = today or now().date()
    cutoff = today - datetime.timedelta(days=keep_days)
    removed = []

    def old_day(name, _st):
        m = DAY_FILE.fullmatch(name)
        try:
            return bool(m) and datetime.date.fromisoformat(m.group(1)) < cutoff
        except ValueError:
            return False

    def stale_marker(name, st):
        return bool(TOOL_USE_ID.fullmatch(name)) and time.time() - st.st_mtime > PENDING_MAX_AGE

    base_fd = _open_dir(str(base))
    if base_fd is None:
        return removed
    try:
        for kind in ("turns", "actions", "tools", "models"):
            fd = _open_dir(kind, base_fd)
            if fd is None:
                continue
            try:
                _prune_dir(fd, base / kind, old_day, removed)
                if kind == "tools":
                    pfd = _open_dir(PENDING.split("/", 1)[1], fd)
                    if pfd is not None:
                        try:
                            _prune_dir(pfd, base / PENDING, stale_marker, removed)
                        finally:
                            os.close(pfd)
            finally:
                os.close(fd)
    finally:
        os.close(base_fd)
    return removed


def main(argv=None):
    p = argparse.ArgumentParser(prog="tracing.py", description="agent trace files")
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("prune", help=f"delete daily trace files older than {KEEP_DAYS} days")
    pr.add_argument("--base", default=str(BASE))
    pr.add_argument("--keep-days", type=int, default=KEEP_DAYS)
    sub.add_parser("new-id", help="print a new trace id")
    ac = sub.add_parser("action", help="write one agent action event (shell callers, e.g. the pre-push guard; "
                                       "trace id from RA_TRACE_ID, no meta)")
    ac.add_argument("tool")
    ac.add_argument("action")
    ac.add_argument("outcome", choices=ACTION_OUTCOMES)
    ac.add_argument("--reason")
    fl = sub.add_parser("flush-pending", help="turn start markers older than --older-than seconds into "
                                              "\"unfinished\" tool events (as the agent user)")
    fl.add_argument("--base", default=str(BASE))
    fl.add_argument("--older-than", type=int, default=6 * 3600)
    args = p.parse_args(argv)
    if args.cmd == "new-id":
        print(new_trace_id())
        return 0
    if args.cmd == "action":
        names = [args.tool, args.action] + ([args.reason] if args.reason else [])
        if not all(NAME.fullmatch(n) for n in names):
            print("tracing: tool, action and reason are short names ([A-Za-z0-9._+-])", file=sys.stderr)
            return 2
        return 0 if write_action(args.tool, args.action, args.outcome, args.reason) else 1
    if args.cmd == "flush-pending":
        os.environ["RA_TRACES"] = args.base  # the events go next to the markers
        from tracing import tool_markers  # here, not at the top: tool_markers imports this module
        n = tool_markers.flush_stale(args.base, max(args.older_than, 60))
        if n:
            print(f"wrote {n} unfinished tool events")
        return 0
    for path in prune(args.base, max(args.keep_days, 1)):
        print(f"removed {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
