"""Codex provider: raw session logs for the host's retention job (lib/raw_log_retention.py).

units(home) lists one CODEX_HOME's rollout files, one unit each: sessions/YYYY/MM/DD/rollout-*.jsonl and
archived_sessions/**/rollout-*.jsonl when that dir exists. EMPTY_DIRS: the job then removes date dirs the
prune left empty below those two (never the two dirs themselves). Never listed: auth.json, config.toml,
history.jsonl, the state database, anything else. Symlinks are skipped, never followed.

The pinned Codex CLI (0.173.0) has no setting that prunes sessions (only [history] for history.jsonl), so
there is no cli_cleanup_off: Codex keeps every rollout until this job removes it.
The local and deepseek providers run Codex too and load this file under their own CODEX_HOME.
"""

import os
import pathlib

KIND = "codex"
EMPTY_DIRS = ("sessions", "archived_sessions")


def _rollouts(top):
    if top.is_symlink() or not top.is_dir():
        return []
    found = []
    for dirpath, dirnames, filenames in os.walk(top):  # os.walk never enters a symlinked dir
        dirnames.sort()
        for name in sorted(filenames):
            p = pathlib.Path(dirpath) / name
            if name.startswith("rollout-") and name.endswith(".jsonl") and not p.is_symlink() and p.is_file():
                found.append(p)
    return found


def units(home):
    home = pathlib.Path(home)
    for top in EMPTY_DIRS:
        yield from ([p] for p in _rollouts(home / top))
