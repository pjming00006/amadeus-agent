"""Daily hosted-model spend ledger. Only the gateway service can write it."""

import fcntl
import json
import pathlib
import uuid
from contextlib import contextmanager

import host_config
from tracing import tracing

STATE_DIR = pathlib.Path("/var/lib/ra-gateway")
PENDING_SECONDS = 20 * 60  # longer than the gateway's 600 s upstream timeout
CAP_REASON = "daily_budget"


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


def admit(alias, limit, now):
    """One in-flight call per billed alias. Persist it before forwarding anything upstream."""
    day = now.date().isoformat()
    path = STATE_DIR / f"{alias}.json"
    with locked():
        state = read(path)
        if state.get("pending"):
            if now.timestamp() - state["started"] < PENDING_SECONDS:
                return None, "budget_busy"
            if state["day"] == day:
                return None, CAP_REASON  # its spend is unknown
        if state.get("day") != day:
            state = {"day": day, "spent": 0}
        if state.get("unmetered") or state["spent"] >= limit:
            return None, CAP_REASON
        request_id = uuid.uuid4().hex
        state.update(pending=request_id, started=now.timestamp())
        host_config.write_json(path, state)
        return request_id, None


def settle(alias, request_id, cost):
    """Only the admitted call can clear its reservation. Missing cost closes the alias for that day."""
    path = STATE_DIR / f"{alias}.json"
    with locked():
        state = read(path)
        if state.get("pending") != request_id:
            return
        del state["pending"]
        del state["started"]
        if cost is None:
            state["unmetered"] = True
        else:
            state["spent"] = round(state["spent"] + cost, 8)
        host_config.write_json(path, state)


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
