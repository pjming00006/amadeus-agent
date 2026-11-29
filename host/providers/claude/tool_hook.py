#!/usr/bin/env python3
"""Claude Code tool trace hook: one tool event per tool call (lib/tracing.py, docs/ARCHITECTURE.md "Tracing").

  tool_hook.py hook                    PreToolUse / PostToolUse / PostToolUseFailure (JSON on stdin)
  tool_hook.py install SETTINGS.json   add the three hooks to the account's settings.json (idempotent;
                                       every other key and hook is kept). provider_install runs it
  tool_hook.py uninstall SETTINGS.json remove them again (agent_settings.tool_trace = "off")

PreToolUse writes the call's start time to <traces>/tools/.pending/<tool_use_id>; PostToolUse (success)
or PostToolUseFailure (error) writes the event to <traces>/tools/YYYY-MM-DD.jsonl, with duration_ms from
Claude's own `duration_ms` if it sent one, else from the start marker. Calls that never finish (denied,
session killed) leave a marker and no event; `tracing.py prune` removes markers after a day.

Metadata only (the privacy rule): tool name, program names for Bash (never arguments), extension and path
depth for file tools, the MCP server and tool, sizes in characters. RA_TRACE_ID is the request's trace id
(null in Remote Control sessions); session_id is Claude's, the same one the turn event carries.

Must never get in the way of a tool call: prints nothing, swallows every error and always exits 0. The
command in settings.json adds `|| true` too (Python exits 2, which would block the call, if the bundle is
missing for a moment during a deploy). Stdlib only, runs as `python3 -I`.
"""

import json
import os
import pathlib
import re
import shlex
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")
MARKER = "tool_hook.py hook"  # how install recognises its own handlers
TIMEOUT_S = 10
FILE_TOOLS = {"Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "NotebookRead", "Glob", "Grep", "LS"}
SHELL_TOOLS = {"Bash", "BashOutput", "KillShell", "KillBash", "PowerShell"}
WEB_TOOLS = {"WebFetch", "WebSearch"}
AGENT_TOOLS = {"Task", "Agent"}
PENDING_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")


def _tracing():
    sys.path.insert(0, str(HERE.parent.parent / "lib"))
    import tracing
    return tracing


def kind_of(tool_name):
    if tool_name in SHELL_TOOLS:
        return "shell"
    if tool_name in FILE_TOOLS:
        return "file"
    if tool_name in WEB_TOOLS:
        return "web"
    if tool_name in AGENT_TOOLS:
        return "agent"
    if isinstance(tool_name, str) and tool_name.startswith("mcp__"):
        return "mcp"
    return "other"


def meta_of(tr, tool_name, tool_input, data):
    """Names, counts and sizes from the tool input; never values the agent or a file supplied."""
    ti = tool_input if isinstance(tool_input, dict) else {}
    kind = kind_of(tool_name)
    meta = {}
    if kind == "shell" and isinstance(ti.get("command"), str):
        progs = tr.shell_programs(ti["command"])
        meta.update(program=tr.main_program(progs), programs=progs, command_chars=len(ti["command"]))
        if ti.get("run_in_background") is True:
            meta["background"] = True
    elif kind == "file":
        path = next((ti[k] for k in ("file_path", "notebook_path", "path") if isinstance(ti.get(k), str)), None)
        meta.update(tr.path_meta(path))
        if tool_name == "MultiEdit" and isinstance(ti.get("edits"), list):
            meta["edits"] = len(ti["edits"])
    elif kind == "mcp":
        server, tool = tr.mcp_parts(tool_name)
        meta.update(mcp_server=server, mcp_tool=tool)
    elif kind == "agent":
        meta["subagent_type"] = tr.safe_name(ti.get("subagent_type"))
    # Called from inside a subagent: its type (a name like "Explore"), so its tools can be told apart.
    if data.get("agent_type"):
        meta["in_subagent"] = tr.safe_name(data.get("agent_type"))
    return meta


def _pending(tr, tool_use_id):
    if not isinstance(tool_use_id, str) or not PENDING_ID.fullmatch(tool_use_id):
        return None
    return tr.base_dir() / tr.PENDING / tool_use_id


def start(tr, data):
    p = _pending(tr, data.get("tool_use_id"))
    if p is None:
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, str(time.monotonic_ns()).encode())
    finally:
        os.close(fd)


def started_ms_ago(tr, tool_use_id):
    """Milliseconds since PreToolUse for this call (and removes its marker), or None."""
    p = _pending(tr, tool_use_id)
    if p is None:
        return None
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            raw = os.read(fd, 64)
        finally:
            os.close(fd)
        os.unlink(p)
        return max(0, (time.monotonic_ns() - int(raw)) // 1_000_000)
    except (OSError, ValueError):
        return None


def finish(tr, data, failed):
    tool_name = data.get("tool_name")
    tool_use_id = data.get("tool_use_id")
    measured = started_ms_ago(tr, tool_use_id)
    duration = data.get("duration_ms")
    if not (isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0):
        duration = measured
    reason = None
    if failed:
        reason = "interrupted" if data.get("is_interrupt") is True else None
        response = data.get("error")
    else:
        response = data.get("tool_response")
        if isinstance(response, dict) and response.get("interrupted") is True:
            failed, reason = True, "interrupted"
    tr.write_tool("claude", tool_name, kind_of(tool_name), "error" if failed else "ok",
                  session_id=data.get("session_id"), tool_use_id=tool_use_id, duration_ms=duration, reason=reason,
                  input_chars=tr.chars(data.get("tool_input")), response_chars=tr.chars(response),
                  meta=meta_of(tr, tool_name, data.get("tool_input"), data))


def hook(stdin=None):
    """The hook entry point. Never raises, never prints to stdout."""
    try:
        data = json.loads((stdin or sys.stdin).read() or "{}")
        if not isinstance(data, dict):
            return 0
        tr = _tracing()
        event = data.get("hook_event_name")
        if event == "PreToolUse":
            start(tr, data)
        elif event in ("PostToolUse", "PostToolUseFailure"):
            finish(tr, data, event == "PostToolUseFailure")
    except Exception as e:  # noqa: BLE001 (a trace must never break a tool call)
        try:
            print(f"tool_hook: warning: {e.__class__.__name__}: {e}", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
    return 0


# ---- settings.json ------------------------------------------------------------------------------

def command(script=None):
    script = pathlib.Path(script or __file__).resolve()
    return f"python3 -I {shlex.quote(str(script))} hook 2>/dev/null || true"


def ours(handler):
    return isinstance(handler, dict) and MARKER in str(handler.get("command", ""))


def with_hooks(settings, cmd, enabled=True):
    """settings with our handler on each of EVENTS (matcher "*") exactly once, or none when not enabled.
    Other handlers and groups stay as they are; ours is updated in place."""
    settings = json.loads(json.dumps(settings))
    hooks = settings.get("hooks")
    if hooks is None:
        if not enabled:
            return settings
        hooks = settings["hooks"] = {}
    if not isinstance(hooks, dict):
        raise ValueError('"hooks" is not an object')
    want = {"type": "command", "command": cmd, "timeout": TIMEOUT_S}
    for event in EVENTS:
        groups = hooks.get(event)
        if groups is None:
            groups = []
        if not isinstance(groups, list):
            raise ValueError(f'"hooks.{event}" is not a list')
        placed, new_groups = False, []
        for g in groups:
            if not (isinstance(g, dict) and isinstance(g.get("hooks"), list) and any(ours(h) for h in g["hooks"])):
                new_groups.append(g)
                continue
            handlers = []
            for h in g["hooks"]:
                if not ours(h):
                    handlers.append(h)
                elif enabled and not placed and g.get("matcher") in ("*", "", None):
                    handlers.append(want)
                    placed = True
            if handlers:
                new_groups.append({**g, "hooks": handlers})
        if enabled and not placed:
            new_groups.append({"matcher": "*", "hooks": [want]})
        if new_groups:
            hooks[event] = new_groups
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop("hooks", None)
    return settings


def install(path, enabled=True):
    """Add (or remove) the hooks in settings.json. Writes only when something changes, through a
    symlink, keeping the file's mode. Returns "changed" / "unchanged"; raises on a file it can't parse."""
    path = pathlib.Path(os.path.realpath(path))
    text = path.read_text() if path.exists() else ""
    settings = json.loads(text) if text.strip() else {}
    if not isinstance(settings, dict):
        raise ValueError(f"{path} is not a JSON object")
    new = with_hooks(settings, command(), enabled)
    if new == settings:
        return "unchanged"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tool-hook.{os.getpid()}")
    tmp.write_text(json.dumps(new, indent=2) + "\n")
    try:
        os.chmod(tmp, path.stat().st_mode & 0o777 if path.exists() else 0o600)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return "changed"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["hook"]:
        return hook()
    if len(argv) == 2 and argv[0] in ("install", "uninstall"):
        try:
            result = install(argv[1], argv[0] == "install")
        except (OSError, ValueError) as e:
            print(f"tool_hook: {argv[0]}: {argv[1]} left alone ({e})", file=sys.stderr)
            return 1
        if result == "changed":
            print(f"tool_hook: {argv[0]}ed the tool trace hooks in {argv[1]}", file=sys.stderr)
        return 0
    print("usage: tool_hook.py hook | install SETTINGS.json | uninstall SETTINGS.json", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
