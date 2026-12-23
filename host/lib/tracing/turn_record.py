"""The bridge's side of ra_common/turn.py: record a turn's kind through root, read it back as the agent, and have
root sign what a turn asks for (ra_common/signed.py).

started(p, kind): accounts.start_chat calls it right after provider_chat started (RA_TASK_KIND), before the
bridge writes the prompt to its stdin; for the kinds in RECORDED it runs `sudo -n /usr/local/bin/ra-turn begin KIND PID`
(+ CHAT/CONV/ACCOUNT/AGENT for a peer_mail turn that resumes a conversation: ra-email's peer delegations; + the
firing task's id, RA_TASK_ID, for a task, followup or checkin run; + "SUB/PR/HEAD", RA_TASK_ID too, for the
bridge's separate pr.review command). A deploy decision turn is recorded too (turn.QUIET_KINDS: it
restricts nothing, it only tells root the turn isn't the owner's).
A failure stops the turn before it saw anything (fail closed): a jobfail turn must be read-only, and a follow-up's
run must not be able to set more follow-ups.

current(): the recorded kind of the turn this process is part of (agent-dev, agent-tasks), from root's record and
/proc, never from the environment. None outside such a turn; "unknown" when the records can't be read (callers
treat it as read-only: fail closed).

sign(what, obj): root signs a task, job or subscription. control_job authorizes an owner request
or lets the worker consume a pending round count.
check_job(job): `sudo ra-turn check job` (the dev-job runner, before it runs a job); verify_job(job): `sudo ra-turn
verify job` (the bridge's Retry tap: root's own copy of the failed job, when its record wasn't changed);
These return (result, problem, refused): refused is True when root said no (exit 3), not when it couldn't be asked. trace_id:
passed to root as RA_TRACE_ID (sudo keeps it), so root's action event joins the job's trace.

kill_strays(): the bridge, after every turn: kills the agent user's processes left in the bridge's service that are
no longer under the bridge (a turn's child that detached itself, e.g. `setsid nohup ... &`), so nothing a turn
started outlives it. Processes still under the bridge (the bridge, its own calls, a concurrent turn) are never
touched. Not covered: a process that left the service (`systemd-run --user`, the agent user has linger).
"""

import hashlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

from chat import chat_turn
import host_config  # same directory

_ROOTLIB = str(pathlib.Path(__file__).resolve().parent.parent.parent / "rootlib")
if _ROOTLIB not in sys.path:
    sys.path.append(_ROOTLIB)
from ra_common import Failed  # noqa: E402
from ra_common import signed as ra_signed  # noqa: E402
from ra_common import turn  # noqa: E402

RA_TURN = "/usr/local/bin/ra-turn"
RECORDED = turn.KINDS
OWNER_TEXT = turn.OWNER_TEXT
READ_ONLY = turn.READ_ONLY
TASK_KINDS = turn.TASK_KINDS
SUB_KINDS = turn.SUB_KINDS
TIMEOUT = 20
CGROUP_FS = "/sys/fs/cgroup"
STRAY_PASSES = 5  # a stray that keeps forking gets this many SIGKILL rounds


def origin_arg(env):
    """"CHAT/CONV/ACCOUNT/AGENT" for `ra-turn begin` from a turn's environment (the bridge set it), or None when
    the turn has no conversation yet (a fresh one) or a field isn't well-formed."""
    parts = [str((env or {}).get(k) or "") for k in ("RA_CHAT_ID", "RA_CONV_ID", "RA_ACCOUNT", "RA_AGENT")]
    text = "/".join(parts)
    return text if turn.ORIGIN.fullmatch(text) else None


def task_arg(env):
    """A scheduled run's task id for `ra-turn begin` from the turn's environment (the bridge set RA_TASK_ID), or
    None when it isn't one."""
    task = str((env or {}).get("RA_TASK_ID") or "")
    return task if turn.TASK_ID.fullmatch(task) else None


def sub_arg(env):
    """The bridge review command's "SUB/PR/HEAD" for `ra-turn begin` (the bridge set RA_TASK_ID), or None."""
    sub = str((env or {}).get("RA_TASK_ID") or "")
    return sub if turn.SUB.fullmatch(sub) else None


def record(kind, pid, run=None, origin=None, trace_id=None):
    """Record provider_chat process `pid` as a `kind` turn (origin: its conversation, ORIGIN_KINDS only; or the
    firing task's id, or the exact display request for OWNER_TEXT). -> None, or why it couldn't."""
    extra = origin and kind in (*turn.ORIGIN_KINDS, *turn.TASK_KINDS, *turn.SUB_KINDS, OWNER_TEXT)
    argv = ["sudo", "-n", RA_TURN, "begin", kind, str(pid)] + ([origin] if extra else [])
    try:
        p = (run or subprocess.run)(argv, capture_output=True, text=True, timeout=TIMEOUT,
                                    env=dict(os.environ, RA_TRACE_ID=trace_id) if trace_id else None)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"ra-turn didn't run ({e.__class__.__name__})"
    if p.returncode != 0:
        return (p.stderr or p.stdout or f"ra-turn exited {p.returncode}").strip()[-300:]
    return None


def started(p, kind, kill_wait=10, run=None, env=None):
    """provider_chat process p just started a `kind` turn (nothing written to its stdin yet): record it when it's a
    RECORDED kind (env: the turn's environment, for a peer_mail turn's conversation). -> None, or the error reply
    when it couldn't be recorded (p is stopped then)."""
    if kind not in RECORDED:
        return None
    problem = record(kind, p.pid, run, origin_arg(env) if kind in turn.ORIGIN_KINDS
                     else task_arg(env) if kind in TASK_KINDS else sub_arg(env) if kind in turn.SUB_KINDS else None,
                     **({"trace_id": (env or {}).get("RA_TRACE_ID")} if kind in SUB_KINDS else {}))
    if not problem:
        return None
    chat_turn.kill_group(p)
    chat_turn.collect(p, "", None, kill_wait, kill_wait)  # closes stdin without a prompt; reaps it
    what = "read-only turn" if kind in READ_ONLY else f"{kind} turn"
    host_config.log(f"{kind} turn not run: couldn't record it: {problem}")
    return f"couldn't record this {what} ({problem}), so it didn't run"


def current(pid=None, quiet=False):
    """This process's recorded turn kind, None, or "unknown" (records unreadable). quiet: count turn.QUIET_KINDS
    too (a deploy decision turn: is this the owner's own chat turn?)."""
    try:
        return turn.kind_of(pid, quiet=quiet)
    except Failed:
        return "unknown"


SYSTEMCTL = "/usr/bin/systemctl"


def _systemctl(argv, **kwargs):
    """subprocess.run for ra_common.turn.unit_main_pid with systemctl by its absolute path, not PATH's."""
    return subprocess.run([SYSTEMCTL, *argv[1:]], **kwargs)


def in_bridge_turn(pid=None, bridge_pid=None, proc=None):
    """True when process `pid` (default: this one) runs under one of the chat bridge's turns (a provider_chat child of
    its main process, ra_common.turn.bridge_turns), from /proc alone. A dev or review job, a Remote Control session or
    a process that left the turn: False. Anything that can't be read: False (callers refuse on it). The bridge's MainPID
    comes from SYSTEMCTL by absolute path: the caller runs without sudo and could put another `systemctl` first on PATH."""
    try:
        main = turn.unit_main_pid(turn.BRIDGE_UNIT, _systemctl) if bridge_pid is None else bridge_pid
        turns = set(turn.bridge_turns(main, proc))
        return bool(turns) and bool(turns & set(turn.ancestry(os.getpid() if pid is None else pid, proc)))
    except Exception:  # noqa: BLE001  (fail closed)
        return False


def sandboxed():
    """Look for a sandbox after root's records or signature are unavailable."""
    if turn.in_user_namespace():
        return True
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as status:
            if any(line.split() == ["NoNewPrivs:", "1"] for line in status):
                return True
    except OSError:
        pass
    try:
        return os.stat("/etc/sudo.conf").st_uid == 65534
    except OSError:
        return False


SANDBOXED = ("can't verify the turn kind inside a sandbox, so this is refused. Run `{cmd}` as one plain "
             "command (no pipes, `&&`/`;` or `$(...)`) so it runs outside the sandbox.")


def read_only(pid=None):
    """True in a read-only turn (or when that can't be told)."""
    k = current(pid)
    return k == "unknown" or k in READ_ONLY


def _root(argv, data, run=None, trace_id=None):
    """sudo -n ra-turn ARGV with data (JSON) on stdin -> (stdout, problem, refused). trace_id: RA_TRACE_ID for root
    (else this process's own, if any)."""
    env = dict(os.environ)
    if trace_id:
        env["RA_TRACE_ID"] = trace_id
    try:
        p = (run or subprocess.run)(["sudo", "-n", RA_TURN, *argv], input=json.dumps(data, ensure_ascii=False),
                                    capture_output=True, text=True, timeout=TIMEOUT, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"ra-turn didn't run ({e.__class__.__name__})", False
    if p.returncode != 0:
        msg = (p.stderr or p.stdout or f"ra-turn exited {p.returncode}").strip()[-500:]
        return None, msg.removeprefix("ra-turn: refused: ").removeprefix("ra-turn: "), p.returncode == 3
    return p.stdout, None, False


def _json_answer(out, problem, refused):
    if problem:
        return None, problem, refused
    try:
        res = json.loads(out)
    except ValueError:
        return None, "ra-turn's answer isn't JSON", False
    return (res, None, False) if isinstance(res, dict) else (None, "ra-turn's answer isn't an object", False)


def sign(what, obj, run=None, trace_id=None):
    """Root's signature for an agent-tasks request (what="task": the signed request), a new dev job ("job": its
    "signed" stamp), a new PR subscription ("sub": root's signed copy) or the owner's decisions about a PR's findings
    ("override": root's new record). -> (dict, problem, refused)."""
    return _json_answer(*_root(["sign", what], obj, run, trace_id))


def verify_override(repo, pr, run=None, trace_id=None):
    """Root's record of a PR's owner overrides ({} for none). Read it through devjobs.loop_content.overrides().
    -> (dict, problem, refused)."""
    return _json_answer(*_root(["verify", "override"], {"repo": repo, "pr": pr}, run, trace_id))


def verify_sub(sub_id, run=None, trace_id=None, *, ended=False):
    """Bridge only. Return the live subscription or, with ended=True, only a confirmed ending and its chat."""
    req = {"id": sub_id, "ended": True} if ended else {"id": sub_id}
    return _json_answer(*_root(["verify", "sub"], req, run, trace_id))


def end_sub(sub_id, reason, run=None, trace_id=None):
    """Root ends PR subscription `sub_id` (the chat bridge, or the owner's chat turn with reason "cancelled").
    -> (dict, problem, refused)."""
    return _json_answer(*_root(["end", "sub"], {"id": sub_id, "reason": reason}, run, trace_id))


def pin_sub(sub_id, pr, branch, run=None, trace_id=None, observation=None):
    """The chat bridge pins the PR a --job or --branch subscription follows (root checks it against what it signed).
    -> (root's copy, problem, refused)."""
    req = {"id": sub_id, "pr": pr, "branch": branch, "observation": observation}
    return _json_answer(*_root(["pin", "sub"], req, run, trace_id))


def note_sub(sub_id, event, step, run=None, trace_id=None, **meta):
    """The chat bridge has root write one activity line for a subscription's event (fixed codes, ids and counts
    only: reason, job, pr, round, verdict, findings). -> (dict, problem, refused)."""
    fields = ("reason", "job", "pr", "round", "verdict", "findings", "head", "reviewed_head", "phase")
    req = {"id": sub_id, "event": event, "step": step, "trace_id": trace_id,
           **{k: v for k, v in meta.items() if k in fields and v is not None}}
    return _json_answer(*_root(["note", "sub"], req, run, trace_id))


def note_brief():
    """Ask root to record a brief save on the current chat trace."""
    return _json_answer(*_root(["note", "brief"], {}))


def note_job(job_id, event, run=None, trace_id=None, **meta):
    """Root writes one activity line for a dev job's lifecycle (ra_common/loop_events.py): "queued" (only the id),
    "done" or "failed" (the dev-job worker only; pr, round, verdict, findings). -> (dict, problem, refused)."""
    fields = ("pr", "round", "verdict", "findings", "head", "reviewed_head", "phase")
    req = {"id": job_id, "event": event, "trace_id": trace_id,
           **{k: v for k, v in meta.items() if k in fields and v is not None}}
    return _json_answer(*_root(["note", "job"], req, run, trace_id))


FACT_FIELDS = ("kind", "repo", "pr", "head", "job", "opened", "round", "verdict", "findings", "review_status",
               "override", "decisions")


def note_fact(kind, run=None, trace_id=None, **fields):
    """Root writes one fact of the loop, once per fact id (ra_common/loop_events.py): a PR fact from the chat bridge,
    a job fact from the dev-job worker, an outside review from the bridge, override_recorded from the owner's chat turn,
    override_applied from the worker or the bridge. -> ({"ok", "fact", "duplicate"}, problem, refused)."""
    req = {"kind": kind, "trace_id": trace_id,
           **{k: v for k, v in fields.items() if k in FACT_FIELDS and v is not None}}
    return _json_answer(*_root(["note", "fact"], req, run, trace_id))


def check_job(job, run=None, trace_id=None, *, inspect_only=False):
    """Root checks a queued job's stamp. Only a claim consumes the run-once ID.
    -> (True, None, False) or (None, problem, refused)."""
    out, problem, refused = _root(["inspect" if inspect_only else "check", "job"], job, run, trace_id)
    return (True, None, False) if problem is None else (None, problem, refused)


def control_job(job, rounds=None, *, take=False, stop_only=False, now_only=False, trace_id=None):
    req = {"id": job["id"], "trace_id": job.get("trace_id"), "rounds": rounds}
    if not take and job.get("repo"):
        req["repo"] = job["repo"]
    if not take and job.get("status") == "queued":
        req["queued"] = job
    if stop_only:
        req["stop_only"] = True
    if now_only:
        req["now_only"] = True
    return _json_answer(*_root(["take" if take else "control", "job"], req, trace_id=trace_id))


def job_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def report_digest(job):
    fields = ("id", "trace_id", "repo", "github_repo", "branch", "pr_number", "pr_url", "continues",
              "review_reports", "step_reports", "progress_reviews", "status", "review_only", "sync",
              "expected_repo", "expected_head", "chat_id", "continuation_id", "pending_push", "review_published")
    # Failure activity always has the fixed outcome "failed". It uses no terminal
    # timestamp, verdict or round from the writable job file.
    if job.get("status") not in ("running", "failed"):
        fields += ("finished", "verdict", "round")
    return job_digest([job.get(k) for k in fields])


def job_boundary(job, stage):
    # Bind the entire execution snapshot, including the lease and controls. Report repair
    # can still work after the next step starts or a Retry adds fields to a terminal job.
    req = {"id": job["id"], "trace_id": job.get("trace_id"), "stage": stage,
           "digest": job_digest({k: v for k, v in job.items() if k != "retry_facts"}),
           "reports": report_digest(job)}
    if stage == "arm" and job["loop_state"]["stage"] == "settled":
        # A settled review is an observed outcome. A failure is only evidence once prepare reports it.
        req["settlement"] = report_digest(dict(job, status="done", finished=job["settled_at"]))
    if stage == "repair" and job["status"] == "done" and job.get("verdict") == "needs attention":
        # A stopped run cannot claim approval from running reports alone.
        req["interrupted"] = report_digest(dict(job, status="running"))
    _, problem, refused = _root(["boundary", "job"], req, trace_id=job.get("trace_id"))
    return problem, refused


def review_evidence(job, *, record, trace_id):
    """Bind a published review (the worker's, or an outside one the bridge took) to its PR, checkout and exact
    structured findings."""
    fields = ("id", "repo", "github_repo", "pr_number", "branch", "review_commit", "published_round", "open_findings")
    req = {"id": job["id"], "record": record, "pr_key": job_digest([job["github_repo"].lower(), job["pr_number"]]),
           "digest": job_digest([job.get(k) for k in fields])}
    _, problem, _ = _root(["review", "job"], req, trace_id=trace_id)
    return problem is None


def sign_continuation(job, trace_id=None):
    """Only the worker can ask root to sign this continuation."""
    return _json_answer(*_root(["continue", "job"], job, trace_id=trace_id))


def migrate_job(checkpoint, trace_id=None):
    """Verify an old checkpoint digest, or clear the digests after worker startup recovery."""
    _, problem, _ = _root(["migrate", "job"], checkpoint, trace_id=trace_id)
    return problem


def verify_job(job, run=None, trace_id=None):
    """Root's own copy of failed job `job` (what it signed) when the record's Retry fields still match it.
    Only those fields go to root (signed.RETRY_FIELDS): a finished job's review reports and logs can be larger
    than root takes. -> (dict, problem, refused)."""
    fields = {k: job[k] for k in ra_signed.RETRY_FIELDS if k in job} if isinstance(job, dict) else job
    return _json_answer(*_root(["verify", "job"], fields, run, trace_id))


def strays(me=None, proc=None, cgroup_fs=None, uid=None, bridge_pid=None):
    """[pid] of the agent user's processes in the chat bridge's service that aren't under it. Only when this process
    is the bridge's main process (systemd's MainPID; bridge_pid for tests): anything else, e.g. tests run from inside
    a chat turn, finds none."""
    me = os.getpid() if me is None else me
    cg = turn.proc_cgroup(me, proc)
    if cg != turn.BRIDGE_CGROUP or me != (turn.bridge_main_pid() if bridge_pid is None else bridge_pid):
        return []
    uid = os.getuid() if uid is None else uid
    try:
        with open(f"{cgroup_fs or CGROUP_FS}{cg}/cgroup.procs", encoding="ascii") as f:
            pids = [int(x) for x in f.read().split()]
    except (OSError, ValueError):
        return []
    return [p for p in pids if p != me and turn.proc_uid(p, proc) == uid
            and me not in {a for a, _ in turn.ancestry(p, proc)}]


def kill_strays(trace_id=None, find=None, kill=os.kill):
    """Kill what strays() finds (SIGKILL, up to STRAY_PASSES rounds). -> how many were killed. One bridge.kill_strays
    action event (count only) when any were."""
    find, killed = find or strays, 0
    for _ in range(STRAY_PASSES):
        found = find()
        if not found:
            break
        for p in found:
            try:
                kill(p, signal.SIGKILL)
                killed += 1
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(0.05)
    if killed:
        from tracing import tracing  # lazily: tracing isn't needed for the common case
        host_config.log(f"killed {killed} process(es) a turn left behind detached")
        tracing.write_action("bridge", "bridge.kill_strays", "ok", None, trace_id, count=killed)
    return killed
