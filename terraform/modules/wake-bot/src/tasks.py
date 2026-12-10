"""Scheduled tasks for the wake bot, stored as EventBridge Scheduler schedules.

Each task is one schedule in TASK_GROUP. Its target is this Lambda, and the
target input carries the task's ID, delivery chat, prompt, summary and optional profile ID.
When it fires, handler.handle_scheduled() queues the prompt for the host and wakes it if needed.

New schedules use the owner's runtime time zone. An
at() or --at value with a trailing Z or a UTC offset is rejected rather than
guessed at: that's how a reminder once ended up 8 hours late.

Ways to create a task:
  - Telegram /at and /every (strict syntax, parsed here): created ENABLED, since
    the allowlisted user typed it.
  - The host's `agent-tasks` tool (the agent turning plain language into a
    schedule): created DISABLED, and a Confirm/Cancel message goes to Telegram, in a chat
    the owner is in (owner_in, as for move). Only a Confirm tap from the owner enables it, and only under that message as
    this Lambda rendered it (confirm_text, re-rendered from the schedule at the message's
    date) with the Confirm label: the agent holds the bot token, so it could otherwise put
    a task:on button under any message or label it anything.
  - `agent-tasks followup` (a one-time check-back the agent sets for itself, e.g. "see
    tomorrow whether the hotel replied"): bounded instead of confirmed. One at() only,
    15 min..7 days ahead, at most FOLLOWUP_MAX_PENDING waiting and FOLLOWUP_MAX_PER_DAY
    created per local day; created ENABLED with an FYI + Cancel message. Its prompt starts
    with FOLLOWUP_PREAMBLE (read/check and report only), and a run started by a follow-up
    can't set another one (no chains).

Signed requests (verify_signed): agent-tasks create, followup and move count only when root on the host signed
them (`sudo ra-turn sign task`, ra_common/signed.py). Root signs nothing for a failed job's read-only
investigation turn, no followup or move for a follow-up's run, and puts its own record of the turn in
origin_kind; the agent user can invoke this function directly, so nothing else would stop it.

Which chat: chat_id is where the task delivers and where its Confirm card goes: the chat it was created in, or
with `agent-tasks create --chat` another chat the owner named (create_request; the asking chat comes along as
from_chat_id, only for the activity log and the decision line back to that conversation). Both are in root's
signature; the owner must be in the target chat and the card must arrive there, else nothing is created. A group's title is kept with the task (chat_title, from getChat
at creation) so /tasks can say where each task delivers ("private" or the group's title, else the id). When the
host's bridge can't send there any more (group deleted, bot removed, group migrated to a supergroup: host
lib/chat/chat_delivery.py), it sends the result to a migrated group's new id (Telegram's migrate_to_chat_id), else
the owner's private chat, and reports {"action": "chat_gone"} here (chat_gone_request): Telegram's getChat decides
what happened. A confirmed migration moves EVERY live task and follow-up on the old id to the new one at once
(move_chat_tasks: the schedule's target is rewritten, one move_chat activity event per task), whichever task, job or
dev-chat message reported it, even a one-time task the Scheduler already deleted; any other report is one deliver
event.

Titles: tasks created before chat_title was kept show a group's id; list, /tasks and chats refresh them from getChat
(with_titles: once per chat per call, nothing written). `agent-tasks chats` (chats_request) lists the chats the bot
knows: the owner's private chat, every chat a task delivers to and the groups the host has seen the owner use, each
with its title and task count. Each group is checked with getChat: "reachable" only when Telegram answers with the
chat; a group that became a supergroup (migrate_to_chat_id on getChat's refusal, or, for a basic group getChat still
answers, on getChatMember's: migrated_to) is folded into its new id, the old id under "was" (read-only: nothing moves here). Telegram's own migrate service
message (handler.py -> chat_migrated) moves that group's tasks to the new id at once, after getChat confirms it; if
it never came (or came before this code ran), the first refused delivery to the old id moves them all
(chat_gone_request).

Moving a task (`agent-tasks move ID`, move_request): the destination is always the chat the request came from (the
host's RA_CHAT_ID, as for create), never a chat the agent names apart from that. The Lambda checks an allowlisted user
is in that chat and posts a Confirm/Cancel card there (move_text); only the owner's Confirm tap under that card, as
this Lambda rendered it, moves the schedule's target (retarget, the same rewrite as a migrated group's), to the chat
the tapped card is in. Cancel changes nothing. Request and tap are activity events.

Firing (fired, handler.handle_scheduled): the host's role may invoke this function too, so the event's
task is never trusted. Only its id counts; the prompt, chat, user, profile and kind come from the stored
schedule, which must be in GROUP, ENABLED and due now (not_due); anything else is refused with an activity
event (fire/refused, id and reason code only). One-time schedules are therefore kept until they fire
(ActionAfterCompletion NONE; older DELETE ones are switched by migrate_one_time) and deleted right after
(after_fire) or by prune.

Follow-ups are named f<hex> (tasks: t<hex>) and carry "kind": "followup". They are kept
after they ran or were cancelled (ActionAfterCompletion NONE; cancel disables them), so the
daily limit can count them without any other storage; such finished ones are hidden from
lists and deleted once they were created before today (prune).

To-dos (`agent-tasks create --todo`): a t<hex> task with "kind": "todo", set only at creation (create_request; nothing
later infers or changes it). Confirmed like any created task, but its prompt is the owner's action item and nothing
runs an agent for it: a firing queues {"group_card_event": "todo_fire"} with the text and the occurrence's scheduled
time (occurrence_time: at()'s time, or the cron firing the event belongs to) and the host's chat bridge sends a
native card with a Clear button (host lib/chat/todos.py). The host keeps each fired occurrence until the owner clears
it, so a one-time to-do outlives its deleted schedule. at() and cron() only: a rate() firing has no time this
function can work out, and the host dedupes occurrences by (task, scheduled time).
"""

import json
import os
import re
import secrets as pysecrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import BotoCoreError, ClientError

import activity
from activity_event import valid_trace_id
import handler as h
import email_approval
import owner_decision
import task_preferences
import settings_runtime
import task_settings
from destinations import (legacy_task_account_unverified, legacy_task_pin, task_profile_id, task_profile_label,
                          task_list_text, task_profile_name)
from email_approval import AUTO_ENTITIES, is_owner, normalize, tapped_labels
from tgfmt import BUTTON, notice, shorten, title_entities

GROUP = os.environ.get("TASK_GROUP", "")
SCHEDULER_ROLE = os.environ.get("SCHEDULER_ROLE", "")
TZ_NAME = os.environ.get("TIMEZONE", "UTC")
MAX_TASKS = int(os.environ.get("MAX_TASKS", "20") or 20)
MIN_INTERVAL_MINUTES = 15
MAX_PROMPT = 4000  # schedule target input is capped at 8 KB

FOLLOWUP = "followup"
TODO = "todo"
TODO_MAX_TEXT = 1000  # the card shows it in full
FOLLOWUP_MIN_MINUTES = 15
FOLLOWUP_MAX_DAYS = 7
FOLLOWUP_MAX_PENDING = 5
FOLLOWUP_MAX_PER_DAY = 10
FOLLOWUP_MAX_REASON = 200
FOLLOWUP_MAX_PROMPT = 2000  # UTF-16 units, like Telegram: the FYI shows it in full (4096 max)
# EventBridge Scheduler retries a target for up to an hour; don't prune one that may still fire.
FOLLOWUP_RETRY_WINDOW = timedelta(hours=1)
# Fixed, so as_dict can strip it again. NO_UPDATE: the bridge sends nothing for that reply.
FOLLOWUP_PREAMBLE = (
    "[Automatic follow-up] You set this one-time check-back for yourself earlier; the owner did not "
    "just ask for it. You may read and check things and report what you find. Do not send email, "
    "share or upload Drive files, start dev jobs (agent-dev), or create scheduled tasks or follow-ups "
    "(agent-tasks): if something like that seems needed, suggest it to the owner in your reply instead. "
    "If nothing changed and there is nothing worth telling the owner, reply with exactly NO_UPDATE "
    "and nothing else.\n\nYour note for this follow-up:\n")

sched = boto3.client("scheduler")

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def tz_name():
    return settings_runtime.timezone_name(TZ_NAME)


def tz(name=None):
    name = name or tz_name()
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001  (no tz database: fall back to UTC)
        return timezone.utc


def schedule_zone(schedule):
    return tz(schedule.get("ScheduleExpressionTimezone") or "UTC")


def now_utc():
    return datetime.now(timezone.utc)


def now_local():
    return now_utc().astimezone(tz())


# --- Validation --------------------------------------------------------------

def not_utc_error():
    return ValueError(f"Times are local {tz_name()}, not UTC: give the owner's local time "
                      "without a trailing 'Z' or a UTC offset (no time-zone conversion needed).")


OFFSET = r"\s*(?:Z|UTC|[+-]\d{2}(?::?\d{2})?)"
LOCAL_DT = r"\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?"


def at_expression(value):
    """'YYYY-MM-DD HH:MM' (owner's local time) -> at(YYYY-MM-DDThh:mm:00)."""
    v = (value or "").strip()
    if re.fullmatch(LOCAL_DT + OFFSET, v, re.I):
        raise not_utc_error()
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ T](\d{1,2}):(\d{2})(?::00)?", v)
    if not m:
        raise ValueError(f"--at must be 'YYYY-MM-DD HH:MM' in {tz_name()}, e.g. '2026-12-01 20:30'.")
    when = datetime.strptime(f"{m[1]} {int(m[2]):02d}:{m[3]}", "%Y-%m-%d %H:%M")
    return f"at({when:%Y-%m-%dT%H:%M:00})"


def validate_expression(expr):
    """Raise ValueError unless expr is a Scheduler expression we allow."""
    if re.fullmatch(r"at\(" + LOCAL_DT + OFFSET + r"\)", expr, re.I):
        raise not_utc_error()
    if re.fullmatch(r"at\(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\)", expr):
        when = datetime.strptime(expr[3:-1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=tz())
        if when <= now_local():
            raise ValueError(f"{expr} is in the past ({tz_name()}).")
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


# --- Next run (shown in plain local time, so the owner can check it) ----------

MONTHS = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}
CRON_DAYS = {d: i + 1 for i, d in enumerate("SUN MON TUE WED THU FRI SAT".split())}  # AWS: 1 = Sunday


def _cron_field(spec, lo, hi, names=None):
    """One AWS cron field -> set of ints, or None for "any". ValueError on L, W, # etc."""
    if spec in ("*", "?"):
        return None
    out = set()
    for part in spec.split(","):
        rng, _, step = part.partition("/")
        val = lambda x: (names or {}).get(x.upper()) or int(x)  # noqa: E731
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = (val(x) for x in rng.split("-", 1))
        else:
            a = val(rng)
            b = hi if step else a
        out.update(range(a, b + 1, int(step or 1)))
    return out


def next_cron(fields, now):
    mins, hours = _cron_field(fields[0], 0, 59), _cron_field(fields[1], 0, 23)
    dom, months = _cron_field(fields[2], 1, 31), _cron_field(fields[3], 1, 12, MONTHS)
    dow, years = _cron_field(fields[4], 1, 7, CRON_DAYS), _cron_field(fields[5], 1970, 2199)
    for i in range(400):
        day = now.date() + timedelta(days=i)
        if ((dom and day.day not in dom) or (months and day.month not in months)
                or (dow and (day.weekday() + 1) % 7 + 1 not in dow) or (years and day.year not in years)):
            continue
        for hh in sorted(hours if hours is not None else range(24)):
            for mm in sorted(mins if mins is not None else range(60)):
                when = datetime(day.year, day.month, day.day, hh, mm, tzinfo=now.tzinfo)
                if when > now:
                    return when
    return None


def next_run(expr, now=None, *, zone=None):
    """Next time a schedule fires (local datetime), or None when it can't be worked out
    here (rate(): counted from when it's switched on; unusual cron syntax)."""
    zone = zone or tz()
    now = (now or now_local()).astimezone(zone)
    try:
        if expr.startswith("at("):
            return datetime.strptime(expr[3:-1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=zone)
        m = re.fullmatch(r"cron\((.+)\)", expr)
        if m and len(m[1].split()) == 6:
            return next_cron(m[1].split(), now)
    except ValueError:
        pass
    return None


def relative(when, now):
    # In UTC: same-zone aware datetimes subtract in wall-clock time, off by an hour across DST.
    mins = int((when.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds() // 60)
    if mins < 1:
        return "in under a minute" if mins >= 0 else "in the past"
    d, rest = divmod(mins, 1440)
    hh, mm = divmod(rest, 60)
    parts = [f"{d}d"] * bool(d) + [f"{hh}h"] * bool(hh) + [f"{mm}m"] * bool(mm and not d)
    return "in " + " ".join(parts)


def next_run_text(expr, now=None, end=None, *, zone=None):
    """'Tue Nov 24 20:30 PST (in 1h 2m)', or a plain explanation for rate(). end: the
    schedule's EndDate (--until), after which it never runs."""
    now = now or now_local()
    when = next_run(expr, now, zone=zone)
    if when is None:
        if expr.startswith("rate("):
            return f"{expr[5:-1]} after it's switched on, then every {expr[5:-1]}"
        return None
    shown = f"{when:%a %b} {when.day} {when:%H:%M} {when.tzname()}"
    if end is not None and when > end:
        return f"none: the next time ({shown}) is after the until date {end.astimezone(zone or tz()):%Y-%m-%d}"
    return f"{shown} ({relative(when, now)})"


def mismatch_warning(summary, expr, now=None, *, zone=None):
    """One-time task whose summary says today/tonight/tomorrow but runs on another day."""
    m = re.search(r"\b(today|tonight|tomorrow)\b", summary or "", re.I)
    if not m or not expr.startswith("at("):
        return None
    now = now or now_local()
    when = next_run(expr, now, zone=zone)
    if when is None:
        return None
    word = m[1].lower()
    want = now.date() + timedelta(days=1 if word == "tomorrow" else 0)
    if when.date() == want:
        return None
    return (f"⚠️ The summary says \"{word}\" but it runs {when:%a %b} {when.day} {when:%H:%M} "
            f"{when.tzname()}. The summary and the time don't match: check before you confirm.")


# --- Schedules ---------------------------------------------------------------

def new_task_id(prefix):
    """A short id no schedule has yet. Ids are only 4 hex digits and cancelled/ran follow-ups
    are kept (daily limit), so a random pick can collide with an existing schedule."""
    taken = {item["Name"] for page in sched.get_paginator("list_schedules").paginate(GroupName=GROUP)
             for item in page.get("Schedules", [])}
    for _ in range(50):
        task_id = prefix + pysecrets.token_hex(2)
        if task_id not in taken:
            return task_id
    raise ValueError("Couldn't find a free task id; try again.")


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


def create(chat_id, user_id, prompt, summary, expression, until=None, *, enabled=False, profile_id=None,
           profile_name=None, kind=None, nonce=None, origin_trace_id=None, preferences=None):
    """Store one schedule and its optional profile pin."""
    profile_id = task_profile_id(profile_id)
    if profile_id and kind == TODO:
        raise ValueError("To-dos do not run a profile.")
    prompt, summary = (prompt or "").strip(), (summary or "").strip() or expression
    if not prompt:
        raise ValueError("The to-do needs a text." if kind == TODO else "The task needs a prompt.")
    if kind == TODO and len(prompt) > TODO_MAX_TEXT:
        raise ValueError(f"To-do text is too long (max {TODO_MAX_TEXT} characters).")
    if len(prompt) > MAX_PROMPT:
        raise ValueError(f"Prompt is too long (max {MAX_PROMPT} characters).")
    if preferences is not None:
        preferences = task_preferences.validate(preferences)
        if preferences and kind in (TODO, FOLLOWUP):
            raise ValueError("Execution settings are for scheduled agent tasks.")
    validate_expression(expression)
    if kind == TODO and (expression.startswith("rate(") or next_run(expression) is None):
        raise ValueError("A to-do needs a clock time: --at, or a cron() schedule (not rate()).")
    # Follow-ups have their own limits (create_followup) and don't take the owner's task slots.
    if kind != FOLLOWUP and sum(not is_followup(s, t) for s, t in live(list_all())) >= MAX_TASKS:
        raise ValueError(f"Already {MAX_TASKS} tasks; /cancel some first.")

    task_id = new_task_id("f" if kind == FOLLOWUP else "t")
    task = {"id": task_id, "chat_id": chat_id, "user_id": str(user_id), "profile_id": profile_id,
            "prompt": prompt, "summary": shorten(summary)}
    if name := task_profile_name(profile_id, profile_name):
        task["profile_name"] = name
    title = chat_title(chat_id)
    if title:
        task["chat_title"] = title
    if kind in (FOLLOWUP, TODO):
        task["kind"] = kind
    if preferences:
        task["preferences"] = preferences
    if not nonce and kind not in (FOLLOWUP, TODO):
        task["instance_id"] = pysecrets.token_hex(16)
    if nonce:
        task["nonce"] = nonce  # the signed request's (verify_signed): the same request never makes two tasks
    if origin_trace_id := valid_trace_id(origin_trace_id):
        task["origin_trace_id"] = origin_trace_id
    params = {
        "Name": task_id,
        "GroupName": GROUP,
        "ScheduleExpression": expression,
        "ScheduleExpressionTimezone": tz_name(),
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
        # Kept after it fired (not DELETE): handle_scheduled reads the stored task when it fires, so the
        # schedule must still exist then. handle_scheduled (or prune) deletes a one-time task afterwards.
        params["ActionAfterCompletion"] = "NONE"
    sched.create_schedule(**params)
    return task_id


KEEP_ON_UPDATE = ["Name", "GroupName", "ScheduleExpression", "ScheduleExpressionTimezone", "FlexibleTimeWindow",
                  "Target", "Description", "StartDate", "EndDate", "ActionAfterCompletion", "KmsKeyArn", "State"]


def update(task_id, state=None, task=None, after=None):
    """Rewrite a schedule as it is, with a new State, task (the target's input) and/or ActionAfterCompletion."""
    s = sched.get_schedule(Name=task_id, GroupName=GROUP)
    params = {k: s[k] for k in KEEP_ON_UPDATE if s.get(k) is not None}
    if state:
        params["State"] = state
    if after:
        params["ActionAfterCompletion"] = after
    if task is not None:
        params["Target"] = dict(params["Target"], Input=json.dumps({"scheduled_task": task}))
    sched.update_schedule(**params)


def set_state(task_id, state):
    update(task_id, state=state)


def chat_title(chat_id):
    """A group's title (getChat) to keep with its task, for /tasks; None for a private chat or when Telegram
    doesn't say."""
    try:
        if int(chat_id) > 0:
            return None
    except (TypeError, ValueError):
        return None
    r = h.telegram_answer("getChat", chat_id=int(chat_id))
    title = ((r or {}).get("result") or {}).get("title") if isinstance(r, dict) and r.get("ok") else None
    return shorten(" ".join(str(title).split()), 64) if title else None


def with_titles(items, cache=None):
    """(schedule, task) pairs with a refreshed chat_title for group tasks that have none (created before titles
    were kept): one getChat per chat, in memory only (nothing is written). cache: {chat id: title or None}."""
    cache = {} if cache is None else cache
    out = []
    for s, t in items:
        cid = str(t.get("chat_id") or "")
        if cid.startswith("-") and not t.get("chat_title"):
            if cid not in cache:
                cache[cid] = chat_title(cid)
            if cache[cid]:
                t = dict(t, chat_title=cache[cid])
        out.append((s, t))
    return out


def retarget(task_id, t, chat_id):
    """Point task task_id (its target input t) at chat_id, with that chat's title: a migrated group
    (chat_gone_request) or the owner's Confirm on a move card. -> the new task dict."""
    t = dict(t, chat_id=int(chat_id))
    t.pop("chat_title", None)
    title = chat_title(chat_id)
    if title:
        t["chat_title"] = title
    update(task_id, task=t)
    return t


def chat_label(t):
    """Where a task delivers: "private" (a private chat: its id is the user's), the group's title in quotes,
    else the group's id."""
    cid = str(t.get("chat_id") or "")
    if cid.isdigit():
        return "private"
    return f'"{t["chat_title"]}"' if t.get("chat_title") else cid or "unknown"


CANCEL_INTENT_FAILED = "Couldn't save the cancellation. The schedule is still in place. Try again."
CANCEL_SCHEDULER_FAILED = "Scheduler couldn't complete the cancellation. Try again."


def cancel(task_id, *, actor, via=None):
    """Block unattended replay before deleting a task or disabling a pending follow-up."""
    followup = is_followup_id(task_id)
    source = "followup" if followup else "task"
    task = {}

    def record(action, outcome, reason=None, *, require_storage=False):
        return activity.record(source, action, outcome, task_id, actor,
                               task.get("summary", "") if outcome != "noop" else "",
                               {"via": via, "origin_trace_id": task.get("origin_trace_id"), "reason": reason},
                               require_storage=require_storage)

    try:
        if task_id:
            schedule, task = get(task_id)
            if not followup or pending_followup(schedule):
                if record("cancel_intent", "done", require_storage=True) is None:
                    record("cancel", "failed", "cancellation_intent_write_failed")
                    return {"ok": False, "id": task_id, "error": CANCEL_INTENT_FAILED, "retryable": True}
                if followup:
                    set_state(task_id, "DISABLED")
                else:
                    sched.delete_schedule(Name=task_id, GroupName=GROUP)
                record("cancel", "cancelled")
                return {"ok": True, "id": task_id, "state": "cancelled"}
    except sched.exceptions.ResourceNotFoundException:
        pass
    except Exception as e:  # noqa: BLE001 (botocore ClientError: throttling, access denied...)
        record("cancel", "failed", "schedule_update_failed")
        return {"ok": False, "id": task_id, "error": f"Scheduler error cancelling {task_id}: {e}. Try again.",
                "retryable": True, "scheduler_error": True}
    record("cancel", "noop", "already_gone" if via == "button" else "not_found")
    why = ("already ran, already cancelled, or never existed" if followup
           else "already cancelled, discarded, or never confirmed")
    return {"ok": False, "id": task_id, "not_found": True, "error": f"no such task {task_id} ({why})"}


def cancel_request(task_id):
    if not is_task_id(task_id):
        raise ValueError("Use a scheduled task ID.")
    return cancel(task_id, actor="agent")


# --- Follow-ups ----------------------------------------------------------------

def is_followup_id(task_id):
    return bool(re.fullmatch(r"f[0-9a-f]{4}", task_id or ""))


def is_followup(s, t):
    return t.get("kind") == FOLLOWUP or is_followup_id(t.get("id"))


def is_todo(t):
    """Classified at creation only: the stored task's own "kind"."""
    return isinstance(t, dict) and t.get("kind") == TODO and not is_followup_id(t.get("id"))


def pending_followup(s, now=None):
    """Enabled and not run yet."""
    when = next_run(s["ScheduleExpression"], now, zone=schedule_zone(s))
    return s.get("State") == "ENABLED" and when is not None and when > (now or now_local())


def is_one_time(s):
    return s.get("ScheduleExpression", "").startswith("at(")


def ran_one_time(s, t, now):
    """A one-time task (not a follow-up) more than FOLLOWUP_RETRY_WINDOW past its time: handle_scheduled
    deletes it once it fired, so this one was never delivered or wasn't deleted. Nothing more will come."""
    return not is_followup(s, t) and is_one_time(s) and finished_followup(dict(s, State="ENABLED"), now)


def live(items, now=None):
    """Tasks, minus follow-ups that already ran or were cancelled (kept only for the daily count) and
    one-time tasks past their time."""
    now = now or now_local()
    return [(s, t) for s, t in items
            if (not is_followup(s, t) or pending_followup(s, now)) and not ran_one_time(s, t, now)]


def start_of_today(now):
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def created_today(s, now):
    c = s.get("CreationDate")
    return c is not None and c >= start_of_today(now)


def finished_followup(s, now):
    """Cancelled, or its time is more than FOLLOWUP_RETRY_WINDOW past (Scheduler may still be
    delivering it until then)."""
    when = next_run(s["ScheduleExpression"], now, zone=schedule_zone(s))
    return s.get("State") != "ENABLED" or when is None or \
        when.astimezone(timezone.utc) < now.astimezone(timezone.utc) - FOLLOWUP_RETRY_WINDOW


def prune(items, now=None):
    """Delete finished follow-ups created before today (local) and one-time tasks past their time;
    returns the rest."""
    now = now or now_local()
    keep = []
    for s, t in items:
        if (is_followup(s, t) and finished_followup(s, now) and not created_today(s, now)) or \
                ran_one_time(s, t, now):
            try:
                sched.delete_schedule(Name=s["Name"], GroupName=GROUP)
            except sched.exceptions.ResourceNotFoundException:
                pass
            else:
                if s.get("State") == "DISABLED" and not is_followup(s, t):
                    activity.record("task", "expire", "expired", s["Name"], "system",
                                    details={"origin_trace_id": t.get("origin_trace_id")})
            continue
        keep.append((s, t))
    return keep


# --- A schedule firing (handler.handle_scheduled) -------------------------------------

# The host's instance role may invoke this function (agent-tasks), so a {"scheduled_task": ...} event proves
# nothing: anything on the host could send one with its own prompt and chat. Only the id counts; the task
# that runs is the stored schedule's target input, which only this function writes (the host role can't
# create or change schedules, chat.tf DenyChangingTaskSchedules). The schedule must also be active and due.
FIRE_EARLY = timedelta(minutes=5)  # clock skew between Scheduler and this function
FIRE_LATE = FOLLOWUP_RETRY_WINDOW + timedelta(minutes=10)  # Scheduler's retries + Lambda's async queue


def is_task_id(task_id):
    return isinstance(task_id, str) and bool(re.fullmatch(r"[tf][0-9a-f]{4}", task_id))


def utc(dt):
    return dt.astimezone(timezone.utc)


def not_due(s, now):
    """A fixed reason when schedule s can't be firing now, else None. at(): within FIRE_EARLY before to
    FIRE_LATE after its time. cron(): a firing time in that window. rate() and cron syntax next_run can't
    work out: not checked (the schedule still has to exist and be active)."""
    expr = s.get("ScheduleExpression", "")
    zone = schedule_zone(s)
    end = s.get("EndDate")
    if end is not None and utc(end) < utc(now) - FIRE_LATE:
        return "ended"
    if expr.startswith("at("):
        when = next_run(expr, now, zone=zone)
        if when is None or not utc(when) - FIRE_EARLY <= utc(now) <= utc(when) + FIRE_LATE:
            return "not due"
    elif expr.startswith("cron("):
        when = next_run(expr, now - FIRE_LATE, zone=zone)
        if when is not None and utc(when) > utc(now) + FIRE_EARLY:
            return "not due"
    return None


def fired(event_task, now=None):
    """(task, None): the stored task to run for a schedule firing, or (None, reason) to refuse it. Only
    event_task's id is used; reason is a fixed code (no prompt text)."""
    task_id = event_task.get("id") if isinstance(event_task, dict) else None
    if not is_task_id(task_id):
        return None, "bad id"
    try:
        s, t = get(task_id)
    except sched.exceptions.ResourceNotFoundException:
        return None, "no such task"
    except (KeyError, TypeError, ValueError):
        return None, "unreadable task"
    if t.get("id") != task_id or s.get("Name") != task_id:
        return None, "id mismatch"
    if s.get("State") != "ENABLED":
        return None, "not active"
    reason = not_due(s, now or now_utc())
    return (None, reason) if reason else ((s, t), None)


def after_fire(s, t):
    """A one-time task (not a follow-up: those are kept for the daily count) is deleted once queued, as
    ActionAfterCompletion DELETE did before, so the same id can't be fired twice."""
    if is_followup(s, t) or not is_one_time(s):
        return
    try:
        sched.delete_schedule(Name=s["Name"], GroupName=GROUP)
    except sched.exceptions.ResourceNotFoundException:
        pass


def occurrence_time(s, now=None):
    """The scheduled time (aware, local) of the firing happening now: at()'s own time, or the latest cron firing
    from FIRE_LATE ago to FIRE_EARLY ahead (a retry keeps the time of the firing it retries), else now to the
    minute. The host keys a to-do's occurrence by it, so a retried or re-queued firing is never a second one."""
    zone = schedule_zone(s)
    now = (now or now_utc()).astimezone(zone)
    expr = s.get("ScheduleExpression", "")
    if expr.startswith("at("):
        when = next_run(expr, now, zone=zone)
        if when is not None:
            return when
    last, when = None, next_run(expr, now - FIRE_LATE, zone=zone) if expr.startswith("cron(") else None
    for _ in range(200):
        if when is None or utc(when) > utc(now) + FIRE_EARLY:
            break
        last, when = when, next_run(expr, when, zone=zone)
    return last or now.replace(second=0, microsecond=0)


def todo_body(s, t, trace_id, now=None):
    """The chat queue body for a to-do firing: no prompt to run, only the card's facts (host lib/chat/todos.py)."""
    when = occurrence_time(s, now)
    return {"group_card_event": "todo_fire", "chat_id": t["chat_id"], "user_id": t.get("user_id"),
            "trace_id": trace_id,
            "todo": {"id": t["id"], "text": t.get("prompt") or "", "summary": t.get("summary") or "",
                     **({"chat_title": t["chat_title"]} if t.get("chat_title") else {}),
                     "due": utc(when).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "recurring": not is_one_time(s)}}


def refused_fire(event_task, reason):
    """Activity event for a refused firing: the id (when it looks like one) and the reason code only."""
    task_id = event_task.get("id") if isinstance(event_task, dict) else None
    task_id = task_id if is_task_id(task_id) else None
    activity.record("followup" if is_followup_id(task_id) else "task", "fire", "refused", task_id, "system", "",
                    {"reason": reason})


_migrated = []


def migrate_one_time():
    """Schedules created before fired() existed: one-time tasks with ActionAfterCompletion DELETE may be
    gone when this function reads them, so the run would be refused. Switch them to NONE (once per
    execution environment; handler: on a firing and on the webhook check). Never raises."""
    if _migrated:
        return 0
    _migrated.append(True)
    n = 0
    try:
        for s, t in list_all():
            if is_one_time(s) and s.get("ActionAfterCompletion") == "DELETE":
                update(s["Name"], after="NONE")
                n += 1
    except Exception as e:  # noqa: BLE001 (retried in the next execution environment)
        _migrated.clear()
        print(f"one-time task migration failed: {e.__class__.__name__}: {e}")
    if n:
        print(f"one-time tasks kept until they fire: {n}")
    return n


DURATION = re.compile(r"(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?", re.I)


def parse_duration(value):
    """'2d', '36h', '90m', '1d12h', '2h30m' -> timedelta. ValueError otherwise."""
    v = (value or "").strip().lower()
    m = DURATION.fullmatch(v)
    if not v or not m or not any(m.groups()):
        raise ValueError("--in must be like 90m, 36h, 2d or 1d12h (minutes, hours, days).")
    d, hh, mm = (int(x or 0) for x in m.groups())
    return timedelta(days=d, hours=hh, minutes=mm)


def followup_time(in_value=None, at_value=None, now=None):
    """--in DURATION or --at 'YYYY-MM-DD HH:MM' (local) -> (at() expression, local datetime),
    checked to be FOLLOWUP_MIN_MINUTES..FOLLOWUP_MAX_DAYS from now. Durations are counted in
    real time (UTC), so 36h across a DST change is still 36 hours."""
    now = (now or now_local()).replace(second=0, microsecond=0)
    if bool(in_value) == bool(at_value):
        raise ValueError("A follow-up needs exactly one of --in or --at.")
    if in_value:
        when = (now.astimezone(timezone.utc) + parse_duration(in_value)).astimezone(tz())
        # In the repeated hour after a DST fall-back, at()'s wall time means the first pass
        # (Scheduler's choice): move a second-pass time to the end of that hour instead.
        while when.fold:
            when = (when.astimezone(timezone.utc) + timedelta(minutes=1)).astimezone(tz())
        expr = f"at({when:%Y-%m-%dT%H:%M:00})"
    else:
        expr = at_expression(at_value)
        when = datetime.strptime(expr[3:-1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=tz())
    ahead = when.astimezone(timezone.utc) - now.astimezone(timezone.utc)
    if ahead < timedelta(minutes=FOLLOWUP_MIN_MINUTES):
        raise ValueError(f"A follow-up must be at least {FOLLOWUP_MIN_MINUTES} minutes ahead "
                         f"({when:%a %b} {when.day} {when:%H:%M} is {relative(when, now)}).")
    if ahead > timedelta(days=FOLLOWUP_MAX_DAYS):
        raise ValueError(f"A follow-up can be at most {FOLLOWUP_MAX_DAYS} days ahead; for later, use "
                         "`agent-tasks create` (the owner confirms it).")
    return expr, when


def create_followup(req):
    """agent-tasks followup: ENABLED at once (bounded instead of confirmed), FYI + Cancel to Telegram. req is
    root-signed (verify_signed), so its origin_kind is root's record of the asking turn, not the client's word."""
    if req.get("origin_kind") == FOLLOWUP:
        raise ValueError("This run was started by a follow-up, and follow-ups can't set more follow-ups "
                         "(no chains). Tell the owner instead, or use `agent-tasks create` if they asked "
                         "for a task (they confirm it in Telegram).")
    chat_id, user_id = str(req.get("chat_id", "")).strip(), str(req.get("user_id", "")).strip()
    # Runs without a Confirm, so the FYI, its Cancel button and the results must reach the owner:
    # only an allowlisted user's private chat (its ID is the user's ID), never a chat the host names.
    if chat_id not in h.ALLOWED_USER_IDS or user_id not in h.ALLOWED_USER_IDS:
        raise ValueError("Follow-ups can only be set from the owner's private chat with the bot. "
                         "Use `agent-tasks create` instead (the owner confirms it).")
    chat_id = int(chat_id)
    reason = " ".join((req.get("reason") or "").split())
    if not reason:
        raise ValueError("A follow-up needs --reason (what you're checking back on, shown to the owner).")
    if len(reason) > FOLLOWUP_MAX_REASON:
        raise ValueError(f"--reason is too long (max {FOLLOWUP_MAX_REASON} characters).")
    prompt = (req.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("A follow-up needs --prompt.")
    if utf16_len(prompt) > FOLLOWUP_MAX_PROMPT:
        raise ValueError(f"--prompt is too long for a follow-up (max {FOLLOWUP_MAX_PROMPT} characters; "
                         "emoji count as 2).")
    expr, when = followup_time(req.get("in"), req.get("at"))
    now = now_local()
    followups = [(s, t) for s, t in prune(list_all(), now) if is_followup(s, t)]
    fallback = " Use `agent-tasks create` instead (the owner confirms it), or cancel one (`agent-tasks list`)."
    if sum(pending_followup(s, now) for s, _ in followups) >= FOLLOWUP_MAX_PENDING:
        raise ValueError(f"Already {FOLLOWUP_MAX_PENDING} follow-ups waiting (the most at once).{fallback}")
    if sum(created_today(s, now) for s, _ in followups) >= FOLLOWUP_MAX_PER_DAY:
        raise ValueError(f"Already {FOLLOWUP_MAX_PER_DAY} follow-ups set today (the most per day). "
                         "Use `agent-tasks create` instead (the owner confirms it).")
    task_id = create(chat_id, user_id, FOLLOWUP_PREAMBLE + prompt, f"Follow-up: {reason}", expr, enabled=True,
                     kind=FOLLOWUP, nonce=req.get("nonce"), origin_trace_id=req.get("trace_id"),
                     profile_id=request_pin(req), profile_name=req.get("profile_name"), preferences=req.get("preferences"))
    d = as_dict(*get(task_id))
    shown = f"{when:%a %b} {when.day} {when:%H:%M} {when.tzname()} ({relative(when, now)})"
    # The full prompt: the owner's only look at what runs unconfirmed (reason + prompt fit in 4096).
    text = notice("⏰ Follow-up set", ("Task", task_id), ("Next run", shown),
                  ("Profile", task_profile_label(d["profile"], d.get("profile_name"))), ("Reason", reason),
                  f"\nIt will check:\n{prompt}")
    try:
        r = h.telegram_api("sendMessage", chat_id=chat_id, disable_web_page_preview=True, text=text,
                           entities=title_entities(text),
                           reply_markup={"inline_keyboard": [[
                               {"text": BUTTON["cancel"], "callback_data": f"task:del:{task_id}"}]]})
        if not (isinstance(r, dict) and r.get("ok")):
            raise RuntimeError(f"Telegram said {r!r}"[:200])
    except Exception as e:  # noqa: BLE001 - any failure: the owner wasn't told, so it must not run
        try:
            sched.delete_schedule(Name=task_id, GroupName=GROUP)
        except sched.exceptions.ResourceNotFoundException:
            pass
        print(f"follow-up {task_id}: FYI failed ({type(e).__name__}: {e}); deleted it")
        raise ValueError("Couldn't tell the owner about this follow-up in Telegram, so it was not set. "
                         "Try again later, or tell the owner directly.") from e
    return {"ok": True, "id": task_id, "kind": FOLLOWUP, "state": "active (the owner was told and can cancel it)",
            "schedule": d["schedule"], "timezone": d["timezone"], "next_run": d["next_run"],
            "profile": d["profile"], **({"profile_name": d["profile_name"]} if "profile_name" in d else {})}


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def as_dict(s, t, now=None, inspect_settings=False):
    zone = schedule_zone(s)
    followup = is_followup(s, t)
    prompt = t.get("prompt") or ""
    prefs = t.get("preferences", {})
    routing = t
    state = {}
    if inspect_settings and is_agent_task(s, t) and s["State"] == "ENABLED":
        state, _ = task_settings.read(s, t)
        prefs = task_settings.effective(s, t, state)
        routing = task_settings.routing(t, state)
    legacy = "profile_id" not in routing and any(key in routing for key in ("agent", "account", "account_source"))
    profile = legacy_task_pin(routing) if legacy else routing.get("profile_id")
    # Pending Confirm text must still match what was sent. Current lists resolve the ID on the host.
    name = task_profile_name(profile, t.get("profile_name")) if not inspect_settings else None
    return {
        **({"preferences": prefs} if prefs else {}),
        **({"legacy_routing": True} if legacy and not is_todo(t) else {}),
        **({"legacy_account_unverified": True} if legacy and not is_todo(t) and not profile
           and legacy_task_account_unverified(routing) else {}),
        "id": t["id"], "kind": FOLLOWUP if followup else TODO if is_todo(t) else "task",
        "state": "active" if s["State"] == "ENABLED" else "cancelled" if followup else "pending",
        "schedule": s["ScheduleExpression"], "timezone": s.get("ScheduleExpressionTimezone", "UTC"),
        "until": s["EndDate"].astimezone(zone).strftime("%Y-%m-%d") if s.get("EndDate") else None,
        "summary": t.get("summary"), "profile": profile or "default",
        **({"profile_name": name} if name else {}),
        "prompt": prompt.removeprefix(FOLLOWUP_PREAMBLE) if followup else t.get("prompt"),
        "chat": chat_label(t),
        "next_run": next_run_text(s["ScheduleExpression"], now, end=s.get("EndDate"), zone=zone),
        "active_since": active_since(s),
    }


def active_since(s):
    """When an enabled task was switched on (ISO, local): its last change, i.e. the Confirm tap (an
    agent-tasks task: only Confirm changes it), else its creation (/at, /every, follow-ups). The host's
    weekly report (lib/tracing/task_report.py) counts expected runs from here. None while pending/cancelled."""
    when = s.get("LastModificationDate") or s.get("CreationDate")
    return when.astimezone(schedule_zone(s)).isoformat(timespec="seconds") if s.get("State") == "ENABLED" and when else None


def legacy_confirm_label(task):
    """Keep pending Confirm cards issued before profile pins verifiable."""
    agent = task.get("agent") or "auto"
    account = task.get("account")
    if agent == "auto":
        agent = "default agent when it runs"
    if not account or account == "main" or (
        PROFILE_ID.fullmatch(agent) and task.get("account_source") != "explicit"
    ):
        return agent
    return f"{agent} · {account} account"


def describe(d, next_line=True, legacy_label=None):
    until = f" until {d['until']}" if d["until"] else ""
    nxt = f"\n   Next run: {d['next_run']}" if next_line and d.get("next_run") else ""
    if d.get("kind") == TODO:  # no agent runs it: the owner's own action item
        return (f"{d['id']} · to-do · {d['state']} · {d['summary']}{nxt}\n"
                f"   {d['schedule']} {d['timezone']}{until}")
    profile = legacy_label or f"Profile: {task_profile_label(d['profile'], d.get('profile_name'))}"
    preferences = f"\n   Execution settings: {task_preferences.summary(d['preferences'])}" if d.get("preferences") else ""
    return (f"{d['id']} · {d['state']} · {d['summary']}{nxt}\n"
            f"   {d['schedule']} {d['timezone']}{until} · {profile}\n"
            f"   {d['prompt'][:100]}{preferences}")


def next_run_short(expr, now=None, end=None, *, zone=None):
    """The /tasks card's next run: 'Mon 12/28 10:00 (in 26d)' (next_run_text's words when there's no time)."""
    now = now or now_local()
    when = next_run(expr, now, zone=zone)
    if when is None or (end is not None and when > end):
        return next_run_text(expr, now, end, zone=zone)
    return f"{when:%a %m/%d %H:%M} ({relative(when, now)})"


def card(s, t, now=None):
    """One /tasks card and its pin for live display. Confirm cards use describe() instead."""
    now = now or now_local()
    d = as_dict(s, t, now, inspect_settings=True)
    since = d["active_since"] and datetime.fromisoformat(d["active_since"])
    since = since or (s.get("CreationDate") and s["CreationDate"].astimezone(tz()))
    todo = d["kind"] == TODO
    if d["state"] == "pending":
        emoji, state = "⏳", "to-do, pending (waiting for Confirm)" if todo else "pending (waiting for Confirm)"
    elif d["state"] == "active":
        emoji, state = "⏰", "follow-up" if d["kind"] == FOLLOWUP else "to-do" if todo else "active"
    else:
        emoji, state = "🗑", d["state"]
    head = " · ".join(x for x in (since and f"{since:%m/%d %H:%M}", d["id"], state) if x)
    lines = [f"{emoji} {head}", f"  {shorten(d['summary'] or d['schedule'])}"]
    nxt = next_run_short(s["ScheduleExpression"], now, end=s.get("EndDate"), zone=schedule_zone(s))
    if nxt:
        lines.append(f"  Next run: {nxt}")
    if d["timezone"] != tz_name():
        lines.append(f"  Time zone: {d['timezone']}")
    lines.append(f"  Chat: {d['chat']}")
    extra = [d["until"] and f"until {d['until']}"]
    if d.get("preferences"):
        lines.append(f"  Execution settings: {task_preferences.summary(d['preferences'])}")
    if any(extra):
        lines.append("  " + " · ".join(x for x in extra if x))
    return "\n".join(lines), None if todo else d["profile"]


def list_cards():
    items = with_titles(live(prune(list_all())))
    if not items:
        return notice("⏰ Tasks", "No scheduled tasks. Ask the agent in plain words, or use /at and /every."), []
    now = now_local()
    # Active first (soonest next run first), then pending.
    latest = datetime.max.replace(tzinfo=timezone.utc)
    items.sort(key=lambda st: (st[0].get("State") != "ENABLED",
                               next_run(st[0]["ScheduleExpression"], now, zone=schedule_zone(st[0])) or latest,
                               st[1].get("id") or ""))
    return notice("⏰ Tasks", ("Time zone for new tasks", tz_name())), [card(s, t, now) for s, t in items]


def list_for_chat(chat_id, user_id):
    heading, cards = list_cards()
    if h.CHAT_QUEUE_URL and any(id_ and id_ != "default" for _, id_ in cards):
        trace_id = activity.new_trace_id()
        try:
            if h.instance()["State"]["Name"] == "running":
                h.send_to_bridge({"task_list": {"heading": heading, "cards": cards}, "chat_id": chat_id,
                                  "user_id": user_id, "trace_id": trace_id})
                activity.record("chat", "tasks_list", "started", actor=h.who(user_id), details={"trace_id": trace_id})
                return None  # the bridge resolves current names from the host's catalog
        except (BotoCoreError, ClientError):
            activity.record("chat", "tasks_list", "failed", actor=h.who(user_id),
                            details={"trace_id": trace_id, "reason": "dispatch_failed"})
    return task_list_text(heading, cards)


# --- Host requests (agent-tasks) --------------------------------------------

def handle_request(req):
    """Called by the host's agent-tasks tool via lambda:Invoke. Never enables a task (create), except
    a follow-up, which is bounded instead (create_followup). Every create/followup/cancel is recorded in the
    activity log as the agent's (actor "agent")."""
    out = run_request(req)
    action = req.get("action") if isinstance(req, dict) else None
    if action == "edit":
        tid = req.get("id")
        tid = tid if isinstance(tid, str) and TASK_ID.fullmatch(tid) else None
        activity.record("task", "edit", "proposed" if out.get("ok") else "refused", tid, "agent",
                        details={**request_origin(req), "card_id": out.pop("card_id", None),
                                 "trace_id": valid_trace_id(req.get("trace_id")),
                                 "reason": None if out.get("ok") else "edit_refused"})
    if action == "move" and isinstance(out, dict):
        tid = out.get("id") if isinstance(out.get("id"), str) and TASK_ID.fullmatch(out["id"]) else None
        outcome = "proposed" if out.get("ok") else "noop" if out.get("not_found") else "refused"
        activity.record("followup" if is_followup_id(tid) else "task", "move", outcome, tid, "agent",
                        MOVE_SUBJECT + out["summary"] if out.get("summary") else "",
                        dict({"from": out.get("from_chat"), "reason": None if out.get("ok") else out.get("error"),
                              "trace_id": req.get("trace_id") if out.get("ok") else None,
                              "card_id": out.pop("card_id", None)},
                             **request_origin(req)))
    if action == "cancel" and not is_task_id(req.get("id")):
        activity.record("task", "cancel", "refused", actor="agent", details={"reason": out.get("error")})
    if action in ("create", FOLLOWUP) and isinstance(out, dict):
        tid = out.get("id") if isinstance(out.get("id"), str) and TASK_ID.fullmatch(out["id"]) else None
        source = "followup" if action == FOLLOWUP or is_followup_id(tid) else "task"
        outcome = (("proposed" if action == "create" else "started")
                   if out.get("ok") else "noop" if out.get("not_found") else "refused")
        summary = req.get("summary") or (f"Follow-up: {req.get('reason')}" if action == FOLLOWUP else "")
        details = dict({"next_run": out.get("next_run"), "reason": None if out.get("ok") else out.get("error"),
                        "kind": TODO if action == "create" and req.get("kind") == TODO else None,
                        "trace_id": req.get("trace_id") if out.get("ok") else None,
                        "origin_trace_id": out.pop("origin_trace_id", None)},
                       **request_origin(req))
        activity.record(source, action, outcome, tid, "agent", summary, details)
    return out


TASK_ID = re.compile(r"[tf][0-9a-f]{4}")
CONV_ID = re.compile(r"[0-9a-f]{8}")
PROFILE_ID = re.compile(r"p-[0-9a-f]{24}")


def request_origin(req):
    """The asking chat conversation for the activity log ("conv", "chat", "account"), so the host's chat bridge
    can tell that conversation about the owner's Confirm/Cancel (host/lib/chat/chat_decisions.py). Well-formed
    values only; a routing hint, nothing more. A create --chat asked in one chat (from_chat_id) for another
    (chat_id): "chat" is the asking one, "to" the target's id and "to_title" its title (metadata only)."""
    out = {}
    if CONV_ID.fullmatch(str(req.get("conv_id") or "")):
        out["conv"] = req["conv_id"]
    target = str(req.get("chat_id") or "").strip()
    if not re.fullmatch(r"-?[0-9]{1,20}", target):
        target = None
    asked_in = from_chat_of(req) if req.get("action") == "create" else None
    if asked_in and asked_in != target:
        out["chat"] = asked_in
        if target:
            out["to"] = target
            title = chat_title(target)
            if title:
                out["to_title"] = title
    elif target:
        out["chat"] = target
    if re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", str(req.get("account") or "")):
        out["account"] = req["account"]
    return out


# --- Root-signed requests (host: ra_common/signed.py, `sudo ra-turn sign task`) -----------------------------
# The host's agent user can invoke this function itself, so agent-tasks' own checks stop nothing. create, followup
# and move count only when root on the host signed them: root signs nothing for a read-only turn (a failed job's
# investigation) and no followup/move for a follow-up's run, and sets origin_kind from its own record of the
# turn. Shared approval key (email_approval.approval_key), own signing domain. list, chats, cancel and chat_gone
# stay unsigned.
SIGNED_ACTIONS = ("create", FOLLOWUP, "move", "edit")
REQUEST_TTL = 300  # ra_common.signed.TASK_TTL
UNSIGNED = ("Not signed by the host's root, so not done: run it with agent-tasks (which asks `sudo ra-turn sign`). "
            "A failed job's investigation turn can't ask for this, and a follow-up's run can't set follow-ups "
            "or move tasks.")


def verify_signed(req, now=None):
    """ValueError unless req carries root's valid, unexpired signature over all of it, with a nonce no task has
    used yet (create/followup)."""
    key = email_approval.approval_key()
    if key is None:
        raise ValueError("The approval key isn't set up (make email-approval-key), so signed requests can't be "
                         "checked.")
    body = {k: v for k, v in req.items() if k != "sig"}
    if not owner_decision.verify("task_request", key, req):
        raise ValueError(UNSIGNED)
    now = int(now_local().timestamp()) if now is None else now
    if not (body.get("v") == 1 and type(body.get("exp")) is int and now < body["exp"] <= now + REQUEST_TTL + 60):
        raise ValueError("The signed request expired; run agent-tasks again.")
    nonce = body.get("nonce")
    if not (isinstance(nonce, str) and re.fullmatch(r"[0-9a-f]{32}", nonce)):
        raise ValueError(UNSIGNED)
    if body.get("action") in ("create", FOLLOWUP) and any(t.get("nonce") == nonce for _, t in list_all()):
        raise ValueError("This signed request was used already; run agent-tasks again.")
    return req


def run_request(req):
    try:
        action = req.get("action")
        if action in SIGNED_ACTIONS:
            verify_signed(req)
        if action == "create":
            return create_request(req)
        if action == FOLLOWUP:
            return create_followup(req)
        if action == "edit":
            task_id = req.get("id")
            if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
                raise ValueError("Use a scheduled task ID.")
            s, t = get_active_settings_task(task_id)
            return task_settings.propose(s, t, req)
        if action == "list":
            return {"ok": True, "timezone": tz_name(),
                    "tasks": [as_dict(s, t, inspect_settings=True) for s, t in with_titles(live(prune(list_all())))]}
        if action == "profile_references":
            id_ = req.get("profile_id")
            if not isinstance(id_, str) or not PROFILE_ID.fullmatch(id_):
                raise ValueError("Invalid profile ID.")
            references = []
            for schedule, task in list_all():
                state, _ = task_settings.read(schedule, task) if is_agent_task(schedule, task) else ({}, None)
                routing = task_settings.routing(task, state)
                if id_ in (routing.get("profile_id"), legacy_task_pin(routing), (state.get("proposal") or {}).get("profile_id")):
                    references.append(task["id"])
            return {"ok": True, "tasks": sorted(references)}
        if action == "chats":
            return chats_request(req)
        if action == "move":
            return move_request(req)
        if action == "cancel":
            return cancel_request(req["id"])
        if action == "chat_gone":
            return chat_gone_request(req)
        return {"ok": False, "error": f"unknown action {action!r}"}
    except (ValueError, KeyError) as e:
        return {"ok": False, "error": str(e)}
    except sched.exceptions.ValidationException as e:
        return {"ok": False, "error": f"Scheduler rejected it: {e}"}


GONE_SOURCES = {"task": "task", "followup": "followup", "jobfail": "chat", "decision": "chat", "job": "chat",
                "devchat": "chat", "mail": "chat", "peer_mail": "chat"}  # devchat: the /devchat group (host lib/chat/dev_chat.py), e.g. it migrated


def chat_gone_request(req):
    """The bridge couldn't use a stored chat and sent to the owner's private chat or a migrated group's new id
    (host lib/chat/chat_delivery.py; req "sent_to": where the message went instead, only recorded). The host's word
    is only the agent user's claim, so Telegram decides (getChat on that chat): a group that became a supergroup
    moves EVERY live task and follow-up delivering to the old id to the new one (move_chat_tasks, as chat_migrated
    does), one move_chat event each, also when the report comes from a one-time task the Scheduler already deleted,
    a job or the dev chat (then the reporter itself gets the deliver event below). A chat Telegram can't use either
    is recorded as gone (actor system); one Telegram still knows (the bot may only have lost the right to post) as
    the agent's report. Nothing else changes."""
    kind, rid, chat = req.get("kind"), str(req.get("id") or ""), str(req.get("chat_id") or "")
    sent_to = str(req.get("sent_to") or "")
    if kind not in GONE_SOURCES or not re.fullmatch(r"-?[0-9]{1,20}", chat) or \
            not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", rid) or sent_to and not re.fullmatch(r"-?[0-9]{1,20}", sent_to):
        raise ValueError("bad chat_gone request")
    source, s, t = GONE_SOURCES[kind], None, None
    if source != "chat":
        if not TASK_ID.fullmatch(rid):
            raise ValueError(f"bad task id {rid!r}")
        try:
            s, t = get(rid)
        except sched.exceptions.ResourceNotFoundException:
            pass  # a one-time task the Scheduler deleted after it fired: its chat's other tasks still move
        if t is not None and str(t.get("chat_id")) != chat:
            raise ValueError(f"task {rid} doesn't deliver to chat {chat}")
    answer = h.telegram_answer("getChat", chat_id=int(chat))
    # A route check can report a private delivery without triggering the existing send-refusal migration path.
    new = None if req.get("notice_only") is True else migrated_to(chat, answer)
    refused = isinstance(answer, dict) and not answer.get("ok") or bool(new)
    details = {"chat": chat, "reason": " ".join(str(req.get("reason") or "").split())[:160] or None,
               "telegram": answer.get("description") if refused and not answer.get("ok") else None,
               "sent_to": sent_to or None}
    if req.get("daily_fallback") is True:
        details["daily_fallback"] = True
    summary = (t or {}).get("summary") or ""
    if new:
        items = ([(s, t)] if t is not None else []) + live(list_all())  # the reporter even if no longer live
        moved = move_chat_tasks(chat, new, dict(details, to=str(new)), items, reporter=rid)
        if rid in moved:
            return {"ok": True, "id": rid, "moved_to": str(new), "moved": moved}
        activity.record(source, "deliver", "failed", rid, "system", summary, dict(details, to=str(new)))
        return {"ok": True, "id": rid, "confirmed": True, "moved_to": str(new), "moved": moved}
    activity.record(source, "deliver", "failed", rid, "system" if refused else "agent", summary, details)
    return {"ok": True, "id": rid, "confirmed": refused}


def move_chat_tasks(old, new, details, items, reporter=None):
    """A confirmed migration old -> new (the caller asked Telegram): every task in items [(schedule, task)]
    delivering to old (once each) moves to new (retarget), one move_chat "done" event each (actor system;
    details, plus "reported_by" for the tasks that didn't report it). -> the moved ids."""
    here = {s["Name"]: (s, t) for s, t in items if str(t.get("chat_id")) == str(old)}
    moved = []
    for rid, (s, t) in here.items():
        retarget(rid, t, new)
        d = dict(details) if reporter in (None, rid) else dict(details, reported_by=reporter)
        activity.record("followup" if is_followup(s, t) else "task", "move_chat", "done", rid, "system",
                        t.get("summary") or "", d)
        moved.append(rid)
    return moved

# --- Chats and moving a task to another chat (agent-tasks chats / move) ---------------------------------

MOVE_SUBJECT = "Move here: "
MOVE_MAX_AGE = 86400  # a move card older than this (by Telegram's date) can't be confirmed any more
MAX_KNOWN_CHATS = 50
MEMBER = ("creator", "administrator", "member", "restricted")


def owner_in(chat_id):
    """An allowlisted user can read chat_id: their own private chat, or a group Telegram says they're in."""
    cid = str(chat_id)
    if cid in h.ALLOWED_USER_IDS:
        return True
    if not cid.startswith("-"):
        return False
    for uid in sorted(h.ALLOWED_USER_IDS):
        r = h.telegram_answer("getChatMember", chat_id=int(cid), user_id=int(uid))
        status = ((r or {}).get("result") or {}).get("status") if isinstance(r, dict) and r.get("ok") else None
        if status in MEMBER:
            return True
    return False


def chat_id_of(value, missing="No current chat: `agent-tasks move` only works in a Telegram chat turn."):
    v = str(value if value is not None else "").strip()
    if not re.fullmatch(r"-?[0-9]{1,20}", v):
        raise ValueError(missing)
    return v


def move_text(t, from_label):
    """The Confirm/Cancel card for moving task t here (re-rendered and byte-compared on the tap)."""
    kind = "follow-up" if is_followup(None, t) else "task"
    return notice(f"⏰ Move {kind} here?", ("Task", t.get("id")), ("Summary", t.get("summary") or ""),
                  ("Now delivers to", from_label),
                  "Tap Confirm to get its results in this chat. Nothing changes until you do.")


def move_request(req):
    """agent-tasks move ID: post the move card in the requesting chat (module docstring). Changes nothing."""
    task_id = str(req.get("id") or "")
    if not TASK_ID.fullmatch(task_id):
        raise ValueError(f"bad task id {task_id!r}")
    dest = chat_id_of(req.get("chat_id"))
    try:
        s, t = get(task_id)
    except sched.exceptions.ResourceNotFoundException:
        return {"ok": False, "id": task_id, "not_found": True, "error": f"no such task {task_id}"}
    (s, t), = with_titles([(s, t)])
    out = {"id": task_id, "summary": t.get("summary") or "", "from_chat": str(t.get("chat_id") or "")}
    if is_followup(s, t) and not pending_followup(s):
        return dict(out, ok=False, error=f"follow-up {task_id} already ran or was cancelled")
    if str(t.get("chat_id")) == dest:
        return dict(out, ok=False, error=f"{task_id} already delivers to this chat ({chat_label(t)}); nothing to move")
    if not owner_in(dest):
        return dict(out, ok=False, error="The owner isn't in this chat (or Telegram didn't say), so a task can't "
                                         "move here.")
    r = h.telegram_send(int(dest), move_text(t, chat_label(t)), reply_markup={"inline_keyboard": [[
        {"text": BUTTON["confirm"], "callback_data": f"task:mv2:{task_id}"},
        {"text": BUTTON["cancel"], "callback_data": f"task:mvno2:{task_id}"}]]})
    if not (isinstance(r, dict) and r.get("ok")):
        return dict(out, ok=False, error="Couldn't post the Confirm card in this chat; nothing changed.")
    return dict(out, ok=True, state="waiting: the owner must tap Confirm in this chat",
                now_delivers_to=chat_label(t), card_id=move_card_id(dest, (r.get("result") or {}).get("message_id")))


def move_card_id(chat_id, message_id):
    """Join each move proposal to its own card. Several cards may refer to one task."""
    if type(message_id) is int and re.fullmatch(r"-?[0-9]{1,20}", str(chat_id)):
        return f"{chat_id}:{message_id}"
    return None


def is_move_message(msg, data, task_id, t):
    """msg is the card move_request posted for task_id, tapped on its Confirm button, as rendered now (titles
    refreshed the same way), dated by Telegram within MOVE_MAX_AGE; only the bold title as formatting."""
    text, date = msg.get("text"), msg.get("date")
    labels = tapped_labels(msg, data)
    if not isinstance(text, str) or not isinstance(date, int) or not labels:
        return False
    if any(label != BUTTON["confirm"] for label in labels):
        return False
    title = title_entities(text)
    if any(e not in title and (e or {}).get("type") not in AUTO_ENTITIES for e in msg.get("entities") or []):
        return False
    if now_local().timestamp() - date > MOVE_MAX_AGE:
        return False
    return normalize(text) == normalize(move_text(t, chat_label(t)))


def handle_move_callback(cq, verb, task_id):
    """Only the owner's taps reach here (handle_callback checked is_owner)."""
    user_id, msg, chat_id = h.callback_parts(cq)
    source = "followup" if is_followup_id(task_id) else "task"
    # Old cards have only a task ID in the proposal log. Keep that join for their callbacks.
    card_id = move_card_id(chat_id, msg.get("message_id")) if verb.endswith("2") else None

    def record(outcome, summary="", **details):
        activity.record(source, "move", outcome, task_id, h.who(user_id), MOVE_SUBJECT + summary if summary else "",
                        dict({"to": str(chat_id) if chat_id else None, "card_id": card_id}, **details))

    try:
        s, t = get(task_id)
    except sched.exceptions.ResourceNotFoundException:
        record("noop", reason="no longer exists")
        h.answer_callback(cq, "ℹ️ This task no longer exists")
        return h.append_result(chat_id, msg, "ℹ️ This task no longer exists") if chat_id else h.http(200, "ok")
    summary = t.get("summary") or ""
    if verb in ("mvno", "mvno2"):
        record("discarded", summary)
        result = "🗑 Cancelled. It still delivers where it did."
    else:
        (s, shown), = with_titles([(s, t)])
        if not chat_id or not is_move_message(msg, cq.get("data"), task_id, shown):
            print(f"move callback for {task_id} on a message that isn't its move card")
            record("refused", reason="not the task's own move card")
            return h.answer_ok(cq, "This message can't move a task.")
        if str(t.get("chat_id")) == str(chat_id):
            record("noop", summary, reason="already delivers here")
            result = "ℹ️ It already delivers to this chat"
        elif is_followup(s, t) and not pending_followup(s):
            record("noop", summary, reason="already ran or was cancelled")
            result = "ℹ️ This follow-up already ran or was cancelled"
        else:
            try:
                retarget(task_id, t, chat_id)
            except Exception:
                record("failed", summary, reason="schedule_update_failed")
                raise
            record("confirmed", summary, **{"from": str(t.get("chat_id"))})
            result = "✅ Moved: its results now come to this chat"
    h.answer_callback(cq, result)
    return h.append_result(chat_id, msg, result) if chat_id else h.http(200, "ok")


def migrated_to(chat_id, answer):
    """A group that became a supergroup -> the new id (str), else None. answer: getChat's on chat_id. Telegram's
    parameters.migrate_to_chat_id on a getChat refusal, or, when getChat still answers for a basic group (type
    "group" or none), on getChatMember's refusal for an allowlisted user: the one call seen to carry it live
    (2026-12-04, the dev chat). Whether getChat refuses an old group is unverified."""
    if not isinstance(answer, dict):
        return None
    if not answer.get("ok"):
        new = (answer.get("parameters") or {}).get("migrate_to_chat_id")
    elif (answer.get("result") or {}).get("type") not in (None, "group") or not h.ALLOWED_USER_IDS:
        return None
    else:
        r = h.telegram_answer("getChatMember", chat_id=int(chat_id), user_id=int(sorted(h.ALLOWED_USER_IDS)[0]))
        new = (r.get("parameters") or {}).get("migrate_to_chat_id") \
            if isinstance(r, dict) and not r.get("ok") else None
    return str(new) if new and str(new) != str(chat_id) else None


def chat_state(chat_id):
    """getChat on a group -> (title or None, reachable, new id or None). reachable: True when Telegram answers
    with the chat, False when it refuses or the group became a supergroup (then the new id, migrated_to()),
    None when Telegram couldn't be reached."""
    r = h.telegram_answer("getChat", chat_id=int(chat_id))
    if not isinstance(r, dict):
        return None, None, None
    new = migrated_to(chat_id, r)
    if r.get("ok"):
        title = (r.get("result") or {}).get("title")
        return (shorten(" ".join(str(title).split()), 64) if title else None), not new, new
    return None, False, new


def chats_request(req):
    """agent-tasks chats: the owner's private chat(s), every chat a task delivers to, and the chats the host
    knows (req "known": ids the bridge has seen; only kept when Telegram still knows the chat), with title and
    tasks. A group that became a supergroup (getChat on the old id says so) is folded into its new id: one entry,
    the old id under "was", its tasks counted there (they move on their next run, chat_gone_request). Read-only."""
    items = live(prune(list_all()))
    by_chat = {}
    for s, t in items:
        by_chat.setdefault(str(t.get("chat_id") or ""), []).append(t)
    known = [str(x) for x in (req.get("known") or [])[:MAX_KNOWN_CHATS] if re.fullmatch(r"-?[0-9]{1,20}", str(x))]
    ids = list(dict.fromkeys([*sorted(h.ALLOWED_USER_IDS), *by_chat, *known]))
    info = {}  # group id -> chat_state(): one getChat per group

    def look(cid):
        if cid not in info:
            info[cid] = chat_state(cid)
        return info[cid]

    moved = {cid: look(cid)[2] for cid in ids if cid.startswith("-") and look(cid)[2]}  # old -> new (one hop)
    out = []
    for cid in dict.fromkeys(moved.get(cid, cid) for cid in ids):
        if not cid:
            continue
        olds = [o for o, n in moved.items() if n == cid]
        tasks_here = by_chat.get(cid, []) + [t for o in olds for t in by_chat.get(o, [])]
        entry = {"chat_id": cid, "tasks": len(tasks_here), "task_ids": [t.get("id") for t in tasks_here]}
        if not cid.startswith("-"):
            if cid not in h.ALLOWED_USER_IDS:
                continue  # not a chat the owner has with the bot
            out.append(dict(entry, kind="private", title=None, label="private"))
            continue
        title, reachable, _ = look(cid)
        title = title or next((t.get("chat_title") for t in tasks_here if t.get("chat_title")), None)
        if not title and not tasks_here:
            continue  # a chat the host named that Telegram doesn't know (or the bot left): not listed
        if olds:
            entry["was"] = olds
        out.append(dict(entry, kind="group", title=title, label=f'"{title}"' if title else cid,
                        reachable=reachable))
    return {"ok": True, "chats": out}


def chat_migrated(msg):
    """Telegram's service message for a group that became a supergroup (webhook "message" with
    migrate_to_chat_id in the old group, migrate_from_chat_id in the new one; both may come). Telegram must name
    the same new id for the old one (migrated_to: getChat, else getChatMember); then every live task delivering to
    the old id moves there (move_chat_tasks, as chat_gone_request does on a delivery refusal), one move_chat activity event each
    (actor system). Not confirmed: one move_chat "refused" event per such task (reason "not confirmed"), nothing
    moves. No task on the old id: nothing is asked or recorded."""
    chat = (msg.get("chat") or {}).get("id")
    old, new = (chat, msg.get("migrate_to_chat_id")) if msg.get("migrate_to_chat_id") else \
        (msg.get("migrate_from_chat_id"), chat)
    if not (isinstance(old, int) and isinstance(new, int) and old < 0 and new < 0 and old != new):
        return []
    here = [(s, t) for s, t in live(list_all()) if str(t.get("chat_id")) == str(old)]  # live(): not finished ones
    if here and chat_state(old)[2] != str(new):
        print(f"migration {old} -> {new} not confirmed by Telegram; nothing moved")
        for s, t in here:
            activity.record("followup" if is_followup(s, t) else "task", "move_chat", "refused", s["Name"], "system",
                            t.get("summary") or "", {"chat": str(old), "to": str(new), "reason": "not confirmed"})
        return []
    return move_chat_tasks(old, new, {"chat": str(old), "to": str(new), "reason": "the group became a supergroup"},
                           here)


def confirm_text(d, warning, legacy_label=None):
    """The Confirm/Cancel message for a pending task (as_dict) and its mismatch_warning. A to-do says so in its
    title and shows its text instead of a prompt (no agent runs it)."""
    if d.get("kind") == TODO:
        head = notice("⏰ New to-do: confirm?", ("Next run", d["next_run"]), warning)
        parts = [head, describe(d, next_line=False), f"To-do:\n{d['prompt']}",
                 "When it's due, a card comes here with a Clear button; it stays on this chat's card until cleared."]
        return "\n\n".join(x for x in parts if x)
    head = notice("⏰ New task: confirm?", ("Next run", d["next_run"]), warning)
    parts = [head, describe(d, next_line=False, legacy_label=legacy_label), f"Full prompt:\n{d['prompt']}"]
    return "\n\n".join(x for x in parts if x)


def request_pin(req):
    """Keep a signed pin from an in-flight request during a bundle update."""
    return req["profile_id"] if "profile_id" in req else legacy_task_pin(req)


def create_request(req):
    """agent-tasks create: a DISABLED task delivering to req's chat_id and its Confirm/Cancel card in that same
    chat. With --chat (from_chat_id: the chat the agent was asked in) that is another chat the owner named; both
    are in root's signature, so neither changes afterwards. The owner must be in it and the card must arrive
    there, else nothing is created."""
    chat_id = int(chat_id_of(req.get("chat_id"), "No chat to confirm in."))
    elsewhere = from_chat_of(req) is not None and from_chat_of(req) != str(chat_id)
    where = "that chat" if elsewhere else "this chat"
    if not owner_in(chat_id):
        raise ValueError(f"The owner isn't in {where} (or Telegram didn't say, e.g. the bot isn't in it), so a "
                         f"task can't be created there.")
    expr = at_expression(req["at"]) if req.get("at") else (req.get("schedule") or "").strip()
    kind = req.get("kind")
    if kind not in (None, "task", TODO):
        raise ValueError(f"Unknown task kind {kind!r}: use a task or a to-do.")
    task_id = create(chat_id, req.get("user_id", ""), req.get("prompt"), req.get("summary"), expr,
                     req.get("until"), profile_id=request_pin(req), nonce=req.get("nonce"),
                     profile_name=req.get("profile_name"),
                     origin_trace_id=req.get("trace_id"), kind=TODO if kind == TODO else None,
                     preferences=req.get("preferences"))
    s, t = get(task_id)
    d = as_dict(s, t)
    warning = mismatch_warning(d["summary"], d["schedule"])
    try:
        r = h.telegram_send(chat_id, confirm_text(d, warning),
                            reply_markup={"inline_keyboard": [[
                                {"text": BUTTON["confirm"], "callback_data": f"task:on:{task_id}"},
                                {"text": BUTTON["cancel"], "callback_data": f"task:del:{task_id}"}]]})
        problem = None if isinstance(r, dict) and r.get("ok") else \
            str((r or {}).get("description") if isinstance(r, dict) else r or "no answer")[:160]
    except Exception as e:  # noqa: BLE001 - any failure: no card, so nobody can confirm it
        problem = type(e).__name__
    if problem:
        try:
            sched.delete_schedule(Name=task_id, GroupName=GROUP)
        except sched.exceptions.ResourceNotFoundException:
            pass
        print(f"task {task_id}: Confirm card failed ({problem}); deleted it")
        raise ValueError(f"Couldn't post the Confirm card in {where} ({chat_label(t)}): Telegram said {problem}. "
                         "Nothing was created.")
    out = {"ok": True, "id": task_id, "state": "pending: the user must tap Confirm in Telegram",
           "schedule": d["schedule"], "timezone": d["timezone"], "next_run": d["next_run"],
           "profile": d["profile"], **({"profile_name": d["profile_name"]} if "profile_name" in d else {})}
    if d.get("preferences"):
        out["preferences"] = d["preferences"]
    if d["kind"] == TODO:
        out["kind"] = TODO
    if elsewhere:
        out.update(chat=chat_label(t), state=f"pending: the user must tap Confirm in {chat_label(t)}")
    if warning:
        out["warning"] = warning
    return out


def is_agent_task(schedule, task):
    return not (is_followup(schedule, task) or is_todo(task))


def get_active_settings_task(task_id):
    try:
        s, t = get(task_id)
    except sched.exceptions.ResourceNotFoundException:
        raise ValueError("This task no longer exists.") from None
    if not is_agent_task(s, t) or s["State"] != "ENABLED":
        raise ValueError("Settings can be edited on active scheduled agent tasks.")
    return s, t


def from_chat_of(req):
    """create --chat: the chat the agent was asked in (a well-formed id), else None."""
    v = str(req.get("from_chat_id") or "").strip()
    return v if re.fullmatch(r"-?[0-9]{1,20}", v) else None


# --- Telegram ----------------------------------------------------------------

def is_confirm_message(msg, data, task_id):
    """msg is the confirmation handle_request sent for task_id, tapped on its Confirm button: the text
    re-rendered from the schedule as of the message's date (Telegram's, so the agent can't set it; 30 s back
    to 1 s ahead, for the "in 1h 2m" rendered just before sending), only the bold title as formatting.
    Raises ResourceNotFoundException for a task that's gone."""
    text, date = msg.get("text"), msg.get("date")
    labels = tapped_labels(msg, data)
    if not isinstance(text, str) or not isinstance(date, int) or not labels:
        return False
    title = title_entities(text)
    if (any(label != BUTTON["confirm"] for label in labels)
            or any(e not in title and (e or {}).get("type") not in AUTO_ENTITIES for e in msg.get("entities") or [])):
        return False
    s, t = get(task_id)
    if s.get("State") != "DISABLED":
        return False
    zone = schedule_zone(s)
    for delta in (1, 0, -30):
        now = datetime.fromtimestamp(date + delta, zone)
        d = as_dict(s, t, now)
        legacy = legacy_confirm_label(t) if d.get("legacy_routing") else None
        warning = mismatch_warning(d["summary"], d["schedule"], now, zone=zone)
        if normalize(text) == normalize(confirm_text(d, warning, legacy)):
            return True
    return False


def activity_task(task_id):
    """Stored schedule metadata for the activity log, when the schedule still exists."""
    try:
        return get(task_id)[1]
    except Exception:  # noqa: BLE001
        return {}


def handle_callback(cq):
    """Confirm/Cancel buttons on a pending task, Cancel on a follow-up (f<hex>: never "on"), Confirm/Cancel on a
    move card (handle_move_callback). Only the owner's taps count (email_approval.is_owner:
    the first allowlisted user), as for every other approval."""
    user_id, msg, chat_id = h.callback_parts(cq)
    edit = re.fullmatch(r"task:(ec|ex):(t[0-9a-f]{4}):([0-9a-f]{32})", cq.get("data") or "")
    if edit:
        return task_settings.decide(cq, *edit.groups(), get_active_settings_task)
    m = re.fullmatch(r"task:(on|del|mv2?|mvno2?):([tf][0-9a-f]{4})", cq.get("data") or "")
    task_id = m[2] if m else None
    verb = {"on": "confirm", "del": "cancel"}.get(m[1], "move") if m else "tap"

    task = {}

    def record(outcome, reason=None):
        source = "followup" if is_followup_id(task_id) else "task"
        subject = task.get("summary", "") if outcome == "confirmed" else ""
        details = {"reason": reason, "origin_trace_id": task.get("origin_trace_id")}
        activity.record(source, verb, outcome, task_id, h.who(user_id), subject, details)

    if not is_owner(user_id) or not m or (m[1] == "on" and is_followup_id(m[2])):
        record("refused", "not the owner" if m and not is_owner(user_id) else "not allowed")
        return h.answer_ok(cq, "Not allowed.")
    action = m[1]
    if verb == "move":
        return handle_move_callback(cq, action, task_id)
    if action == "del":
        out = cancel(task_id, actor=h.who(user_id), via="button")
        if out.get("retryable"):
            error = CANCEL_SCHEDULER_FAILED if out.get("scheduler_error") else out["error"]
            return h.answer_ok(cq, f"❌ {error}")
        result = "🗑 Cancelled" if out["ok"] else "ℹ️ Already gone"
    else:
        task = activity_task(task_id)
        if not is_confirm_message(msg, cq.get("data"), task_id):
            print(f"task callback for {task_id} on a message that isn't its confirmation")
            record("refused", "not the task's own confirmation")
            return h.answer_ok(cq, "This message can't confirm a task.")
        try:
            set_state(task_id, "ENABLED")
            result = f"✅ Confirmed: /cancel {task_id} stops it"
            record("confirmed")
        except sched.exceptions.ResourceNotFoundException:
            result = "ℹ️ This task no longer exists"
            record("noop", "not_found")
        except Exception:
            record("failed", "schedule_update_failed")
            raise
    h.answer_callback(cq, result)
    if not chat_id:
        return h.http(200, "ok")
    return h.append_result(chat_id, msg, result)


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


def handle_command(cmd, text, chat_id, user_id):
    """Return reply text, or None if the bridge will answer /tasks."""
    try:
        if cmd == "tasks":
            return list_for_chat(chat_id, user_id)
        if cmd == "cancel":
            parts = text.split()
            if len(parts) < 2:
                return notice("ℹ️ /cancel", "Usage: /cancel <task id> (see /tasks)")
            tid = parts[1] if TASK_ID.fullmatch(parts[1]) else None
            out = cancel(tid, actor=h.who(user_id), via="/cancel")
            if out.get("not_found"):
                return notice("❓ Task not found", ("Task", parts[1]))
            if not out["ok"]:
                error = CANCEL_SCHEDULER_FAILED if out.get("scheduler_error") else out["error"]
                return notice("❌ Cancellation failed", ("Task", tid), error)
            return notice("🗑 Task cancelled", ("Task", tid))
        m = re.match(r"^/\w+(@\w+)?\s+(.+?):\s+(.+)$", text, re.S)
        if not m:
            return ("ℹ️ Usage\n/at in 2h: <prompt>\n/at tomorrow 18:00: <prompt>\n"
                    "/every weekday 09:00 until 2026-12-31: <prompt>")
        spec, prompt = m[2], m[3]
        if cmd == "at":
            expr, summary = parse_at(spec)
            until = None
        else:
            expr, summary, until = parse_every(spec)
        try:
            task_id = create(chat_id, user_id, prompt, summary, expr, until, enabled=True)
        except (ValueError, sched.exceptions.ValidationException) as e:
            activity.record("task", cmd, "refused", None, h.who(user_id), summary, {"reason": str(e)})
            raise
        nxt = next_run_text(expr, end=end_of_day_utc(until) if until else None)
        activity.record("task", cmd, "done", task_id, h.who(user_id), summary, {"next_run": nxt, "via": f"/{cmd}"})
        return notice("⏰ Task scheduled", ("Task", task_id), ("Schedule", f"{summary} ({tz_name()})"),
                      ("Next run", nxt), f"/cancel {task_id} stops it.")
    except ValueError as e:
        return notice("❌ Not scheduled", ("Reason", str(e)))
    except sched.exceptions.ValidationException as e:
        return notice("❌ Not scheduled", ("Reason", f"Scheduler rejected it: {e}"))
