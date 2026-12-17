"""Claude Code provider: raw session logs for the host's retention job (lib/raw_log_retention.py).

units(home) lists one account dir's per-session data as units (lists of paths deleted together), the paths
Claude's own cleanupPeriodDays sweep covers (https://code.claude.com/docs/en/claude-directory):
  projects/<project>/<session>.jsonl and projects/<project>/<session>/ (subagents, tool results): one unit
  file-history/<session>/, image-cache/<session>/, uploads/<session>/
  each entry of plans/, debug/, paste-cache/, session-env/, shell-snapshots/, tasks/, todos/
Never listed: .credentials.json, settings.json, CLAUDE.md, history.jsonl, projects/*/memory/, anything else in
the dir. Symlinks are skipped, never followed (the job deletes nothing through them).

cli_cleanup_off(home) sets cleanupPeriodDays to 3650 in the account's settings.json, so Claude's own sweep never
runs before the host's. Claude refuses 0 and has no off switch; 3650 days is effectively off. Every other key is
kept (tool_hook.update_settings, as the tool trace hooks are added); another account's settings.json links the
default one, so every account gets it.
"""

import importlib.util
import pathlib
import re

KIND = "claude"
CLEANUP_DAYS = 3650
SESSION = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
PER_SESSION = ("file-history", "image-cache", "uploads")
PER_ENTRY = ("plans", "debug", "paste-cache", "session-env", "shell-snapshots", "tasks", "todos")
EMPTY_DIRS = ()


def _entries(d):
    """The non-symlink entries of d (a real dir), sorted; nothing when d is missing or a symlink."""
    if d.is_symlink() or not d.is_dir():
        return []
    return sorted(p for p in d.iterdir() if not p.is_symlink())


def units(home):
    home = pathlib.Path(home)
    for project in _entries(home / "projects"):
        if not project.is_dir():
            continue
        sessions = {}
        for p in _entries(project):
            if p.is_file() and p.suffix == ".jsonl" and SESSION.fullmatch(p.stem):
                sessions.setdefault(p.stem, []).append(p)
            elif p.is_dir() and SESSION.fullmatch(p.name):  # never memory/ or other dirs
                sessions.setdefault(p.name, []).append(p)
        yield from (sessions[k] for k in sorted(sessions))
    for name in PER_SESSION:
        yield from ([p] for p in _entries(home / name) if p.is_dir())
    for name in PER_ENTRY:
        yield from ([p] for p in _entries(home / name))


def _tool_hook():
    path = pathlib.Path(__file__).resolve().parent / "tool_hook.py"
    spec = importlib.util.spec_from_file_location("ra_claude_tool_hook", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cli_cleanup_off(home):
    """"changed" / "unchanged"; raises on a settings.json it can't parse (left alone)."""
    path = pathlib.Path(home) / "settings.json"
    return _tool_hook().update_settings(path, lambda s: {**s, "cleanupPeriodDays": CLEANUP_DAYS})
