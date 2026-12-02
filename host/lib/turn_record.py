"""The bridge's side of ra_common/turn.py: record a turn's kind through root, and read it back as the agent.

started(p, kind): accounts.start_chat calls it right after provider_chat started (RA_TASK_KIND), before the
bridge writes the prompt to its stdin; for the kinds in RECORDED it runs `sudo -n /usr/local/bin/ra-turn begin KIND PID`. For a
read-only kind a failure stops the turn before it saw anything (fail closed); for a follow-up it's logged and the
turn runs (agent-tasks still has RA_TASK_KIND for its no-chains rule).

current(): the recorded kind of the turn this process is part of (agent-dev, agent-tasks), from root's record and
/proc, never from the environment. None outside such a turn; "unknown" when the records can't be read (callers
treat it as read-only: fail closed).
"""

import pathlib
import subprocess
import sys

import chat_turn  # same directory
import host_config  # same directory

_ROOTLIB = str(pathlib.Path(__file__).resolve().parent.parent / "rootlib")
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
    RECORDED kind. -> None, or the error reply when a read-only turn couldn't be recorded (p is stopped then)."""
    if kind not in RECORDED:
        return None
    problem = record(kind, p.pid, run)
    if not problem:
        return None
    if kind not in READ_ONLY:
        host_config.log(f"couldn't record the {kind} turn (agent-tasks falls back to RA_TASK_KIND): {problem}")
        return None
    chat_turn.kill_group(p)
    chat_turn.collect(p, "", None, kill_wait, kill_wait)  # closes stdin without a prompt; reaps it
    host_config.log(f"{kind} turn not run: couldn't record it as read-only: {problem}")
    return f"couldn't record this read-only turn ({problem}), so it didn't run"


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
