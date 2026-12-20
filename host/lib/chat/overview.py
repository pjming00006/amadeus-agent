"""The pinned overview: one message in the owner's PRIVATE chat with the bot, pinned silently and edited in place.

  📌 Overview

  Waiting for you → 3
  📧 Email · to hotel@example.com: Late check-in
  ⏰ Task t1a2b · Weekdays 09:00
  ⚠️ PR #76 · remote-agent · Activity log: one read-only…

  Dev jobs → 1 running · 2 queued
  ▶️ ab12cd · review 1/3 · 26m · Pinned overview message
  ⏳ cd34ef · Split the hotspot docs
  ⏳ ef56ab · Dependabot weekly

  Next 24 h → 1 task
  ⏰ 09:00 · t1a2b · Weekdays 09:00

  Updated 14:05

Labels are bold (HTML); times are the owner's local time; no tables (docs/STYLE.md). Each section caps its lines
(WAIT_SHOWN, QUEUED_SHOWN, DUE_SHOWN) and says "+N more".

Sources (read-only, metadata only: subjects and titles, never bodies or prompts; no sudo):
  approvals   the owner's activity log (ra_common/activity.py): a root tool's "proposed" event (email, drive,
              calendar, app, repo) that has no later closing event (approved, sent, done, discarded, expired,
              failed ...) and is younger than APPROVAL_TTL (every tool drops a request after 24 h). The host half
              is read from its files (root-written, readable by the agent); the Lambda's half (repo Create /
              Discard taps) is read for "repo" objects only, at most every REMOTE_EVERY s or after a push.
              Why not `sudo ra-* --list-pending`: their pending dirs are root 0700 under /srv/agent/secrets, and
              five sudo runs per refresh would each write audit lines and action events; the log already has
              every request and its outcome.
  tasks       `agent-tasks list` (lib/task_alerts.list_tasks: the Lambda, no wake): "pending" ones wait for
              Confirm; active ones firing in the next 24 h (lib/task_schedule.py). At most every TASKS_EVERY s, or
              after a task/follow-up event reached the bridge (chat_decisions pushes, poke()).
  PR cards    lib/devjobs/pr_sync.py's state file: each repo's live card while it's "open".
  dev jobs    lib/devjobs/dev_jobs.py's job files: running (id, phase, minutes, title), queued (count + next 3).

When (start(): only the running bridge; never a turn, never owner activity for lib/idle_stop.py, never wakes the
host: nothing is queued to the Lambda):
  - tick() on the bridge's main loop (after each SQS poll, so every <= 20 s) compares a cheap signature (the
    job files', pr-sync.json's and today's activity files' mtimes) and a dirty flag (poke(): chat_decisions
    after pushed or read events, /overview on): a change -> refresh; plus a safety refresh every SAFETY_EVERY s.
  - At most one refresh per DEBOUNCE s, on its own thread, one at a time. A refresh whose body (the text
    without the "Updated" line) is unchanged edits nothing, except the safety refresh (moves "Updated").
  - The message is sent with disable_notification and pinned with disable_notification=true; its id is kept in
    STATE. An edit Telegram answers "message to edit not found" (deleted) -> a new message, pinned. The safety
    refresh asks getChat: no pinned message at all (unpinned by hand) -> ours is pinned again (another pin the
    owner made is left alone).
  - /overview on|off (the Lambda records on/off in the activity log; the bridge checks the user): off unpins it,
    forgets it and stops updating; on (the default) sends a new one at the next tick. Bare /overview: status.
Failures never touch chat turns: everything is caught, logged and traced (tool "bridge", actions
overview.refresh, overview.on, overview.off; metadata only: counts, mode, reason codes).
"""

import json
import pathlib
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import host_config  # same directory
from chat import owner_notice
from chat.notice_format import md_escape, notice, shorten
from tracing import tracing

STATE = pathlib.Path.home() / ".local/state/remote-agent/overview.json"
DEBOUNCE = 20            # s between refreshes (and so edits)
SAFETY_EVERY = 600       # s: refresh anyway (the "Updated" line, tasks coming due, a missed change)
TASKS_EVERY = 600        # s between `agent-tasks list` calls without a task event
REMOTE_EVERY = 600       # s between reads of the Lambda's activity half (repo taps) without a push
APPROVAL_TTL = 24 * 3600  # every root tool drops a waiting request after 24 h
WAIT_SHOWN, QUEUED_SHOWN, DUE_SHOWN = 8, 3, 8
LINE_CHARS = 60
APPROVALS = {"email": ("📧", "Email"), "drive": ("📁", "Drive share"), "calendar": ("📅", "Calendar"),
             "app": ("🧾", "App request"), "repo": ("📦", "New repo")}
CLOSED = ("approved", "confirmed", "discarded", "cancelled", "expired", "sent", "done", "failed")
REMOTE_KEY = re.compile(r"events/\d{4}/\d{2}/\d{2}/\d{6}-repo-[^/]*\.json")  # activity.object_key(), repo only
log = host_config.log
_lock = threading.Lock()  # one refresh or toggle at a time: STATE and the message


# --- State -------------------------------------------------------------------------------------------------

def load():
    """{"on": bool (default True), "message_id": int|None, "body": the last body sent, "at": epoch}."""
    try:
        st = json.loads(STATE.read_text())
        if not isinstance(st, dict):
            raise ValueError
    except (OSError, ValueError):
        st = {}
    st["on"] = st.get("on") is not False
    return st


def save(st):
    host_config.write_json(STATE, st)


# --- Gathering ---------------------------------------------------------------------------------------------

def epoch(ts):
    return int(datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def pending_approvals(events, now):
    """Activity events (either half, any order) -> the requests still waiting for the owner's tap, oldest first:
    [{"source", "rid", "subject", "at"}]."""
    proposed, closed = {}, set()
    for ev in events:
        src, rid = ev.get("source"), ev.get("request_id")
        if src not in APPROVALS or not rid:
            continue
        if ev.get("outcome") == "proposed" and ev.get("actor") == "agent":
            proposed[(src, rid)] = {"source": src, "rid": rid, "subject": ev.get("subject") or "",
                                    "at": epoch(ev["ts"])}
        elif ev.get("outcome") in CLOSED:
            closed.add((src, rid))
    return sorted((p for k, p in proposed.items() if k not in closed and now - p["at"] < APPROVAL_TTL),
                  key=lambda p: p["at"])


def rootlib():
    import sys
    path = str(pathlib.Path(__file__).resolve().parent.parent.parent / "rootlib")
    if path not in sys.path:
        sys.path.append(path)
    from ra_common import activity
    return activity


def live_pr_cards(path=None):
    """pr_sync's live, open cards: [{"repo", "number", "title"}]. Read only (its locked_state writes back)."""
    if path is None:
        from devjobs import pr_sync
        path = pr_sync.STATE
    try:
        state = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return []
    cards, out = state.get("cards") or {}, []
    for repo, rs in sorted((state.get("repos") or {}).items()):
        card = cards.get((rs or {}).get("live") or "")
        if card and card.get("status") == "open" and card.get("prs"):
            pr = card["prs"][0]
            out.append({"repo": repo, "number": pr.get("number"), "title": pr.get("title") or ""})
    return out


def due_tasks(tasks, now, zone, hours=24):
    """Active tasks firing in [now, now + hours): [(when, task)], soonest first."""
    import task_schedule  # same directory
    out = []
    for t in tasks:
        if t.get("state") != "active" or not t.get("schedule"):
            continue
        task_zone = host_config.zone(t["timezone"]) if t.get("timezone") else zone
        try:
            times = task_schedule.firings(t["schedule"], now, now + timedelta(hours=hours), task_zone) or []
        except Exception:  # noqa: BLE001  (a schedule we can't read: not listed)
            times = []
        if t.get("until"):
            times = [w for w in times if w.astimezone(task_zone).strftime("%Y-%m-%d") <= t["until"]]
        out += [(w, t) for w in times]
    return sorted(out, key=lambda x: x[0])


def job_phase(job):
    if job.get("sync"):
        return "sync"
    if job.get("round"):
        from devjobs.dev_job_cards import review_rounds
        return f"review {job['round']}/{review_rounds(job)}"
    return "dev"


# --- Rendering ---------------------------------------------------------------------------------------------

def esc(text):
    """Literal text in the card's Markdown."""
    return md_escape(str(text or ""))


def same_body(saved, body, rendered):
    """The change check. Before the card text became Markdown, the saved "body" was the card as the chat platform
    drew it (Telegram HTML); rendered(body) gives that form, so the first refresh after the upgrade behaves (edits,
    traces) as it would have without the upgrade."""
    return saved == body or (isinstance(saved, str) and saved.startswith("📌 <b>") and saved == rendered(body))


def short(text, limit=LINE_CHARS):
    return shorten(" ".join(str(text or "").split()), limit)


def minutes(seconds):
    from chat.notice_format import compact_duration
    return compact_duration(max(0, seconds))


def clock(when, now, zone):
    when = when.astimezone(zone)
    return f"{when:%H:%M}" if when.date() == now.astimezone(zone).date() else f"{when:%a %H:%M}"


def section(label, value, lines, shown=None, total=None):
    out = [f"**{esc(label)}** → {esc(value)}"] + lines[:shown]
    extra = (total if total is not None else len(lines)) - (shown if shown is not None else len(lines))
    if shown is not None and extra > 0:
        out.append(esc(f"+{extra} more"))
    return out


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def render(data, now, zone):
    """data (gather()) -> (Markdown text, body). body is the text without the "Updated" line: the change check.
    Markdown: **bold** and esc()'d literal text only (the chat adapter draws it, e.g. telegram_format.card_html)."""
    waiting = []
    for a in data.get("approvals") or []:
        emoji, noun = APPROVALS[a["source"]]
        waiting.append(f"{emoji} {noun}" + (f" · {esc(short(a['subject']))}" if a.get("subject") else ""))
    for t in data.get("pending_tasks") or []:
        waiting.append(f"⏰ Task {esc(t.get('id'))} · {esc(short(t.get('summary')))}")
    for c in data.get("pr_cards") or []:
        waiting.append(f"⚠️ PR {esc('#')}{esc(c['number'])} · {esc(c['repo'].split('/')[-1])} · "
                       f"{esc(short(c['title'], 40))}")
    lines = ["📌 **Overview**", ""]
    lines += section("Waiting for you", len(waiting) or "nothing", waiting, WAIT_SHOWN)

    running, queued = data.get("running") or [], data.get("queued") or []
    from devjobs.dev_job_cards import parse_time
    jobs = []
    for j in running:
        started = parse_time(j.get("started"))
        took = f" · {minutes((now - started).total_seconds())}" if started else ""
        jobs.append(f"▶️ {esc(j.get('id'))} · {job_phase(j)}{took} · {esc(short(j.get('title'), 50))}")
    jobs_value = " · ".join(x for x in (running and f"{len(running)} running", queued and f"{len(queued)} queued")
                            if x) or "none"
    queued_lines = [f"⏳ {esc(j.get('id'))} · {esc(short(j.get('title'), 50))}" for j in queued]
    lines += [""] + section("Dev jobs", jobs_value, jobs)
    if queued_lines:
        lines += queued_lines[:QUEUED_SHOWN]
        if len(queued_lines) > QUEUED_SHOWN:
            lines.append(esc(f"+{len(queued_lines) - QUEUED_SHOWN} more queued"))

    due = data.get("due") or []
    if data.get("tasks_error"):
        lines += ["", "**Next 24 h** → tasks unavailable"]
    else:
        due_lines = [f"⏰ {clock(w, now, zone)} · {esc(t.get('id'))} · {esc(short(t.get('summary')))}"
                     for w, t in due]
        lines += [""] + section("Next 24 h", plural(len(due), "task") if due else "no tasks", due_lines, DUE_SHOWN)
    body = "\n".join(lines)
    text = f"{body}\n\nUpdated {now.astimezone(zone):%H:%M}"
    return text, body


# --- The controller ----------------------------------------------------------------------------------------

class Overview:
    """One per running bridge (start()). tick() runs on the main thread; refresh() on its own thread."""

    def __init__(self, bridge, tz_name=None, list_tasks=None, s3=None):
        self.bridge, self.tz_name = bridge, tz_name
        self.list_tasks, self.s3 = list_tasks, s3  # tests: stand-ins for agent-tasks list and S3
        self.dirty, self.tasks_stale, self.remote_stale = True, True, True
        self.sig, self.last_run, self.next_safety = None, None, 0.0
        self.tasks, self.tasks_at, self.tasks_error = [], 0.0, None
        self.remote, self.remote_at = [], 0.0
        self.thread = None

    @staticmethod
    def watched():
        """The files whose change means "refresh": job files, pr-sync.json, today's and yesterday's activity."""
        from devjobs import dev_jobs, pr_sync
        act = pathlib.Path(rootlib().ACTIVITY_DIR)
        today = datetime.now(timezone.utc).date()
        days = [act / f"{d:%Y-%m-%d}.jsonl" for d in (today - timedelta(days=1), today)]
        return [dev_jobs.JOBS_DIR, *sorted(dev_jobs.JOBS_DIR.glob("*.json")), pr_sync.STATE, *days]

    def signature(self):
        sig = []
        for p in self.watched():
            try:
                sig.append((p.name, p.stat().st_mtime_ns))
            except OSError:
                sig.append((p.name, None))
        return tuple(sig)

    # main thread ----

    def tick(self, mono=None):
        """Starts a refresh when something changed (or the safety refresh is due), at most every DEBOUNCE s."""
        mono = time.monotonic() if mono is None else mono
        if self.thread and self.thread.is_alive():
            return False
        if self.last_run is not None and mono - self.last_run < DEBOUNCE:
            return False
        try:
            sig = self.signature()
        except Exception as e:  # noqa: BLE001
            log(f"overview: {e!r}")
            sig = None
        safety = mono >= self.next_safety
        if not (self.dirty or safety or sig != self.sig):
            return False
        self.sig, self.dirty, self.last_run = sig, False, mono
        if safety:
            self.next_safety = mono + SAFETY_EVERY
        self.thread = threading.Thread(target=self.refresh, kwargs={"safety": safety}, daemon=True)
        self.thread.start()
        return True

    def poke(self, sources=()):
        """Something the overview shows may have changed (chat_decisions saw these activity sources)."""
        sources = set(sources)
        if sources & {"task", "followup"}:
            self.tasks_stale = True
        if "repo" in sources:
            self.remote_stale = True
        self.dirty = True

    # refresh thread ----

    def zone(self):
        return host_config.zone(self.tz_name or self.bridge.tb.timezone_name())

    def gather(self, now):
        """-> (data for render(), [source names that failed])."""
        failed, data = [], {}
        t = now.timestamp()
        events = []
        try:
            act = rootlib()
            problems = []
            events += act.read_local(now - timedelta(seconds=APPROVAL_TTL + 3600), problems=problems)
            events += self.remote_events(act, now, problems)
            if problems:
                failed.append("approvals")
                log(f"overview: activity log: {problems[0]}")
        except Exception as e:  # noqa: BLE001
            failed.append("approvals")
            log(f"overview: approvals: {e!r}")
        data["approvals"] = pending_approvals(events, t)
        try:
            data["pr_cards"] = live_pr_cards()
        except Exception as e:  # noqa: BLE001
            failed.append("pr_sync")
            log(f"overview: PR cards: {e!r}")
        try:
            from devjobs import dev_jobs
            jobs = dev_jobs.list_jobs()
            data["running"] = [j for j in jobs if j.get("status") == "running"]
            data["queued"] = dev_jobs.queue_order(jobs)
        except Exception as e:  # noqa: BLE001
            failed.append("jobs")
            log(f"overview: jobs: {e!r}")
        tasks = self.task_list(t)
        if self.tasks_error:
            failed.append("tasks")
            data["tasks_error"] = True
        data["pending_tasks"] = [x for x in tasks if x.get("state") == "pending"]
        data["due"] = due_tasks(tasks, now, self.zone())
        return data, failed

    def task_list(self, t):
        if self.tasks_stale or t - self.tasks_at >= TASKS_EVERY:
            self.tasks_stale = False
            try:
                if self.list_tasks is None:
                    import task_alerts  # same directory
                    self.tasks = task_alerts.list_tasks()
                else:
                    self.tasks = self.list_tasks()
                self.tasks_at, self.tasks_error = t, None
            except Exception as e:  # noqa: BLE001
                self.tasks_error = e.__class__.__name__
                log(f"overview: agent-tasks list: {e!r}")
        return self.tasks

    def remote_events(self, act, now, problems):
        bucket = getattr(self.bridge, "activity_bucket", None)
        if not bucket:
            return []
        t = now.timestamp()
        if self.remote_stale or t - self.remote_at >= REMOTE_EVERY:
            self.remote_stale = False
            remote_problems = []
            s3 = self.s3 or host_config.aws_client("s3")
            got = act.read_remote(s3, bucket, now - timedelta(seconds=APPROVAL_TTL + 3600), remote_problems,
                                  keep=lambda key: bool(REMOTE_KEY.fullmatch(key)))
            if remote_problems:
                problems.extend(remote_problems)
            else:
                self.remote, self.remote_at = got, t
        return self.remote

    def refresh(self, safety=False, now=None):
        """Gather, render, then edit (or create) the message. Never raises. -> mode (for tests)."""
        trace = tracing.new_trace_id()
        try:
            with host_config.turn_settings(), _lock:
                return self._refresh(safety, now or datetime.now(timezone.utc), trace)
        except Exception as e:  # noqa: BLE001
            log(f"overview: refresh failed: {e!r}")
            tracing.write_action("bridge", "overview.refresh", "error", "refresh_failed", trace)
            return "error"

    def _refresh(self, safety, now, trace):
        owner = self.bridge.owner
        st = load()
        if not owner or not st["on"]:
            return "off"
        data, failed = self.gather(now)
        text, body = render(data, now, self.zone())
        counts = {"waiting": len(data.get("approvals") or []) + len(data.get("pending_tasks") or [])
                  + len(data.get("pr_cards") or []), "running": len(data.get("running") or []),
                  "queued": len(data.get("queued") or []), "due": len(data.get("due") or [])}
        reason = "partial" if failed else None
        mid = st.get("message_id")
        changed = not mid or not same_body(st.get("body"), body, self.bridge.notices.render_card)
        if not changed and not safety:
            if reason:
                tracing.write_action("bridge", "overview.refresh", "error", reason, trace, mode="unchanged", **counts)
            return "unchanged"
        mode = "edit"
        pin_reason = None
        if mid:
            answer = self.bridge.notices.edit_card(owner_notice.Origin(owner), mid, text, markdown=True)
            if answer.missing:
                mid, mode = None, "recreate"
            elif not answer.ok:
                tracing.write_action("bridge", "overview.refresh", "error", "edit_failed", trace, mode=mode, **counts)
                return "error"
            elif safety:
                repinned, pin_reason = self.check_pinned(owner, mid)
                if repinned:
                    mode = "repin"
        if not mid:
            mode = "create" if mode == "edit" else mode
            if st.get("sending"):
                tracing.write_action("bridge", "overview.refresh", "error", "send_unconfirmed", trace, mode=mode)
                return "error"
            mid, pin_reason = self.create(owner, text, st)
            if not mid:
                tracing.write_action("bridge", "overview.refresh", "error", "send_failed", trace, mode=mode, **counts)
                return "error"
        st.update(message_id=mid, body=body, at=int(now.timestamp()))
        save(st)
        reason = pin_reason or reason
        if changed or mode != "edit" or reason:
            tracing.write_action("bridge", "overview.refresh", "error" if reason else "ok", reason, trace,
                                 mode=mode, **counts)
        return mode

    def create(self, owner, text, st):
        """Send and pin silently. Return the message ID and any pin failure code."""
        st.update(sending=True, message_id=None)
        save(st)
        answer = self.bridge.notices.send_card(owner_notice.Origin(owner), text, markdown=True)
        mid = int(answer.message.message_id) if answer.message else None
        if mid or answer.definitively_refused:
            st.pop("sending")
            st["message_id"] = mid
            save(st)
        if mid:
            pinned = self.bridge.groups.pin(owner, mid)
            if not pinned.ok:
                log(f"overview: couldn't pin it: {pinned.description}")
                return mid, "pin_failed"
        return mid, None

    def check_pinned(self, owner, mid):
        """Restore a missing pin. Return whether it was restored and any failure code."""
        chat = self.bridge.groups.chat_info(owner)
        info = chat.info
        if info is None:
            return False, "pin_check_failed"
        if info.has_pin:
            return False, None
        if not self.bridge.groups.pin(owner, mid).ok:
            return False, "pin_failed"
        return True, None

    # /overview ----

    def command(self, text):
        """/overview [on|off] from the owner (Bridge.command checked the user) -> the reply."""
        words = text.split()[1:]
        word = words[0].lower() if words else ""
        trace = tracing.new_trace_id()
        with _lock:
            st = load()
            if not word or (word == "on" and st.get("sending")):
                if st.get("sending"):
                    return notice("⚠️ Overview delivery unconfirmed",
                                  "Check your private chat. Use /overview off then /overview on to create a new one.")
                return notice("📌 Overview", ("Status", "on" if st["on"] else "off"),
                              "A pinned message in your private chat with what waits for you, dev jobs and tasks due.",
                              "/overview on or /overview off switches it.")
            if word == "on":
                was = st["on"]
                st["on"] = True
                save(st)
                self.dirty = self.tasks_stale = self.remote_stale = True
                self.last_run = None
                tracing.write_action("bridge", "overview.on", "ok", "already_on" if was else None, trace)
                return notice("✅ Overview on", "Pinned in your private chat; it updates without notifying you.",
                              "/overview off unpins it.")
            if word == "off":
                mid, owner = st.get("message_id"), self.bridge.owner
                unpinned = None
                if mid and owner:
                    unpinned = self.bridge.groups.unpin(owner, mid).ok
                save({"on": False})
                tracing.write_action("bridge", "overview.off", "ok", "unpin_failed" if unpinned is False else None,
                                     trace)
                return notice("✅ Overview off", "Unpinned; it no longer updates." if unpinned is not False else
                              "It no longer updates; unpin it by hand if it's still pinned.",
                              "/overview on brings it back.")
        tracing.write_action("bridge", "overview.set", "refused", "bad_option", trace)
        return notice("❓ Unknown /overview option", "Use /overview, /overview on or /overview off.")


# --- The bridge's hooks ------------------------------------------------------------------------------------

def start(bridge):
    """telegram_bridge.main: the overview of this bridge (off for bridges that never call this, e.g. tests)."""
    bridge.overview = Overview(bridge)
    return bridge.overview


def of(bridge):
    return bridge.__dict__.get("overview") if bridge is not None else None


def tick(bridge):
    """Bridge.run, after each SQS poll. Never raises."""
    ov = of(bridge)
    if ov is None or not getattr(bridge, "owner", None):
        return
    try:
        ov.tick()
    except Exception as e:  # noqa: BLE001
        log(f"overview: {e!r}")


def poke(bridge, events=()):
    """chat_decisions: activity events reached the bridge (pushed or read). Never raises."""
    ov = of(bridge)
    if ov is not None:
        try:
            ov.poke({ev.get("source") for ev in events if isinstance(ev, dict)})
        except Exception as e:  # noqa: BLE001
            log(f"overview: {e!r}")
