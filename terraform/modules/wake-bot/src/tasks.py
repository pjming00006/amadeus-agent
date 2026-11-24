"""Scheduled tasks for the wake bot, stored as EventBridge Scheduler schedules.

Each task is one schedule in TASK_GROUP. Its target is this Lambda, and the
target input carries the task: {"scheduled_task": {id, chat_id, user_id, agent,
prompt, summary}}. When it fires, handler.handle_scheduled() queues the prompt
for the host and wakes the host if needed.

Ways to create a task:
  - Telegram /at and /every (strict syntax, parsed here): created ENABLED, since
    the allowlisted user typed it.
  - The host's `agent-tasks` tool (the agent turning plain language into a
    schedule): created DISABLED, and a Confirm/Cancel message goes to Telegram.
    Only a Confirm tap from an allowlisted user enables it.
"""

import json
import os
import re
import secrets as pysecrets
from datetime import datetime, timedelta, timezone

import boto3

import handler as h

GROUP = os.environ.get("TASK_GROUP", "")
SCHEDULER_ROLE = os.environ.get("SCHEDULER_ROLE", "")
TZ_NAME = os.environ.get("TIMEZONE", "UTC")
DEFAULT_AGENT = os.environ.get("DEFAULT_AGENT", "claude")
MAX_TASKS = int(os.environ.get("MAX_TASKS", "20") or 20)
MIN_INTERVAL_MINUTES = 15
MAX_PROMPT = 4000  # schedule target input is capped at 8 KB

sched = boto3.client("scheduler")

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(TZ_NAME)
    except Exception:  # noqa: BLE001  (no tz database: fall back to UTC)
        return timezone.utc


def now_local():
    return datetime.now(tz())


# --- Validation --------------------------------------------------------------

def validate_expression(expr):
    """Raise ValueError unless expr is a Scheduler expression we allow."""
    if re.fullmatch(r"at\(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\)", expr):
        when = datetime.strptime(expr[3:-1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=tz())
        if when <= now_local():
            raise ValueError(f"{expr} is in the past ({TZ_NAME}).")
        return
    m = re.fullmatch(r"rate\((\d+) (minute|minutes|hour|hours|day|days)\)", expr)
    if m:
        n, unit = int(m[1]), m[2]
        minutes = n * {"m": 1, "h": 60, "d": 1440}[unit[0]]
        if minutes < MIN_INTERVAL_MINUTES:
            raise ValueError(f"Runs at most every {MIN_INTERVAL_MINUTES} minutes.")
        if (n == 1) != (not unit.endswith("s")):
            raise ValueError("Use rate(1 hour) / rate(2 hours): singular only for 1.")
        return
    m = re.fullmatch(r"cron\((.+)\)", expr)
    if m:
        fields = m[1].split()
        if len(fields) != 6:
            raise ValueError("cron needs 6 fields: minutes hours day-of-month month day-of-week year.")
        if not re.fullmatch(r"\d{1,2}(,\d{1,2}){0,3}", fields[0]):
            raise ValueError(f"cron minutes must be fixed numbers (at most 4 per hour, so every {MIN_INTERVAL_MINUTES}+ min).")
        if "?" not in (fields[2], fields[4]):
            raise ValueError("cron needs '?' in either day-of-month or day-of-week.")
        return
    raise ValueError("Schedule must be at(YYYY-MM-DDThh:mm:ss), rate(N minutes|hours|days) or cron(6 fields).")


def end_of_day_utc(day):
    d = datetime.strptime(day, "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=tz())
    if d <= now_local():
        raise ValueError(f"'until {day}' is already past.")
    return d.astimezone(timezone.utc)


# --- Schedules ---------------------------------------------------------------

def list_all():
    out = []
    for page in sched.get_paginator("list_schedules").paginate(GroupName=GROUP):
        for item in page.get("Schedules", []):
            try:
                out.append(get(item["Name"]))
            except sched.exceptions.ResourceNotFoundException:
                pass
    return out


def get(task_id):
    s = sched.get_schedule(Name=task_id, GroupName=GROUP)
    return s, json.loads(s["Target"]["Input"])["scheduled_task"]


def create(chat_id, user_id, agent, prompt, summary, expression, until=None, enabled=False):
    prompt, summary = (prompt or "").strip(), (summary or "").strip() or expression
    if not prompt:
        raise ValueError("The task needs a prompt.")
    if len(prompt) > MAX_PROMPT:
        raise ValueError(f"Prompt is too long (max {MAX_PROMPT} characters).")
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", agent or ""):
        raise ValueError(f"Bad agent name '{agent}'.")
    validate_expression(expression)
    if len(list_all()) >= MAX_TASKS:
        raise ValueError(f"Already {MAX_TASKS} tasks; /cancel some first.")

    task_id = "t" + pysecrets.token_hex(2)
    task = {"id": task_id, "chat_id": chat_id, "user_id": str(user_id), "agent": agent,
            "prompt": prompt, "summary": summary[:200]}
    params = {
        "Name": task_id,
        "GroupName": GROUP,
        "ScheduleExpression": expression,
        "ScheduleExpressionTimezone": TZ_NAME,
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "State": "ENABLED" if enabled else "DISABLED",
        "Description": summary[:512],
        "Target": {
            "Arn": h.FUNCTION_ARN,
            "RoleArn": SCHEDULER_ROLE,
            "Input": json.dumps({"scheduled_task": task}),
            "RetryPolicy": {"MaximumRetryAttempts": 2, "MaximumEventAgeInSeconds": 3600},
        },
    }
    if until:
        params["EndDate"] = end_of_day_utc(until)
    if expression.startswith("at("):
        params["ActionAfterCompletion"] = "DELETE"
    sched.create_schedule(**params)
    return task_id


def set_state(task_id, state):
    s = sched.get_schedule(Name=task_id, GroupName=GROUP)
    keep = ["Name", "GroupName", "ScheduleExpression", "ScheduleExpressionTimezone", "FlexibleTimeWindow",
            "Target", "Description", "StartDate", "EndDate", "ActionAfterCompletion", "KmsKeyArn"]
    params = {k: s[k] for k in keep if s.get(k) is not None}
    params["State"] = state
    sched.update_schedule(**params)


def cancel(task_id):
    try:
        sched.delete_schedule(Name=task_id, GroupName=GROUP)
        return True
    except sched.exceptions.ResourceNotFoundException:
        return False


def as_dict(s, t):
    return {
        "id": t["id"], "state": "active" if s["State"] == "ENABLED" else "pending",
        "schedule": s["ScheduleExpression"], "timezone": s.get("ScheduleExpressionTimezone", "UTC"),
        "until": s["EndDate"].astimezone(tz()).strftime("%Y-%m-%d") if s.get("EndDate") else None,
        "summary": t.get("summary"), "agent": t.get("agent"), "prompt": t.get("prompt"),
    }


def describe(d):
    until = f" until {d['until']}" if d["until"] else ""
    return (f"{d['id']} · {d['state']} · {d['summary']}\n"
            f"   {d['schedule']} {d['timezone']}{until} · {d['agent']}\n"
            f"   {d['prompt'][:100]}")


# --- Host requests (agent-tasks) --------------------------------------------

def handle_request(req):
    """Called by the host's agent-tasks tool via lambda:Invoke. Never enables a task."""
    try:
        action = req.get("action")
        if action == "create":
            chat_id = int(req["chat_id"])
            task_id = create(chat_id, req.get("user_id", ""), req.get("agent") or DEFAULT_AGENT, req.get("prompt"),
                             req.get("summary"), (req.get("schedule") or "").strip(), req.get("until"),
                             enabled=False)
            d = as_dict(*get(task_id))
            h.telegram_api("sendMessage", chat_id=chat_id, disable_web_page_preview=True,
                           text=f"⏰ New task (needs your OK)\n\n{describe(d)}\n\nFull prompt:\n{d['prompt']}",
                           reply_markup={"inline_keyboard": [[
                               {"text": "✅ Confirm", "callback_data": f"task:on:{task_id}"},
                               {"text": "❌ Cancel", "callback_data": f"task:del:{task_id}"}]]})
            return {"ok": True, "id": task_id, "state": "pending: the user must tap Confirm in Telegram"}
        if action == "list":
            return {"ok": True, "timezone": TZ_NAME, "tasks": [as_dict(s, t) for s, t in list_all()]}
        if action == "cancel":
            return {"ok": cancel(req["id"])}
        return {"ok": False, "error": f"unknown action {action!r}"}
    except (ValueError, KeyError) as e:
        return {"ok": False, "error": str(e)}
    except sched.exceptions.ValidationException as e:
        return {"ok": False, "error": f"Scheduler rejected it: {e}"}


# --- Telegram ----------------------------------------------------------------

def handle_callback(cq):
    """Confirm/Cancel buttons on a pending task."""
    user_id = str((cq.get("from") or {}).get("id", ""))
    msg = cq.get("message") or {}
    m = re.fullmatch(r"task:(on|del):(t[0-9a-f]{4})", cq.get("data") or "")
    if user_id not in h.ALLOWED_USER_IDS or not m:
        h.telegram_api("answerCallbackQuery", callback_query_id=cq.get("id"), text="Not allowed.")
        return h.http(200, "ok")
    action, task_id = m[1], m[2]
    try:
        if action == "on":
            set_state(task_id, "ENABLED")
            result = f"✅ Active. /cancel {task_id} to stop it."
        else:
            result = "❌ Cancelled." if cancel(task_id) else "Already gone."
    except sched.exceptions.ResourceNotFoundException:
        result = "This task no longer exists."
    h.telegram_api("answerCallbackQuery", callback_query_id=cq.get("id"), text=result[:190])
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id:
        return h.http(200, "ok")
    return h.http(200, json.dumps({"method": "editMessageText", "chat_id": chat_id,
                                   "message_id": msg.get("message_id"),
                                   "text": f"{msg.get('text', '')}\n\n{result}"}), "application/json")


UNITS = {"m": "minute", "h": "hour", "d": "day"}


def _rate(n, unit):
    word = UNITS[unit[0]]
    return f"rate({n} {word}{'' if n == 1 else 's'})"


def parse_at(spec):
    spec = spec.strip().lower()
    now = now_local()
    m = re.fullmatch(r"in\s+(\d+)\s*(m|mins?|minutes?|h|hrs?|hours?|d|days?)", spec)
    if m:
        when = now + timedelta(**{UNITS[m[2][0]] + "s": int(m[1])})
    else:
        m = re.fullmatch(r"(today|tomorrow)\s+(\d{1,2}):(\d{2})", spec)
        if m:
            day = now.date() + timedelta(days=1 if m[1] == "tomorrow" else 0)
            when = datetime(day.year, day.month, day.day, int(m[2]), int(m[3]), tzinfo=tz())
        else:
            m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ t](\d{1,2}):(\d{2})", spec)
            if not m:
                raise ValueError("Use /at in 2h: …, /at tomorrow 18:00: … or /at 2026-12-01 09:00: …")
            when = datetime.strptime(f"{m[1]} {m[2]}:{m[3]}", "%Y-%m-%d %H:%M").replace(tzinfo=tz())
    return f"at({when:%Y-%m-%dT%H:%M:00})", f"Once, {when:%a %b %d %H:%M}"


def parse_every(spec):
    spec = " " + spec.strip().lower() + " "
    until = None
    m = re.search(r"\suntil\s+(\d{4}-\d{2}-\d{2})\s", spec)
    if m:
        until, spec = m[1], spec.replace(m[0], " ")
    hh, mm, at_text = 9, 0, ""
    m = re.search(r"\s(?:at\s+)?(\d{1,2}):(\d{2})\s", spec)
    if m:
        hh, mm, spec = int(m[1]), int(m[2]), spec.replace(m[0], " ")
        at_text = f" at {hh:02d}:{mm:02d}"
    rest = spec.strip()
    m = re.fullmatch(r"(\d+)\s*(m|mins?|minutes?|h|hrs?|hours?)", rest)
    if m:
        expr, summary = _rate(int(m[1]), m[2]), f"Every {m[1]}{m[2][0]}"
    elif rest in ("day", "daily", "days"):
        expr, summary = f"cron({mm} {hh} * * ? *)", f"Every day{at_text or ' at 09:00'}"
    elif rest in ("weekday", "weekdays"):
        expr, summary = f"cron({mm} {hh} ? * MON-FRI *)", f"Weekdays{at_text or ' at 09:00'}"
    elif rest in ("weekend", "weekends"):
        expr, summary = f"cron({mm} {hh} ? * SAT,SUN *)", f"Weekends{at_text or ' at 09:00'}"
    elif rest in ("hour", "hourly"):
        expr, summary = f"cron({mm} * * * ? *)", f"Every hour at :{mm:02d}"
    elif re.fullmatch(r"(mon|tue|wed|thu|fri|sat|sun)(\s*,\s*(mon|tue|wed|thu|fri|sat|sun))*", rest):
        days = [d.strip() for d in rest.split(",")]
        expr = f"cron({mm} {hh} ? * {','.join(d.upper() for d in days)} *)"
        summary = f"Every {', '.join(d.capitalize() for d in days)}{at_text or ' at 09:00'}"
    else:
        raise ValueError("Use /every day|weekday|weekend|mon,thu|6h [HH:MM] [until YYYY-MM-DD]: …")
    if until:
        summary += f" until {until}"
    return expr, summary, until


TASK_COMMANDS = {"tasks", "cancel", "at", "every"}


def handle_command(cmd, text, chat_id, user_id):
    """Returns the reply text for /tasks, /cancel, /at, /every."""
    try:
        if cmd == "tasks":
            items = [as_dict(s, t) for s, t in list_all()]
            if not items:
                return "No scheduled tasks. Ask the agent in plain words, or use /at and /every."
            return f"Tasks ({TZ_NAME}):\n\n" + "\n\n".join(describe(d) for d in items)
        if cmd == "cancel":
            parts = text.split()
            if len(parts) < 2:
                return "Usage: /cancel <task id> (see /tasks)"
            return f"Cancelled {parts[1]}." if cancel(parts[1]) else f"No task {parts[1]}."
        m = re.match(r"^/\w+(@\w+)?\s+(.+?):\s+(.+)$", text, re.S)
        if not m:
            return ("Usage:\n/at in 2h: <prompt>\n/at tomorrow 18:00: <prompt>\n"
                    "/every weekday 09:00 until 2026-12-31: <prompt>")
        spec, prompt = m[2], m[3]
        if cmd == "at":
            expr, summary = parse_at(spec)
            until = None
        else:
            expr, summary, until = parse_every(spec)
        task_id = create(chat_id, user_id, DEFAULT_AGENT, prompt, summary, expr, until, enabled=True)
        return f"⏰ Scheduled {task_id}: {summary} ({TZ_NAME}), runs with {DEFAULT_AGENT}.\n/cancel {task_id} to stop it."
    except ValueError as e:
        return str(e)
    except sched.exceptions.ValidationException as e:
        return f"Scheduler rejected it: {e}"
