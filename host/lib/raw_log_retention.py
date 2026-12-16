#!/usr/bin/env python3
"""Raw CLI log retention: the host, not each CLI, decides how long raw session logs are kept.

  raw_log_retention.py [--dry-run] [--days N]   prune every account dir (nightly timer, as the agent user)
  raw_log_retention.py cli-settings             only turn the CLIs' own cleanup off (agentctl install)

The owner's raw_log_retention_days setting (default 30, 7 to 365; ra_common/user_settings.py) applies to every
agent. Each provider with a providers/<name>/retention.py adapter names its session data in one account dir
(units(home): lists of paths deleted together); the dirs come from provider.sh's ACCOUNT_DIR for each account
(lib/accounts.py), so a new provider or account needs no change here. A unit goes when the newest mtime of
everything in it is older than the setting: a session with one fresh file is kept whole. Symlinks are never
followed. Before pruning, adapters with cli_cleanup_off(home) turn the CLI's own sweep off (Claude's
cleanupPeriodDays), so the two never disagree. The protected transcript store (/srv/agent/transcripts) is
not touched.

A failure on one account dir is logged and the run goes on with the rest; it exits 1 if any failed. When the
setting can't be read, nothing is deleted and the run fails. --dry-run prints the counts and paths it would
delete and changes nothing. One action event per run (tool raw-log-retention): per kind (claude/codex) homes,
files, bytes and errors, the days used and where they came from. Never paths or session ids.
"""

import argparse
import os
import pathlib
import shutil
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import accounts  # noqa: E402  (same directory)
import host_config  # noqa: E402
from tracing import tracing  # noqa: E402

from ra_common import user_settings  # noqa: E402  (accounts puts rootlib on the path)

SETTING = "raw_log_retention_days"
TOOL = "raw-log-retention"
DAY = 86400


def log(msg):
    print(f"raw-log-retention: {msg}", file=sys.stderr, flush=True)


def homes(home=None, root=accounts.RA_ROOT):
    """(provider, account, adapter, real dir) for each existing account dir of a provider with a retention
    adapter, each real dir once (a symlinked account dir is skipped: its target is listed in its own right)."""
    seen = set()
    for script in sorted((pathlib.Path(root) / "providers").glob("*/provider.sh")):
        provider = script.parent.name
        adapter = accounts.load_provider_module(provider, "retention", root)
        if adapter is None:
            continue
        for account in accounts.ACCOUNTS:  # every login dir present, also a work dir no longer selectable
            d = accounts.config_dir(provider, account, home, root)
            if d is None or d.is_symlink() or not d.is_dir():
                continue
            real = pathlib.Path(os.path.realpath(d))
            if real in seen:
                continue
            seen.add(real)
            yield provider, account, adapter, real


def _raise(error):
    raise error


def scan(paths):
    """(newest mtime, files, bytes) of the unit, by lstat: never through a symlink."""
    newest, files, size = 0.0, 0, 0
    for p in paths:
        st = os.lstat(p)
        newest = max(newest, st.st_mtime)
        if not os.path.isdir(p) or os.path.islink(p):
            files, size = files + 1, size + st.st_size
            continue
        # Doesn't enter symlinked dirs. An unreadable subdir raises: it might hold a fresh file.
        for dirpath, dirnames, filenames in os.walk(p, onerror=_raise):
            for name in dirnames + filenames:
                st = os.lstat(os.path.join(dirpath, name))
                newest = max(newest, st.st_mtime)
                if name in filenames or os.path.islink(os.path.join(dirpath, name)):
                    files, size = files + 1, size + st.st_size
    return newest, files, size


def remove(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)  # unlinks symlinks inside, never their targets
    else:
        os.unlink(path)


def remove_empty_dirs(top):
    """Remove the empty dirs below top (not top), deepest first."""
    if top.is_symlink() or not top.is_dir():
        return
    for dirpath, dirnames, _ in os.walk(top, topdown=False):
        if pathlib.Path(dirpath) == top:
            continue
        try:
            os.rmdir(dirpath)
        except OSError:
            pass  # not empty


def prune_home(adapter, home, cutoff, dry_run, out=sys.stdout):
    """{"files", "bytes", "errors"} for one account dir. Raises when the dir can't be listed."""
    stats = {"files": 0, "bytes": 0, "errors": 0}
    for unit in list(adapter.units(home)):
        try:
            newest, files, size = scan(unit)
        except OSError as e:
            stats["errors"] += 1
            log(f"{home}: couldn't read a session ({e.__class__.__name__})")
            continue
        if newest >= cutoff:
            continue
        if dry_run:
            for p in unit:
                print(p, file=out)
        else:
            try:
                for p in unit:
                    remove(p)
            except OSError as e:
                stats["errors"] += 1
                log(f"{home}: couldn't delete a session ({e.__class__.__name__})")
                continue
        stats["files"] += files
        stats["bytes"] += size
    if not dry_run:
        for top in getattr(adapter, "EMPTY_DIRS", ()):
            remove_empty_dirs(home / top)
    return stats


def cli_cleanup_off(provider, account, adapter, d):
    """Turn one account dir's CLI cleanup off (when the adapter can) -> True when that failed."""
    off = getattr(adapter, "cli_cleanup_off", None)
    try:
        if off is not None and off(d) == "changed":
            log(f"{provider} ({account}): turned the CLI's own log cleanup off")
        return False
    except (OSError, ValueError) as e:
        log(f"{provider} ({account}): couldn't turn the CLI's own log cleanup off ({e.__class__.__name__}: {e})")
        return True


def cli_settings(home=None, root=accounts.RA_ROOT):
    """Turn every CLI's own cleanup off (agentctl install) -> exit code. One action event."""
    found = list(homes(home, root))
    failed = sum(cli_cleanup_off(*h) for h in found)
    tracing.write_action(TOOL, "cli_settings", "error" if failed else "ok", "home_failed" if failed else None,
                         trace_id=tracing.current_trace_id() or tracing.new_trace_id(), homes=len(found),
                         homes_failed=failed)
    return 1 if failed else 0


def retention_days(override=None):
    """(days, source): --days, else the owner's setting. Raises ValueError / ra_common.Failed."""
    if override is not None:
        return user_settings.validate(SETTING, override), "override"
    return user_settings.validate(SETTING, host_config.operational_limit(SETTING)), "setting"


def run(dry_run=False, days=None, home=None, root=accounts.RA_ROOT, now=None, out=sys.stdout):
    trace_id = tracing.current_trace_id() or tracing.new_trace_id()
    action = "dry_run" if dry_run else "prune"
    try:
        days, source = retention_days(days)
    except Exception as e:  # noqa: BLE001 (store or configuration trouble: delete nothing)
        log(f"the {SETTING} setting is unavailable, nothing deleted ({e})")
        tracing.write_action(TOOL, action, "error", "setting_unavailable", trace_id=trace_id)
        return 1
    cutoff = (time.time() if now is None else now) - days * DAY
    totals, failed = {}, 0
    for provider, account, adapter, d in homes(home, root):
        kind = getattr(adapter, "KIND", provider)
        t = totals.setdefault(kind, {"homes": 0, "files": 0, "bytes": 0, "errors": 0})
        t["homes"] += 1
        ok = True
        if not dry_run and cli_cleanup_off(provider, account, adapter, d):
            ok = False
            t["errors"] += 1
        try:
            stats = prune_home(adapter, d, cutoff, dry_run, out)
        except Exception as e:  # noqa: BLE001 (one account dir's trouble never stops the others)
            ok = False
            t["errors"] += 1
            log(f"{provider} ({account}): failed ({e.__class__.__name__}: {e})")
        else:
            ok = ok and not stats["errors"]
            for k in ("files", "bytes", "errors"):
                t[k] += stats[k]
            verb = "would delete" if dry_run else "deleted"
            log(f"{provider} ({account}): {verb} {stats['files']} files, {stats['bytes']} bytes"
                + (f", {stats['errors']} errors" if stats["errors"] else ""))
        failed += not ok
    meta = {"days": days, "source": source, "homes_failed": failed}
    for kind, t in sorted(totals.items()):
        meta.update({f"{kind}_{k}": v for k, v in t.items()})
    tracing.write_action(TOOL, action, "error" if failed else "ok", "home_failed" if failed else None,
                         trace_id=trace_id, **meta)
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prune raw CLI session logs older than raw_log_retention_days.")
    parser.add_argument("command", nargs="?", choices=("prune", "cli-settings"), default="prune")
    parser.add_argument("--dry-run", action="store_true", help="print what would be deleted; change nothing")
    parser.add_argument("--days", type=int, help="use this many days instead of the setting (same 7-365 range)")
    args = parser.parse_args(argv)
    if args.command == "cli-settings":
        return cli_settings()
    return run(dry_run=args.dry_run, days=args.days)


if __name__ == "__main__":
    sys.exit(main())
