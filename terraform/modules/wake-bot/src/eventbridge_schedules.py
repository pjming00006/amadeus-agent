"""EventBridge Scheduler adapter for stored schedules (schedule_store.py): the only wake-bot module that calls the
scheduler.

Each Schedule is one EventBridge schedule in TASK_GROUP, named by its id. The target is this Lambda and the target
input contains {"scheduled_task": task}, plus Scheduler's occurrence time and a private firing key for new recurring
to-dos. One-time schedules are created with
ActionAfterCompletion NONE: handle_scheduled reads the stored task when it fires, so the schedule must still exist
then (tasks.after_fire or tasks.prune deletes it). Older ones had DELETE; migrate_one_time switches them.
"""

import json
import os
from contextlib import contextmanager

import boto3

import handler as h
from schedule_store import NotFound, Rejected, Schedule

GROUP = os.environ.get("TASK_GROUP", "")
SCHEDULER_ROLE = os.environ.get("SCHEDULER_ROLE", "")
RETRY_POLICY = {"MaximumRetryAttempts": 2, "MaximumEventAgeInSeconds": 3600}
MAX_DESCRIPTION = 512
# update_schedule replaces the whole schedule, so every field it doesn't change is sent again.
KEEP_ON_UPDATE = ["Name", "GroupName", "ScheduleExpression", "ScheduleExpressionTimezone", "FlexibleTimeWindow",
                  "Target", "Description", "StartDate", "EndDate", "ActionAfterCompletion", "KmsKeyArn", "State"]

sched = boto3.client("scheduler")


@contextmanager
def neutral_errors():
    try:
        yield
    except sched.exceptions.ResourceNotFoundException as e:
        raise NotFound(str(e)) from e
    except sched.exceptions.ValidationException as e:
        raise Rejected(str(e)) from e


def state(enabled):
    return "ENABLED" if enabled else "DISABLED"


def target_input(task, firing_key=None):
    payload = {"scheduled_task": task}
    if firing_key:
        payload.update(firing_key=firing_key, scheduled_time="<aws.scheduler.scheduled-time>")
    return json.dumps(payload)


def read(schedule_id):
    """The schedule as EventBridge returns it."""
    with neutral_errors():
        return sched.get_schedule(Name=schedule_id, GroupName=GROUP)


def record(s):
    payload = json.loads(s["Target"]["Input"])
    return Schedule(id=s.get("Name"), expression=s.get("ScheduleExpression", ""),
                    timezone=s.get("ScheduleExpressionTimezone") or "UTC", enabled=s.get("State") == "ENABLED",
                    end=s.get("EndDate"), created=s.get("CreationDate"), modified=s.get("LastModificationDate"),
                    task=payload["scheduled_task"], firing_key=payload.get("firing_key"))


# --- Port ----------------------------------------------------------------------

def list_ids():
    with neutral_errors():
        return [item["Name"] for page in sched.get_paginator("list_schedules").paginate(GroupName=GROUP)
                for item in page.get("Schedules", [])]


def list_all():
    out = []
    for schedule_id in list_ids():
        try:
            out.append(get(schedule_id))
        except NotFound:
            pass
    return out


def get(schedule_id):
    return record(read(schedule_id))


def create(schedule, description=""):
    params = {
        "Name": schedule.id,
        "GroupName": GROUP,
        "ScheduleExpression": schedule.expression,
        "ScheduleExpressionTimezone": schedule.timezone,
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "State": state(schedule.enabled),
        "Description": description[:MAX_DESCRIPTION],
        "Target": {
            "Arn": h.FUNCTION_ARN,
            "RoleArn": SCHEDULER_ROLE,
            "Input": target_input(schedule.task, schedule.firing_key),
            "RetryPolicy": dict(RETRY_POLICY),
        },
    }
    if schedule.end:
        params["EndDate"] = schedule.end
    if schedule.expression.startswith("at("):
        params["ActionAfterCompletion"] = "NONE"
    with neutral_errors():
        sched.create_schedule(**params)


def update(schedule_id, *, enabled=None, task=None):
    changes = {}
    if enabled is not None:
        changes["State"] = state(enabled)
    rewrite(schedule_id, changes, task)


def rewrite(schedule_id, changes, task=None):
    """Send a schedule back as it is, with changed fields and/or a new task."""
    s = read(schedule_id)
    params = {k: s[k] for k in KEEP_ON_UPDATE if s.get(k) is not None} | changes
    if task is not None:
        payload = json.loads(s["Target"]["Input"])
        params["Target"] = dict(params["Target"], Input=target_input(task, payload.get("firing_key")))
    with neutral_errors():
        sched.update_schedule(**params)


def delete(schedule_id):
    with neutral_errors():
        sched.delete_schedule(Name=schedule_id, GroupName=GROUP)


# --- EventBridge only ------------------------------------------------------------

_migrated = []


def migrate_one_time():
    """One-time schedules created before tasks.fired() existed have ActionAfterCompletion DELETE, so they may be
    gone when this function reads them and the run would be refused. Switch them to NONE (once per execution
    environment; handler: on a firing and on the webhook check). Never raises."""
    if _migrated:
        return 0
    _migrated.append(True)
    n = 0
    try:
        for schedule_id in list_ids():
            try:
                s = read(schedule_id)
            except NotFound:
                continue
            if s.get("ScheduleExpression", "").startswith("at(") and s.get("ActionAfterCompletion") == "DELETE":
                rewrite(schedule_id, {"ActionAfterCompletion": "NONE"})
                n += 1
    except Exception as e:  # noqa: BLE001 (retried in the next execution environment)
        _migrated.clear()
        print(f"one-time task migration failed: {e.__class__.__name__}: {e}")
    if n:
        print(f"one-time tasks kept until they fire: {n}")
    return n
