"""Keep-awake holds and idle-stop settings: the one place that says what keeps the host up and for how long
(docs/architecture/power.md "Keep-awake holds and idle settings"). Stdlib only.

Holds. A flow that needs the host awake registers a hold instead of adding its own idle check:
  register(source, key, reason, until)  one JSON file per hold in HOLDS_DIR: {"v", "source", "key", "reason",
                                        "created", "until"} (created survives a refresh of the same hold)
  release(source, key)                  removes it
  sync(source, wanted, ttl)             a service's whole set for one source: registers or refreshes every
                                        key in `wanted` ({key: reason}, until = now + ttl), releases the rest
  holds()                               every readable hold, expired ones included
Writers are our own services (the chat bridge, the dev-job worker), running as the agent user, so the agent
user could write a hold too. That's why the reader, not the writer, enforces the limits: `agentctl idle-check`
(root, check_holds()) counts a hold only while
  - it was written after this boot (a hold from before a power-off is stale: its writer is gone),
  - now < until, and
  - now < first_seen + awake_hold_max_minutes, where first_seen is when root first saw that source/key
    (SEEN_FILE: root-owned, in /run, so a reboot forgets it). Rewriting "created" or "until" can't move it.
Writers refresh with a short ttl, so a crashed writer's hold ends within ttl. Expired holds are ignored by
every reader and deleted by the writer side (register/sync prune them). Root only reads HOLDS_DIR (no symlinks
followed, regular files up to MAX_FILE bytes, at most MAX_HOLDS of them); it never deletes there.

Idle settings. Three numbers; settings() is the only reader, change() the only writer:
  idle_stop_minutes       stop after this long without activity (0 = off; else at least 15)
  task_idle_stop_minutes  stop this long after a scheduled task that was the last thing (0 = off; else at least 5)
  awake_hold_max_minutes  the most one hold can keep the host up (MIN_HOLD..MAX_HOLD)
The deploy-time defaults come from Terraform through CONFIG_FILE (agentctl refresh_config; awake_hold_max_minutes
isn't a Terraform variable, so it's the built-in 240 unless the config has it: a new config key would restart the
agent service on deploy); the owner's runtime
override (Telegram /idle, signed by the wake bot, applied by root's ra-idle) lives in OVERRIDE_FILE (root dir
0755, file 0644; a file not owned by root or writable by others is ignored). change() checks the bounds and
records one activity event and one trace event.

CLI (agentctl as root: `python3 -I -c` with /usr/local/lib/remote-agent first on sys.path):
  get NAME                    the current value (an integer; 0 when unreadable)
  show                        every setting with its value and where it came from, one per line
  holds-check --boot EPOCH    counts the active holds and updates SEEN_FILE (root): prints "N source/key ..."
"""

import json
import os
import re
import stat
import sys
import time

HOLDS_DIR = "/srv/agent/home/.local/state/remote-agent/awake-holds"
SEEN_FILE = "/run/remote-agent/awake-seen.json"
CONFIG_FILE = "/etc/remote-agent/config.json"
OVERRIDE_DIR = "/srv/agent/idle"
OVERRIDE_FILE = os.path.join(OVERRIDE_DIR, "settings.json")
NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
REASON_MAX = 80
MAX_FILE = 4096
MAX_HOLDS = 100
MIN_HOLD, MAX_HOLD = 30, 1440
MAX_MINUTES = 525600  # a sanity limit (a year); Terraform has none

# name -> (built-in default when the host config has none, the Telegram word, the smallest value other than 0)
SETTINGS = {
    "idle_stop_minutes": (0, "stop", 15),
    "task_idle_stop_minutes": (0, "task", 5),
    "awake_hold_max_minutes": (240, "hold", MIN_HOLD),
}
WORDS = {word: name for name, (_, word, _) in SETTINGS.items()}


# ---- settings --------------------------------------------------------------------------------------------

def check(name, value):
    """value as an int if it's allowed for `name`; ValueError with the rule otherwise."""
    if name not in SETTINGS:
        raise ValueError(f"unknown setting {name!r}")
    if isinstance(value, bool) or not (isinstance(value, int) or isinstance(value, str) and value.isdigit()):
        raise ValueError(f"{name} must be a whole number of minutes")
    value, low = int(value), SETTINGS[name][2]
    if name == "awake_hold_max_minutes":
        if not MIN_HOLD <= value <= MAX_HOLD:
            raise ValueError(f"{name} must be {MIN_HOLD} to {MAX_HOLD} minutes")
    elif value != 0 and not low <= value <= MAX_MINUTES:
        raise ValueError(f"{name} must be 0 (off) or at least {low} minutes")
    return value


def _read_json(p, owner=None):
    """A small JSON object from p, or {} (missing, damaged, too large; owner: must be owned by that uid and not
    group/other-writable, the file and its directory)."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        if owner is not None:
            st = os.lstat(os.path.dirname(p))
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022:
                return {}
        fd = os.open(p, flags)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or owner is not None and (st.st_uid != owner or st.st_mode & 0o022):
                return {}
            data = f.read(MAX_FILE * 4 + 1)
        v = json.loads(data) if len(data) <= MAX_FILE * 4 else {}
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def load_override(path=None, owner=0):
    """The owner's override: {"changed": epoch, "values": {name: int}}, only the valid values."""
    v = _read_json(path or OVERRIDE_FILE, owner)
    values = {}
    for name, value in (v.get("values") or {}).items() if isinstance(v.get("values"), dict) else ():
        try:
            values[name] = check(name, value)
        except ValueError:
            pass
    changed = v.get("changed")
    return {"changed": changed if type(changed) is int else 0, "values": values}


def settings(config=None, override=None, owner=0):
    """{name: (value, "default" | "override")} for every setting. config: the host config dict (default: read
    CONFIG_FILE); override: the override file's path (tests)."""
    cfg = _read_json(CONFIG_FILE) if config is None else config
    over = load_override(override, owner)["values"]
    out = {}
    for name, (builtin, _, _) in SETTINGS.items():
        if name in over:
            out[name] = (over[name], "override")
            continue
        try:
            out[name] = (check(name, cfg[name]), "default")
        except (KeyError, ValueError):
            out[name] = (builtin, "default")
    return out


def value(name, **kw):
    return settings(**kw)[name][0]


def change(name, new, *, by, via, at=None, path=None, trace_id=None, tool="ra-idle"):
    """The one way to change a setting (root). new: minutes, or None to go back to the deploy-time default.
    Checks the bounds (ValueError), writes the override atomically, records the activity and trace events.
    -> (old value, new value, source now) as settings() reports them."""
    from ra_common import activity, files, trace  # root's copies; the readers above don't need them

    at = int(time.time()) if at is None else at
    if name not in SETTINGS:
        raise ValueError(f"unknown setting {name!r}")
    if new is not None:
        new = check(name, new)
    path = path or OVERRIDE_FILE
    before = settings(override=path, owner=os.geteuid())
    state = load_override(path, os.geteuid())
    if new is None:
        state["values"].pop(name, None)
    else:
        state["values"][name] = new
    files.ensure_dir(os.path.dirname(path), mode=0o755)
    files.write_private(path, json.dumps({"v": 1, "changed": at, "values": state["values"]}, sort_keys=True),
                        mode=0o644)
    after = settings(override=path, owner=os.geteuid())
    action = "idle-reset" if new is None else "idle-set"
    old_value, (new_value, source) = before[name][0], after[name]
    activity.record("power", action, "done", None, "owner", f"{SETTINGS[name][1]} {new_value} min",
                    {"setting": name, "value": new_value, "previous": old_value, "source": source, "via": via,
                     "by": by, "trace_id": trace_id}, tool=tool)
    trace.trace_write(tool, action=f"power.{action.replace('-', '_')}", outcome="ok",
                      meta={"setting": name, "value": new_value, "previous": old_value, "source": source, "via": via},
                      trace_id=trace_id)
    return old_value, new_value, source


# ---- holds: writing (the agent's services) -----------------------------------------------------------------

def _hold_file(source, key, d):
    if not (isinstance(source, str) and NAME.fullmatch(source) and isinstance(key, str) and NAME.fullmatch(key)):
        raise ValueError("hold source and key: 1-40 of a-z 0-9 _ . -, starting with a letter or digit")
    return os.path.join(d, f"{source}--{key}.json")


def _clean_reason(reason):
    text = "".join(c if c.isprintable() else " " for c in str(reason or ""))
    return " ".join(text.split())[:REASON_MAX]


def register(source, key, reason, until, *, now=None, d=None):
    """Write or refresh one hold. -> True when it's new (no live hold with this source/key before)."""
    d = d or HOLDS_DIR
    now = int(time.time()) if now is None else now
    p = _hold_file(source, key, d)
    os.makedirs(d, mode=0o755, exist_ok=True)
    prune(now, d)
    old = _read_json(p)
    fresh = not (old and _int(old.get("until")) > now)
    created = now if fresh else min(_int(old.get("created")) or now, now)
    data = {"v": 1, "source": source, "key": key, "reason": _clean_reason(reason), "created": created,
            "until": int(until)}
    tmp = f"{p}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, p)
    return fresh


def release(source, key, *, d=None):
    """Remove a hold. -> True when there was one."""
    try:
        os.unlink(_hold_file(source, key, d or HOLDS_DIR))
        return True
    except FileNotFoundError:
        return False


def sync(source, wanted, ttl, *, until=None, now=None, d=None):
    """Make `source`'s holds exactly `wanted` ({key: reason}), each until now + ttl seconds, or until[key] (epoch
    seconds) for a key that has a fixed end. -> (keys added, keys released)."""
    d = d or HOLDS_DIR
    now = int(time.time()) if now is None else now
    until = until or {}
    added = [key for key, reason in sorted(wanted.items())
             if register(source, key, reason, until.get(key, now + ttl), now=now, d=d)]
    released = [h["key"] for h in holds(d) if h["source"] == source and h["key"] not in wanted
                and release(source, h["key"], d=d)]
    return added, released


def prune(now=None, d=None):
    """Delete expired or damaged hold files (the writer side: never as root). -> how many."""
    if os.geteuid() == 0:
        return 0
    d = d or HOLDS_DIR
    now = int(time.time()) if now is None else now
    n = 0
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    for name in names:
        if not name.endswith(".json"):
            continue
        p = os.path.join(d, name)
        h = _read_json(p)
        if _int(h.get("until")) <= now:
            try:
                os.unlink(p)
                n += 1
            except OSError:
                pass
    return n


# ---- holds: reading ------------------------------------------------------------------------------------

def _int(v):
    return v if type(v) is int and v >= 0 else 0


def holds(d=None):
    """Every well-formed hold in d: dicts with source, key, reason, created, until and written (the file's
    mtime). Reads without following symlinks; skips anything odd. Never raises."""
    d = d or HOLDS_DIR
    out = []
    try:
        dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return out
    try:
        names = sorted(n for n in os.listdir(dfd) if n.endswith(".json"))[:MAX_HOLDS]
        for name in names:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            except OSError:
                continue
            with os.fdopen(fd, "rb") as f:
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE:
                    continue
                try:
                    h = json.loads(f.read(MAX_FILE + 1))
                except (OSError, ValueError):
                    continue
            if not (isinstance(h, dict) and isinstance(h.get("source"), str) and NAME.fullmatch(h["source"])
                    and isinstance(h.get("key"), str) and NAME.fullmatch(h["key"])
                    and name == f"{h['source']}--{h['key']}.json"):
                continue
            out.append({"source": h["source"], "key": h["key"], "reason": _clean_reason(h.get("reason")),
                        "created": _int(h.get("created")), "until": _int(h.get("until")), "written": int(st.st_mtime)})
    except OSError:
        pass
    finally:
        os.close(dfd)
    return out


def active(found, now, boot, cap_minutes, seen=None):
    """The holds in `found` that keep the host up now, each with "ends" (when it stops counting).
    seen: {"source/key": first seen} (root's record); a hold not in it counts from min(created, now)."""
    seen = seen or {}
    out = []
    for h in found:
        if h["written"] < boot:
            continue
        first = _int(seen.get(f"{h['source']}/{h['key']}")) or min(h["created"] or now, now)
        ends = min(h["until"], first + cap_minutes * 60)
        if now < ends:
            out.append(dict(h, ends=ends, first_seen=first))
    return out


def load_seen(path=None, owner=0):
    """Root's first-seen record ({"source/key": epoch}); trusted only when `owner` (root) owns it."""
    v = _read_json(path or SEEN_FILE, owner=owner)
    return {k: v[k] for k in v if isinstance(k, str) and _int(v[k])}


def check_holds(now, boot, *, d=None, seen_path=None, config=None, override=None):
    """agentctl idle-check (root): the active holds, and SEEN_FILE updated to the holds present now (a released
    hold starts a new count when it comes back). -> list of active holds."""
    seen_path = seen_path or SEEN_FILE
    cap = settings(config=config, override=override)["awake_hold_max_minutes"][0]
    found = [h for h in holds(d) if h["written"] >= boot]
    seen = load_seen(seen_path, os.geteuid())  # root's own record (the tests' user in tests)
    now_seen = {}
    for h in found:
        k = f"{h['source']}/{h['key']}"
        now_seen[k] = _int(seen.get(k)) or now
    if os.geteuid() == 0 or seen_path != SEEN_FILE:
        try:
            os.makedirs(os.path.dirname(seen_path), mode=0o755, exist_ok=True)
            tmp = f"{seen_path}.tmp{os.getpid()}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "w") as f:
                json.dump(now_seen, f)
            os.replace(tmp, seen_path)
        except OSError as e:
            print(f"awake: couldn't save {seen_path} ({e.strerror or e})", file=sys.stderr)
    return active(found, now, boot, cap, now_seen)


def status(now=None, boot=None, d=None):
    """For /host (any user): (settings(), active holds) using root's first-seen record when readable."""
    now = int(time.time()) if now is None else now
    if boot is None:
        try:
            with open("/proc/uptime") as f:
                boot = int(now - float(f.read().split()[0]))
        except (OSError, ValueError):
            boot = 0
    s = settings()
    return s, active(holds(d), now, boot, s["awake_hold_max_minutes"][0], load_seen())


# ---- CLI -------------------------------------------------------------------------------------------------

def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "get" and argv[1] in SETTINGS:
        try:
            print(value(argv[1]))
        except Exception:  # noqa: BLE001 (agentctl: 0 = off, as with a missing setting before)
            print(0)
        return 0
    if argv == ["show"]:
        for name, (v, source) in settings().items():
            print(f"{name}={v} ({source})")
        return 0
    if len(argv) == 3 and argv[:2] == ["holds-check", "--boot"] and argv[2].isdigit():
        found = check_holds(int(time.time()), int(argv[2]))
        print(" ".join([str(len(found))] + [f"{h['source']}/{h['key']}" for h in found]))
        return 0
    print("usage: awake get NAME | show | holds-check --boot EPOCH", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
