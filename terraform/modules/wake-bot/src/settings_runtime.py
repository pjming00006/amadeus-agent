"""Wake-bot storage wiring for the shared owner settings."""

import os
from contextvars import ContextVar

from botocore.exceptions import BotoCoreError, ClientError

import activity
from ra_common import owner_tz, user_settings

_snapshot = ContextVar("owner_settings_snapshot", default=None)


def store(defaults=None):
    return user_settings.Store(activity.s3() if activity.BUCKET else None, activity.BUCKET,
                               defaults if defaults is not None else {"timezone": os.environ.get("TIMEZONE", "UTC")},
                               activity.put_versioned_json)


def begin():
    return _snapshot.set({})


def end(token):
    _snapshot.reset(token)


def timezone_name(default):
    """One settings snapshot per invocation, loaded only when a consumer needs it."""
    if not owner_tz.valid(default):
        default = "UTC"
    snapshot = _snapshot.get()
    if snapshot is None:
        # Standalone task helpers use their supplied seed outside the Lambda entry point.
        return default
    if "timezone" not in snapshot:
        try:
            snapshot.update(store({"timezone": default}).snapshot())
        except (BotoCoreError, ClientError, OSError, ValueError, KeyError, TypeError):
            raise ValueError("Could not read user settings. Try again.") from None
    return snapshot["timezone"][0]
