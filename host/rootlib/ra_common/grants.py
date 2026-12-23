"""Grants: what a scheduled task's runs, or a PR subscription's event turns, may do beyond the ordinary.

Authority comes from the owner and only shrinks. A grant is set only when its holder is created, from the owner's
own chat turn, and nothing changes it later:
  - a scheduled task (`agent-tasks create ... --grant NAME`): shows on the task's Confirm card and counts once the
    owner taps Confirm. Whatever a run creates gets at most the grants of what started it (child_grants), and in
    v1 that is always none.
  - a PR subscription (`pr-sub subscribe ... --grant NAME`, `agent-dev start --subscribe --grant NAME`, host
    lib/devjobs/pr_subscriptions.py): shows on its FYI card; root keeps the subscription as it signed it.

One module for both, read where each check is made: the wake-bot Lambda (tasks.py: checkin.create; Terraform zips
this file as grants.py) and root (ra-turn, ra_common/signed.py sign_job: pr.review, loop.extend). Stdlib only.

Callers never read a grant list themselves. They ask this module:
  grants_of(holder, known)  the known grants a stored task (or subscription) holds
  may(run, action)       whether a run may do a grant-gated action (a dotted name, e.g. "checkin.create")
  child_grants(parent, known)  the grants a holder created by run `parent` may carry
  requested(names, parent, known)  the grants a create request asked for, checked against child_grants (ValueError)
  created_by(run)        the {"kind", "id"} a new task records when a scheduled run created it
  describe(names, holder)  the grants as the Confirm (or FYI) card shows them (holder: a subscription's limits)

A run (Run) is the origin of a signed request: root's recorded turn kind (origin_kind: None for the owner's chat
turn) and, for a scheduled run, the firing task's id (origin_task) with that task as stored now (run_of); for a PR
subscription's event turn (kind SUB_KIND) root's own copy of that subscription. All of it comes from root's
record or signature, never from the agent's environment.

Known grants (GRANTS: name -> (holder, what the card says)):
  checkin.create   task: the task's runs may set check-ins (`agent-tasks checkin`), with every check-in limit as usual.
  pr.review        subscription: its event turns may queue `agent-dev start --continue <that PR> --review-only`
                   through the bridge once per eligible head (ra_common/signed.py sign_job).
  loop.extend      subscription: once, when the PR's internal dev loop ends with all rounds used and findings left,
                   its event turn may have the bridge continue that loop with up to N more rounds (N: the owner's
                   dev_review_rounds when the grant was attached, kept in root's copy as EXTEND_ROUNDS;
                   ra_common/signed.py extend_grant).
"""

from dataclasses import dataclass, field
import re

GRANTS = {
    "checkin.create": ("task", "its runs may set check-ins"),
    "pr.review": ("subscription", "one review-only job per eligible head on this PR"),
    "loop.extend": ("subscription", "once, up to {rounds} rounds"),
}
KNOWN = tuple(n for n, (holder, _) in GRANTS.items() if holder == "task")  # a task's grants (agent-tasks --grant)
SUBSCRIPTION = tuple(n for n, (holder, _) in GRANTS.items() if holder == "subscription")  # a PR subscription's
SHOWN = {n: shown for n, (_, shown) in GRANTS.items()}  # what the Confirm / FYI card says each grant allows
NAME = re.compile(r"[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,3}")
SCHEDULED = ("task", "followup", "checkin")  # runs a stored schedule started (root records its id)
SUB_KIND = "prsub"  # a PR subscription's event turn (ra_common/turn.py records it)
OWNER = (None, "mail")  # the owner's chat turn and the owner's own forwarded email: no grant needed
MAX_NAMES = 8
EXTEND_ROUNDS = "extend_rounds"  # root's copy of a subscription with loop.extend: N, fixed when it was signed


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
    subscription: dict = field(default_factory=dict)  # root's copy of the subscription, for a SUB_KIND turn


def run_of(req, lookup, is_task_id):
    """The Run behind a signed request. lookup(task_id) -> the stored task dict of an enabled schedule, or None;
    is_task_id: the task store's own id check (tasks.is_task_id), so the id format lives in one place."""
    kind = req.get("origin_kind")
    task_id = req.get("origin_task") if kind in SCHEDULED else None
    task_id = task_id if is_task_id(task_id) else None
    task = (lookup(task_id) or {}) if task_id else {}
    return Run(kind, task_id, task if isinstance(task, dict) and task.get("id") == task_id else {})


def grants_of(holder, known=KNOWN):
    """The known grants a stored task (or, with known=SUBSCRIPTION, a subscription) holds, as a sorted tuple
    (unknown stored names don't count)."""
    names = holder.get("grants") if isinstance(holder, dict) else None
    return tuple(sorted({n for n in names if n in known})) if isinstance(names, list) else ()


def may(run, action):
    """Whether run may take the grant-gated action: the owner's turns may; a scheduled task's run only when its
    task holds the grant; a PR subscription's event turn only when root's copy of the subscription holds it; any
    other run (a follow-up's or check-in's run, correspondent mail, a failed job's investigation) may not."""
    if action not in GRANTS:
        return False
    if run.kind in OWNER:
        return True
    if GRANTS[action][0] == "subscription":
        return run.kind == SUB_KIND and action in grants_of(run.subscription, SUBSCRIPTION)
    return run.kind == "task" and action in grants_of(run.task)


def child_grants(parent, known=KNOWN):
    """The grants a holder created by run `parent` may carry: any of `known` from the owner's chat turn (they ask,
    then see it on its card), else none (v1: a child holds a subset of its parent's grants, fixed to empty)."""
    return frozenset(known) if parent.kind is None else frozenset()


def requested(names, parent, known=KNOWN):
    """A create request's grants (None or a list of names) -> the sorted tuple to store. ValueError for a
    malformed or unknown name, or one this run may not hand out (child_grants)."""
    if names is None:
        return ()
    if not isinstance(names, list) or len(names) > MAX_NAMES or not all(isinstance(n, str) for n in names):
        raise ValueError("--grant takes grant names.")
    unknown = [n for n in names if n not in known]
    if unknown:
        shown = ", ".join(n if NAME.fullmatch(n) else "(malformed)" for n in unknown[:3])
        raise ValueError(f"Unknown grant: {shown}. Known grants: {', '.join(known)}. Nothing created.")
    out = tuple(sorted(set(names)))
    if not set(out) <= child_grants(parent, known):
        raise ValueError("Grants can only be set from the owner's chat, when the owner asks for them. Nothing created.")
    return out


def describe(names, holder=None):
    """A card's line value for grants: "checkin.create (its runs may set check-ins)", "" for none. holder: the
    stored subscription, for loop.extend's limit ("loop.extend (once, up to 3 rounds)")."""
    rounds = (holder or {}).get(EXTEND_ROUNDS) if isinstance(holder, dict) else None
    return "; ".join(f"{n} ({SHOWN[n].format(rounds=rounds if type(rounds) is int else '?')})"
                     for n in names if n in GRANTS)


def created_by(run):
    """{"kind", "id"} of the scheduled run that created a task, or None (the owner's turns and other origins)."""
    if run.kind in SCHEDULED:
        return {"kind": run.kind, "id": run.task_id}
    return None
