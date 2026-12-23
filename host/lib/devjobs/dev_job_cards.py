"""/jobs, /job <id> and agent-dev list/show: one card per dev job (docs/STYLE.md "Lists"). Job records are
lib/devjobs/dev_jobs.py's; this module only renders them (local time, compact durations, full titles)."""

from datetime import datetime, timezone

from chat import chat_selection
import accounts  # same directory
import host_config  # same directory
from ra_common.user_settings import MAX_DEV_ROUNDS, REGISTRY
from devjobs.dev_job_leases import WHOLE_REPO, lease_of, scope_of, short_lease, takes_lease
from devjobs.dev_job_recovery import continues_label
from chat.notice_format import Detailed, compact_duration, notice, shorten
from ra_common.text import one_line
from ra_common import signed

MAX_ROUNDS = REGISTRY["dev_review_rounds"].default  # jobs admitted before per-job budgets


def default_rounds():
    return max(1, min(MAX_DEV_ROUNDS, host_config.operational_limit("dev_review_rounds", MAX_ROUNDS)))


def review_rounds(job):
    if job.get("review_only"):
        return 1
    return min(MAX_DEV_ROUNDS, job.get("review_rounds", job.get("max_rounds", MAX_ROUNDS)))


def remaining(job):
    return max(0, review_rounds(job) - job.get("completed_rounds", 0))


# One card per job: "<emoji> <times> · <id> · <state>", then the full title, then the PR. Times are local,
# "HH:MM" today and "MM/DD HH:MM" on other days (per timestamp): queued "15:20", running "14:44 → started 16:20",
# finished "14:44 → 16:12" (queued → ended). Running first, then queued (queue order), then finished, newest
# finish first. Durations compact: "waiting 1h22m" (queued), "running 21m", "ran 38m" (start to end).
# Parallel jobs (lib/devjobs/dev_job_leases.py): a running job's card shows its lease ("Lease: whole repo"), and
# "Paused: …" while it waits for another job; a queued job's card says why it waits ("Waits: lease overlap with
# m1lke7 in remote-agent", "Waits: memory (…)") and its declared scope when it has one.

JOB_EMOJI = {"running": "▶️", "queued": "⏳", "done": "✅", "failed": "❌", "cancelled": "🚫"}
UNVERIFIED = "needs attention · outcome not verified"
UNVERIFIED_CHECK = "Check: the saved worktree, the PR and its reviews before a continuation"
VERDICT_WORDS = {"approve": "review approved", "changes": "findings left", "clean": "merges cleanly",
                 "accepted": "accepted with follow-ups", "needs attention": "needs attention",
                 "failed": "failed", "pr wait": "waiting for a PR"}
STEPS = {"dev": ("development", "developer"), "fix": ("fix", "developer"),
         "review": ("review", "reviewer"), "merge_review": ("merge review", "reviewer"),
         "review_only": ("review only", "reviewer"), "sync": ("sync", "worker"),
         "continue": ("checking the PR", "worker"), "resume": ("resuming", "worker"),
         "final_check": ("final merge check", "worker"), "finish": ("finishing", "worker")}
STAGES = {"starting": "starting", "push_pending": "checking push", "edit_pending": "updating PR",
          "pushed": "changes published", "publication_pending": "publishing review",
          "published": "checking review", "stale": "head changed", "settled": "finishing"}


def result_words(event):
    """Use only the codes and commits recorded with this event."""
    if event.get("phase") == "unpublished":
        return "review unpublished"
    if event.get("phase") == "stopped":
        return "stopped with findings"
    if event.get("phase") == "exhausted":
        return "round limit reached"
    verdict = str(event.get("outcome") or "").replace("_", " ")
    if verdict == "approve" and event.get("reviewed_head") and event.get("head") != event["reviewed_head"]:
        return "earlier review approved"
    return VERDICT_WORDS.get(verdict, event.get("word", "job ended"))


def short_head(head):
    return head[:7] if isinstance(head, str) and signed.GIT_OID(head) else "unknown"


def job_head(job):
    saved = job.get("loop_state") or {}
    steps = job.get("step_reports") or []
    if job.get("facts_unverified"):
        return None
    state = saved.get("state") or {}
    # The worker may have confirmed a push without advancing the controller.
    published = steps[-1].get("head") if steps else None
    if job.get("finished_head"):
        return job["finished_head"]
    if published and (saved.get("stage") in ("push_pending", "pushed")
                      or (job.get("verdict") == "needs attention" and state.get("head") == job.get("review_commit"))):
        return published
    return (state.get("head") or published or job.get("review_commit")
            or job.get("initial_head") or job.get("expected_head"))


def finish_fields(job):
    """Snapshot the outcome once, before any later PR change or Feed delivery."""
    phase = "ended"
    if job.get("status") == "done":
        if job.get("verdict") == "changes" and not job.get("review_only") and not job.get("sync"):
            if job.get("stop_after_round"):
                phase = "stopped"
            elif job.get("round") == review_rounds(job):
                phase = "exhausted"
        if job.get("review_published") is False and job.get("verdict") == "approve":
            phase = "unpublished"
    fields = {"phase": phase}
    for name, value in (("head", job_head(job)), ("reviewed_head", job.get("review_commit"))):
        if isinstance(value, str) and signed.GIT_OID(value):
            fields[name] = value
    return fields


def last_review(job):
    reports = job.get("review_reports") or []
    state = (job.get("loop_state") or {}).get("state") or {}
    report = reports[-1] if reports else {}
    verdict = report.get("verdict") or state.get("verdict") or job.get("verdict")
    head = report.get("head") or state.get("reviewed_head") or job.get("review_commit")
    if verdict in ("approve", "changes", "needs attention") and (head or verdict != "needs attention"):
        return VERDICT_WORDS[verdict], head, report.get("unpublished") or job.get("review_published") is False
    return None


def round_label(job):
    limit = 1 if job.get("sync") else review_rounds(job)
    rnd = job.get("round") or job.get("completed_rounds", 0)
    if job["status"] == "running":
        step = (job.get("loop_state") or {}).get("step") or {}
        if step.get("action") in ("dev", "fix", "review", "review_only", "sync"):
            rnd = max(rnd, job.get("completed_rounds", 0) + 1)
    return f"{min(limit, rnd)}/{limit}"


def pending_control(job):
    if job.get("stopping") == "now":
        return "Immediate stop requested"
    if job.get("stopping"):
        return "Stopping after this step"
    if job.get("stop_after_round"):
        return "Stop requested after this round"
    if job.get("requested_rounds"):
        return f"Rounds requested: {job['requested_rounds']} at the next step"
    return None


def progress(job):
    """A saved step says what the worker is doing, never that a future step succeeded."""
    status = job["status"]
    if status == "queued":
        return "queued", "worker"
    if status == "running":
        if job.get("finishing"):
            return "finishing", "worker"
        if wait := job.get("waiting"):
            holder = str(wait.get("for") or "")
            return "paused", f"waiting for job {holder}" if signed.JOB_ID(holder) else "waiting for files"
        saved = job.get("loop_state") or {}
        if stage := STAGES.get(saved.get("stage")):
            return stage, "worker"
        return STEPS.get((saved.get("step") or {}).get("action"), ("running", "worker"))
    verdict = job.get("verdict")
    if job.get("facts_unverified") or verdict == "needs attention":
        return (UNVERIFIED if job.get("facts_unverified") else "needs attention",
                "owner checks the worktree, PR and reviews")
    if status == "failed":
        return "failed", "owner checks the failure before retrying"
    if status == "cancelled":
        return "cancelled", "no further steps"
    if job.get("continuation_id"):
        return "waiting for a PR", "worker after merge"
    if verdict == "changes":
        stage = result_words(dict(finish_fields(job), outcome=verdict))
        return stage, "author fixes findings" if job.get("review_only") else "owner reviews findings"
    if verdict == "approve":
        if job.get("review_published") is False:
            return "review unpublished", "owner checks the review"
        if not job.get("pr_number"):
            return "review complete", "owner checks the branch"
        return result_words(dict(finish_fields(job), outcome=verdict)), "owner checks the head before merge"
    return VERDICT_WORDS.get(verdict, "done"), "owner checks the result"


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


def stopped_round(job):
    if job.get("status") == "done" and job.get("stop_after_round") and job.get("verdict") in ("approve", "changes"):
        return job.get("completed_rounds")
    return None


def job_state(job, now, position=None):
    """"running 26m · review 1/3", "queued (#1 in line) · waiting 1h22m", "ran 47m · review approved",
    "failed · ran 1h12m", "cancelled (never started)"..."""
    status = job.get("status") or "unknown"
    started, finished = parse_time(job.get("started")), parse_time(job.get("finished"))
    ran = compact_duration((finished - started).total_seconds()) if started and finished else None
    if status == "running":
        so_far = compact_duration((now - started).total_seconds()) if started else None
        word = "paused" if job.get("waiting") else "running"
        state = f"{word} {so_far}" if so_far else word
        if job.get("loop_state"):
            stage, actor = progress(job)
            return f"{state} · {stage} {round_label(job)} · {actor}"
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
    if job.get("facts_unverified"):
        # Root rejected the saved outcome: never show it, whatever the record claims.
        return f"ran {ran} · {UNVERIFIED}" if ran else UNVERIFIED
    if status in ("failed", "cancelled") and not started:
        return f"{status} (never started)"
    if status == "done":
        state = f"ran {ran}" if ran else "done"
        if rnd := stopped_round(job):
            state += f" · stopped after round {rnd}"
        verdict = job.get("verdict")
        if job.get("loop_state") and verdict in ("approve", "changes") and not stopped_round(job):
            return f"{state} · {progress(job)[0]}"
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
    if job.get("facts_unverified"):
        return "⚠️"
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
    if rnd := stopped_round(job):
        summary.append(f"Stopped after round {rnd} as requested.")
    for line in lines:
        if isinstance(line, tuple) and line[0] == "Reason" and isinstance(line[1], str):
            reason = line[1]
            if len(reason) > 200 or "\n" in reason:
                line = ("Reason", shorten(reason.splitlines()[0]))
                detail = "\n".join(filter(None, (reason, detail)))
        summary.append(line)
    msg = notice(head or f"Job {job['id']} {title}", shorten(job.get("title")), *summary)
    return msg, detail


def job_card(job, now=None, tz_name=None, position=None, waits=None, held=False):
    """One card; waits: why a queued job can't start yet (dev_jobs.startable)."""
    now = now or datetime.now(timezone.utc)
    times = job_times(job, now, host_config.zone(tz_name or host_config.DEFAULT_TZ))
    head = f"{job_emoji(job)} {times} ·" if times else job_emoji(job)
    line = f"{head} {job.get('id', '?')} · {job_state(job, now, position)}"
    line += f" · {profile_label(job)}"
    if job.get("continues"):
        line += f" · continues {continues_label(job['continues'])}"
    if job.get("review_only"):
        line += " · review only"
    lines = [line, f"  {job_title(job)}"]
    if job.get("status") == "running":
        if takes_lease(job):
            lines.append(f"  Lease: {short_lease(lease_of(job))}")
        if job.get("waiting"):
            lines.append(f"  Paused: waits for {job['waiting'].get('for')}: {job['waiting'].get('reason')}")
    elif job.get("status") == "queued":
        if WHOLE_REPO not in scope_of(job):
            lines.append(f"  Scope: {short_lease(scope_of(job))}")
        if waits:
            lines.append(f"  {waits}" if waits.startswith("Blocked: ") else f"  Waits: {waits}")
    if job.get("finishing") and job.get("status") == "running":
        lines.append("  Finishing")
    elif job.get("status") in ("queued", "running"):
        if pending := pending_control(job):
            lines.append(f"  {pending}")
        elif not job.get("sync") and (job.get("max_rounds") or job.get("review_rounds")):
            lines.append(f"  Rounds left: {remaining(job)}")
    if job.get("loop_id"):
        lines.append(f"  Loop: {job['loop_id']}")
        if job.get("status") in ("done", "failed", "cancelled"):
            lines.append(f"  Next: {progress(job)[1]}")
    if job.get("facts_unverified"):
        lines.append(f"  {UNVERIFIED_CHECK}")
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
             auto_release=None):
    """One job's card; verbose (/job <id>, agent-dev show): plus its details and the log's tail. auto_release:
    the held lease's auto-release line (dev_job_gates.auto_release_line)."""
    text = job_card(job, now, tz_name, waits=waits, held=held)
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
    if claimed := job.get("unverified_outcome"):
        # Evidence for the inspection only, kept out of the card's state line.
        details.append("Unverified saved outcome: " + ", ".join(
            f"{k} {one_line(str(v), 200)}" for k, v in claimed.items() if k in ("status", "verdict", "finished")))
    unread = job.get("unread_files") or []
    if unread:
        text += f"\nUnread files: {len(unread)}"
        details.append("Unread files: " + ", ".join(one_line(path, 256) for path in unread))
    for label, value in (*route,
                         ("Dev model", job.get("run_dev_model")), ("Review model", job.get("run_review_model")),
                         ("Repo", job.get("repo")), ("Branch", job.get("branch")),
                         ("Timeout", f"{job['timeout_minutes']} min" if job.get("timeout_minutes") else None),
                         ("Keep hold", "yes" if job.get("keep_hold") else None),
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
