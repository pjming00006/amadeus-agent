"""Scheduled-task failure emails (bridge) and the state the weekly report shares (lib/tracing/task_report.py).

The chat bridge's run_task makes one Run per scheduled task or follow-up run. When the run doesn't
succeed (every "❌ Not run": agent not available, usage limit with no fallback, fallback limited too; or
a turn the trace marks "error": start_failed, timeout, provider_error such as a logged-out account), the
Telegram notice goes out first, then Run.failed() emails the owner on a background thread. So does a run
whose chat is gone (group deleted, bot removed: lib/chat/chat_delivery.py sent the result to the owner's private
chat instead; Run.chat_gone), with what the owner can do about it (/cancel, create it again elsewhere):

  sudo -n ra-email --subject "[remote-agent] ❌ Task t1a2b failed: <summary>" --body-file <file>

Body: one "Label: value" line each (Task, Summary, Kind, Schedule, Scheduled for, Started, Agent, Account,
Fallback, Reason, Next run, Trace ID, Host). Metadata only, like the traces: never the prompt or the reply
(Reason carries the first line of an error message, at most REASON_CHARS). The schedule comes from
`agent-tasks list` (the Lambda), else from the registry below.

Limits (ALERTS state file): at most one email per task per PER_TASK, and at most MAX_PER_DAY failure
emails in any 24 h (ra-email itself allows 20/day for everything). A suppressed email is recorded
("emailed": "suppressed") and counted in the weekly report. Any email error is caught and logged: the
Telegram notice never waits for or depends on it.

State (as the agent user, ~/.local/state/remote-agent/):
  task-alerts.json  {"failures": [{ts, task_id, kind, reason, trace_id, emailed}], "sent": [{ts, task_id}]}
                    failures kept KEEP_DAYS (the weekly report reads them), sent 24 h
  tasks-seen.json   {task_id: {id, kind, summary, schedule, timezone, until, agent, account, active_since,
                    first_seen, last_seen}}: every task the host saw in a run or an `agent-tasks list`, so
                    the report still knows one-time tasks the Scheduler deleted after they fired. No prompts.
"""

import datetime
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading

import host_config  # same directory
import task_schedule  # same directory
from ra_common import user_settings
from tracing import tracing

STATE_DIR = pathlib.Path.home() / ".local/state/remote-agent"
ALERTS = STATE_DIR / "task-alerts.json"
REGISTRY = STATE_DIR / "tasks-seen.json"
RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
RA_EMAIL = "/usr/local/bin/ra-email"
PER_TASK = datetime.timedelta(hours=1)
MAX_PER_DAY = 5
KEEP_DAYS = 35
REGISTRY_DAYS = 60
REASON_CHARS = 160
SUBJECT_CHARS = 150
CHAT_GONE = "its chat isn't reachable"  # Run.chat_gone's reason (the run itself went fine)
RUN_ASYNC = True  # tests set False: failed() then sends before it returns
LOCK = threading.RLock()  # state files: one alert thread at a time (the worker runs one task at a time anyway)
log = host_config.log


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def stamp(t):
    return t.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")


def parse_ts(value):
    try:
        t = datetime.datetime.fromisoformat(str(value))
        return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def shown(t, tz):
    """'Mon 2026-11-30 09:00 PST'."""
    t = t.astimezone(tz)
    return f"{t:%a %Y-%m-%d %H:%M} {t.tzname()}"


def one_line(text, limit):
    first = " ".join(str(text or "").strip().splitlines()[:1]).strip()
    return first if len(first) <= limit else first[:limit - 1].rstrip() + "…"


def load(path):
    try:
        v = json.loads(pathlib.Path(path).read_text())
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


# --- Task info: `agent-tasks list` + the local registry ----------------------------------------

def list_tasks(runner=subprocess.run):
    """`agent-tasks list` -> its tasks (dicts). Raises on any failure."""
    p = runner([sys.executable, str(RA_ROOT / "bin/agent-tasks"), "list"], capture_output=True, text=True,
               timeout=90)
    out = json.loads(p.stdout or "null")
    if not isinstance(out, dict) or not out.get("ok"):
        raise RuntimeError(one_line((out or {}).get("error") if isinstance(out, dict) else p.stderr, 200)
                           or f"exit {p.returncode}")
    return [t for t in out.get("tasks") or [] if isinstance(t, dict) and t.get("id")]


REGISTRY_KEYS = ("id", "kind", "summary", "schedule", "timezone", "until", "profile", "active_since")


def remember(tasks, now=None, path=None):
    """Merge tasks (dicts with at least "id"; only REGISTRY_KEYS kept, never the prompt) into the
    registry; returns it. Entries not seen for REGISTRY_DAYS are dropped."""
    now = now or now_utc()
    path = path or REGISTRY
    with LOCK:
        reg = load(path)
        for t in tasks:
            e = reg.setdefault(str(t["id"]), {"first_seen": stamp(now)})
            e.update({k: t[k] for k in REGISTRY_KEYS if t.get(k) not in (None, "")})
            e["last_seen"] = stamp(now)
        cutoff = now - datetime.timedelta(days=REGISTRY_DAYS)
        reg = {k: v for k, v in reg.items() if (parse_ts(v.get("last_seen")) or now) >= cutoff}
        host_config.write_json(path, reg, indent=1)
        return reg


# --- Email -------------------------------------------------------------------------------------

class EmailQuotaReached(RuntimeError):
    """The outgoing mail tool refused before sending."""


def email_limit_notice(notices, title, reason, action, trace_id, *, source):
    """Tell the configured owner that a background email was refused."""
    from chat import owner_notice
    from chat.notice_format import notice

    if not notices:
        tracing.write_action(source, action, "refused", "no_notice_channel", trace_id)
        return
    try:
        sent = notices.send_text(owner_notice.Private(None), notice(title, ("Reason", reason)), trace_id=trace_id)
    except Exception:  # noqa: BLE001 (sending the notice must not break the task or timer)
        sent = None
    tracing.write_action(source, action, "ok" if sent and sent.complete else "error",
                         None if sent and sent.complete else "send_failed", trace_id)


def send_email(subject, body, runner=subprocess.run, *, trace_id=None, html=False):
    """Send one email to the owner through ra-email. Raises when it fails."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="task-email-", suffix=".txt", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(body)
        env = os.environ.copy()
        if tid := tracing.valid_trace_id(trace_id):
            env["RA_TRACE_ID"] = tid
        else:
            env.pop("RA_TRACE_ID", None)
        command = ["sudo", "-n", RA_EMAIL, "--subject", subject, "--body-file", name]
        if html:
            command.append("--html")
        p = runner(command, capture_output=True, text=True, timeout=120, env=env)
        if p.returncode != 0:
            refusal = "ra-email: refused: rate limit: "
            if p.returncode == 3 and p.stderr.startswith(refusal):
                raise EmailQuotaReached(one_line(p.stderr[len(refusal):], 300))
            raise RuntimeError(f"ra-email exit {p.returncode}: {one_line(p.stderr, 300)}")
    finally:
        os.unlink(name)


def subject_line(tag, text):
    """'[remote-agent] <text>' on one line, cut to SUBJECT_CHARS."""
    return one_line(f"[{tag}] {' '.join(str(text).split())}", SUBJECT_CHARS)


def allow(state, task_id, now, limit=MAX_PER_DAY):
    """None when a failure email may go out now, else why not (rate limits)."""
    sent = [(parse_ts(s.get("ts")), s.get("task_id")) for s in state.get("sent") or []]
    day = [t for t, _ in sent if t and now - t < datetime.timedelta(days=1)]
    if any(t and i == task_id and now - t < PER_TASK for t, i in sent):
        return f"already emailed about {task_id} in the last hour"
    if len(day) >= limit:
        reset = user_settings.rolling_reset([t.timestamp() for t in day], limit)
        shown = user_settings.local_reset(reset, host_config.zone(host_config.owner_tz_name()))
        return f"Failure email limit is {limit} per rolling 24 h." + (f" Next slot after {shown}." if shown else "")
    return None


def record(failure, emailed, now, path=None):
    """Append the failure (emailed: True | False | "suppressed") and, when an email went out, its send time."""
    path = path or ALERTS
    with LOCK:
        state = load(path)
        cutoff = now - datetime.timedelta(days=KEEP_DAYS)
        state["failures"] = [f for f in state.get("failures") or [] if (parse_ts(f.get("ts")) or now) >= cutoff]
        state["failures"].append(dict(failure, emailed=emailed))
        state["sent"] = [s for s in state.get("sent") or []
                         if (parse_ts(s.get("ts")) or now) > now - datetime.timedelta(days=1)]
        if emailed is True:
            state["sent"].append({"ts": stamp(now), "task_id": failure["task_id"]})
        host_config.write_json(path, state, indent=1)


# --- One scheduled run -------------------------------------------------------------------------

class Run:
    """A scheduled task / follow-up run in the bridge (run_task). account and fallback are filled in
    as the run goes; failed() sends the email (or records why not)."""

    def __init__(self, task, kind, agent, account, tz_name, queued_ms=None, sender=None, lister=None, owner=None, notices=None):
        self.task, self.kind, self.agent, self.account = task or {}, kind, agent, account
        self.notices = notices
        self.owner = owner  # the owner's private chat: where messages go when the task's chat is gone
        self.tz = host_config.zone(tz_name)
        self.tz_name = tz_name
        self.started = now_utc()
        self.queued = (datetime.datetime.fromtimestamp(queued_ms / 1000, datetime.timezone.utc)
                       if queued_ms else None)
        self.fallback = None  # (agent, account, trace) once the fallback ran
        self.fallback_note = None  # why it wasn't tried
        self.fallback_profile = None
        self.sender, self.lister = sender or send_email, lister or list_tasks
        try:
            remember([{"id": self.task_id, "kind": kind, "summary": self.task.get("summary"),
                       "profile": self.task.get("profile_id") or "default"}])
        except Exception as e:  # noqa: BLE001
            log(f"task registry: {e!r}")

    @property
    def task_id(self):
        return str(self.task.get("id") or "?")

    def use_fallback(self, agent, account, trace):
        """The fallback's trace (same trace id, "fallback": true); run_agent fills in its outcome."""
        self.fallback = (agent, account, dict(trace, fallback=True))
        return self.fallback[2]

    def not_run(self, notices, chat_id, label, reason, *extra, trace=None):
        """The "❌ Not run" Telegram notice (lib/chat/chat_delivery.py: a gone chat's goes to the owner's), then the
        failure email."""
        from chat import chat_delivery  # lazy: the report doesn't need it
        from chat.notice_format import notice
        sent = chat_delivery.send(notices, chat_id, notice(label, "❌ Not run", ("Reason", reason), *extra), self.owner,
                                  (self.kind, self.task_id), group_title=self.task.get("chat_title"),
                                  trace_id=(trace or {}).get("trace_id"))
        detail = " ".join((reason, *(line for line in extra if isinstance(line, str))))
        self.failed(detail, trace, gone=sent if sent.reason and not (sent.moved_to and sent.complete) else None)

    def chat_gone(self, sent, trace=None):
        """A migration resolves routing, but only a complete send resolves delivery."""
        if not sent.moved_to:
            self.failed(CHAT_GONE, trace, gone=sent)
        elif not sent.complete:
            self.failed("delivery to the new group was incomplete or unconfirmed", trace, gone=sent)

    def finished(self, trace):
        """After the last turn: email when the trace says it failed ("error"; run_agent fills in
        trace["outcome"], trace["reason"] and, for errors, trace["error"])."""
        if (trace or {}).get("outcome") == "error":
            why = trace.get("reason") or "error"
            msg = one_line(trace.get("error"), REASON_CHARS)
            self.failed(f"{why}: {msg}" if msg else why, trace)

    def failed(self, reason, trace=None, gone=None):
        """gone: the chat_delivery.Delivery when the task's chat is gone (the email says what to do)."""
        fields = {"ts": stamp(now_utc()), "task_id": self.task_id, "kind": self.kind,
                  "reason": one_line(reason, REASON_CHARS), "trace_id": (trace or {}).get("trace_id")}
        if gone is not None:
            fields["chat"] = {"id": gone.asked, "reason": one_line(gone.reason, REASON_CHARS),
                              "moved_to": gone.moved_to, "ids": gone.ids or [],
                              "complete": gone.complete, "unconfirmed": gone.unconfirmed}
        if not RUN_ASYNC:
            return self._alert(fields)
        threading.Thread(target=self._alert, args=(fields,), daemon=True, name="task-alert").start()

    def _alert(self, fields):
        try:
            now = now_utc()
            limit = host_config.operational_limit("task_failure_emails", 0)
            with LOCK:
                why = allow(load(ALERTS), self.task_id, now, limit)
                record(fields, "suppressed" if why else True, now)
            if why:
                log(f"task {self.task_id} failed; email suppressed: {why}")
                if why.startswith("Failure email limit"):
                    self.limit_notice(why, now, fields["trace_id"])
                return
            subject, body = self.email(fields)
            try:
                self.sender(subject, body, trace_id=fields["trace_id"])
            except EmailQuotaReached as exc:
                self.limit_notice(f"Outgoing email limit reached. {exc}", now, fields["trace_id"])
                return
            log(f"task {self.task_id} failed; emailed the owner")
        except Exception as e:  # noqa: BLE001 (the email must never break the bridge)
            log(f"task {self.task_id} failure email failed: {e!r}")

    def limit_notice(self, reason, now, trace_id):
        if not self.notices:
            return
        with LOCK:
            state = load(ALERTS)
            last = parse_ts(state.get("limit_notice"))
            if last and now - last < datetime.timedelta(days=1):
                return
            state["limit_notice"] = stamp(now)
            host_config.write_json(ALERTS, state, indent=1)
        email_limit_notice(self.notices, "⏳ Task emails paused", reason, "owner_notice.task_failure_email", trace_id,
                           source="bridge")

    def info(self):
        """The task's schedule info: `agent-tasks list` (also refreshes the registry), else the registry."""
        try:
            reg = remember(self.lister())
        except Exception as e:  # noqa: BLE001
            log(f"task {self.task_id}: agent-tasks list failed: {e!r}")
            reg = load(REGISTRY)
        return reg.get(self.task_id) or {}

    def email(self, fields):
        info = self.info()
        expr = info.get("schedule")
        tz_name = info.get("timezone") or self.tz_name
        tz = host_config.zone(tz_name)
        summary = self.task.get("summary") or info.get("summary") or ""
        if expr:
            schedule = f"{expr} ({task_schedule.describe(expr)}, {tz_name})"
            due = task_schedule.last_at_or_before(expr, self.queued or self.started, tz)
            end = info.get("until")
            end = (datetime.datetime.strptime(end, "%Y-%m-%d").replace(hour=23, minute=59, tzinfo=tz)
                   if end else None)
            nxt = task_schedule.next_after(expr, now_utc(), tz, end)
            next_run = shown(nxt, tz) if nxt else ("see `agent-tasks list`" if task_schedule.kind(expr) == "rate"
                                                   else "none")
        else:
            schedule, due, next_run = "unknown (no longer listed: one-time tasks are gone after they fire)", None, \
                "none listed"
        if due:
            scheduled_for = shown(due, self.tz)
        elif self.queued:
            scheduled_for = f"{shown(self.queued, self.tz)} (queued by the wake bot)"
        else:
            scheduled_for = "unknown"
        profile = self.task.get("profile_id") or "default"
        if self.fallback:
            fb, _, fb_trace = self.fallback
            target = self.fallback_profile or (fb_trace.get("execution") or {}).get("destination_id") or fb
            fallback = f"tried {target}: {fb_trace.get('outcome') or 'unknown'}"
        else:
            fallback = f"not tried ({self.fallback_note or 'no replay-safe refusal'})"
        chat = fields.get("chat")
        gone = []
        if chat:
            moved = chat["moved_to"]
            target = f"the new group ({moved})" if moved else "your private chat"
            gone.append(("Chat", f"{chat['id']} moved to {moved}" if moved else
                         f"{chat['id']} isn't reachable: {chat['reason']}"))
            if chat["complete"]:
                gone.append(("Delivered to", "your private chat instead"))
            elif chat["ids"]:
                rest = "unconfirmed" if chat["unconfirmed"] else "not sent"
                count = len(chat["ids"])
                parts = "1 part" if count == 1 else f"{count} parts"
                gone.append(("Delivery", f"{parts} confirmed in {target}. The rest was {rest}."))
            elif chat["unconfirmed"]:
                gone.append(("Delivery", f"Unconfirmed. Check {target}."))
            else:
                gone.append(("Delivered to", "nowhere"))
            if not moved:
                advice = f"/cancel {self.task_id} in Telegram, then create it again from another chat."
                if chat["complete"]:
                    advice += " Until then its results come to your private chat."
                gone.append(("What to do", advice))
        lines = [("Task", self.task_id), ("Summary", one_line(summary, 200) or "-"), ("Kind", self.kind),
                 ("Schedule", schedule), ("Scheduled for", scheduled_for), ("Started", shown(self.started, self.tz)),
                 ("Profile", profile), ("Fallback", fallback),
                 ("Reason", fields["reason"]), *gone, ("Next run", next_run),
                 ("Trace ID", fields.get("trace_id") or "none (the agent didn't start)"),
                 ("Host", f"{host_config.ra_name()} ({socket.gethostname()})")]
        body = "\n".join(f"{k}: {v}" for k, v in lines) + "\n"
        if chat and fields["reason"] == CHAT_GONE:
            title = f"{'⚠️' if chat['complete'] else '❌'} Task {self.task_id}: chat not reachable"
        else:
            title = f"❌ Task {self.task_id} failed"
        title += f": {one_line(summary, 80)}" if summary.strip() else ""
        return subject_line(host_config.ra_name(), title), body
