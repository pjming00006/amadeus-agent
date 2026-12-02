"""/jobs, /job <id> and agent-dev list/show: one card per dev job (docs/STYLE.md "Lists"). Job records are
lib/dev_jobs.py's; this module only renders them (local time, compact durations, full titles)."""

from datetime import datetime, timezone

import accounts  # same directory
import host_config  # same directory
from dev_job_recovery import continues_label  # same directory
from telegram_format import compact_duration, shorten  # same directory

MAX_ROUNDS = 3  # review rounds per job (dev_jobs.MAX_ROUNDS is this)

# One card per job: "<emoji> <created MM/DD HH:MM> · <id> · <state>", then the full title, then the PR.
# Running first, then queued (queue order), then finished newest first. Times local, durations compact.

JOB_EMOJI = {"running": "▶️", "queued": "⏳", "done": "✅", "failed": "❌", "cancelled": "🚫"}
VERDICT_WORDS = {"approve": "review approved", "changes": "findings left", "clean": "merges cleanly"}
RECENT_FINISHED = 5
DEFAULT_TZ = "America/Los_Angeles"


def job_account(job):
    return job.get("account") or accounts.DEFAULT


def parse_time(value):
    """A job timestamp ("...Z", UTC) -> aware datetime, or None when missing or malformed."""
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def local_tz_name():
    """The owner's time zone for CLI output (agent-dev list): the chat config's, else America/Los_Angeles."""
    try:
        return host_config.chat_config().get("timezone") or DEFAULT_TZ
    except Exception:  # noqa: BLE001  (no SSM access: still show local times in the default zone)
        return DEFAULT_TZ


def job_state(job, now, position=None):
    """"running 26m", "queued (#1 in line)", "done in 47m · review approved", "failed after 1h12m"..."""
    status = job.get("status") or "unknown"
    started, finished = parse_time(job.get("started")), parse_time(job.get("finished"))
    took = compact_duration((finished - started).total_seconds()) if started and finished else None
    if status == "running":
        ran = compact_duration((now - started).total_seconds()) if started else None
        state = f"running {ran}" if ran else "running"
        if job.get("round"):
            state += f" · review round {job['round']}/{MAX_ROUNDS}"
        return state
    if status == "queued":
        return f"queued (#{position} in line)" if position else "queued"
    if status in ("failed", "cancelled") and not started:
        return f"{status} (never started)"
    if status == "done":
        state = f"done in {took}" if took else "done"
        verdict = job.get("verdict")
        return f"{state} · {VERDICT_WORDS.get(verdict, verdict)}" if verdict else state
    if status in ("failed", "cancelled"):
        return f"{status} after {took}" if took else status
    return status


def job_emoji(job):
    if job.get("status") == "done" and job.get("verdict") not in (None, "approve", "clean"):
        return "⚠️"  # done, but with findings left or needing the owner
    return JOB_EMOJI.get(job.get("status"), "❓")


def job_title(job):
    """The job's full title (or its task's first line), cut only past TITLE_MAX at a word boundary."""
    return shorten(job.get("title") or (job.get("task") or "").strip().split("\n", 1)[0] or "(no title)")


def job_card(job, now=None, tz_name=None, position=None):
    now = now or datetime.now(timezone.utc)
    created = parse_time(job.get("created"))
    head = [job_emoji(job)]
    if created:
        head.append(f"{created.astimezone(host_config.zone(tz_name or DEFAULT_TZ)):%m/%d %H:%M} ·")
    line = " ".join(head) + f" {job.get('id', '?')} · {job_state(job, now, position)}"
    if job.get("sync") and job.get("status") == "queued":
        line += " · priority"  # runs before other queued jobs (dev_jobs.queue_order)
    agent, account = job.get("agent") or host_config.default_agent(), job_account(job)
    if agent != host_config.default_agent() or account != accounts.DEFAULT:  # the default isn't repeated
        line += f" · {accounts.label(agent, account)}"
    if job.get("continues"):
        line += f" · continues {continues_label(job['continues'])}"
    lines = [line, f"  {job_title(job)}"]
    if job.get("pr_url"):
        lines.append(f"  PR #{job['pr_number']} · {job['pr_url']}" if job.get("pr_number") else f"  {job['pr_url']}")
    elif job.get("compare_url"):
        lines.append(f"  {job['compare_url']}")
    return "\n".join(lines)


def describe(job, verbose=False, tz_name=None, now=None, log_path=None):
    """One job's card; verbose (/job <id>, agent-dev show): plus its details and the log's tail."""
    text = job_card(job, now, tz_name)
    if not verbose:
        return text
    created = parse_time(job.get("created"))
    if created:
        created = created.astimezone(host_config.zone(tz_name or DEFAULT_TZ))
    for label, value in (("Agent", accounts.label(job.get("agent") or "?", job_account(job))),
                         ("Repo", job.get("repo")), ("Branch", job.get("branch")),
                         ("Created", created and f"{created:%a %b} {created.day} {created:%H:%M %Z}"),
                         ("Error", job.get("error"))):
        if value:
            text += f"\n{label}: {value}"
    if log_path and log_path.exists():
        tail = log_path.read_text(errors="replace").strip().splitlines()[-15:]
        text += "\n\nLog:\n" + "\n".join(tail)
    return text
