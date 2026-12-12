"""Stored schedules: the wake bot's scheduler-neutral port for tasks, to-dos and follow-ups.

Model (no scheduler field names):
  Schedule  one stored schedule: id, expression, timezone (a name), enabled, end / created / modified (aware
            datetimes or None) and task, the dict stored with it.

Port (this module's functions; one adapter today, eventbridge_schedules.py): list ids, list, get, create, update,
delete. The scheduler is both the clock and the only store: when a schedule fires, handler.handle_scheduled gets the
stored task's id and tasks.py reads the schedule back. Rules (limits, confirm, what may fire) stay in tasks.py.

Expressions are the project's own format, at(YYYY-MM-DDThh:mm:ss), cron(6 fields) and rate(N unit), in the schedule's
time zone: another scheduler's adapter would have to accept them.

Errors: NotFound and Rejected, with the scheduler's own text. Anything else the scheduler raises propagates as it is.
"""

from dataclasses import dataclass, field
from datetime import datetime


class NotFound(Exception):
    """No schedule has this id."""


class Rejected(Exception):
    """The scheduler refused the request as invalid, e.g. an expression it doesn't accept."""


@dataclass(frozen=True)
class Schedule:
    id: str
    expression: str
    timezone: str = "UTC"
    enabled: bool = False
    end: datetime | None = None
    created: datetime | None = None
    modified: datetime | None = None
    task: dict | None = None
    firing_key: str | None = field(default=None, repr=False)


def _adapter():
    import eventbridge_schedules  # the only adapter; imported lazily (it imports handler and this module)
    return eventbridge_schedules


def list_ids():
    """Every stored schedule's id."""
    return _adapter().list_ids()


def list_all():
    """Every stored Schedule; one deleted while listing is left out."""
    return _adapter().list_all()


def get(schedule_id):
    """The stored Schedule. KeyError, TypeError or ValueError when its task can't be read."""
    return _adapter().get(schedule_id)


def create(schedule, description=""):
    """Store a new Schedule (created and modified are the scheduler's). It stays stored after a one-time run."""
    return _adapter().create(schedule, description)


def update(schedule_id, *, enabled=None, task=None):
    """Switch a stored schedule on or off and/or replace its task; everything else stays as it is."""
    return _adapter().update(schedule_id, enabled=enabled, task=task)


def delete(schedule_id):
    return _adapter().delete(schedule_id)
