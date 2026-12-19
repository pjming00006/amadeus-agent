"""/jobs, /job <id> and agent-dev list/show: one card per dev job (docs/STYLE.md "Lists"). Job records are
lib/devjobs/dev_jobs.py's; this module only renders them (local time, compact durations, full titles)."""

from datetime import datetime, timezone

from chat import chat_selection
import accounts  # same directory
import host_config  # same directory
from devjobs.dev_job_decision import choice_text, pending
from devjobs.dev_job_leases import WHOLE_REPO, lease_of, scope_of, short_lease
from devjobs.dev_job_recovery import continues_label
from chat.notice_format import Detailed, compact_duration, notice, shorten
from ra_common.text import one_line

MAX_ROUNDS = 3  # default, including jobs admitted before per-job budgets


def review_rounds(job):
    return 1 if job.get("review_only") else job.get("review_rounds", MAX_ROUNDS)

# One card per job: "<emoji> <times> · <id> · <state>", then the full title, then the PR. Times are local,
# "HH:MM" today and "MM/DD HH:MM" on other days (per timestamp): queued "15:20", running "14:44 → started 16:20",
# finished "14:44 → 16:12" (queued → ended). Running first, then queued (queue order), then finished, newest
# finish first. Durations compact: "waiting 1h22m" (queued), "running 21m", "ran 38m" (start to end).
# Parallel jobs (lib/devjobs/dev_job_leases.py): a running job's card shows its lease ("Lease: whole repo"), and
# "Paused: …" while it waits for another job; a queued job's card says why it waits ("Waits: lease overlap with
# m1lke7 in remote-agent", "Waits: memory (…)") and its declared scope when it has one.

JOB_EMOJI = {"running": "▶️", "queued": "⏳", "done": "✅", "failed": "❌", "cancelled": "🚫"}
VERDICT_WORDS = {"approve": "review approved", "changes": "findings left", "clean": "merges cleanly",
                 "accepted": "accepted with follow-ups"}  # accepted: lib/devjobs/dev_job_decision.py
RECENT_FINISHED = 5


def job_account(job):
    return job.get("account") or accounts.default()


def parse_time(value):
    """A job timestamp ("...Z", UTC) -> aware datetime, or None when missing or malformed."""
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def local_tz_name():
    """The owner's time zone for CLI output (agent-dev list): the chat config's, else host_config.DEFAULT_TZ."""
    return host_config.owner_tz_name()


def job_state(job, now, position=None, newer=None):
    """"running 26m · review 1/3", "queued (#1 in line) · waiting 1h22m", "ran 47m · review approved",
    "failed · ran 1h12m", "cancelled (never started)"..."""
    status = job.get("status") or "unknown"
    started, finished = parse_time(job.get("started")), parse_time(job.get("finished"))
    ran = compact_duration((finished - started).total_seconds()) if started and finished else None
    if status == "running":
        so_far = compact_duration((now - started).total_seconds()) if started else None
        word = "paused" if job.get("waiting") else "running"
        state = f"{word} {so_far}" if so_far else word
        if job.get("round"):
            state += f" · review {job['round']}/{review_rounds(job)}"
        return state
    if status == "queued":
        state = f"queued (#{position} in line)" if position else "queued"
        if job.get("sync") or job.get("continues"):
            state += " · priority"  # runs before other queued jobs (dev_jobs.queue_order)
        created = parse_time(job.get("created"))
        waited = compact_duration((now - created).total_seconds()) if created else None
        return f"{state} · waiting {waited}" if waited else state
    if status in ("failed", "cancelled") and not started:
        return f"{status} (never started)"
    if status == "done":
        state = f"ran {ran}" if ran else "done"
        verdict = job.get("verdict")
        if newer:
            return f"continued as {newer}"
        if (job.get("decision") or {}).get("state") == "accepting":
            return "acceptance in progress"
        if pending(job):
            d = job["decision"]
            if d["state"] == "timeout":
                return "needs decision · files released"
            since = parse_time(d.get("since"))
            minutes = max(0, int((now - since).total_seconds() // 60)) if since else 0
            return f"needs decision ({d['kind']}) · waiting {minutes // 60}h {minutes % 60}m"
        if verdict == "needs_decision" and (child := (job.get("decision") or {}).get("continuation_id")):
            return f"continued as {child}"
        return f"{state} · {VERDICT_WORDS.get(verdict, verdict)}" if verdict else state
    if status in ("failed", "cancelled"):
        return f"{status} · ran {ran}" if ran else status
    return status


def clock(when, now, zone):
    """A timestamp in the owner's zone: "16:12" on now's local day, else "12/01 23:50"."""
    when = when.astimezone(zone)
    return f"{when:%H:%M}" if when.date() == now.astimezone(zone).date() else f"{when:%m/%d %H:%M}"


def job_times(job, now, zone):
    """The card's time span: queued time, then "→ started <t>" (running) or "→ <end>" (finished); either side
    left out when its timestamp is missing (older records)."""
    created = parse_time(job.get("created"))
    status = job.get("status")
    if status == "running":
        started = parse_time(job.get("started"))
        later = started and f"started {clock(started, now, zone)}"
    elif status == "queued":
        later = None
    else:
        finished = parse_time(job.get("finished"))
        later = finished and clock(finished, now, zone)
    first = created and clock(created, now, zone)
    return " → ".join(t for t in (first, later) if t)


def job_emoji(job):
    if job.get("status") == "done" and job.get("verdict") not in (None, "approve", "clean", "accepted"):
        return "⚠️"  # done, but with findings left or needing the owner
    if job.get("status") == "running" and job.get("waiting"):
        return "⏸️"  # paused until another job ends (lib/devjobs/dev_job_leases.py)
    return JOB_EMOJI.get(job.get("status"), "❓")


def job_title(job):
    """The job's full title (or its task's first line), cut only past TITLE_MAX at a word boundary."""
    return shorten(job.get("title") or (job.get("task") or "").strip().split("\n", 1)[0] or "(no title)")


def followups_line(job):
    count = job.get("followups")
    return ("Follow-ups", count) if count else None


def profile_label(job):
    id_ = job.get("run_profile_id") or job.get("route_id")
    if not id_:
        id_ = chat_selection.legacy_id(job.get("agent") or host_config.default_agent(), job_account(job))
    return chat_selection.name(id_)


def job_update(job, title, lines, head, detail):
    """Keep the first line of long reasons in the summary and the full reason in details."""
    summary = []
    for line in lines:
        if isinstance(line, tuple) and line[0] == "Reason" and isinstance(line[1], str):
            reason = line[1]
            if len(reason) > 200 or "\n" in reason:
                line = ("Reason", shorten(reason.splitlines()[0]))
                detail = "\n".join(filter(None, (reason, detail)))
        summary.append(line)
    msg = notice(head or f"Job {job['id']} {title}", shorten(job.get("title")), *summary)
    return msg, detail


def job_card(job, now=None, tz_name=None, position=None, waits=None, held=False, newer=None):
    """One card; waits: why a queued job can't start yet (dev_jobs.startable)."""
    now = now or datetime.now(timezone.utc)
    times = job_times(job, now, host_config.zone(tz_name or host_config.DEFAULT_TZ))
    head = f"{job_emoji(job)} {times} ·" if times else job_emoji(job)
    line = f"{head} {job.get('id', '?')} · {job_state(job, now, position, newer)}"
    line += f" · {profile_label(job)}"
    if job.get("continues"):
        line += f" · continues {continues_label(job['continues'])}"
    if job.get("review_only"):
        line += " · review only"
    lines = [line, f"  {job_title(job)}"]
    if job.get("status") == "running":
        lines.append(f"  Lease: {short_lease(lease_of(job))}")
        if job.get("waiting"):
            lines.append(f"  Paused: waits for {job['waiting'].get('for')}: {job['waiting'].get('reason')}")
    elif job.get("status") == "queued":
        if WHOLE_REPO not in scope_of(job):
            lines.append(f"  Scope: {short_lease(scope_of(job))}")
        if waits:
            lines.append(f"  {waits}" if waits.startswith("Blocked: ") else f"  Waits: {waits}")
    if pending(job) and not newer:
        lines.append(f"  Choices: {choice_text(job['decision']['kind'])} (agent-dev decide {job['id']})")
    if held:
        lines.append(f"  Lease: held by PR #{job['pr_number']}")
    if job.get("pr_url"):
        lines.append(f"  PR #{job['pr_number']} · {job['pr_url']}" if job.get("pr_number") else f"  {job['pr_url']}")
    elif job.get("compare_url"):
        lines.append(f"  {job['compare_url']}")
    if followups := followups_line(job):
        lines.append(f"  {followups[0]}: {followups[1]}")
    return "\n".join(lines)


def describe(job, verbose=False, tz_name=None, now=None, log_path=None, *, waits=None, held=False,
             auto_release=None, newer=None):
    """One job's card; verbose (/job <id>, agent-dev show): plus its details and the log's tail. auto_release:
    the held lease's auto-release line (dev_job_gates.auto_release_line)."""
    text = job_card(job, now, tz_name, waits=waits, held=held, newer=newer)
    if not verbose:
        return text
    if auto_release:
        text += f"\n  {auto_release}"
    created = parse_time(job.get("created"))
    if created:
        created = created.astimezone(host_config.zone(tz_name or host_config.DEFAULT_TZ))
    pin = job.get("profile_id")
    route = (("Profile pin", chat_selection.name(pin) if pin else "Default"),
             ("Selected profile", profile_label(job)))
    details = []
    unread = job.get("unread_files") or []
    if unread:
        text += f"\nUnread files: {len(unread)}"
        details.append("Unread files: " + ", ".join(one_line(path, 256) for path in unread))
    for label, value in (*route,
                         ("Dev model", job.get("run_dev_model")), ("Review model", job.get("run_review_model")),
                         ("Repo", job.get("repo")), ("Branch", job.get("branch")),
                         ("Keep hold", "yes (decision holds still expire after 4 h)" if job.get("keep_hold") else None),
                         ("Mode", "review only (one review, no fixes or pushes)" if job.get("review_only") else None),
                         ("Created", created and f"{created:%a %b} {created.day} {created:%H:%M %Z}"),
                         ("Error", job.get("error"))):
        if value:
            if label in ("Repo", "Keep hold", "Mode", "Error"):
                text += f"\n{label}: {value}" if label != "Error" else f"\nError: {shorten(value)}"
                if label != "Error" or shorten(value) == value:
                    continue
            details.append(f"{label}: {value}")
    if log_path and log_path.exists():
        log = log_path.read_text(errors="replace").strip().splitlines()
        if log:
            # Older logs hold card delimiters; show them as data so the outer section stays unambiguous.
            boundary = Detailed.marker.strip()
            details += ["Log:" if len(log) <= 15 else "Log (last 15 lines):",
                        *(line.replace(boundary, "-- Details --") for line in log[-15:])]
    return Detailed.build(text, "\n".join(details))
