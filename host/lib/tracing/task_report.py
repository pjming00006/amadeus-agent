#!/usr/bin/env python3
"""Weekly scheduled-task health report by email (deterministic: no agent turn, no LLM).

systemd/remote-agent-task-report.timer runs it as the agent user on Mondays at 08:00
in the owner's time zone (Persistent: a run missed while the host was stopped happens at the next boot,
after SETTLE_SECONDS of uptime so tasks queued while it was off run first). It reports on the last
full week, Monday 00:00 to Sunday 24:00 in the owner's time zone:

1. Tasks: `agent-tasks list` (the Lambda; also refreshes lib/task_alerts.py's registry), plus the
   registry (one-time tasks and follow-ups the Scheduler deleted or hides after they fired) and any
   task id with a run in the traces.
2. Expected runs per task in the week (lib/task_schedule.py), from when it was switched on ("active_since"
   from the Lambda; else the first time the host saw it) to its --until day. A task no longer listed
   counts only until the host last saw it (cancelled), except one-time ones (they're gone after firing).
   rate() schedules have no known phase: expected = whole intervals in the active span.
3. Runs from the trace files (/srv/agent/traces/turns/, entry "scheduled"; one run per trace id, its
   last turn's outcome: a fallback that answered is ok) plus lib/task_alerts.py's failure records for
   runs that never started an agent (no trace). Each expected time is matched to the first run from 10
   minutes before it until the next expected time (at most 24 h later), so a run delayed by a stopped
   host still counts. Expected but unmatched = missing.

Email: "[remote-agent] Scheduled tasks weekly: all OK" or "... ⚠️ N issue(s)" (failed + missing), one
block per task, tasks with issues first, then the non-OK runs with dates and reasons.

  python3 task_report.py [--dry-run] [--now ISO] [--no-wait]   (--dry-run prints instead of emailing)
"""

import argparse
import datetime
import html
import json
import os
import pathlib
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import host_config  # noqa: E402  (same directory)
import task_alerts  # noqa: E402
import task_schedule  # noqa: E402
from chat import owner_notice  # noqa: E402
from tracing import tracing  # noqa: E402

SETTLE_SECONDS = 600
EARLY = datetime.timedelta(minutes=10)  # a run this much before its expected time still matches it
GRACE = datetime.timedelta(hours=24)  # ... and at most this much after
UTC = datetime.timezone.utc
log = host_config.log


def week_window(now, tz):
    """(start, end) of the last full Mon 00:00 .. next Mon 00:00 week before now, local."""
    today = now.astimezone(tz).date()
    monday = today - datetime.timedelta(days=today.weekday())
    start = monday - datetime.timedelta(days=7)
    mk = lambda d: datetime.datetime(d.year, d.month, d.day, tzinfo=tz)  # noqa: E731
    return mk(start), mk(monday)


# --- Runs -------------------------------------------------------------------------------------

def trace_runs(start, end, base=None):
    """{task_id: [run]} from the turn traces in [start, end) (and to-do cards, group_card.todo_card with fire): run =
    {ts, outcome, reason, trace_id}.
    One run per trace id (a fallback turn shares it); its outcome is the last turn's."""
    base = pathlib.Path(base or tracing.base_dir()) / "turns"
    by_trace = {}
    day = (start - datetime.timedelta(days=1)).date()
    while day <= (end + datetime.timedelta(days=1)).date():
        try:
            lines = (base / f"{day:%Y-%m-%d}.jsonl").read_text().splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
            if e.get("type") == "action" and e.get("action") == "group_card.todo_card" and meta.get("fire"):
                # A to-do's firing runs no agent: its delivered card is the run (lib/chat/group_cards.py).
                e = dict(e, task_id=meta.get("task_id"))
            elif e.get("type") != "turn" or e.get("entry") != "scheduled":
                continue
            ts = task_alerts.parse_ts(e.get("ts"))
            if not ts or not e.get("task_id") or not (start <= ts < end):
                continue
            key = e.get("trace_id") or f"{e['task_id']}@{e['ts']}"
            by_trace.setdefault(key, []).append((ts, e))
        day += datetime.timedelta(days=1)
    out = {}
    for key, events in by_trace.items():
        events.sort(key=lambda x: x[0])
        first, last = events[0][0], events[-1][1]
        out.setdefault(last["task_id"], []).append({"ts": first, "outcome": last.get("outcome") or "error",
                                                     "reason": last.get("reason"), "trace_id": last.get("trace_id")})
    return out


def merge_failures(runs, failures, start, end):
    """Add task_alerts failure records: reasons for traced runs; runs of their own when no agent
    started (no trace id). Returns {task_id: suppressed email count} in the window."""
    suppressed = {}
    for f in failures:
        ts, tid = task_alerts.parse_ts(f.get("ts")), f.get("task_id")
        if not ts or not tid or not (start <= ts < end):
            continue
        if f.get("emailed") == "suppressed":
            suppressed[tid] = suppressed.get(tid, 0) + 1
        traced = [r for r in runs.get(tid, []) if f.get("trace_id") and r["trace_id"] == f["trace_id"]]
        if traced:
            traced[0]["reason"] = f.get("reason") or traced[0]["reason"]
        elif not f.get("trace_id"):
            runs.setdefault(tid, []).append({"ts": ts, "outcome": "error", "reason": f.get("reason"),
                                             "trace_id": None})
    for rs in runs.values():
        rs.sort(key=lambda r: r["ts"])
    return suppressed


# --- Expected runs ----------------------------------------------------------------------------

def span(info, start, end, tz, listed, first_run=None):
    """[from, to) of the window the task was switched on in, or None."""
    since = task_alerts.parse_ts(info.get("active_since")) if info.get("active_since") else None
    if since is None:  # no Lambda timestamp: the first time the host saw it, or its first run
        seen = [t for t in (task_alerts.parse_ts(info.get("first_seen")), first_run) if t]
        since = min(seen) if seen else start
    to = end
    if info.get("until"):
        d = datetime.datetime.strptime(info["until"], "%Y-%m-%d")
        to = min(to, datetime.datetime(d.year, d.month, d.day, tzinfo=tz) + datetime.timedelta(days=1))
    if listed is False and task_schedule.kind(info.get("schedule")) != "at" and info.get("last_seen"):
        to = min(to, task_alerts.parse_ts(info["last_seen"]) + EARLY)  # gone: cancelled since
    frm = max(start, since)
    return (frm, to) if frm < to else None


def expected(info, start, end, tz, listed, first_run=None):
    """(times or None, count): the expected firings in the window (None for rate(): count only)."""
    expr = info.get("schedule")
    if not expr or (listed and info.get("state") not in (None, "active")):
        return [], 0
    s = span(info, start, end, tz, listed, first_run)
    if s is None:
        return [], 0
    times = task_schedule.firings(expr, s[0], s[1], tz)
    if times is not None:
        return times, len(times)
    step = task_schedule.rate_interval(expr)
    return None, (int((s[1] - s[0]) / step) if step else 0)


def match(times, runs, expr, tz, start, end):
    """Each expected time takes the first unused run from EARLY before it until EARLY before the next
    expected time (at most GRACE after it). -> (matched runs + other runs inside the window, missing times)."""
    nxt = task_schedule.next_after(expr, times[-1], tz)
    used, missing = set(), []
    for t, b in zip(times, times[1:] + [nxt or times[-1] + GRACE]):
        hi = min(b - EARLY, t + GRACE) if b - EARLY > t else t + GRACE
        hit = next((i for i, r in enumerate(runs) if i not in used and t - EARLY <= r["ts"] < hi), None)
        if hit is None:
            missing.append(t)
        else:
            used.add(hit)
    return [r for i, r in enumerate(runs) if i in used or start <= r["ts"] < end], missing


# --- Report -----------------------------------------------------------------------------------

def build(now, tz, tz_name, listed_tasks, registry, runs, suppressed, list_error=None):
    """-> (subject, body, issue count). listed_tasks: `agent-tasks list` tasks, or None when it failed."""
    start, end = week_window(now, tz)
    listed = {t["id"]: t for t in listed_tasks or []}
    ids = set(listed) | {i for i, e in registry.items() if e.get("schedule")} | set(runs)
    blocks = []
    for tid in sorted(ids):
        info = dict(registry.get(tid) or {}, **listed.get(tid, {}))
        in_list = None if listed_tasks is None else tid in listed
        task_runs = runs.get(tid, [])
        task_zone = host_config.zone(info["timezone"]) if info.get("timezone") else tz
        times, count = expected(info, start, end, task_zone, in_list, task_runs[0]["ts"] if task_runs else None)
        if times:
            task_runs, missing = match(times, task_runs, info["schedule"], task_zone, start, end)
        else:
            task_runs = [r for r in task_runs if start <= r["ts"] < end]
            missing = [None] * max(0, count - len(task_runs))
        if not count and not task_runs:
            continue
        ok = sum(r["outcome"] == "ok" for r in task_runs)
        failed = [r for r in task_runs if r["outcome"] != "ok"]
        issues = sorted([(r["ts"], f"failed: {r['reason'] or r['outcome']}") for r in failed], key=lambda x: x[0])
        gone = " (not listed any more: cancelled?)" if in_list is False else ""
        issues += [(t, f"missing: no run recorded{gone}") for t in missing if t]
        if any(t is None for t in missing):
            issues.append((None, f"missing: {sum(t is None for t in missing)} fewer runs than expected (rate)"))
        blocks.append((len(failed) + len(missing), tid, block(tid, info, count, ok, failed, missing, issues,
                                                             suppressed.get(tid), tz)))
    blocks.sort(key=lambda b: (b[0] == 0, b[1]))  # issues first
    n = sum(b[0] for b in blocks)
    head = [f"Week: {start:%a %Y-%m-%d} – {(end - datetime.timedelta(days=1)):%a %Y-%m-%d} ({tz_name})",
            f"Tasks: {len(blocks)} · issues: {n}"]
    if list_error:
        head.append(f"Note: agent-tasks list failed ({list_error}); tasks from the host's registry only.")
    if not blocks:
        head.append("No scheduled task was due or ran last week.")
    body = "\n".join(head) + "\n\n" + "\n\n".join(b[2] for b in blocks) + "\n"
    title = "Scheduled tasks weekly: " + (f"⚠️ {n} issue{'s' * (n != 1)}" if n else "all OK")
    return task_alerts.subject_line(host_config.ra_name(), title), body, n


def block(tid, info, count, ok, failed, missing, issues, suppressed, tz):
    expr = info.get("schedule")
    schedule = f"{expr} ({task_schedule.describe(expr)}, {info.get('timezone') or '?'})" if expr else "unknown"
    until = f" until {info['until']}" if info.get("until") else ""
    lines = [f"{'⚠️' if issues else '✅'} {tid} · {task_alerts.one_line(info.get('summary'), 100) or '-'}",
             f"Schedule: {schedule}{until}",
             f"Profile: {info.get('profile') or 'default'}",
             f"{'≈' if task_schedule.kind(expr) == 'rate' else ''}expected {count} · ok {ok} · "
             f"failed {len(failed)} · missing {len(missing)}"]
    for t, what in issues:
        lines.append(f"- {task_alerts.shown(t, tz) if t else 'week'}: {what}")
    if suppressed:
        lines.append(f"- {suppressed} failure email{'s' * (suppressed != 1)} suppressed (rate limit)")
    return "\n".join(lines)


def ci_metrics(start, end):
    script = pathlib.Path(__file__).with_name("trace_analytics.py")
    try:
        p = subprocess.run([sys.executable, "-I", str(script), "ci-week", start.isoformat(), end.isoformat()],
                           capture_output=True, text=True)
        if p.returncode == 0:
            return json.loads(p.stdout)
    except (OSError, ValueError):
        pass
    return None


def ci_lines(metrics):
    """Label and value pairs for the plain preview and the email."""
    if metrics is None:
        return [("Results", "CI metrics unavailable")]
    sources = {row["source"]: row for row in metrics["counts"]}
    lines = []
    for label, key in (("Runs", "runs"), ("Failed runs", "failed"), ("Flaky runs", "flaky")):
        github = sources.get("github", {}).get(key, 0)
        host = sources.get("host", {}).get(key, 0)
        lines.append((label, f"{github + host} (GitHub {github}, host {host})"))
    failing = metrics["failing"]
    slowest = metrics["slowest"]
    for label, values in (("Top failing tests", [f"{r['test_id']} ({r['failures']})" for r in failing]),
                          ("Slowest tests", [f"{r['test_id']} ({r['seconds']:.2f} s)" for r in slowest])):
        lines.append((label, values[0] if values else "None"))
        lines.extend(("", value) for value in values[1:])
    return lines


def ci_section(lines, *, as_html=False):
    if as_html:
        body = "<br>\n".join(
            f"<strong>{html.escape(label)}</strong> → {html.escape(value)}" if label else html.escape(value)
            for label, value in lines)
        return f"<p><strong>CI</strong><br>\n{body}</p>"
    return "\n".join(["**CI**", *(f"**{label}** → {value}" if label else value for label, value in lines)])


def settle(seconds, uptime_path="/proc/uptime", sleep=time.sleep):
    """Just booted (a Persistent run): let the bridge run tasks queued while the host was off."""
    try:
        up = float(pathlib.Path(uptime_path).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return
    if up < seconds:
        log(f"up {int(up)} s: waiting {int(seconds - up)} s for queued tasks first")
        sleep(seconds - up)


def owner_tz():
    name = host_config.owner_tz.installed()
    return name, host_config.zone(name)


def main(argv=None):
    p = argparse.ArgumentParser(prog="task_report.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--dry-run", action="store_true", help="print the email instead of sending it")
    p.add_argument("--now", help="report as if it were this time (ISO), for checks")
    p.add_argument("--no-wait", action="store_true", help=f"don't wait for {SETTLE_SECONDS} s of uptime")
    a = p.parse_args(argv)
    host_config.env_file_defaults()
    if not a.no_wait and not a.now:
        settle(SETTLE_SECONDS)
    now = task_alerts.parse_ts(a.now) if a.now else task_alerts.now_utc()
    tz_name, tz = owner_tz()
    listed, list_error = None, None
    try:
        listed = task_alerts.list_tasks()
        task_alerts.remember(listed, now)
    except Exception as e:  # noqa: BLE001
        list_error = task_alerts.one_line(str(e) or repr(e), 200)
        log(f"agent-tasks list failed: {e!r}")
    start, end = week_window(now, tz)
    runs = trace_runs(start - EARLY, end + GRACE)
    suppressed = merge_failures(runs, task_alerts.load(task_alerts.ALERTS).get("failures") or [], start, end + GRACE)
    subject, body, n = build(now, tz, tz_name, listed, task_alerts.load(task_alerts.REGISTRY), runs, suppressed,
                             list_error)
    ci = ci_lines(ci_metrics(start, end))
    if a.dry_run:
        print(f"Subject: {subject}\n\n{body}\n{ci_section(ci)}")
        return 0
    trace_id = tracing.valid_trace_id(os.environ.get("RA_TRACE_ID")) or tracing.new_trace_id()
    try:
        task_alerts.send_email(subject, "<div>" + html.escape(body).replace("\n", "<br>\n") + "</div>" +
                               ci_section(ci, as_html=True), html=True, trace_id=trace_id)
    except task_alerts.EmailQuotaReached as exc:
        notices, _ = owner_notice.worker_channel()
        task_alerts.email_limit_notice(notices, "❌ Weekly report not emailed", str(exc),
                                       "owner_notice.task_report_email", trace_id, source="task_report")
        log("weekly task report email refused by quota")
        return 0
    log(f"weekly task report sent: {n} issue(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
