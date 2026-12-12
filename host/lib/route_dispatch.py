"""The one fallback dispatcher: every agent turn that may move to another profile walks its candidates here.

Callers: scheduled tasks, follow-ups, fresh email and failed-job investigations (lib/chat/unattended_turn.py),
the first turn of a dev job (lib/devjobs/dev_job_routing.py), and Telegram chat turns and handoffs
(lib/chat/turn_core.py, lib/chat/chat_turn.py), which run only their chosen profile and offer the next one.

One chain per entry: plan() for fresh work (pin > kind default > global chain), saved() for work derived from a
saved job (its signed route_id + route_remaining). dispatch() checks each candidate, records route.resolve
skipped / started / retry / the final outcome and route.exhausted, and advances only when the attempt reports a
replay-safe refusal. A read-only explanation can also retry after an unusable reply.
"""

import dataclasses

import job_routes
import named_profiles
from chat.chat_reply import SAFE_RETRY_REASONS
from ra_common import Failed, destinations
from tracing import tracing

__all__ = ("SAFE_RETRY_REASONS", "Attempt", "Skip", "Result", "dispatch", "plan", "saved")


@dataclasses.dataclass(frozen=True)
class Skip:
    """A candidate that can't run now: why (plain line for the notice), code (fixed trace reason)."""

    why: str
    code: str


@dataclasses.dataclass
class Attempt:
    """What a run callback reports. retry: the provider's replay-safety signal; the walk advances only when it is
    in SAFE_RETRY_REASONS and stop is False. note: the reason line for the next notice when it advances.
    stop: end the walk now (cancelled, superseded); outcome None records nothing. reasons: replaces the notice lines
    returned with a stop."""

    value: object = None
    outcome: str | None = "ok"
    reason: str | None = None
    retry: str | None = None
    note: str | None = None
    stop: bool = False
    reasons: list | None = None


@dataclasses.dataclass
class Result:
    """selection/value: the candidate that ended the walk and its callback value (None: nothing ran to the end).
    attempt: that callback's Attempt (exhausted: the last safe refusal, if any). advanced: the last candidate was skipped or safely refused.
    next/next_index: offer mode only, the next eligible candidate and its index in the candidate tuple."""

    selection: object = None
    value: object = None
    reasons: list = dataclasses.field(default_factory=list)
    attempt: Attempt | None = None
    advanced: bool = False
    next: object = None
    next_index: int | None = None


class Step:
    """Passed to the run callback: position (1-based), the notice lines so far, started() right before launch."""

    def __init__(self, record, sel, position, reasons):
        self._record, self._sel, self.position, self.reasons = record, sel, position, reasons
        self.was_started = False
        self.trace_meta = {}

    def started(self, **meta):
        """Record launch metadata on the started event and the outcome for this attempt."""
        if not self.was_started:
            self.was_started = True
            self.trace_meta = meta
            self._record(self._sel, "started", None, self.trace_meta)


def dispatch(candidates, run, *, trace_id, check, tool="bridge", meta=None, positions=True, offer=False,
             report_exhausted=True):
    """Walk candidates in order.

    check(sel) -> Skip to skip it, else a value handed to run(sel, prepared, step) -> Attempt.
    offer: run only the first candidate; after it is skipped or safely refused, return the next eligible one in
    Result.next without running it (chats: the owner confirms the switch).
    Exceptions from the callbacks propagate."""
    meta = dict(meta or {})
    reasons = []

    def record(sel, outcome, reason, position, attempt_meta=None):
        extra = {"position": position} if positions else {}
        job_routes.record(sel, outcome, reason, trace_id, tool, **(meta | extra | (attempt_meta or {})))

    advanced, last = False, None
    for index, sel in enumerate(candidates):
        position = index + 1
        prepared = check(sel)
        if isinstance(prepared, Skip):
            record(sel, "skipped", prepared.code, position)
            reasons.append(f"Skipped {sel.label()} · {prepared.why}")
            advanced = True
            continue
        if offer and index > 0:
            return Result(reasons=reasons, attempt=last, advanced=True, next=sel, next_index=index)
        step = Step(lambda s, o, r, fields: record(s, o, r, position, fields), sel, position, reasons)
        attempt = run(sel, prepared, step)
        if attempt.stop:
            if attempt.outcome is not None:
                record(sel, attempt.outcome, attempt.reason, position, step.trace_meta)
            return Result(sel, attempt.value, reasons if attempt.reasons is None else attempt.reasons, attempt)
        if attempt.retry in (*SAFE_RETRY_REASONS, "read_only_reply_unavailable"):
            record(sel, "retry", attempt.retry, position, step.trace_meta)
            if attempt.note:
                reasons.append(attempt.note)
            advanced, last = True, attempt
            continue
        record(sel, attempt.outcome, attempt.reason, position, step.trace_meta)
        return Result(sel, attempt.value, reasons, attempt)
    if report_exhausted and candidates:
        tracing.write_action(tool, "route.exhausted", "refused", "no_eligible_candidate", trace_id,
                             kind=candidates[0].kind, candidates=len(candidates), **meta)
    return Result(reasons=reasons, advanced=advanced, attempt=last)


def plan(kind, default_agent, *, pin=None, root=None, profiles=None):
    """The candidate chain for fresh work: pin > kind default > global chain, from the active profile catalog."""
    try:
        catalog = named_profiles.load() if profiles is None else profiles
        return job_routes.plan(kind, default_agent, pin=pin, root=root,
                               registry=named_profiles.registry(catalog))
    except Failed as e:
        raise job_routes.RouteError(str(e)) from None


def saved_ids(job):
    """The saved job's chain (route_id first), or None when it has none. Malformed fields count as none."""
    start, rest = job.get("route_id"), job.get("route_remaining", [])
    if not start or not isinstance(rest, list):
        return None
    try:
        return destinations.chain_ids([start, *rest])
    except ValueError:
        return None


def saved(job, kind, default_agent=None, *, root=None, profiles=None, fresh=True):
    """The candidate chain for work derived from a saved job (failed-job investigation, retry, continue): its
    route_id + route_remaining in order, under its saved mode. A job without a usable saved chain gets a fresh plan
    for `kind` (default_agent required then), or RouteError with fresh=False."""
    ids = saved_ids(job)
    if ids is None:
        if not fresh:
            raise job_routes.RouteError("the job's saved route is invalid")
        return plan(kind, default_agent, root=root, profiles=profiles)
    try:
        registry = named_profiles.registry(named_profiles.load() if profiles is None else profiles)
    except Failed as e:
        raise job_routes.RouteError(str(e)) from None
    mode = job.get("route_mode") if job.get("route_mode") in ("down", "top", "none") else "down"
    return tuple(job_routes.ordered_candidates(kind, job_routes.chain_candidates(ids), root or job_routes.RA_ROOT,
                                               registry, mode=mode))
