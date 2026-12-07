#!/usr/bin/env python3
"""Start markers for Claude's tool calls (providers/claude/tool_hook.py, docs/ARCHITECTURE.md "Tracing").

PreToolUse writes <traces>/tools/.pending/<tool_use_id>: a small JSON object of metadata only (start time,
session, subagent id, tool name, kind, sizes, the tool event's meta; never the input). PostToolUse takes
it; a call that never gets a result is written down from its marker as a "denied" or "unfinished" tool
event (flush_markers: the hook at Stop/SubagentStop/SessionEnd, `tracing.py flush-pending` for sessions
that died). Root's `tracing.py prune` only deletes markers, it never writes into the agent's dirs.

Stdlib only, runnable with `python3 -I`; runs as the agent user.
"""

import json
import os
import pathlib
import stat
import sys
import time

from tracing import tracing

PENDING_FLUSH_AGE = 6 * 3600  # `flush-pending` (agent user) turns markers this old into "unfinished" events
MARKER_KEYS = ("ns", "at", "provider", "session_id", "agent_id", "tool_name", "kind", "input_chars", "meta",
               "trace_id", "asked", "done")


def _marker_path(tool_use_id):
    if not isinstance(tool_use_id, str) or not tracing.TOOL_USE_ID.fullmatch(tool_use_id):
        return None
    return tracing.base_dir() / tracing.PENDING / tool_use_id


def write_marker(tool_use_id, marker):
    """Write (or replace) a call's start marker: a small JSON object of metadata only (MARKER_KEYS:
    start time, session, tool name, kind, sizes, the tool event's meta). Raises on errors (the hook
    swallows them)."""
    p = _marker_path(tool_use_id)
    if p is None:
        return False
    p.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps({k: marker.get(k) for k in MARKER_KEYS if marker.get(k) is not None},
                      ensure_ascii=True, separators=(",", ":"), default=str).encode()
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return True


def _parse_marker(raw):
    """The marker dict; an older bare monotonic_ns marker becomes {"ns": ...}; None if unreadable."""
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return {"ns": value}
    return value if isinstance(value, dict) else None


def read_marker(tool_use_id):
    p = _marker_path(tool_use_id)
    if p is None:
        return None
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            raw = os.read(fd, 65536)
        finally:
            os.close(fd)
    except OSError:
        return None
    return _parse_marker(raw)


def take_marker(tool_use_id):
    """Read and remove a call's marker. None if there is none or another hook run took it first (the
    unlink decides who owns it, so a call is written down once)."""
    marker = read_marker(tool_use_id)
    if marker is None:
        return None
    try:
        os.unlink(_marker_path(tool_use_id))
    except OSError:
        return None
    return marker


def write_marker_event(tool_use_id, marker, outcome, reason):
    """The tool event for a call that never got a result, from its marker (metadata only)."""
    return tracing.write_tool(marker.get("provider") or "claude", marker.get("tool_name"), marker.get("kind"), outcome,
                      session_id=marker.get("session_id"), tool_use_id=tool_use_id, reason=reason,
                      input_chars=marker.get("input_chars"), meta=marker.get("meta"),
                      trace_id=marker.get("trace_id") or "", attempt_id=marker.get("attempt_id") or "")


def flush_markers(select, verdict, base=None):
    """Turn leftover markers into tool events. select(marker, age_s) picks the ones to handle;
    verdict(marker) is (outcome, reason). Markers with "done" (the event is already written, e.g. by
    PermissionDenied) are only removed. Agent user only (prune, as root, just deletes). Returns the
    number of events written; never raises."""
    written = 0
    try:
        d = pathlib.Path(base or tracing.base_dir()) / tracing.PENDING
        fd = tracing._open_dir(str(d))
        if fd is None:
            return 0
        try:
            names = [n for n in os.listdir(fd) if tracing.TOOL_USE_ID.fullmatch(n)]
        finally:
            os.close(fd)
        for name in names:
            try:
                st = os.stat(d / name, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    continue
                marker = read_marker(name)
                if marker is None or not select(marker, time.time() - st.st_mtime):
                    continue
                marker = take_marker(name)
                if marker is None or marker.get("done"):
                    continue
                outcome, reason = verdict(marker)
                written += bool(write_marker_event(name, marker, outcome, reason))
            except OSError as e:
                print(f"tracing: warning: couldn't flush marker {name} ({e})", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"tracing: warning: couldn't flush markers ({e.__class__.__name__}: {e})", file=sys.stderr)
    return written


def flush_stale(base=None, max_age=PENDING_FLUSH_AGE):
    """Markers older than max_age: the session died mid-call or never reached Stop/SessionEnd."""
    return flush_markers(lambda _m, age: age > max_age, lambda _m: ("unfinished", "unfinished"), base)
