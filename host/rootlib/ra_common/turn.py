"""Turn kinds the agent can't change: which bridge turn a process belongs to, recorded by root.

The chat bridge runs as the agent user, so anything it puts in the turn's environment (RA_TASK_KIND) or in a
file it owns, the agent can change too. For the turn kinds in KINDS the bridge instead asks root to record
the turn (`sudo ra-turn begin KIND PID`, right after starting provider_chat and before it sends the prompt):
TURNS_DIR/<pid>-<start>.json, root:root 0644 in a root 0755 dir on /run (tmpfs: gone after a reboot).

kind_of(pid) answers "which recorded turn is this process part of?" from what root sees in /proc, never from
the environment:
  - ancestry: the process, or one of its ancestors, is a recorded turn's provider_chat process (same pid and
    start time, so a reused pid doesn't match);
  - cgroup: the process is in the same systemd service as that turn but no longer under the bridge (the turn's
    parent isn't an ancestor: it detached itself with setsid/nohup and its parent exited), so it still counts.
    Every process still under the bridge is left out: the bridge itself, its own calls (owner-tap relays,
    task-failure emails) and a concurrent turn (only ancestry decides those). For a read-only kind the bridge
    runs the turn alone (lib/chat/bridge_workers.py pick()); a follow-up's run may share the service with
    another turn, so while one runs, any detached process there counts as part of it (no follow-up chains).
A record counts only while its process lives: nobody ends it, so the agent can't either. ra-turn has no
verb that removes a live one. Only the chat bridge itself can make one (begin(): the process that ran sudo is
the bridge unit's MainPID and the turn is its own child), so a turn can't record a sibling, a detached process
or itself as read-only and with it, through the cgroup rule, the whole service.

Email and scheduled turns ("mail": the owner's own, forwarded or Bcc'd email; "task": a scheduled task) are recorded
too, only so root can tell where a turn came from: ra-routes refuses routing proposals from them. They change
nothing else (signed.py signs for them as before).

Read-only kinds (READ_ONLY: failed job investigations, check-ins and PR subscription events): the root tools refuse
anything with a side effect (refuse_side_effect()), and root won't sign an agent-tasks request or a dev job
(ra_common/signed.py, `ra-turn sign`), which the wake-bot Lambda and the dev-job runner require. The one
exception is a PR subscription's event turn ("prsub") whose subscription holds the pr.review grant: root signs a
review-only job on that subscription's PR (signed.sign_job). Only the bridge's review command gets the extra
argument "SUB/PR/HEAD" (sub_of() reads it back). The provider has no tools and gets no such argument. Follow-up
runs ("followup") are recorded too, so "no follow-up from a follow-up" doesn't rest on the environment either:
root signs no followup or move request for them; they keep every other tool.

detached(pid, bridge_pid): a process in the chat bridge's service that isn't under the bridge any more. ra-turn
signs nothing for one (a detached child waiting until its turn is over), and the bridge kills them at the end of
every turn (lib/tracing/turn_record.py kill_strays()).

Limits (docs/ARCHITECTURE.md "Read-only turns"): a process that leaves the service's cgroup (e.g.
`systemd-run --user`: the agent user has linger, so its user manager runs) isn't covered; git push uses the
agent's own keys and isn't gated. This is a second layer under the prompt, not a sandbox.

bridge_turns()/other_turns(): how many chat-bridge turns run right now, from /proc alone (ra-sleep, agentctl
idle-check and install): the bridge's children that lead their own session are its provider_chat processes.

Stdlib only; used by the root tools (from /usr/local/lib/remote-agent) and by host/lib/tracing/turn_record.py (the
bundle's copy, as the agent user: reading only).
"""

import json
import os
import re
import stat
import time

from ra_common import Failed, Refused

TURNS_DIR = "/run/remote-agent/turns"
PROC = "/proc"
BRIDGE_UNIT = "remote-agent-chat.service"  # agentctl's CHAT_UNIT
BRIDGE_CGROUP = f"/system.slice/{BRIDGE_UNIT}"
ROOT_UID = 0
KINDS = ("jobfail", "followup", "peer_mail", "mail", "task", "checkin", "prsub", "decision")
# Positive evidence for settings only. Keep this out of kind_of(), including quiet=True:
# other tools treat an ordinary chat as an unrecorded turn.
OWNER_TEXT = "owner_text"
SETTING_REQUEST = re.compile(r"([a-z0-9_-]{1,64})/(!reset|=?[a-zA-Z0-9_.+-]{1,64})/([0-9]{1,15})/([0-9]{1,20})")
RECORD_KINDS = (*KINDS, OWNER_TEXT)
# Recorded only so root can tell them apart (ra-routes: no routing proposals from email or scheduled turns); they
# restrict nothing else, so a match on one of the original kinds always wins over them (kind_of()).
PLAIN_KINDS = ("mail", "task")
# Recorded only so root can tell an unattended turn from the owner's own chat turn (kind_of(quiet=True): a PR
# subscription is set or ended only from the owner's turn, ra_common/signed.py sign_sub). kind_of() leaves them out,
# so they restrict nothing else: a deploy decision turn (host lib/chat/chat_decisions.py) keeps what it may do.
QUIET_KINDS = ("decision",)
ORIGIN_KINDS = ("peer_mail",)  # kinds whose record may carry the turn's conversation (begin's origin)
ORIGIN = re.compile(r"(-?[0-9]{1,20})/([0-9a-f]{8})/([a-z][a-z0-9_-]{0,31})/([a-z][a-z0-9_-]{0,31})")
READ_ONLY = ("jobfail", "checkin", "prsub")
# Turns a stored schedule started: begin's extra argument is the firing task's id, task_of() reads it back
# (signed.py signs it as origin_task, so the wake-bot Lambda checks that task's grants, never the environment).
TASK_KINDS = ("task", "followup", "checkin")
TASK_ID = re.compile(r"[tfc][0-9a-f]{4}")
# A PR subscription's event turn: begin's extra argument is "SUB/PR/HEAD" (the subscription's id, its bound PR and the
# head SHA the bridge just read from GitHub) when the event may use the subscription's pr.review grant (sub_of();
# ra_common/signed.py sign_job: one review per head), else none.
SUB_KINDS = ("prsub",)
SUB = re.compile(r"([0-9a-f]{8})/([1-9][0-9]{0,8})/([0-9a-f]{40}|[0-9a-f]{64})")
NAME = re.compile(r"([0-9]{1,10})-([0-9]{1,20})\.json")
MAX_FILE = 4096
MAX_DEPTH = 64
WHY = {"jobfail": "this turn investigates a failed dev job and is read-only",
       "checkin": "this check-in turn is read-only",
       "prsub": "this turn reports an event on a subscribed PR and is read-only"}


# ---- /proc ----------------------------------------------------------------------------------------------

def proc_stat(pid, proc=None):
    """(ppid, start time in clock ticks) of a live process, or None."""
    try:
        with open(os.path.join(proc or PROC, str(int(pid)), "stat"), encoding="ascii", errors="replace") as f:
            rest = f.read().rsplit(")", 1)[1].split()
        return int(rest[1]), int(rest[19])
    except (OSError, ValueError, IndexError):
        return None


def proc_session(pid, proc=None):
    """(ppid, session id, start time) of a live process, or None."""
    try:
        with open(os.path.join(proc or PROC, str(int(pid)), "stat"), encoding="ascii", errors="replace") as f:
            rest = f.read().rsplit(")", 1)[1].split()
        return int(rest[1]), int(rest[3]), int(rest[19])
    except (OSError, ValueError, IndexError):
        return None


def proc_uid(pid, proc=None):
    try:
        return os.stat(os.path.join(proc or PROC, str(int(pid)))).st_uid
    except (OSError, ValueError):
        return None


def proc_comm(pid, proc=None):
    try:
        with open(os.path.join(proc or PROC, str(int(pid)), "comm"), encoding="utf-8", errors="replace") as f:
            return f.read(64).strip()
    except (OSError, ValueError):
        return None


def proc_cgroup(pid, proc=None):
    """The process's cgroup v2 path ("/system.slice/x.service"), or None."""
    try:
        with open(os.path.join(proc or PROC, str(int(pid)), "cgroup"), encoding="utf-8", errors="replace") as f:
            for line in f.read(MAX_FILE).splitlines():
                if line.startswith("0::"):
                    return line[3:].strip() or None
    except (OSError, ValueError):
        return None
    return None


def ancestry(pid, proc=None):
    """[(pid, start)] from pid up to (not including) pid 1."""
    out, seen = [], set()
    while pid and pid > 1 and pid not in seen and len(out) < MAX_DEPTH:
        seen.add(pid)
        st = proc_stat(pid, proc)
        if st is None:
            break
        out.append((pid, st[1]))
        pid = st[0]
    return out


def service_cgroup(cg):
    """Only a system service's cgroup is specific enough to stand for one turn."""
    return isinstance(cg, str) and cg.startswith("/system.slice/") and cg.endswith(".service")


def bridge_turns(main_pid, proc=None):
    """[(pid, start)] of the chat bridge's running turns: children of its main process (main_pid, systemd's
    MainPID of the bridge unit) that lead their own session. provider_chat starts that way (accounts.start_chat,
    start_new_session); the bridge's other children (sudo relays, provider_status checks) don't."""
    try:
        main_pid = int(main_pid)
        names = os.listdir(proc or PROC)
    except (TypeError, ValueError, OSError):
        return []
    out = []
    for name in names:
        if name.isdigit() and main_pid > 1:
            st = proc_session(name, proc)
            if st and st[0] == main_pid and st[1] == int(name):
                out.append((int(name), st[2]))
    return sorted(out)


def other_turns(main_pid, pid=None, proc=None):
    """How many chat-bridge turns run besides the one process `pid` (default: this one) is part of."""
    chain = set(ancestry(os.getpid() if pid is None else pid, proc))
    return len([t for t in bridge_turns(main_pid, proc) if t not in chain])


def sudo_caller(pid=None, proc=None):
    """The process that ran sudo to start `pid` (default: this one): the first ancestor above it that isn't a
    root-owned "sudo" (sudo may run as one or two processes). None when there's none."""
    pid = os.getpid() if pid is None else pid
    for p, _ in ancestry(pid, proc)[1:]:
        if not (proc_uid(p, proc) == ROOT_UID and proc_comm(p, proc) == "sudo"):
            return p
    return None


def bridge_main_pid(run=None):
    """The chat bridge unit's MainPID from systemd (0 when it isn't running or systemd can't say)."""
    return unit_main_pid(BRIDGE_UNIT, run)


def unit_main_pid(unit, run=None):
    import subprocess
    try:
        out = (run or subprocess.run)(["systemctl", "show", "-p", "MainPID", "--value", unit],
                                      capture_output=True, text=True, timeout=10).stdout
        return int(out.strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def in_user_namespace(proc=None):
    """True when this process runs in a user namespace (e.g. Codex's bubblewrap sandbox), where root's files
    show up as uid 65534 and /proc ancestry stops at the sandbox: the records can't be checked from there.
    Only explains a Failed to the caller; it never makes a check pass."""
    try:
        with open(os.path.join(proc or PROC, "self", "uid_map"), encoding="ascii") as f:
            return f.read(MAX_FILE).split() != ["0", "0", "4294967295"]
    except OSError:
        return False


# ---- records ----------------------------------------------------------------------------------------------

def _check(p, kind):
    """p is root's `kind` ("dir"/"file"), not a symlink, not group/other-writable. Failed otherwise: someone
    else could have put it there, so nothing in it counts and nothing is done."""
    st = os.lstat(p)
    ok = stat.S_ISDIR(st.st_mode) if kind == "dir" else stat.S_ISREG(st.st_mode)
    if not ok or st.st_uid != ROOT_UID or st.st_mode & 0o022:
        raise Failed(f"{p}: must be a {kind} owned by root and not writable by others; not using it")


def records(turns_dir=None, proc=None):
    """The live records: [{"kind", "pid", "start", "cgroup", "parent", "parent_start", "at"}]. A missing TURNS_DIR: none (only root can
    make it). A bad dir or file: Failed (fail closed)."""
    d = turns_dir or TURNS_DIR
    try:
        _check(d, "dir")
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return []
    except OSError as e:
        raise Failed(f"can't read {d} ({e.strerror or e}); not using it") from None
    out = []
    for name in names:
        m = NAME.fullmatch(name)
        if not m:
            continue
        p = os.path.join(d, name)
        try:
            _check(p, "file")
            with open(p, encoding="utf-8") as f:
                r = json.loads(f.read(MAX_FILE))
        except FileNotFoundError:
            continue  # pruned meanwhile
        except (OSError, ValueError) as e:
            raise Failed(f"can't read {p} ({e}); not using it") from None
        pid, start = int(m.group(1)), int(m.group(2))
        if not isinstance(r, dict) or r.get("kind") not in RECORD_KINDS or r.get("pid") != pid or r.get("start") != start:
            continue
        st = proc_stat(pid, proc)
        if st is None or st[1] != start:
            continue  # that turn is over
        out.append(r)
    return out


def _matching(pid, turns_dir, proc):
    """(records pid is under by ancestry, records it shares a service with after detaching)."""
    live = records(turns_dir, proc)
    if not live:
        return [], []
    pid = os.getpid() if pid is None else pid
    chain = set(ancestry(pid, proc))
    cg = proc_cgroup(pid, proc)
    return ([r for r in live if (r["pid"], r["start"]) in chain],
            [r for r in live if service_cgroup(r.get("cgroup")) and r.get("cgroup") == cg
             and (r.get("parent"), r.get("parent_start")) not in chain])


def kind_of(pid=None, turns_dir=None, proc=None, quiet=False):
    """The recorded kind of the turn process `pid` (default: this one) belongs to, or None. A read-only kind
    wins when two match. QUIET_KINDS only with quiet=True (is this the owner's own chat turn?). Failed when the
    records can't be trusted."""
    under, detached_ = _matching(pid, turns_dir, proc)
    found = [r["kind"] for r in under + detached_
             if r["kind"] != OWNER_TEXT and (quiet or r["kind"] not in QUIET_KINDS)]
    found = [k for k in found if k not in PLAIN_KINDS] or found
    for k in READ_ONLY:
        if k in found:
            return k
    return found[0] if found else None


def owner_text_order(key, value, pid=None, turns_dir=None, proc=None):
    """Require one live bridge turn by ancestry and its positive record. Never grant via cgroup."""
    under, detached_ = _matching(pid, turns_dir, proc)
    if detached_ or len(under) != 1 or under[0]["kind"] != OWNER_TEXT:
        return None
    record = under[0]
    grant = SETTING_REQUEST.fullmatch(str(record.get("setting_request")))
    if not grant or grant[1] != key or grant[2] != str(value):
        return None
    main = bridge_main_pid()
    if (main == record.get("parent") and (record["pid"], record["start"]) in bridge_turns(main, proc)
            and (main, record.get("parent_start")) in ancestry(os.getpid() if pid is None else pid, proc)):
        return [int(grant[3]), int(grant[4])]
    return None


def origin_of(pid=None, turns_dir=None, proc=None):
    """The conversation root recorded for the turn process `pid` runs under ({"chat", "conv", "account",
    "agent"}), only by ancestry and only when exactly one such record has one; else None. The bridge passes
    it to `ra-turn begin` (ORIGIN_KINDS), so a correspondent-mail turn can't name another conversation."""
    under, _ = _matching(pid, turns_dir, proc)
    found = [r["origin"] for r in under if isinstance(r.get("origin"), dict)]
    return dict(found[0]) if len(found) == 1 and len(under) == 1 else None


def task_of(pid=None, turns_dir=None, proc=None):
    """The firing task's id recorded for the scheduled turn process `pid` runs under (TASK_KINDS), only by ancestry
    and only when exactly one record matches and it has a well-formed id; else None."""
    under, _ = _matching(pid, turns_dir, proc)
    task = under[0].get("task") if len(under) == 1 and under[0].get("kind") in TASK_KINDS else None
    return task if isinstance(task, str) and TASK_ID.fullmatch(task) else None


def sub_of(pid=None, turns_dir=None, proc=None):
    """{"id", "pr", "head", "turn"} of the PR subscription event turn process `pid` runs under (SUB_KINDS, recorded
    with "SUB/PR/HEAD"), only by ancestry and only when exactly one record matches; else None. "turn": that
    record's "<pid>-<start>"."""
    under, _ = _matching(pid, turns_dir, proc)
    r = under[0] if len(under) == 1 and under[0].get("kind") in SUB_KINDS else None
    sub = r.get("sub") if r else None
    if not (isinstance(sub, dict) and isinstance(sub.get("id"), str) and type(sub.get("pr")) is int
            and isinstance(sub.get("head"), str) and SUB.fullmatch(f"{sub['id']}/{sub['pr']}/{sub['head']}")):
        return None
    return {"id": sub["id"], "pr": sub["pr"], "head": sub["head"], "turn": f"{r['pid']}-{r['start']}"}


def detached(pid=None, bridge_pid=None, proc=None):
    """True when process `pid` (default: this one) runs in the chat bridge's service but the bridge (bridge_pid, its
    MainPID; None: ask systemd, bridge_main_pid()) isn't among its ancestors: a turn's child that detached itself.
    Anything outside that service: False. An unknown MainPID counts as detached (fail closed)."""
    pid = os.getpid() if pid is None else pid
    if proc_cgroup(pid, proc) != BRIDGE_CGROUP:
        return False
    try:
        bridge_pid = int((bridge_main_pid() if bridge_pid is None else bridge_pid) or 0)
    except (TypeError, ValueError):
        bridge_pid = 0
    return bridge_pid <= 1 or bridge_pid not in {p for p, _ in ancestry(pid, proc)}


def read_only(pid=None, turns_dir=None, proc=None):
    """The read-only kind this process runs in, or None."""
    k = kind_of(pid, turns_dir, proc)
    return k if k in READ_ONLY else None


def refuse_side_effect(what, pid=None, turns_dir=None, proc=None):
    """Refused when the caller is part of a read-only turn. what: e.g. "sending email"."""
    k = read_only(pid, turns_dir, proc)
    if k:
        raise Refused(f"{WHY[k]}: {what} is not allowed here. Suggest it to the owner instead")


def parse_origin(text):
    """"CHAT/CONV/ACCOUNT/AGENT" (begin's optional origin) -> dict, or Refused."""
    m = ORIGIN.fullmatch(str(text or ""))
    if not m:
        raise Refused("origin must be CHAT/CONV/ACCOUNT/AGENT")
    return dict(zip(("chat", "conv", "account", "agent"), m.groups()))


def begin(kind, pid, caller_uid, bridge_pid, caller=None, turns_dir=None, proc=None, now=None, origin=None,
          task=None, sub=None):
    """Root: record `pid` (a child of the process that ran sudo, owned by caller_uid) as a turn of `kind`.
    Only for the chat bridge: the caller (sudo_caller(), or `caller`) must be bridge_pid (bridge_main_pid())
    and pid its direct child. origin: "CHAT/CONV/ACCOUNT/AGENT" of the conversation the turn runs in (only for
    ORIGIN_KINDS; origin_of() reads it back). task: the firing task's id (only for TASK_KINDS; task_of()).
    sub: "SUB/PR/HEAD" of a PR subscription's event (only for SUB_KINDS; sub_of()).
    -> the record. Prunes records of turns that are over."""
    if kind not in RECORD_KINDS:
        raise Refused(f"unknown turn kind {kind!r} (one of: {', '.join(RECORD_KINDS)})")
    setting_request = None
    if kind == OWNER_TEXT:
        if not SETTING_REQUEST.fullmatch(origin or ""):
            raise Refused("Invalid settings request.")
        setting_request, origin = origin, None
    if origin is not None and kind not in ORIGIN_KINDS:
        raise Refused(f"a {kind} turn has no origin")
    if task is not None and (kind not in TASK_KINDS or not TASK_ID.fullmatch(str(task))):
        raise Refused(f"a {kind} turn has no task" if kind not in TASK_KINDS else "not a task id")
    m = SUB.fullmatch(str(sub)) if sub is not None else None
    if sub is not None and (kind not in SUB_KINDS or not m):
        raise Refused(f"a {kind} turn has no subscription" if kind not in SUB_KINDS else "not SUB/PR/HEAD")
    origin = parse_origin(origin) if origin is not None else None
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        raise Refused(f"not a process id: {pid!r}") from None
    st = proc_stat(pid, proc)
    if pid <= 1 or st is None:
        raise Refused(f"no such process: {pid}")
    if proc_uid(pid, proc) != caller_uid:
        raise Refused(f"process {pid} isn't the caller's")
    mine = {p for p, _ in ancestry(os.getpid(), proc)}
    if st[0] not in mine:
        raise Refused(f"process {pid} isn't a child of the caller")
    caller = sudo_caller(proc=proc) if caller is None else caller
    try:
        bridge_pid = int(bridge_pid or 0)
    except (TypeError, ValueError):
        bridge_pid = 0
    if bridge_pid <= 1 or caller != bridge_pid or st[0] != bridge_pid:
        raise Refused("only the chat bridge records turns (its own provider_chat, from its main process)")
    d = turns_dir or TURNS_DIR
    parent = os.path.dirname(d)
    for p in (parent, d):
        if not os.path.lexists(p):
            os.mkdir(p, 0o755)
        _check(p, "dir")
        os.chmod(p, 0o755)
    prune(d, proc)
    parent = proc_stat(st[0], proc)
    r = {"v": 1, "kind": kind, "pid": pid, "start": st[1], "cgroup": proc_cgroup(pid, proc),
         "parent": st[0], "parent_start": parent[1] if parent else None, "at": int(now or time.time())}
    if setting_request:
        r["setting_request"] = setting_request
    if origin:
        r["origin"] = origin
    if task:
        r["task"] = task
    if m:
        r["sub"] = {"id": m.group(1), "pr": int(m.group(2)), "head": m.group(3)}
    p = os.path.join(d, f"{pid}-{st[1]}.json")
    tmp = f"{p}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(r, sort_keys=True))
    except BaseException:
        os.unlink(tmp)
        raise
    os.replace(tmp, p)
    return r


def prune(turns_dir=None, proc=None):
    """Remove the records of turns that are over (and stray files). Root only."""
    d = turns_dir or TURNS_DIR
    for name in os.listdir(d):
        m = NAME.fullmatch(name)
        st = proc_stat(int(m.group(1)), proc) if m else None
        if m and st is not None and st[1] == int(m.group(2)):
            continue
        try:
            os.unlink(os.path.join(d, name))
        except OSError:
            pass  # gone meanwhile, or a directory (left alone; never a match)
