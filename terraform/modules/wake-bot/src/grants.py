"""Task grants: what a scheduled task's own runs may do beyond an ordinary scheduled run.

Authority comes from the owner and only shrinks. A grant is set only when a task is created, from the owner's
own chat turn (`agent-tasks create ... --grant NAME`), shows on the task's Confirm card and counts once the owner
taps Confirm. Nothing changes a task's grants later. Whatever a run creates gets at most the grants of what started
it (child_grants), and in v1 that is always none.

Callers never read a grant list themselves. They ask this module:
  grants_of(task)        the known grants a stored task holds
  may(run, action)       whether a run may do a grant-gated action (a dotted name, e.g. "checkin.create")
  child_grants(parent)   the grants a task created by run `parent` may carry
  requested(names, parent)  the grants a create request asked for, checked against child_grants (ValueError)
  created_by(run)        the {"kind", "id"} a new task records when a scheduled run created it
  describe(names)        the grants as the Confirm card shows them

A run (Run) is the origin of a signed agent-tasks request: root's recorded turn kind (origin_kind: None for the
owner's chat turn) and, for a scheduled run, the firing task's id (origin_task) with that task as stored now
(run_of). Both come from root's signature, never from the agent's environment.

Known grants (KNOWN):
  checkin.create   the task's runs may set check-ins (`agent-tasks checkin`), with every check-in limit as usual.
"""

from dataclasses import dataclass, field
import re

KNOWN = ("checkin.create",)
SHOWN = {"checkin.create": "its runs may set check-ins"}  # what the Confirm card says each grant allows
NAME = re.compile(r"[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,3}")
SCHEDULED = ("task", "followup", "checkin")  # runs a stored schedule started (root records its id)
OWNER = (None, "mail")  # the owner's chat turn and the owner's own forwarded email: no grant needed
MAX_NAMES = 8


class Refused(ValueError):
    """A grant-gated action this run may not take. grant: the action's name, for the logs (metadata only)."""

    def __init__(self, message, grant):
        super().__init__(message)
        self.grant = grant


@dataclass(frozen=True)
class Run:
    kind: str | None  # root's origin_kind
    task_id: str | None = None  # the firing task, for a scheduled run
    task: dict = field(default_factory=dict)  # that task as stored now ({} when it's gone, off or unreadable)


def run_of(req, lookup, is_task_id):
    """The Run behind a signed request. lookup(task_id) -> the stored task dict of an enabled schedule, or None;
    is_task_id: the task store's own id check (tasks.is_task_id), so the id format lives in one place."""
    kind = req.get("origin_kind")
    task_id = req.get("origin_task") if kind in SCHEDULED else None
    task_id = task_id if is_task_id(task_id) else None
    task = (lookup(task_id) or {}) if task_id else {}
    return Run(kind, task_id, task if isinstance(task, dict) and task.get("id") == task_id else {})


def grants_of(task):
    """The known grants a stored task holds, as a sorted tuple (unknown stored names don't count)."""
    names = task.get("grants") if isinstance(task, dict) else None
    return tuple(sorted({n for n in names if n in KNOWN})) if isinstance(names, list) else ()


def may(run, action):
    """Whether run may take the grant-gated action: the owner's turns may; a scheduled task's run only when its
    task holds the grant; any other run (a follow-up's or check-in's run, correspondent mail, a failed job's
    investigation) may not."""
    if action not in KNOWN:
        return False
    if run.kind in OWNER:
        return True
    return run.kind == "task" and action in grants_of(run.task)


def child_grants(parent):
    """The grants a task created by run `parent` may carry: any known grant from the owner's chat turn (they ask,
    then tap Confirm), else none (v1: a child holds a subset of its parent's grants, fixed to empty)."""
    return frozenset(KNOWN) if parent.kind is None else frozenset()


def requested(names, parent):
    """A create request's grants (None or a list of names) -> the sorted tuple to store. ValueError for a
    malformed or unknown name, or one this run may not hand out (child_grants)."""
    if names is None:
        return ()
    if not isinstance(names, list) or len(names) > MAX_NAMES or not all(isinstance(n, str) for n in names):
        raise ValueError("--grant takes grant names.")
    unknown = [n for n in names if n not in KNOWN]
    if unknown:
        shown = ", ".join(n if NAME.fullmatch(n) else "(malformed)" for n in unknown[:3])
        raise ValueError(f"Unknown grant: {shown}. Known grants: {', '.join(KNOWN)}. Nothing created.")
    out = tuple(sorted(set(names)))
    if not set(out) <= child_grants(parent):
        raise ValueError("Grants can only be set from the owner's chat, when the owner asks for them. Nothing created.")
    return out


def describe(names):
    """A Confirm card's line value for grants: "checkin.create (its runs may set check-ins)", "" for none."""
    return "; ".join(f"{n} ({SHOWN[n]})" for n in names if n in KNOWN)


def created_by(run):
    """{"kind", "id"} of the scheduled run that created a task, or None (the owner's turns and other origins)."""
    if run.kind in SCHEDULED:
        return {"kind": run.kind, "id": run.task_id}
    return None
