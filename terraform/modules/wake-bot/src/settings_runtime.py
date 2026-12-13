"""Wake-bot storage and admission for shared owner settings."""

import json
import os
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from itertools import count

from botocore.exceptions import BotoCoreError, ClientError

import activity
from ra_common import owner_tz, user_settings

_snapshot = ContextVar("owner_settings_snapshot", default=None)
ADMISSION_KEY = "user-settings/schedule-admission.json"
ADMISSION_LEASE_SECONDS = 310  # outlasts a Lambda invocation, including a hard timeout
ERRORS = (BotoCoreError, ClientError, OSError, ValueError, KeyError, TypeError)


class AdmissionBusy(ValueError):
    """The admission lease is still held at the end of the wait."""


def defaults():
    return {"timezone": os.environ.get("TIMEZONE", "UTC"),
            "tasks_max": int(os.environ.get("MAX_TASKS", "20") or 20),
            "gpu_runtime_hours": float(os.environ.get("GPU_RUNTIME_DEFAULT", "4")),
            **json.loads(os.environ.get("HOSTED_BUDGET_DEFAULTS", "{}"))}


def store(overrides=None):
    return user_settings.Store(activity.s3() if activity.BUCKET else None, activity.BUCKET,
                               defaults() | (overrides or {}), activity.put_versioned_json,
                               check=check_commitments, guard=change_guard, gpu_default=gpu_default)


def gpu_default():
    parameter = os.environ.get("GPU_RUNTIME_DEFAULT_PARAMETER")
    if not parameter:
        return None
    import handler
    return user_settings.gpu_install_cap(lambda: handler.ssm.get_parameter(Name=parameter))


def begin():
    return _snapshot.set({})


def end(token):
    _snapshot.reset(token)


def timezone_name(default):
    """One time-zone snapshot per invocation, loaded only when it is needed."""
    if not owner_tz.valid(default):
        default = "UTC"
    snapshot = _snapshot.get()
    if snapshot is None:
        return default
    if "timezone" not in snapshot:
        try:
            snapshot["timezone"] = store({"timezone": default}).effective("timezone")[0]
        except ERRORS:
            raise ValueError("Could not read user settings. Try again.") from None
    return snapshot["timezone"]


def values(*keys):
    """Read at admission, inside the guard for quotas backed by live commitments."""
    try:
        current = store()
        state, _ = current.read()
        return tuple(current.effective(key, state)[0] for key in keys)
    except ERRORS:
        raise ValueError("Operational limits are unavailable. Try again.") from None


@contextmanager
def admission(scope="schedules", *, wait_seconds=None, poll_seconds=0.15):
    """Serialize cloud-side admissions with changes to their limits."""
    if not activity.BUCKET:
        yield
        return
    current = store()
    lock_key = ADMISSION_KEY if scope == "schedules" else f"user-settings/{scope}-admission.json"
    deadline = None if wait_seconds is None else time.monotonic() + wait_seconds
    attempts = range(4) if deadline is None else count()
    held = None
    try:
        for _ in attempts:
            lock, etag = current.read(lock_key)
            if lock.get("expires", 0) <= time.time():
                held = activity.put_versioned_json(lock_key, {"expires": time.time() + ADMISSION_LEASE_SECONDS}, etag)
                if held:
                    break
            delay = poll_seconds if deadline is None else min(poll_seconds, deadline - time.monotonic())
            if delay <= 0:
                break
            time.sleep(delay)
        if not held:
            raise AdmissionBusy("Another change for this limit is in progress. Try again.")
    except (BotoCoreError, ClientError, OSError, KeyError, TypeError):
        raise ValueError("Could not check operational limits. Try again.") from None
    try:
        yield
    finally:
        try:
            activity.put_versioned_json(lock_key, {"expires": 0}, held)
        except ERRORS:
            print("settings: could not release admission lease")


def change_guard(key):
    scope = "gpu" if key == "gpu_runtime_hours" else user_settings.REGISTRY[key].commitment
    if scope in ("gpu", "schedules", "repo"):
        return admission(scope)
    return nullcontext()


def check_commitments(key, value):
    scope = user_settings.REGISTRY[key].commitment
    try:
        if scope == "schedules":
            import tasks
            reason = tasks.limit_conflict(key, value)
        elif scope == "repo":
            import repo_create
            count = len(repo_create.pending()) if repo_create.proposals_path() else 0
            reason = f"{count} requests are still waiting." if count > value else None
        else:
            from settings_host import pending_count
            count = pending_count(scope)
            reason = f"{count} requests are still waiting." if count > value else None
    except (*ERRORS, RuntimeError):
        reason = "Existing commitments could not be checked. Try again."
    if reason:
        raise user_settings.CommitmentConflict(key, value, reason)
