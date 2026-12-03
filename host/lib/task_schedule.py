"""Scheduled-task expressions on the host: when a task fires, and the schedule in plain words.

The wake-bot Lambda (terraform/modules/wake-bot/src/tasks.py) validates expressions and shows the next
run; the host can't import it (separate zips: the host bundle is host/ only, the Lambda zips its src/).
This is the host's one copy, for the failure emails (lib/task_alerts.py: Scheduled for, Next run) and
the weekly report (lib/tracing/task_report.py: expected runs). Same AWS cron rules as tasks.py _cron_field /
next_cron; tests/test_task_schedule.py checks both agree on next runs.

Expressions (EventBridge Scheduler, in the task's ScheduleExpressionTimezone):
  at(YYYY-MM-DDThh:mm:ss)                    once
  rate(N minute(s)|hour(s)|day(s))           every N from when it was switched on (phase unknown here)
  cron(min hour day-of-month month day-of-week year)   AWS cron: day-of-week 1 = SUN, '?' = any

Stdlib only.
"""

import re
from datetime import datetime, timedelta, timezone

MONTHS = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}
CRON_DAYS = {d: i + 1 for i, d in enumerate("SUN MON TUE WED THU FRI SAT".split())}  # AWS: 1 = Sunday
DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]  # index = AWS day - 1
MAX_DAYS = 400  # how far cron expansion looks for a next run


def kind(expr):
    """'at', 'rate', 'cron' or None (anything else)."""
    m = re.fullmatch(r"(at|rate|cron)\(.+\)", (expr or "").strip())
    return m[1] if m else None


def at_time(expr, tz):
    """at(...) -> aware local datetime, else None."""
    m = re.fullmatch(r"at\((\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\)", (expr or "").strip())
    return datetime.strptime(m[1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=tz) if m else None


def rate_interval(expr):
    """rate(N unit) -> timedelta, else None."""
    m = re.fullmatch(r"rate\((\d+) (minute|hour|day)s?\)", (expr or "").strip())
    return timedelta(**{m[2] + "s": int(m[1])}) if m and int(m[1]) > 0 else None


def _field(spec, lo, hi, names=None):
    """One AWS cron field -> set of ints, or None for "any". ValueError on L, W, # etc."""
    if spec in ("*", "?"):
        return None
    out = set()
    for part in spec.split(","):
        rng, _, step = part.partition("/")

        def val(x):
            return (names or {}).get(x.upper()) or int(x)
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = (val(x) for x in rng.split("-", 1))
        else:
            a = val(rng)
            b = hi if step else a
        out.update(range(a, b + 1, int(step or 1)))
    return out


def cron_fields(expr):
    """cron(...) -> (mins, hours, dom, months, dow, years) sets (None = any), else None (incl. syntax
    this module doesn't understand)."""
    m = re.fullmatch(r"cron\((.+)\)", (expr or "").strip())
    if not m or len(m[1].split()) != 6:
        return None
    f = m[1].split()
    try:
        return (_field(f[0], 0, 59), _field(f[1], 0, 23), _field(f[2], 1, 31), _field(f[3], 1, 12, MONTHS),
                _field(f[4], 1, 7, CRON_DAYS), _field(f[5], 1970, 2199))
    except ValueError:
        return None


def _day_matches(fields, day):
    _, _, dom, months, dow, years = fields
    return not ((dom and day.day not in dom) or (months and day.month not in months)
                or (dow and (day.weekday() + 1) % 7 + 1 not in dow) or (years and day.year not in years))


def _cron_times(fields, day, tz):
    mins, hours = fields[0], fields[1]
    for hh in sorted(hours if hours is not None else range(24)):
        for mm in sorted(mins if mins is not None else range(60)):
            yield datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)


def firings(expr, start, end, tz):
    """Times an at()/cron() schedule fires in [start, end) (aware datetimes), local to tz, oldest first.
    None for rate() and anything not understood (the caller counts those differently)."""
    t = kind(expr)
    if t == "at":
        when = at_time(expr, tz)
        return [when] if when and _utc(start) <= _utc(when) < _utc(end) else []
    fields = cron_fields(expr) if t == "cron" else None
    if fields is None:
        return None
    out, day = [], start.astimezone(tz).date()
    last = end.astimezone(tz).date()
    while day <= last:
        if _day_matches(fields, day):
            out += [w for w in _cron_times(fields, day, tz) if _utc(start) <= _utc(w) < _utc(end)]
        day += timedelta(days=1)
    return out


def next_after(expr, now, tz, end=None):
    """Next time it fires after now (aware, local to tz), or None (rate(), past at(), past end)."""
    t = kind(expr)
    when = None
    if t == "at":
        when = at_time(expr, tz)
        when = when if when and _utc(when) > _utc(now) else None
    elif t == "cron" and cron_fields(expr):
        fields, day = cron_fields(expr), now.astimezone(tz).date()
        for _ in range(MAX_DAYS):
            if _day_matches(fields, day):
                when = next((w for w in _cron_times(fields, day, tz) if _utc(w) > _utc(now)), None)
                if when:
                    break
            day += timedelta(days=1)
    return when if when and (end is None or _utc(when) <= _utc(end)) else None


def last_at_or_before(expr, now, tz, days=8):
    """The latest firing at or before now within `days` (aware, local), or None (rate(), unknown)."""
    times = firings(expr, now - timedelta(days=days), now + timedelta(seconds=1), tz)
    return times[-1] if times else None


def describe(expr):
    """The schedule in plain words ('every day at 09:00', 'Mon–Fri at 07:30', 'every 2 hours', 'once on
    2026-12-01 at 20:30'); the raw expression when it's unusual."""
    expr = (expr or "").strip()
    t = kind(expr)
    if t == "at":
        when = at_time(expr, timezone.utc)
        return f"once on {when:%Y-%m-%d} at {when:%H:%M}" if when else expr
    if t == "rate":
        m = re.fullmatch(r"rate\((\d+) (minute|hour|day)s?\)", expr)
        return (f"every {m[2]}" if m[1] == "1" else f"every {m[1]} {m[2]}s") if m else expr
    fields = cron_fields(expr)
    if not fields or fields[0] is None or fields[1] is None or fields[5] is not None:
        return expr
    mins, hours, dom, months, dow, _ = fields
    if len(mins) * len(hours) > 6:
        return expr
    times = ", ".join(f"{h:02d}:{m:02d}" for h in sorted(hours) for m in sorted(mins))
    month = "" if months is None else " in " + ", ".join(list(MONTHS)[i - 1].title() for i in sorted(months))
    if dom is not None:
        return f"on day {', '.join(map(str, sorted(dom)))} of the month{month} at {times}"
    if dow is None or len(dow) == 7:
        days = "every day"
    elif dow == {2, 3, 4, 5, 6}:
        days = "Mon–Fri"
    elif dow == {1, 7}:
        days = "weekends"
    else:
        days = "every " + ", ".join(DAY_NAMES[d - 1] for d in sorted(dow, key=lambda d: (d + 5) % 7))  # Mon first
    return f"{days}{month} at {times}"


def _utc(t):
    # Compare in UTC: same-zone aware datetimes compare in wall-clock time, off by an hour across DST.
    return t.astimezone(timezone.utc)
