"""Scheduled tasks for the wake bot: the rules. schedule_store.py is the port to the scheduler that
stores and fires them.

Each task is one stored schedule, which carries the task's ID, delivery chat, prompt, summary and optional profile ID.
When it fires, handler.handle_scheduled() queues the prompt for the host and wakes it if needed.

New schedules use the owner's runtime time zone. An
at() or --at value with a trailing Z or a UTC offset is rejected rather than
guessed at: that's how a reminder once ended up 8 hours late.

Ways to create a task:
  - Telegram /at and /every (strict syntax, parsed here): created ENABLED, since
    the allowlisted user typed it.
  - The host's `agent-tasks` tool (the agent turning plain language into a
    schedule): created DISABLED, and a Confirm/Cancel message goes to Telegram, in a chat
    the owner is in (chats.owner_in, as for move). Only a Confirm tap from the owner enables it, and only
    under that message as this Lambda rendered it (confirm_text, re-rendered from the schedule at the message's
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

Which chat: chat_id is where the task delivers and where its Confirm card goes: the chat it was created in, or with
`agent-tasks create --chat` another chat the owner named (create_request; the asking chat comes along as from_chat_id,
only for the activity log and the decision line back to that conversation). Both are in root's signature; the owner
must be in the target chat and the card must arrive there, else nothing is created. Code here works on a
chats.Destination (platform + opaque chat id) and asks the chats.py port about the chat; a stored task keeps
"platform" and "chat_id" (no "platform", from before it existed: Telegram). A request's chat ids (chat_id, from_chat_id,
sent_to, known) are on its "platform" (signed with the rest; none: Telegram), and a platform with no adapter is
refused (require_platform). A group's title is kept with the task
(chat_title, looked up at creation) so /tasks can say where each task delivers ("private" or the group's title, else
the id). When the host's bridge can't send there any more (group deleted, bot removed, group migrated to a supergroup:
host lib/chat/chat_delivery.py), it sends the result to a migrated group's new id, else the owner's private chat, and
reports {"action": "chat_gone"} here (chat_gone_request): the platform's own answer (chats.state) decides what
happened. A confirmed migration moves EVERY live task and follow-up on the old id to the new one at once
(move_chat_tasks: the schedule's target is rewritten, one move_chat activity event per task), whichever task, job or
dev-chat message reported it, even a one-time task the Scheduler already deleted; any other report is one deliver
event.

Titles: tasks created before chat_title was kept show a group's id; list, /tasks and chats look them up (with_titles:
once per chat per call, nothing written). `agent-tasks chats` (chats_request) lists the chats the bot knows: the
owner's private chat, every chat a task delivers to and the groups the host has seen the owner use, each with its
title and task count. Each group is checked (chats.state): "reachable" only when the platform answers with the chat; a
group replaced by a new id is folded into it, the old id under "was" (read-only: nothing moves here). The platform's
own message about a new id (handler.py -> chat_migrated) moves that group's tasks at once, after chats.state confirms
it; if it never came (or came before this code ran), the first refused delivery to the old id moves them all
(chat_gone_request).

Moving a task (`agent-tasks move ID`, move_request): the destination is always the chat the request came from (the
host's RA_CHAT_ID, as for create), never a chat the agent names apart from that. The Lambda checks an allowlisted user
is in that chat and posts a Confirm/Cancel card there (move_text); only the owner's Confirm tap under that card, as
this Lambda rendered it, moves the schedule's target (retarget, the same rewrite as a migrated group's), to the chat
the tapped card is in. Cancel changes nothing. Request and tap are activity events.

Firing (fired, handler.handle_scheduled): the host's role may invoke this function too. The prompt, chat,
user, profile and kind come from the stored schedule, which must exist, be enabled and due now. New
recurring to-dos authenticate the occurrence timestamp carried by Scheduler. Refusals record the id
and reason code. One-time schedules are kept until they fire and deleted right after (after_fire) or by prune.

Follow-ups are named f<hex> (tasks: t<hex>) and carry "kind": "followup". They are kept
after they ran or were cancelled (cancel disables them), so the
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

import os
import re
import secrets as pysecrets
from calendar import monthrange
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
from itertools import pairwise
from zoneinfo import ZoneInfo

from botocore.exceptions import BotoCoreError, ClientError

import activity
import cards
import chats
from activity_event import valid_trace_id
import handler as h
import email_approval
import owner_decision
import schedule_store
import task_preferences
import settings_runtime
import task_settings
from destinations import (legacy_task_account_unverified, legacy_task_pin, task_profile_id, task_profile_label,
                          task_list_text, task_profile_name)
from email_approval import is_owner, normalize
from tgfmt import BUTTON, notice, shorten

TZ_NAME = os.environ.get("TIMEZONE", "UTC")
MAX_TASKS = int(os.environ.get("MAX_TASKS", "20") or 20)
MIN_INTERVAL_MINUTES = 15
MAX_PROMPT = 4000  # the scheduler stores at most 8 KB per task

FOLLOWUP = "followup"
CHECKIN = "checkin"
BOUNDED_KINDS = (FOLLOWUP, CHECKIN)
TODO = "todo"
TODO_MAX_TEXT = 1000  # the card shows it in full
FOLLOWUP_MIN_MINUTES = 15
FOLLOWUP_MAX_DAYS = 7
FOLLOWUP_MAX_PENDING = 5
FOLLOWUP_MAX_PER_DAY = 10
FOLLOWUP_MAX_REASON = 200
FOLLOWUP_MAX_PROMPT = 2000  # UTF-16 units, like Telegram: the FYI shows it in full (4096 max)
# The scheduler retries a firing for up to an hour; don't prune one that may still fire.
FOLLOWUP_RETRY_WINDOW = timedelta(hours=1)
# Fixed, so as_dict can strip it again. NO_UPDATE: the bridge sends nothing for that reply.
FOLLOWUP_PREAMBLE = (
    "[Automatic follow-up] You set this one-time check-back for yourself earlier; the owner did not "
    "just ask for it. You may read and check things and report what you find. Do not send email, "
    "share or upload Drive files, start dev jobs (agent-dev), or create scheduled tasks or follow-ups "
    "(agent-tasks): if something like that seems needed, suggest it to the owner in your reply instead. "
    "If nothing changed and there is nothing worth telling the owner, reply with exactly NO_UPDATE "
    "and nothing else.\n\nYour note for this follow-up:\n")
CHECKIN_MAX_DAYS = 30
CHECKIN_MAX_PENDING = 20
CHECKIN_MAX_PER_DAY = 2
CHECKIN_TOPIC_MAX = 200
CHECKIN_MORNING = time(8, 30)
CHECKIN_NIGHT = time(22)
CHECKIN_PREAMBLE = (
    "[Automatic check-in] You set this check-in earlier. Ask the owner one short, warm, natural "
    "question about the note in the owner's language. Always ask the question, even if you have "
    "no update. You may read and check things. Do not send email, share Drive files, start dev jobs "
    "or create tasks, follow-ups or check-ins. Suggest those actions to the owner instead.\n\n"
    "Your note for this check-in:\n")
TASK_ID = re.compile(r"[tfc][0-9a-f]{4}")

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
    return tz(schedule.timezone)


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


def validate_expression(expr, minimum=None, *, now=None, end=None):
    """Raise ValueError unless expr is a Scheduler expression we allow."""
    if minimum is None:
        minimum, = settings_runtime.values("tasks_min_interval")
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
        if minutes < minimum:
            raise ValueError(f"Recurring schedules need at least {minimum} minutes between runs.")
        if (n == 1) != (not unit.endswith("s")):
            raise ValueError("Use rate(1 hour) / rate(2 hours): singular only for 1.")
        return
    m = re.fullmatch(r"cron\((.+)\)", expr)
    if m:
        fields = m[1].split()
        if len(fields) != 6:
            raise ValueError("cron needs 6 fields: minutes hours day-of-month month day-of-week year.")
        if not re.fullmatch(r"\d{1,2}(,\d{1,2})*", fields[0]):
            raise ValueError("Use fixed numbers for cron minutes.")
        if "?" not in (fields[2], fields[4]):
            raise ValueError("cron needs '?' in either day-of-month or day-of-week.")
        if cron_too_frequent(fields, minimum, now or now_local(), end):
            raise ValueError(f"Recurring schedules need at least {minimum} minutes between runs.")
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
        stride = int(step or 1)
        if not (lo <= a <= hi and lo <= b <= hi and 1 <= stride):
            raise ValueError("Cron field is outside its allowed range.")
        if a > b and lo == 0 and hi == 23:
            out.update((a + offset) % 24 for offset in range(0, 24 - a + b + 1, stride))
        else:
            out.update(range(a, b + 1, stride))
    return out


def _cron_day_matcher(dom, dow):
    """Compile Scheduler's day selector, including last, nearest weekday and nth weekday."""
    if dow == "?":
        if dom == "L":
            return lambda day: day.day == monthrange(day.year, day.month)[1]
        if match := re.fullmatch(r"(\d{1,2})W", dom):
            target = int(match[1])
            if not 1 <= target <= 31:
                raise ValueError("Cron weekday is outside its allowed range.")

            def nearest_weekday(day):
                last = monthrange(day.year, day.month)[1]
                if target > last or abs(day.day - target) > 2:
                    return False
                weekday = day.replace(day=target).weekday()
                if weekday == 5:
                    return day.day == target + (2 if target == 1 else -1)
                if weekday == 6:
                    return day.day == target + (-2 if target == last else 1)
                return day.day == target

            return nearest_weekday
        days = _cron_field(dom, 1, 31)
        return lambda day: days is None or day.day in days

    def weekday(day):
        return (day.weekday() + 1) % 7 + 1

    if dow == "L":
        dow = "7"
    if match := re.fullmatch(r"([A-Z]{3}|[1-7])(L|#[1-5])", dow):
        wanted, = _cron_field(match[1], 1, 7, CRON_DAYS)
        selector = match[2]
        if selector == "L":
            return lambda day: weekday(day) == wanted and day.day + 7 > monthrange(day.year, day.month)[1]
        ordinal = int(selector[1])
        return lambda day: weekday(day) == wanted and (day.day - 1) // 7 + 1 == ordinal
    days = _cron_field(dow, 1, 7, CRON_DAYS)
    return lambda day: days is None or weekday(day) in days


def _cron_parts(fields):
    minutes = _cron_field(fields[0], 0, 59)
    hours = _cron_field(fields[1], 0, 23)
    times = sorted(h * 60 + m for h in (range(24) if hours is None else hours)
                   for m in (range(60) if minutes is None else minutes))
    if not times:
        raise ValueError("Use valid cron hours and minutes.")
    months = _cron_field(fields[3], 1, 12, MONTHS)
    years = _cron_field(fields[5], 1970, 2199)
    matches_day = _cron_day_matcher(fields[2].upper(), fields[4].upper())
    return times, months, years, matches_day


def _cron_days(day, last, months, years, matches_day):
    while day <= last:
        if ((months is None or day.month in months) and (years is None or day.year in years)
                and matches_day(day)):
            yield day
        day += timedelta(days=1)


@lru_cache(maxsize=32)
def _cron_transitions(zone, first_year, last_year):
    """Dates near an offset change, shared by schedule checks in the same zone."""
    day = datetime(first_year, 1, 1, tzinfo=zone)
    stop = datetime(last_year + 1, 1, 1, tzinfo=zone)
    offset = day.utcoffset()
    transitions = []
    while day < stop:
        next_day = day + timedelta(days=1)
        next_offset = next_day.utcoffset()
        if offset != next_offset:
            transitions.append(day.date())
        day, offset = next_day, next_offset
    return transitions


def _cron_occurrences(day, zone, times):
    midnight = datetime.combine(day, datetime.min.time())
    for minute in times:
        clock = midnight + timedelta(minutes=minute)
        # Scheduler skips missing times and runs once, at the second occurrence of a repeated time.
        run = clock.replace(tzinfo=zone, fold=1).astimezone(timezone.utc)
        if run.astimezone(zone).replace(tzinfo=None) == clock:
            yield run


def cron_too_frequent(fields, minimum, now, end=None):
    times, months, years, matches_day = _cron_parts(fields)
    zone = now.tzinfo
    first = now.astimezone(timezone.utc)
    first_day = now.date()
    last_day = datetime(max(years) if years else 2199, 12, 31).date()
    if end is not None:
        last_day = min(last_day, end.astimezone(zone).date())
        end = end.astimezone(timezone.utc)
    if first_day > last_day:
        return False

    # If every wall-clock gap is safe, only offset changes can shorten a gap.
    wall_gaps = [b - a for a, b in pairwise(times)] + [1440 + times[0] - times[-1]]
    windows = [(first_day, last_day)]
    if min(wall_gaps) >= minimum:
        # Include enough neighboring dates for a one-day minimum even when the offset shifts by a day.
        windows = [(max(first_day, day - timedelta(days=3)), min(last_day, day + timedelta(days=3)))
                   for day in _cron_transitions(zone, first_day.year - 1, last_day.year)]
    minimum = timedelta(minutes=minimum)
    for start, stop in windows:
        previous = None
        for day in _cron_days(start, stop, months, years, matches_day):
            for run in _cron_occurrences(day, zone, times):
                if run <= first or (end is not None and run > end):
                    continue
                if previous is not None and run - previous < minimum:
                    return True
                previous = run
    return False


def limit_conflict(key, value):
    now = now_local()
    items = live(list_all(), now)
    if key == "tasks_min_interval":
        for schedule, task in items:
            if is_followup(schedule, task) or is_one_time(schedule) or (schedule.end and schedule.end <= now):
                continue
            expr = schedule.expression
            if expr.startswith("rate("):
                amount, unit = expr[5:-1].split()
                blocked = int(amount) * {"m": 1, "h": 60, "d": 1440}[unit[0]] < value
            elif expr.startswith("cron("):
                zone = schedule_zone(schedule)
                blocked = cron_too_frequent(expr[5:-1].split(), value, now.astimezone(zone),
                                            schedule.end.astimezone(zone) if schedule.end else None)
            else:
                raise ValueError("Unknown stored schedule expression.")
            if blocked:
                return f"Schedule {schedule.id} runs more often."
        return None
    followups = key == "followup_pending"
    count = sum(is_followup(s, t) == followups for s, t in items if t.get("kind") != CHECKIN)
    return f"{count} {'follow-ups are waiting' if followups else 'schedules already exist'}." if count > value else None


def next_cron(fields, now):
    times, months, years, matches_day = _cron_parts(fields)
    last = min(now.date() + timedelta(days=399), datetime(2199, 12, 31).date())
    first = now.astimezone(timezone.utc)
    for day in _cron_days(now.date(), last, months, years, matches_day):
        for run in _cron_occurrences(day, now.tzinfo, times):
            if run > first:
                return run.astimezone(now.tzinfo)
    return None


def next_run(expr, now=None, *, zone=None):
    """Next time a schedule fires (local datetime), or None when it can't be worked out
    here (rate(): counted from when it's switched on)."""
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
    schedule's end (--until), after which it never runs."""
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
    taken = set(schedule_store.list_ids())
    for _ in range(50):
        task_id = prefix + pysecrets.token_hex(2)
        if task_id not in taken:
            return task_id
    raise ValueError("Couldn't find a free task id; try again.")


def list_all():
    """Every stored (schedule, task) pair."""
    return [(s, s.task) for s in schedule_store.list_all()]


def get(task_id):
    s = schedule_store.get(task_id)
    return s, s.task


def create(*args, **kwargs):
    with settings_runtime.admission():
        return _create(*args, **kwargs)


def _create(destination, user_id, prompt, summary, expression, until=None, *, enabled=False, profile_id=None,
           profile_name=None, kind=None, nonce=None, origin_trace_id=None, preferences=None):
    """Store one schedule, the chat it delivers to (a chats.Destination) and its optional profile pin."""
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
        if preferences and kind in (TODO, *BOUNDED_KINDS):
            raise ValueError("Execution settings are for scheduled agent tasks.")
    zone_name = tz_name()
    end = end_of_day_utc(until) if until else None
    if kind in BOUNDED_KINDS:
        validate_expression(expression, minimum=0)
    else:
        minimum, capacity = settings_runtime.values("tasks_min_interval", "tasks_max")
        validate_expression(expression, minimum=minimum, now=now_utc().astimezone(tz(zone_name)), end=end)
    if kind == TODO and (expression.startswith("rate(") or next_run(expression) is None):
        raise ValueError("A to-do needs a clock time: --at, or a cron() schedule (not rate()).")
    if kind not in BOUNDED_KINDS and sum(not is_bounded(s, t) for s, t in live(list_all())) >= capacity:
        raise ValueError(f"Task limit is {capacity} live schedules. Cancel a schedule or change the quota.")

    task_id = new_task_id({FOLLOWUP: "f", CHECKIN: "c"}.get(kind, "t"))
    task = {"id": task_id, **chats.to_stored(destination), "user_id": str(user_id), "profile_id": profile_id,
            "prompt": prompt, "summary": shorten(summary)}
    if name := task_profile_name(profile_id, profile_name):
        task["profile_name"] = name
    title = chats.title(destination)
    if title:
        task["chat_title"] = title
    if kind in (TODO, *BOUNDED_KINDS):
        task["kind"] = kind
    if preferences:
        task["preferences"] = preferences
    if not nonce and kind not in (TODO, *BOUNDED_KINDS):
        task["instance_id"] = pysecrets.token_hex(16)
    if nonce:
        task["nonce"] = nonce  # the signed request's (verify_signed): the same request never makes two tasks
    if origin_trace_id := valid_trace_id(origin_trace_id):
        task["origin_trace_id"] = origin_trace_id
    keyed_firing = kind == CHECKIN or (kind == TODO and expression.startswith("cron("))
    firing_key = pysecrets.token_hex(32) if keyed_firing else None
    schedule_store.create(schedule_store.Schedule(id=task_id, expression=expression, timezone=zone_name,
                                                  enabled=enabled, end=end, task=task, firing_key=firing_key),
                          description=summary)
    return task_id


def with_titles(items, cache=None):
    """(schedule, task) pairs with a refreshed chat_title for group tasks that have none (created before titles
    were kept): one lookup per chat, in memory only (nothing is written). cache: {destination: title or None}."""
    cache = {} if cache is None else cache
    out = []
    for s, t in items:
        dest = chats.from_stored(t)
        if not t.get("chat_title") and not chats.private(dest):
            if dest not in cache:
                cache[dest] = chats.title(dest)
            if cache[dest]:
                t = dict(t, chat_title=cache[dest])
        out.append((s, t))
    return out


def retarget(task_id, t, destination):
    """Point task task_id (its stored task t) at destination, with that chat's title: a migrated group
    (chat_gone_request) or the owner's Confirm on a move card. Return None if a check-in already changed."""
    title = chats.title(destination)
    checkin = is_checkin_id(task_id)
    with settings_runtime.admission() if checkin else nullcontext():
        if checkin:
            try:
                schedule, latest = get(task_id)
            except schedule_store.NotFound:
                return None
            if not schedule.enabled or chats.from_stored(latest) != chats.from_stored(t):
                return None
            t = latest
        t = dict(t, **chats.to_stored(destination))
        t.pop("chat_title", None)
        if title:
            t["chat_title"] = title
        schedule_store.update(task_id, task=t)
        return t


def chat_label(t):
    """Where a task delivers: "private", the group's title in quotes, else the group's id."""
    dest = chats.from_stored(t)
    if chats.private(dest):
        return "private"
    return f'"{t["chat_title"]}"' if t.get("chat_title") else str(dest) or "unknown"


CANCEL_INTENT_FAILED = "Couldn't save the cancellation. The schedule is still in place. Try again."
CANCEL_SCHEDULER_FAILED = "Scheduler couldn't complete the cancellation. Try again."


def cancel(task_id, *, actor, via=None):
    """Block unattended replay before removing a task from the queue of waiting schedules."""
    followup = is_followup_id(task_id)
    checkin = is_checkin_id(task_id)
    bounded = followup or checkin
    source = "followup" if followup else "task"
    task = {}

    def record(action, outcome, reason=None, *, require_storage=False):
        return activity.record(source, action, outcome, task_id, actor,
                               task.get("summary", "") if outcome != "noop" else "",
                               {"via": via, "origin_trace_id": task.get("origin_trace_id"), "reason": reason,
                                **({"kind": CHECKIN} if checkin else {})},
                               require_storage=require_storage)

    try:
        with settings_runtime.admission() if checkin else nullcontext():
            if task_id:
                schedule, task = get(task_id)
                if checkin and (task.get("dispatch_trace_id") or task.get("fired")):
                    record("cancel", "noop", "already_dispatched")
                    error = ("This check-in was already queued." if task.get("fired")
                             else "This check-in has already started dispatching.")
                    return {"ok": False, "id": task_id, "error": error}
                if not bounded or (schedule.enabled if checkin else pending_followup(schedule)):
                    if record("cancel_intent", "done", require_storage=True) is None:
                        record("cancel", "failed", "cancellation_intent_write_failed")
                        return {"ok": False, "id": task_id, "error": CANCEL_INTENT_FAILED, "retryable": True}
                    if bounded:
                        schedule_store.update(task_id, enabled=False)
                    else:
                        schedule_store.delete(task_id)
                    record("cancel", "cancelled")
                    return {"ok": True, "id": task_id, "state": "cancelled"}
    except schedule_store.NotFound:
        pass
    except Exception as e:  # noqa: BLE001 (scheduler trouble: throttling, access denied...)
        record("cancel", "failed", "schedule_update_failed")
        return {"ok": False, "id": task_id, "error": f"Scheduler error cancelling {task_id}: {e}. Try again.",
                "retryable": True, "scheduler_error": True}
    record("cancel", "noop", "already_gone" if via == "button" else "not_found")
    why = ("already ran, already cancelled, or never existed" if bounded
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


def is_checkin_id(task_id):
    return isinstance(task_id, str) and bool(re.fullmatch(r"c[0-9a-f]{4}", task_id))


def is_bounded(s, t):
    return t.get("kind") == CHECKIN or is_followup(s, t)


def is_todo(t):
    """Classified at creation only: the stored task's own "kind"."""
    return isinstance(t, dict) and t.get("kind") == TODO and not is_followup_id(t.get("id"))


def pending_followup(s, now=None):
    """Enabled and not run yet."""
    when = next_run(s.expression, now, zone=schedule_zone(s))
    return s.enabled and when is not None and when > (now or now_local())


def is_one_time(s):
    return s.expression.startswith("at(")


def ran_one_time(s, t, now):
    """A one-time task (not a follow-up) more than FOLLOWUP_RETRY_WINDOW past its time: handle_scheduled
    deletes it once it fired, so this one was never delivered or wasn't deleted. Nothing more will come."""
    return not is_bounded(s, t) and is_one_time(s) and finished_followup(replace(s, enabled=True), now)


def live(items, now=None):
    """Show pending check-ins and follow-ups alongside the ordinary schedules."""
    now = now or now_local()
    return [(s, t) for s, t in items
            if (not is_bounded(s, t) or pending_followup(s, now)) and not ran_one_time(s, t, now)]


def start_of_today(now):
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def created_today(s, now):
    return s.created is not None and s.created >= start_of_today(now)


def finished_followup(s, now):
    """Cancelled, or its time is more than FOLLOWUP_RETRY_WINDOW past (Scheduler may still be
    delivering it until then)."""
    when = next_run(s.expression, now, zone=schedule_zone(s))
    return not s.enabled or when is None or \
        when.astimezone(timezone.utc) < now.astimezone(timezone.utc) - FOLLOWUP_RETRY_WINDOW


def expired_checkin(s, t, now):
    if t.get("kind") != CHECKIN:
        return False
    claimed = t.get("dispatch_trace_id") or t.get("fired")
    if (s.enabled or claimed) and utc(occurrence_time(s, now)) >= utc(now) - FIRE_LATE:
        return False
    # A claimed dispatch may already be queued. Keep its slot until the local date changes.
    if claimed and checkin_day(s, now) >= now.date():
        return False
    return s.created is None or utc(s.created) + timedelta(seconds=REQUEST_TTL + 60) <= utc(now)


def prune(items, now=None):
    """Delete finished one-time schedules once their retry window and any quota retention have passed."""
    now = now or now_local()
    keep = []
    for s, t in items:
        if (is_followup(s, t) and finished_followup(s, now) and not created_today(s, now)) or \
                expired_checkin(s, t, now) or ran_one_time(s, t, now):
            try:
                schedule_store.delete(s.id)
            except schedule_store.NotFound:
                pass
            else:
                if not s.enabled and not is_bounded(s, t):
                    activity.record("task", "expire", "expired", s.id, "system",
                                    details={"origin_trace_id": t.get("origin_trace_id")})
            continue
        keep.append((s, t))
    return keep


# --- A schedule firing (handler.handle_scheduled) -------------------------------------

# The host's instance role may invoke this function (agent-tasks), so a {"scheduled_task": ...} event proves
# nothing: anything on the host could send one with its own prompt and chat. Run only the stored task,
# which the host role cannot read or change in Scheduler. The schedule must be due and either active
# or a check-in whose dispatch was already claimed.
FIRE_EARLY = timedelta(minutes=5)  # clock skew between Scheduler and this function
FIRE_LATE = FOLLOWUP_RETRY_WINDOW + timedelta(minutes=10)  # Scheduler's retries + Lambda's async queue


def is_task_id(task_id):
    return isinstance(task_id, str) and bool(TASK_ID.fullmatch(task_id))


def utc(dt):
    return dt.astimezone(timezone.utc)


def not_due(s, now):
    """A fixed reason when schedule s can't be firing now, else None. at(): within FIRE_EARLY before to
    FIRE_LATE after its time. cron(): a firing time in that window. rate() and cron syntax next_run can't
    work out: not checked (the schedule still has to exist and be active)."""
    expr = s.expression
    zone = schedule_zone(s)
    if s.end is not None and utc(s.end) < utc(now) - FIRE_LATE:
        return "ended"
    if expr.startswith("at("):
        when = next_run(expr, now, zone=zone)
        if when is None or not utc(when) - FIRE_EARLY <= utc(now) <= utc(when) + FIRE_LATE:
            return "not due"
    elif expr.startswith("cron("):
        when = next_run(expr, utc(now) - FIRE_LATE, zone=zone)
        if when is not None and utc(when) > utc(now) + FIRE_EARLY:
            return "not due"
    return None


def fired(event_task, now=None, *, firing_key=None, scheduled_time=None):
    """Return ((schedule, task, occurrence), None), or (None, fixed refusal reason). Only use the stored
    task, and require the private key from the scheduler payload before accepting its timestamp."""
    task_id = event_task.get("id") if isinstance(event_task, dict) else None
    if not is_task_id(task_id):
        return None, "bad id"
    try:
        s, t = get(task_id)
    except schedule_store.NotFound:
        return None, "no such task"
    except (KeyError, TypeError, ValueError):
        return None, "unreadable task"
    if t.get("id") != task_id or s.id != task_id:
        return None, "id mismatch"
    checkin = t.get("kind") == CHECKIN
    if not s.enabled and not (checkin and t.get("dispatch_trace_id")):
        return None, "not active"
    now = now or now_utc()
    if s.firing_key is None:
        if checkin:
            return None, "bad firing key"
        reason = not_due(s, now)
        return (None, reason) if reason else ((s, t, None), None)
    if (not isinstance(firing_key, str) or not firing_key.isascii()
            or not pysecrets.compare_digest(s.firing_key, firing_key)):
        return None, "bad firing key"
    try:
        when = datetime.strptime(scheduled_time, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None, "bad scheduled time"
    if (not when - FIRE_EARLY <= utc(now) <= when + FIRE_LATE
            or (s.created and when < utc(s.created).replace(second=0, microsecond=0))
            or (s.end and when > utc(s.end))):
        return None, "not due"
    if checkin and when != utc(occurrence_time(s, now)):
        return None, "wrong occurrence"
    return (s, t, when), None


def claim_checkin(s, t, trace_id):
    """Save the occurrence's trace ID before enqueueing so every dispatch attempt uses the same ID."""
    if t.get("dispatch_trace_id"):
        return t
    t = dict(t, dispatch_trace_id=trace_id)
    schedule_store.update(s.id, enabled=False, task=t)
    return t


def finish_checkin_dispatch(s, t, trace_id, *, wake_handled=False):
    """Persist enqueue and wake progress separately, keeping the day's slot taken."""
    if t.get("fired") and not wake_handled:
        return t
    t = dict(t, fired=True, dispatch_trace_id=trace_id)
    if wake_handled:
        t["wake_handled"] = True
    try:
        schedule_store.update(s.id, enabled=False, task=t)
    except Exception:
        activity.record("task", "fire", "failed", s.id, "system",
                        details={"kind": CHECKIN, "trace_id": trace_id, "origin_trace_id": t.get("origin_trace_id"),
                                 "reason": "schedule_update_failed"})
        raise
    return t


def after_fire(s, t):
    """Retire a queued one-time task."""
    if is_followup(s, t) or not is_one_time(s):
        return
    try:
        schedule_store.delete(s.id)
    except schedule_store.NotFound:
        pass


def occurrence_time(s, now=None):
    """For older scheduler payloads, use the at() time or the latest cron match in the firing window."""
    zone = schedule_zone(s)
    now = (now or now_utc()).astimezone(zone)
    expr = s.expression
    if expr.startswith("at("):
        when = next_run(expr, now, zone=zone)
        if when is not None:
            return when
    last, when = None, next_run(expr, utc(now) - FIRE_LATE, zone=zone) if expr.startswith("cron(") else None
    for _ in range(200):
        if when is None or utc(when) > utc(now) + FIRE_EARLY:
            break
        last, when = when, next_run(expr, when, zone=zone)
    return last or now.replace(second=0, microsecond=0)


def todo_body(s, t, trace_id, when=None):
    """The chat queue body for a to-do firing: no prompt to run, only the card's facts (host lib/chat/todos.py).
    platform: the stored destination's, so a host never shows the card on another platform."""
    when = when or occurrence_time(s)
    return {"group_card_event": "todo_fire", "chat_id": t["chat_id"], "platform": chats.from_stored(t).platform,
            "user_id": t.get("user_id"),
            "trace_id": trace_id,
            "todo": {"id": t["id"], "text": t.get("prompt") or "", "summary": t.get("summary") or "",
                     **({"chat_title": t["chat_title"]} if t.get("chat_title") else {}),
                     "due": utc(when).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "recurring": not is_one_time(s)}}


def refused_fire(event_task, reason):
    """Activity event for a refused firing: the id (when it looks like one) and the reason code only."""
    task_id = event_task.get("id") if isinstance(event_task, dict) else None
    task_id = task_id if is_task_id(task_id) else None
    details = {"reason": reason, **({"kind": CHECKIN} if is_checkin_id(task_id) else {})}
    activity.record("followup" if is_followup_id(task_id) else "task", "fire", "refused", task_id, "system", "", details)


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
    dest, user_id = request_chat(req, "chat_id"), str(req.get("user_id", "")).strip()
    # Runs without a Confirm, so the FYI, its Cancel button and the results must reach the owner:
    # only an allowlisted user's private chat, never a chat the host names.
    if dest not in chats.owner_chats(request_platform(req)) or user_id not in h.ALLOWED_USER_IDS:
        raise ValueError("Follow-ups can only be set from the owner's private chat with the bot. "
                         "Use `agent-tasks create` instead (the owner confirms it).")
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
    with settings_runtime.admission():
        followups = [(s, t) for s, t in prune(list_all(), now) if is_followup(s, t)]
        pending_limit, daily_limit = settings_runtime.values("followup_pending", "followup_daily")
        fallback = " Use `agent-tasks create` instead (the owner confirms it), or cancel one (`agent-tasks list`)."
        pending = [next_run(s.expression, now, zone=schedule_zone(s)) for s, _ in followups if pending_followup(s, now)]
        if len(pending) >= pending_limit:
            reset = sorted(pending)[len(pending) - pending_limit] if pending_limit else None
            detail = f" Next slot after {reset.astimezone(tz()):%a %b %d %H:%M %Z}." if reset else ""
            raise ValueError(f"Already {pending_limit} follow-ups waiting (the most at once).{detail}{fallback}")
        if sum(created_today(s, now) for s, _ in followups) >= daily_limit:
            raise ValueError(f"Already {daily_limit} follow-ups set today (the most per day). Capacity resets at local midnight. "
                             "Use `agent-tasks create` instead (the owner confirms it).")
        task_id = _create(dest, user_id, FOLLOWUP_PREAMBLE + prompt, f"Follow-up: {reason}", expr, enabled=True,
                         kind=FOLLOWUP, nonce=req.get("nonce"), origin_trace_id=req.get("trace_id"),
                         profile_id=request_pin(req), profile_name=req.get("profile_name"), preferences=req.get("preferences"))
    d = as_dict(*get(task_id))
    shown = f"{when:%a %b} {when.day} {when:%H:%M} {when.tzname()} ({relative(when, now)})"
    # The full prompt: the owner's only look at what runs unconfirmed (reason + prompt fit in 4096).
    text = notice("⏰ Follow-up set", ("Task", task_id), ("Next run", shown),
                  ("Profile", task_profile_label(d["profile"], d.get("profile_name"))), ("Reason", reason),
                  f"\nIt will check:\n{prompt}")
    try:
        r = cards.send(cards.Card(dest, text, cards.actions("task", [[("del", BUTTON["cancel"])]], task_id),
                                  cards.TITLED))
        if not r.ok:
            raise RuntimeError(f"Telegram said {r.error!r}"[:200])
    except Exception as e:  # noqa: BLE001 - any failure: the owner wasn't told, so it must not run
        try:
            schedule_store.delete(task_id)
        except schedule_store.NotFound:
            pass
        print(f"follow-up {task_id}: FYI failed ({type(e).__name__}: {e}); deleted it")
        raise ValueError("Couldn't tell the owner about this follow-up in Telegram, so it was not set. "
                         "Try again later, or tell the owner directly.") from e
    return {"ok": True, "id": task_id, "kind": FOLLOWUP, "state": "active (the owner was told and can cancel it)",
            "schedule": d["schedule"], "timezone": d["timezone"], "next_run": d["next_run"],
            "profile": d["profile"], **({"profile_name": d["profile_name"]} if "profile_name" in d else {})}


def checkin_time(req, now):
    """Resolve a local minute, then move quiet-hour requests to the next open minute."""
    in_value, at_value = req.get("in"), req.get("at")
    if bool(in_value) == bool(at_value):
        raise ValueError("A check-in needs exactly one of --in or --at.")
    zone = now.tzinfo
    minimum = timedelta(minutes=FOLLOWUP_MIN_MINUTES)
    maximum = timedelta(days=CHECKIN_MAX_DAYS)
    if in_value:
        try:
            delay = parse_duration(in_value)
        except OverflowError:
            raise ValueError(f"A check-in can be at most {CHECKIN_MAX_DAYS} days ahead.") from None
        if delay > maximum:
            raise ValueError(f"A check-in can be at most {CHECKIN_MAX_DAYS} days ahead.")
        requested = (utc(now) + delay).astimezone(zone)
    else:
        requested = next_run(at_expression(at_value), now, zone=zone)
    if utc(requested) - utc(now) < minimum:
        raise ValueError(f"A check-in must be at least {FOLLOWUP_MIN_MINUTES} minutes ahead.")
    when = requested.replace(second=0, microsecond=0)
    if utc(when) - utc(now) < minimum:
        when = (utc(when) + timedelta(minutes=1)).astimezone(zone)
    if requested.time() < CHECKIN_MORNING or when.time() >= CHECKIN_NIGHT:
        day = when.date() + timedelta(days=when.time() >= CHECKIN_NIGHT)
        when = datetime.combine(day, CHECKIN_MORNING, tzinfo=zone)
        moved_from = requested
    else:
        moved_from = None
    if utc(when) - utc(now) > maximum:
        raise ValueError(f"A check-in can be at most {CHECKIN_MAX_DAYS} days ahead, including quiet hours.")
    if when.fold or utc(when).astimezone(zone) != when:
        raise ValueError("Pick a time outside the local clock change.")
    return when, moved_from


def checkin_day(schedule, now):
    when = next_run(schedule.expression, now, zone=schedule_zone(schedule))
    return when.astimezone(now.tzinfo).date()


def create_checkin(req):
    if req.get("origin_kind") in (FOLLOWUP, CHECKIN, "jobfail", "peer_mail"):
        raise ValueError("This turn can't set a check-in. Suggest it to the owner instead.")
    dest = destination_in(req.get("chat_id"), "A check-in needs an owner chat.", request_platform(req))
    user_id = str(req.get("user_id") or "")
    if user_id not in h.ALLOWED_USER_IDS or not chats.owner_in(dest):
        raise ValueError("Choose a chat that the owner and bot are in. See `agent-tasks chats`.")
    topic, prompt = req.get("topic"), req.get("prompt")
    if not isinstance(topic, str) or not topic.strip() or len(topic.splitlines()) != 1 or len(topic) > CHECKIN_TOPIC_MAX:
        raise ValueError(f"--topic needs one line of up to {CHECKIN_TOPIC_MAX} characters.")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("A check-in needs --prompt.")
    if utf16_len(prompt.strip()) > FOLLOWUP_MAX_PROMPT:
        raise ValueError(f"--prompt can have up to {FOLLOWUP_MAX_PROMPT} characters. Emoji count as two.")
    with settings_runtime.admission():
        now = now_local()
        when, moved_from = checkin_time(req, now)
        stored = list_all()
        if any(t.get("nonce") == req["nonce"] for _, t in stored):
            raise ValueError("This signed request was used already. Run agent-tasks again.")
        items = [(s, t) for s, t in prune(stored, now) if t.get("kind") == CHECKIN]
        if sum(pending_followup(s, now) for s, _ in items) >= CHECKIN_MAX_PENDING:
            raise ValueError(f"{CHECKIN_MAX_PENDING} check-ins are waiting. Cancel one before setting another.")
        days = Counter(checkin_day(s, now) for s, t in items if s.enabled or t.get("dispatch_trace_id") or t.get("fired"))
        day = when.date()
        while days[day] >= CHECKIN_MAX_PER_DAY:
            day += timedelta(days=1)
        if day != when.date():
            raise ValueError(f"Two check-ins are already set for {when:%a %b %d}. "
                             f"The next day with room is {day:%Y-%m-%d}.")
        task_id = _create(dest, user_id, CHECKIN_PREAMBLE + prompt.strip(), topic, f"at({when:%Y-%m-%dT%H:%M:00})",
                          enabled=True, kind=CHECKIN, nonce=req.get("nonce"), origin_trace_id=req.get("trace_id"),
                          profile_id=request_pin(req), profile_name=req.get("profile_name"))
    d = as_dict(*get(task_id), now=now)
    out = {k: d[k] for k in ("id", "kind", "state", "schedule", "timezone", "next_run", "profile", "chat")}
    if d.get("profile_name"):
        out["profile_name"] = d["profile_name"]
    if moved_from is not None:
        out["moved_from"] = f"{moved_from:%Y-%m-%d %H:%M}"
    return dict(out, ok=True)


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def as_dict(s, t, now=None, inspect_settings=False):
    zone = schedule_zone(s)
    kind = FOLLOWUP if is_followup(s, t) else CHECKIN if t.get("kind") == CHECKIN else TODO if is_todo(t) else "task"
    preamble = {FOLLOWUP: FOLLOWUP_PREAMBLE, CHECKIN: CHECKIN_PREAMBLE}.get(kind)
    prompt = (t.get("prompt") or "").removeprefix(preamble) if preamble else t.get("prompt")
    prefs = t.get("preferences", {})
    routing = t
    state = {}
    if inspect_settings and is_agent_task(s, t) and s.enabled:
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
        "id": t["id"], "kind": kind,
        "state": "active" if s.enabled else "cancelled" if kind in BOUNDED_KINDS else "pending",
        "schedule": s.expression, "timezone": s.timezone,
        "until": s.end.astimezone(zone).strftime("%Y-%m-%d") if s.end else None,
        "summary": t.get("summary"), "profile": profile or "default",
        **({"profile_name": name} if name else {}),
        "prompt": prompt,
        "chat": chat_label(t),
        "next_run": next_run_text(s.expression, now, end=s.end, zone=zone),
        "active_since": active_since(s),
    }


def active_since(s):
    """When an enabled task was switched on (ISO, local): its last change, i.e. the Confirm tap (an
    agent-tasks task: only Confirm changes it), else its creation (/at, /every, follow-ups). The host's
    weekly report (lib/tracing/task_report.py) counts expected runs from here. None while pending/cancelled."""
    when = s.modified or s.created
    return when.astimezone(schedule_zone(s)).isoformat(timespec="seconds") if s.enabled and when else None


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
    since = since or (s.created and s.created.astimezone(tz()))
    todo = d["kind"] == TODO
    if d["state"] == "pending":
        emoji, state = "⏳", "to-do, pending (waiting for Confirm)" if todo else "pending (waiting for Confirm)"
    elif d["state"] == "active":
        emoji, state = "⏰", {FOLLOWUP: "follow-up", CHECKIN: "check-in", TODO: "to-do"}.get(d["kind"], "active")
    else:
        emoji, state = "🗑", d["state"]
    head = " · ".join(x for x in (since and f"{since:%m/%d %H:%M}", d["id"], state) if x)
    lines = [f"{emoji} {head}", f"  {shorten(d['summary'] or d['schedule'])}"]
    nxt = next_run_short(s.expression, now, end=s.end, zone=schedule_zone(s))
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
    items.sort(key=lambda st: (not st[0].enabled,
                               next_run(st[0].expression, now, zone=schedule_zone(st[0])) or latest,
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
    """Handle agent-tasks requests. Ordinary tasks wait for approval. Follow-ups and check-ins have quotas.

    The activity log records changes requested by the agent.
    """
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
    if action in ("create", *BOUNDED_KINDS) and isinstance(out, dict):
        tid = out.get("id") if isinstance(out.get("id"), str) and TASK_ID.fullmatch(out["id"]) else None
        source = "followup" if action == FOLLOWUP or is_followup_id(tid) else "task"
        outcome = (("proposed" if action == "create" else "started")
                   if out.get("ok") else "noop" if out.get("not_found") else "refused")
        if action == CHECKIN:
            summary = shorten(req["topic"]) if out.get("ok") else ""
            if out.get("unavailable"):
                outcome = "failed"
        else:
            summary = req.get("summary") or (f"Follow-up: {req.get('reason')}" if action == FOLLOWUP else "")
        details = dict({"next_run": out.get("next_run"), "reason": None if out.get("ok") else out.get("error"),
                        "kind": CHECKIN if action == CHECKIN else TODO if action == "create" and req.get("kind") == TODO else None,
                        "trace_id": valid_trace_id(req.get("trace_id")) if out.get("ok") else None,
                        "origin_trace_id": out.pop("origin_trace_id", None)},
                       **request_origin(req))
        activity.record(source, action, outcome, tid, "agent", summary, details)
    return out


CHAT_ACTIONS = ("create", *BOUNDED_KINDS, "edit", "move", "chats", "chat_gone")
CONV_ID = re.compile(r"[0-9a-f]{8}")
PROFILE_ID = re.compile(r"p-[0-9a-f]{24}")


def request_platform(req):
    """The chat platform of a request's chat ids (chat_id, from_chat_id, sent_to, known): its "platform" (signed
    with the rest where the request is signed); none (an older host, the bridge's chat_gone) is DEFAULT_PLATFORM."""
    platform = req.get("platform")
    return chats.DEFAULT_PLATFORM if platform is None else platform


def request_chat(req, key):
    """The Destination a request names under key, on the request's platform; None when there isn't a well-formed
    one (or the platform has no adapter)."""
    return chats.parse(req.get(key), request_platform(req))


def require_platform(req):
    """Refuse a request on a chat platform the wake bot has no adapter for: nothing is done, nowhere else."""
    platform = request_platform(req)
    if not chats.supported(platform):
        raise ValueError(f"No chat on platform {str(platform)[:40]!r}: the wake bot has no adapter for it, "
                         "so nothing was done.")


def request_origin(req):
    """The asking chat conversation for the activity log ("conv", "chat", "account"), so the host's chat bridge
    can tell that conversation about the owner's Confirm/Cancel (host/lib/chat/chat_decisions.py). Well-formed
    values only; a routing hint, nothing more. A create --chat asked in one chat (from_chat_id) for another
    (chat_id): "chat" is the asking one, "to" the target's id and "to_title" its title (metadata only)."""
    out = {}
    if CONV_ID.fullmatch(str(req.get("conv_id") or "")):
        out["conv"] = req["conv_id"]
    target = request_chat(req, "chat_id")
    asked_in = from_chat_of(req) if req.get("action") in ("create", CHECKIN) else None
    if asked_in and asked_in != target:
        out["chat"] = str(asked_in)
        if target:
            out["to"] = str(target)
            title = chats.title(target)
            if title:
                out["to_title"] = title
    elif target:
        out["chat"] = str(target)
    if re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", str(req.get("account") or "")):
        out["account"] = req["account"]
    return out


# --- Root-signed requests (host: ra_common/signed.py, `sudo ra-turn sign task`) -----------------------------
# The host's agent user can invoke this function itself, so agent-tasks' own checks stop nothing. create, followup
# and move count only when root on the host signed them: root signs nothing for a read-only turn (a failed job's
# investigation) and no followup/move for a follow-up's run, and sets origin_kind from its own record of the
# turn. Shared approval key (email_approval.approval_key), own signing domain. list, chats, cancel and chat_gone
# stay unsigned.
SIGNED_ACTIONS = ("create", *BOUNDED_KINDS, "move", "edit")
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
    # Check-in creation checks its nonce inside the admission lock.
    if body.get("action") in ("create", FOLLOWUP) and any(t.get("nonce") == nonce for _, t in list_all()):
        raise ValueError("This signed request was used already; run agent-tasks again.")
    return req


def run_request(req):
    try:
        action = req.get("action")
        if action in SIGNED_ACTIONS:
            verify_signed(req)  # first: a changed "platform" is a bad signature, not an unknown platform
        if action in CHAT_ACTIONS:
            require_platform(req)
        if action == "create":
            return create_request(req)
        if action == FOLLOWUP:
            return create_followup(req)
        if action == CHECKIN:
            return create_checkin(req)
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
    except schedule_store.Rejected as e:
        return {"ok": False, "error": f"Scheduler rejected it: {e}"}
    except (BotoCoreError, ClientError):
        if req.get("action") != CHECKIN:
            raise
        return {"ok": False, "unavailable": True, "error": "Couldn't verify the check-in. Check the task list before retrying."}


GONE_SOURCES = {"task": "task", FOLLOWUP: FOLLOWUP, CHECKIN: "task", "jobfail": "chat", "decision": "chat", "job": "chat",
                "devchat": "chat", "mail": "chat", "peer_mail": "chat"}  # devchat: the /devchat group (host lib/chat/dev_chat.py), e.g. it migrated


def chat_gone_request(req):
    """The bridge couldn't use a stored chat and sent to the owner's private chat or a migrated group's new id
    (host lib/chat/chat_delivery.py; req "sent_to": where the message went instead, only recorded). The host's word
    is only the agent user's claim, so the platform decides (chats.state on that chat): a group with a new id
    moves EVERY live task and follow-up delivering to the old id to the new one (move_chat_tasks, as chat_migrated
    does), one move_chat event each, also when the report comes from a one-time task the Scheduler already deleted,
    a job or the dev chat (then the reporter itself gets the deliver event below). A chat the platform can't use either
    is recorded as gone (actor system); one it still knows (the bot may only have lost the right to post) as
    the agent's report. Nothing else changes."""
    kind, rid, chat = req.get("kind"), str(req.get("id") or ""), request_chat(req, "chat_id")
    sent_to = request_chat(req, "sent_to")
    if kind not in GONE_SOURCES or chat is None or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", rid) or \
            req.get("sent_to") and sent_to is None:
        raise ValueError("bad chat_gone request")
    source, s, t = GONE_SOURCES[kind], None, None
    if source != "chat":
        if not TASK_ID.fullmatch(rid):
            raise ValueError(f"bad task id {rid!r}")
        try:
            s, t = get(rid)
        except schedule_store.NotFound:
            pass  # a one-time task the Scheduler deleted after it fired: its chat's other tasks still move
        if t is not None and chats.from_stored(t) != chat:
            raise ValueError(f"task {rid} doesn't deliver to chat {chat}")
    # A route check can report a private delivery without triggering the existing send-refusal migration path.
    state = chats.state(chat, follow=req.get("notice_only") is not True)
    new, refused = state.moved_to, state.reachable is False
    details = {"chat": str(chat), "reason": " ".join(str(req.get("reason") or "").split())[:160] or None,
               "telegram": state.error,
               "sent_to": str(sent_to) if sent_to else None}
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
    """A confirmed migration old -> new (destinations; the caller asked the platform): every task in items
    [(schedule, task)] delivering to old (once each) moves to new (retarget), one move_chat "done" event each (actor
    system; details, plus "reported_by" for the tasks that didn't report it). -> the moved ids."""
    here = {s.id: (s, t) for s, t in items if chats.from_stored(t) == old}
    moved = []
    for rid, (s, t) in here.items():
        if retarget(rid, t, new) is None:
            continue
        d = dict(details) if reporter in (None, rid) else dict(details, reported_by=reporter)
        activity.record("followup" if is_followup(s, t) else "task", "move_chat", "done", rid, "system",
                        t.get("summary") or "", d)
        moved.append(rid)
    return moved


# --- Chats and moving a task to another chat (agent-tasks chats / move) ---------------------------------

MOVE_SUBJECT = "Move here: "
MOVE_MAX_AGE = 86400  # a move card older than this (by Telegram's date) can't be confirmed any more
MAX_KNOWN_CHATS = 50


def destination_in(value, missing="No current chat: `agent-tasks move` only works in a chat turn.",
                   platform=chats.DEFAULT_PLATFORM):
    """The destination a request names (on its platform); ValueError (missing) when it has no well-formed one."""
    dest = chats.parse(value, platform)
    if dest is None:
        raise ValueError(missing)
    return dest


def move_text(t, from_label):
    """The Confirm/Cancel card for moving task t here (re-rendered and byte-compared on the tap)."""
    kind = "follow-up" if is_followup(None, t) else "check-in" if t.get("kind") == CHECKIN else "task"
    return notice(f"⏰ Move {kind} here?", ("Task", t.get("id")), ("Summary", t.get("summary") or ""),
                  ("Now delivers to", from_label),
                  "Tap Confirm to get its results in this chat. Nothing changes until you do.")


def move_request(req):
    """agent-tasks move ID: post the move card in the requesting chat (module docstring). Changes nothing."""
    task_id = str(req.get("id") or "")
    if not TASK_ID.fullmatch(task_id):
        raise ValueError(f"bad task id {task_id!r}")
    dest = destination_in(req.get("chat_id"), platform=request_platform(req))
    try:
        s, t = get(task_id)
    except schedule_store.NotFound:
        return {"ok": False, "id": task_id, "not_found": True, "error": f"no such task {task_id}"}
    (s, t), = with_titles([(s, t)])
    out = {"id": task_id, "summary": t.get("summary") or "", "from_chat": str(chats.from_stored(t))}
    if is_bounded(s, t) and not pending_followup(s):
        kind = "follow-up" if is_followup(s, t) else "check-in"
        return dict(out, ok=False, error=f"{kind} {task_id} already ran or was cancelled")
    if chats.from_stored(t) == dest:
        return dict(out, ok=False, error=f"{task_id} already delivers to this chat ({chat_label(t)}); nothing to move")
    if not chats.owner_in(dest):
        return dict(out, ok=False, error="The owner isn't in this chat (or Telegram didn't say), so a task can't "
                                         "move here.")
    r = cards.send(cards.Card(dest, move_text(t, chat_label(t)), cards.actions(
        "task", [[("mv2", BUTTON["confirm"]), ("mvno2", BUTTON["cancel"])]], task_id), cards.TITLED))
    if not r.ok:
        return dict(out, ok=False, error="Couldn't post the Confirm card in this chat; nothing changed.")
    return dict(out, ok=True, state="waiting: the owner must tap Confirm in this chat",
                now_delivers_to=chat_label(t), card_id=move_card_id(dest, r.message))


def move_card_id(destination, message_id):
    """Join each move proposal to its own card. Several cards may refer to one task."""
    if type(message_id) is int and destination is not None:
        return f"{destination}:{message_id}"
    return None


def is_move_message(tap, t):
    """The tap is on the card move_request posted for its task, on its Confirm button, as rendered now (titles
    refreshed the same way), dated by the platform within MOVE_MAX_AGE; only the title as formatting."""
    text, date = tap.text, tap.shown_at
    if text is None or date is None or not tap.label_is(BUTTON["confirm"]) or tap.markup == cards.FORMATTED:
        return False
    if now_local().timestamp() - date > MOVE_MAX_AGE:
        return False
    return normalize(text) == normalize(move_text(t, chat_label(t)))


def handle_move_callback(tap):
    """Only the owner's taps reach here (handle_callback checked is_owner)."""
    user_id, dest, verb, task_id = tap.actor, chats.parse(tap.destination, tap.platform), tap.action, tap.request_id
    source = "followup" if is_followup_id(task_id) else "task"
    # Old cards have only a task ID in the proposal log. Keep that join for their callbacks.
    card_id = move_card_id(dest, tap.message) if verb.endswith("2") else None

    def record(outcome, summary="", **details):
        activity.record(source, "move", outcome, task_id, h.who(user_id), MOVE_SUBJECT + summary if summary else "",
                        dict({"to": str(dest) if dest else None, "card_id": card_id}, **details))

    try:
        s, t = get(task_id)
    except schedule_store.NotFound:
        record("noop", reason="no longer exists")
        cards.toast(tap, "ℹ️ This task no longer exists")
        return cards.finish(tap, "ℹ️ This task no longer exists") if dest else h.http(200, "ok")
    summary = t.get("summary") or ""
    if verb in ("mvno", "mvno2"):
        record("discarded", summary)
        result = "🗑 Cancelled. It still delivers where it did."
    else:
        (s, shown), = with_titles([(s, t)])
        if not dest or not is_move_message(tap, shown):
            print(f"move callback for {task_id} on a message that isn't its move card")
            record("refused", reason="not the task's own move card")
            return cards.ack(tap, "This message can't move a task.")
        if chats.from_stored(t) == dest:
            record("noop", summary, reason="already delivers here")
            result = "ℹ️ It already delivers to this chat"
        elif is_bounded(s, t) and not pending_followup(s):
            record("noop", summary, reason="already ran or was cancelled")
            kind = "follow-up" if is_followup(s, t) else "check-in"
            result = f"ℹ️ This {kind} already ran or was cancelled"
        else:
            try:
                moved = retarget(task_id, t, dest)
            except Exception:
                record("failed", summary, reason="schedule_update_failed")
                raise
            if moved is None:
                record("noop", summary, reason="schedule_changed")
                result = "ℹ️ This check-in changed. See /tasks."
            else:
                record("confirmed", summary, **{"from": str(chats.from_stored(t))})
                result = "✅ Moved: its results now come to this chat"
    cards.toast(tap, result)
    return cards.finish(tap, result) if dest else h.http(200, "ok")


def chats_request(req):
    """agent-tasks chats: the owner's private chat(s), every chat a task delivers to, and the chats the host
    knows (req "known": ids the bridge has seen; only kept when the platform still knows the chat), with title and
    tasks. A group replaced by a new id (chats.state on the old one says so) is folded into it: one entry,
    the old id under "was", its tasks counted there (they move on their next run, chat_gone_request). Read-only."""
    items = live(prune(list_all()))
    by_chat = {}
    for s, t in items:
        by_chat.setdefault(chats.from_stored(t), []).append(t)
    platform = request_platform(req)
    known = [d for d in (chats.parse(k, platform) for k in (req.get("known") or [])[:MAX_KNOWN_CHATS]) if d]
    mine = chats.owner_chats(platform)
    dests = [d for d in dict.fromkeys([*mine, *by_chat, *known]) if str(d)]
    info = {}  # group -> chats.state(): one lookup per group

    def look(dest):
        if dest not in info:
            info[dest] = chats.state(dest)
        return info[dest]

    moved = {d: look(d).moved_to for d in dests if not chats.private(d) and look(d).moved_to}  # old -> new (one hop)
    out = []
    for dest in dict.fromkeys(moved.get(d, d) for d in dests):
        olds = [o for o, n in moved.items() if n == dest]
        tasks_here = by_chat.get(dest, []) + [t for o in olds for t in by_chat.get(o, [])]
        entry = {"chat_id": str(dest), "platform": dest.platform, "tasks": len(tasks_here), "task_ids": [t.get("id") for t in tasks_here]}
        if chats.private(dest):
            if dest not in mine:
                continue  # not a chat the owner has with the bot
            out.append(dict(entry, kind="private", title=None, label="private"))
            continue
        state = look(dest)
        title = state.title or next((t.get("chat_title") for t in tasks_here if t.get("chat_title")), None)
        if not title and not tasks_here:
            continue  # a chat the host named that the platform doesn't know (or the bot left): not listed
        if olds:
            entry["was"] = [str(o) for o in olds]
        out.append(dict(entry, kind="group", title=title, label=f'"{title}"' if title else str(dest),
                        reachable=state.reachable))
    return {"ok": True, "chats": out}


def chat_migrated(old, new):
    """The platform's message says group old is now new (inbound.Moved; anyone could have sent it). The platform
    must name the same new id for the old one (chats.state); then every live task delivering to the old id moves
    there (move_chat_tasks, as chat_gone_request does on a delivery refusal), one move_chat activity event each
    (actor system). Not confirmed: one move_chat "refused" event per such task (reason "not confirmed"), nothing
    moves. No task on the old id: nothing is asked or recorded."""
    here = [(s, t) for s, t in live(list_all()) if chats.from_stored(t) == old]  # live(): not finished ones
    if here and chats.state(old).moved_to != new:
        print(f"migration {old} -> {new} not confirmed by the platform; nothing moved")
        for s, t in here:
            activity.record("followup" if is_followup(s, t) else "task", "move_chat", "refused", s.id, "system",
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
    dest = destination_in(req.get("chat_id"), "No chat to confirm in.", request_platform(req))
    elsewhere = from_chat_of(req) not in (None, dest)
    where = "that chat" if elsewhere else "this chat"
    if not chats.owner_in(dest):
        raise ValueError(f"The owner isn't in {where} (or Telegram didn't say, e.g. the bot isn't in it), so a "
                         f"task can't be created there.")
    expr = at_expression(req["at"]) if req.get("at") else (req.get("schedule") or "").strip()
    kind = req.get("kind")
    if kind not in (None, "task", TODO):
        raise ValueError(f"Unknown task kind {kind!r}: use a task or a to-do.")
    task_id = create(dest, req.get("user_id", ""), req.get("prompt"), req.get("summary"), expr,
                     req.get("until"), profile_id=request_pin(req), nonce=req.get("nonce"),
                     profile_name=req.get("profile_name"),
                     origin_trace_id=req.get("trace_id"), kind=TODO if kind == TODO else None,
                     preferences=req.get("preferences"))
    s, t = get(task_id)
    d = as_dict(s, t)
    warning = mismatch_warning(d["summary"], d["schedule"])
    try:
        r = cards.send(cards.Card(dest, confirm_text(d, warning), cards.actions(
            "task", [[("on", BUTTON["confirm"]), ("del", BUTTON["cancel"])]], task_id), cards.TITLED))
        problem = None if r.ok else str(r.error or "no answer")[:160]
    except Exception as e:  # noqa: BLE001 - any failure: no card, so nobody can confirm it
        problem = type(e).__name__
    if problem:
        try:
            schedule_store.delete(task_id)
        except schedule_store.NotFound:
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
    return not (is_bounded(schedule, task) or is_todo(task))


def get_active_settings_task(task_id):
    try:
        s, t = get(task_id)
    except schedule_store.NotFound:
        raise ValueError("This task no longer exists.") from None
    if not is_agent_task(s, t) or not s.enabled:
        raise ValueError("Settings can be edited on active scheduled agent tasks.")
    return s, t


def from_chat_of(req):
    """create --chat: the chat the agent was asked in, else None."""
    return request_chat(req, "from_chat_id")


# --- Telegram ----------------------------------------------------------------

def is_confirm_message(tap):
    """The tap is on the confirmation handle_request sent for its task, on its Confirm button: the text
    re-rendered from the schedule as of the card's send time (the platform's, so the agent can't set it; 30 s
    back to 1 s ahead, for the "in 1h 2m" rendered just before sending), only the title as formatting.
    Raises schedule_store.NotFound for a task that's gone."""
    text, date = tap.text, tap.shown_at
    if text is None or date is None or not tap.label_is(BUTTON["confirm"]) or tap.markup == cards.FORMATTED:
        return False
    s, t = get(tap.request_id)
    if s.enabled:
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


def handle_callback(tap):
    """Confirm/Cancel buttons on a pending task, Cancel on a follow-up (f<hex>: never "on"), Confirm/Cancel on a
    move card (handle_move_callback), Confirm/Cancel on a settings card (task_settings.decide). Only the owner's
    taps count (email_approval.is_owner: the first allowlisted user), as for every other approval."""
    user_id, chat_id = tap.actor, tap.destination
    task_card = tap.kind == "task"
    if (task_card and tap.action in ("ec", "ex") and re.fullmatch(r"t[0-9a-f]{4}", tap.request_id)
            and re.fullmatch(r"[0-9a-f]{32}", tap.token)):
        return task_settings.decide(tap, get_active_settings_task)
    ok = (task_card and tap.action in ("on", "del", "mv", "mv2", "mvno", "mvno2")
          and is_task_id(tap.request_id) and not tap.token)
    task_id = tap.request_id if ok else None
    verb = {"on": "confirm", "del": "cancel"}.get(tap.action, "move") if ok else "tap"

    task = {}

    def record(outcome, reason=None):
        source = "followup" if is_followup_id(task_id) else "task"
        subject = task.get("summary", "") if outcome == "confirmed" else ""
        details = {"reason": reason, "origin_trace_id": task.get("origin_trace_id")}
        activity.record(source, verb, outcome, task_id, h.who(user_id), subject, details)

    if not is_owner(user_id) or not ok or (tap.action == "on" and (is_followup_id(task_id) or is_checkin_id(task_id))):
        record("refused", "not the owner" if ok and not is_owner(user_id) else "not allowed")
        return cards.ack(tap, "Not allowed.")
    action = tap.action
    if verb == "move":
        return handle_move_callback(tap)
    if action == "del":
        out = cancel(task_id, actor=h.who(user_id), via="button")
        if out.get("retryable"):
            error = CANCEL_SCHEDULER_FAILED if out.get("scheduler_error") else out["error"]
            return cards.ack(tap, f"❌ {error}")
        result = "🗑 Cancelled" if out["ok"] else "ℹ️ Already gone"
    else:
        task = activity_task(task_id)
        if not is_confirm_message(tap):
            print(f"task callback for {task_id} on a message that isn't its confirmation")
            record("refused", "not the task's own confirmation")
            return cards.ack(tap, "This message can't confirm a task.")
        try:
            schedule_store.update(task_id, enabled=True)
            result = f"✅ Confirmed: /cancel {task_id} stops it"
            record("confirmed")
        except schedule_store.NotFound:
            result = "ℹ️ This task no longer exists"
            record("noop", "not_found")
        except Exception:
            record("failed", "schedule_update_failed")
            raise
    cards.toast(tap, result)
    if not chat_id:
        return h.http(200, "ok")
    return cards.finish(tap, result)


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
            task_id = create(chats.parse(chat_id), user_id, prompt, summary, expr, until, enabled=True)
        except (ValueError, schedule_store.Rejected) as e:
            activity.record("task", cmd, "refused", None, h.who(user_id), summary, {"reason": str(e)})
            raise
        nxt = next_run_text(expr, end=end_of_day_utc(until) if until else None)
        activity.record("task", cmd, "done", task_id, h.who(user_id), summary, {"next_run": nxt, "via": f"/{cmd}"})
        return notice("⏰ Task scheduled", ("Task", task_id), ("Schedule", f"{summary} ({tz_name()})"),
                      ("Next run", nxt), f"/cancel {task_id} stops it.")
    except ValueError as e:
        return notice("❌ Not scheduled", ("Reason", str(e)))
    except schedule_store.Rejected as e:
        return notice("❌ Not scheduled", ("Reason", f"Scheduler rejected it: {e}"))
