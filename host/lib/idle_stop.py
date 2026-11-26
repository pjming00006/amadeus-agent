#!/usr/bin/env python3
"""Shorter idle stop after a scheduled task (task_idle_stop_minutes).

A scheduled task often wakes a stopped host just to run one short prompt. Without this the
host then stays up for the full idle_stop_minutes. The chat bridge keeps a small "last turn"
marker; `agentctl idle-check` (root, every 5 min) asks this module whether the task clock
says stop. The normal idle rule in agentctl is unchanged; this can only stop earlier.

Marker ($HOME/.local/state/remote-agent/last-turn.json, written by the bridge, next to its
chat state) is one of:
  {"kind": "chat", "at": T}                      last bridge activity was the owner
  {"kind": "busy", "task_id", "since", "human_at"}  a task is queued or running
  {"kind": "task", "task_id", "finished_at", "human_at"}  the last turn was a task and the
                                                 bridge had nothing else waiting
human_at is the newest activity that wasn't a scheduled task's own run: owner activity at
the bridge, plus the agent's transcript activity seen just before the task was queued
(Remote Control use), but not the previous task's own transcripts. What counts as owner
activity is described once, in docs/ARCHITECTURE.md ("Shorter idle stop after a task").
Known limit: transcripts written while a task is queued or running count as the task's,
so Remote Control use that starts and ends during a task (and nothing after it) doesn't
keep the normal clock. A bridge that starts with a leftover busy marker resets it to
"chat" (on_restart).

The task clock stops the host when the marker says "task", the task finished after boot,
nothing happened since (no transcript writes past finished_at + GRACE, no SSM session, no
dev job, load quiet), task_idle_stop_minutes have passed since the task and
idle_stop_minutes have passed since human_at. Anything else: normal rule only.

The normal rule also counts the marker's owner activity (owner_at: "at" of a chat marker,
"human_at" of busy/task), so a Telegram chat with any agent, including a chat-fallback
provider whose transcripts agentctl may not see, keeps the host up.

Pure functions below; the CLI (`idle_stop.py check|owner-at ...`) is what agentctl runs.
Exit codes of `check`: 0 = stop now, 1 = keep running, other = error (agentctl keeps running).
`owner-at` prints owner_at(marker) (0 when there's no usable marker) and exits 0.
"""

import argparse
import json
import os
import pathlib
import sys

MARKER = pathlib.Path.home() / ".local/state/remote-agent/last-turn.json"
GRACE = 60  # seconds: transcript mtimes vs. the bridge's clock


def num(v):
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


# --- Marker transitions (the bridge calls these under its queue lock) -------------

def human_at(prev, activity):
    """Newest non-task activity, given the previous marker and the agent's current
    transcript activity (epoch, 0 = unknown)."""
    kind = prev.get("kind")
    h = num(prev.get("at")) if kind == "chat" else num(prev.get("human_at"))
    if kind == "busy":
        return h  # transcripts written now may be that task's own
    if kind == "task" and activity <= num(prev.get("finished_at")) + GRACE:
        return h  # the previous task's own transcripts
    return max(h, num(activity))


def on_task_queued(prev, task_id, activity, now):
    """A scheduled task arrived. -> new marker (busy)."""
    if prev.get("kind") == "busy":
        return prev  # another task is already queued or running: keep its human_at
    return {"kind": "busy", "task_id": task_id, "since": now, "human_at": human_at(prev, activity)}


def on_owner(prev, now):
    """The owner did something (chat text, a command, a chat turn ended). While a task is
    queued or running the marker stays busy, remembering the owner's activity."""
    if prev.get("kind") == "busy":
        return dict(prev, human_at=max(num(prev.get("human_at")), now))
    return {"kind": "chat", "at": now}


def on_restart(prev, now):
    """A new bridge process starts: a leftover busy marker (restart or power-off mid-task)
    becomes owner activity now, so the next task can't reuse its stale human_at."""
    return {"kind": "chat", "at": now} if prev.get("kind") == "busy" else prev


def on_turn_done(prev, kind, task_id, nothing_waiting, now):
    """The worker finished a turn of `kind` ("task" or "chat")."""
    if kind != "task":
        return {"kind": "chat", "at": now} if nothing_waiting else on_owner(prev, now)
    if nothing_waiting and prev.get("kind") == "busy":
        return {"kind": "task", "task_id": task_id, "finished_at": now, "human_at": num(prev.get("human_at"))}
    return prev


def owner_at(marker):
    """Epoch of the owner's last activity the bridge saw (0 = none): a chat marker's "at",
    or a busy/task marker's "human_at". Counted by agentctl's normal idle rule."""
    kind = marker.get("kind")
    if kind == "chat":
        return num(marker.get("at"))
    if kind in ("busy", "task"):
        return num(marker.get("human_at"))
    return 0


# --- Decision (agentctl idle-check, via the CLI below) -----------------------------------------------

def task_clock(marker, now, boot, activity, busy, idle_minutes, task_minutes):
    """-> {"applies": bool, "stop": bool, "stops_at": epoch|None, "why": str}.
    applies: the task clock is in charge (the last turn was a task and nothing happened
    since). stop: it says power off now. Never true when either setting is 0."""
    def no(why):
        return {"applies": False, "stop": False, "stops_at": None, "why": why}

    if task_minutes <= 0 or idle_minutes <= 0:
        return no("task clock off")
    kind = marker.get("kind")
    if kind != "task":
        return no(f"last turn: {kind or 'unknown'}")
    fin, tid = num(marker.get("finished_at")), marker.get("task_id") or "?"
    if fin < boot:
        return no("last task ran before this boot")
    if busy:
        return no("busy")
    if num(activity) > fin + GRACE:
        return no(f"agent active after task {tid}")
    human = num(marker.get("human_at"))
    stops_at = max(fin + task_minutes * 60, human + idle_minutes * 60)
    stop = now >= stops_at
    why = f"{(now - fin) // 60}/{task_minutes} min since task {tid}"
    if human and now < human + idle_minutes * 60:
        why += f", owner active {(now - human) // 60}/{idle_minutes} min ago"
    return {"applies": True, "stop": stop, "stops_at": stops_at, "why": why}


def read_marker(path):
    try:
        v = json.loads(pathlib.Path(path).read_text())
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def write_marker(path, marker):
    # Same as host_config.write_json; kept here because agentctl runs this file with `python3 -I`
    # (no host/lib on sys.path), so it imports nothing from host/lib.
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(marker))
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Task idle clock for agentctl idle-check.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--marker", required=True)
    for name in ("now", "boot", "activity", "busy", "idle-minutes", "task-minutes"):
        c.add_argument(f"--{name}", type=int, required=True)
    o = sub.add_parser("owner-at")
    o.add_argument("--marker", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "owner-at":
        print(owner_at(read_marker(a.marker)))
        return 0
    r = task_clock(read_marker(a.marker), a.now, a.boot, a.activity, bool(a.busy),
                   a.idle_minutes, a.task_minutes)
    print(f"task clock: {r['why']}")
    return 0 if r["stop"] else 1


if __name__ == "__main__":
    sys.exit(main())
