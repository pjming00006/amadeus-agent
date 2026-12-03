"""The bridge's side of ra_common/turn.py: record a turn's kind through root, read it back as the agent, and have
root sign what a turn asks for (ra_common/signed.py).

started(p, kind): accounts.start_chat calls it right after provider_chat started (RA_TASK_KIND), before the
bridge writes the prompt to its stdin; for the kinds in RECORDED it runs `sudo -n /usr/local/bin/ra-turn begin KIND PID`.
A failure stops the turn before it saw anything (fail closed): a jobfail turn must be read-only, and a follow-up's
run must not be able to set more follow-ups.

current(): the recorded kind of the turn this process is part of (agent-dev, agent-tasks), from root's record and
/proc, never from the environment. None outside such a turn; "unknown" when the records can't be read (callers
treat it as read-only: fail closed).

sign(what, obj): `sudo ra-turn sign task|job` -> root's signed request / job stamp (agent-tasks, dev_jobs.queue_job);
check_job(job): `sudo ra-turn check job` (the dev-job runner, before it runs a job). Both return (result, problem,
refused): refused is True when root said no (exit 3), not when it couldn't be asked.
"""

import json
import pathlib
import subprocess
import sys

from chat import chat_turn
import host_config  # same directory

_ROOTLIB = str(pathlib.Path(__file__).resolve().parent.parent.parent / "rootlib")
if _ROOTLIB not in sys.path:
    sys.path.append(_ROOTLIB)
from ra_common import Failed  # noqa: E402
from ra_common import turn  # noqa: E402

RA_TURN = "/usr/local/bin/ra-turn"
RECORDED = turn.KINDS
READ_ONLY = turn.READ_ONLY
TIMEOUT = 20


def record(kind, pid, run=None):
    """Record provider_chat process `pid` as a `kind` turn. -> None, or why it couldn't."""
    try:
        p = (run or subprocess.run)(["sudo", "-n", RA_TURN, "begin", kind, str(pid)], capture_output=True, text=True,
                                    timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"ra-turn didn't run ({e.__class__.__name__})"
    if p.returncode != 0:
        return (p.stderr or p.stdout or f"ra-turn exited {p.returncode}").strip()[-300:]
    return None


def started(p, kind, kill_wait=10, run=None):
    """provider_chat process p just started a `kind` turn (nothing written to its stdin yet): record it when it's a
    RECORDED kind. -> None, or the error reply when it couldn't be recorded (p is stopped then)."""
    if kind not in RECORDED:
        return None
    problem = record(kind, p.pid, run)
    if not problem:
        return None
    chat_turn.kill_group(p)
    chat_turn.collect(p, "", None, kill_wait, kill_wait)  # closes stdin without a prompt; reaps it
    what = "read-only turn" if kind in READ_ONLY else f"{kind} turn"
    host_config.log(f"{kind} turn not run: couldn't record it: {problem}")
    return f"couldn't record this {what} ({problem}), so it didn't run"


def current(pid=None):
    """This process's recorded turn kind, None, or "unknown" (records unreadable)."""
    try:
        return turn.kind_of(pid)
    except Failed:
        return "unknown"


def read_only(pid=None):
    """True in a read-only turn (or when that can't be told)."""
    k = current(pid)
    return k == "unknown" or k in READ_ONLY


def _root(argv, data, run=None):
    """sudo -n ra-turn ARGV with data (JSON) on stdin -> (stdout, problem, refused)."""
    try:
        p = (run or subprocess.run)(["sudo", "-n", RA_TURN, *argv], input=json.dumps(data, ensure_ascii=False),
                                    capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"ra-turn didn't run ({e.__class__.__name__})", False
    if p.returncode != 0:
        msg = (p.stderr or p.stdout or f"ra-turn exited {p.returncode}").strip()[-500:]
        return None, msg.removeprefix("ra-turn: refused: ").removeprefix("ra-turn: "), p.returncode == 3
    return p.stdout, None, False


def sign(what, obj, run=None):
    """Root's signature for an agent-tasks request (what="task": the signed request) or a new dev job ("job": its
    "signed" stamp). -> (dict, problem, refused)."""
    out, problem, refused = _root(["sign", what], obj, run)
    if problem:
        return None, problem, refused
    try:
        res = json.loads(out)
    except ValueError:
        return None, "ra-turn's answer isn't JSON", False
    return (res, None, False) if isinstance(res, dict) else (None, "ra-turn's answer isn't an object", False)


def check_job(job, run=None):
    """Root checks a queued job's stamp before the runner runs it (once per job). -> (True, None, False) or
    (None, problem, refused)."""
    out, problem, refused = _root(["check", "job"], job, run)
    return (True, None, False) if problem is None else (None, problem, refused)
