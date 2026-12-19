"""Daily hosted-model spend ledger. Only the gateway service can write it.

One JSON file per billed alias (STATE_DIR/<alias>.json):
  day        the installed time zone's date the spend belongs to
  spent      estimated USD admitted calls cost that day
  unmetered  true once a call's cost couldn't be determined (closes the alias until the next day)
  inflight   {request id: start epoch} calls admitted today, at most max_inflight with `earlier`
  earlier    {request id: start epoch} calls admitted on an earlier day and still running: they hold a slot,
             their cost belonged to their own day
  queue      {ticket: [first wait epoch, last check epoch]} requests waiting for a slot, served oldest first
A ledger from before several calls per alias ("pending" + "started") is read as one `inflight` reservation.
"""

import asyncio
import copy
import fcntl
import json
import pathlib
import uuid
from contextlib import contextmanager

import host_config
from tracing import tracing

STATE_DIR = pathlib.Path("/var/lib/ra-gateway")
PENDING_SECONDS = 20 * 60  # longer than the gateway's 600 s upstream timeout
QUEUE_SECONDS = 120  # how long a request waits for a free slot before budget_busy
POLL_SECONDS = 0.5  # how often a waiting request checks the ledger again
QUEUE_SEEN_SECONDS = 5  # a waiter refreshes its last check at most this often (fewer ledger writes)
QUEUE_STALE_SECONDS = 15  # a waiter not seen for this long is gone (e.g. a restarted gateway): drop its place
# model_gateway_max_inflight (host/rootlib/ra_common/user_settings.py REGISTRY; tests keep the two in step).
DEFAULT_MAX_INFLIGHT = 4
MAX_INFLIGHT_RANGE = (1, 16)
CAP_REASON = "daily_budget"
BUSY_REASON = "budget_busy"


def valid_inflight(value):
    return type(value) is int and MAX_INFLIGHT_RANGE[0] <= value <= MAX_INFLIGHT_RANGE[1]


@contextmanager
def locked():
    with (STATE_DIR / "budget.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def ledger(raw):
    """The ledger in the current shape (a copy: the caller compares it with `raw` to skip unchanged writes)."""
    state = copy.deepcopy(raw)
    inflight = state.get("inflight") if isinstance(state.get("inflight"), dict) else {}
    pending, started = state.pop("pending", None), state.pop("started", None)
    if pending:
        inflight[pending] = started
    state["inflight"] = inflight
    for key in ("earlier", "queue"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    return state


def _save(path, state, raw):
    state = {k: v for k, v in state.items() if v != {}}  # empty slots and queue stay out of the file
    if state != raw:
        host_config.write_json(path, state)


def admit(alias, limit, now, max_inflight=DEFAULT_MAX_INFLIGHT, ticket=None):
    """Reserve one of the alias's max_inflight slots. Persisted before anything goes upstream.
    (request_id, None) when admitted, (None, reason) when refused. BUSY_REASON: every slot is taken, or
    waiters queued earlier come first; with a ticket the request keeps its place in the queue."""
    day = now.date().isoformat()
    t = now.timestamp()
    path = STATE_DIR / f"{alias}.json"
    with locked():
        raw = read(path)
        state = ledger(raw)
        if state.get("day") != day:
            # Calls still running from an earlier day keep their slots; their cost belonged to that day.
            state = {"day": day, "spent": 0, "inflight": {},
                     "earlier": {**state["earlier"], **state["inflight"]}, "queue": state["queue"]}
        for request_id, started in list(state["inflight"].items()):
            if t - started >= PENDING_SECONDS:
                del state["inflight"][request_id]
                state["unmetered"] = True  # its spend is unknown
        state["earlier"] = {r: s for r, s in state["earlier"].items() if t - s < PENDING_SECONDS}
        state["queue"] = {k: v for k, v in state["queue"].items()
                          if isinstance(v, list) and len(v) == 2 and t - v[1] < QUEUE_STALE_SECONDS}
        if state.get("unmetered") or state["spent"] >= limit:
            state["queue"].pop(ticket, None)
            _save(path, state, raw)
            return None, CAP_REASON
        waiting = sorted(state["queue"], key=lambda k: (state["queue"][k][0], k))
        ahead = waiting.index(ticket) if ticket in state["queue"] else len(waiting)
        if len(state["inflight"]) + len(state["earlier"]) + ahead < max_inflight:
            state["queue"].pop(ticket, None)
            request_id = uuid.uuid4().hex
            state["inflight"][request_id] = t
            _save(path, state, raw)
            return request_id, None
        if ticket is not None:
            first, seen = state["queue"].get(ticket, (t, None))
            state["queue"][ticket] = [first, seen if seen is not None and t - seen < QUEUE_SEEN_SECONDS else t]
        _save(path, state, raw)
        return None, BUSY_REASON


def leave(alias, ticket):
    """Give up a place in the alias's queue."""
    path = STATE_DIR / f"{alias}.json"
    with locked():
        raw = read(path)
        state = ledger(raw)
        state["queue"].pop(ticket, None)
        _save(path, state, raw)


def _leave_quietly(alias, ticket):
    try:
        leave(alias, ticket)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass  # a dead place is dropped after QUEUE_STALE_SECONDS


def _undo(alias, ticket, admitted):
    """A cancelled wait: free what its last check took (a slot, at no cost, and its place in the queue)."""
    try:
        request_id, _ = admitted.result()
        if request_id:
            settle(alias, request_id, 0)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, asyncio.CancelledError):
        pass
    _leave_quietly(alias, ticket)


async def admit_queued(alias, limit, clock, max_inflight=DEFAULT_MAX_INFLIGHT, wait=None, poll=None):
    """admit() again until a slot frees, the budget closes or `wait` seconds pass (then BUSY_REASON).
    Each check takes the lock in a worker thread, so other calls go on meanwhile. clock: () -> aware now.
    Returns (request_id, reason, queue_ms): queue_ms is the time spent waiting, None when it never waited."""
    wait = QUEUE_SECONDS if wait is None else wait
    poll = POLL_SECONDS if poll is None else poll
    loop = asyncio.get_running_loop()
    begin = loop.time()
    ticket = uuid.uuid4().hex
    queued = finished = False
    try:
        while True:
            check = asyncio.ensure_future(asyncio.to_thread(admit, alias, limit, clock(), max_inflight, ticket))
            try:
                request_id, reason = await asyncio.shield(check)
            except asyncio.CancelledError:
                # The check may still admit in its thread: free that slot once it's done.
                check.add_done_callback(lambda done: _undo(alias, ticket, done))
                raise
            waited = loop.time() - begin
            if reason != BUSY_REASON:  # admitted or refused: admit() took the ticket out of the queue
                finished = True
                return request_id, reason, int(waited * 1000) if queued else None
            queued = True
            if waited >= wait:
                finished = True
                await asyncio.to_thread(_leave_quietly, alias, ticket)
                return None, reason, int(waited * 1000)
            await asyncio.sleep(min(poll, wait - waited))
    finally:
        if queued and not finished:  # cancelled or failed while waiting: give the place up
            _leave_quietly(alias, ticket)


def settle(alias, request_id, cost):
    """Only the admitted call can clear its reservation. Missing cost closes the alias for that day; a call
    admitted on an earlier day only frees its slot."""
    path = STATE_DIR / f"{alias}.json"
    with locked():
        raw = read(path)
        state = ledger(raw)
        if state["earlier"].pop(request_id, None) is not None:
            _save(path, state, raw)
            return
        if state["inflight"].pop(request_id, None) is None:
            return
        if cost is None:
            state["unmetered"] = True
        else:
            state["spent"] = round(state.get("spent", 0) + cost, 8)
        _save(path, state, raw)


def notice_dir():
    return tracing.base_dir() / "models" / ".budget-notices"


def cap_message(limit):
    return f"Model budget reached. Limit is ${limit:g} per day in the installed time zone."


def flag_notice(day, alias, trace_id, limit=None, *, reset_at=None):
    """Publish the first cap refusal of the day to the bridge, with metadata only."""
    with locked():
        path = notice_dir() / f"{day}.json"
        if not path.exists():
            host_config.write_json(path, {"day": day, "alias": alias, "trace_id": trace_id,
                                         "limit": limit, "reset_at": reset_at})
