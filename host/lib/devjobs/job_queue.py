"""Root-signed dev jobs: the queue is the agent user's own directory, so the runner runs only jobs root signed.

The queue serializes worker claims with cancellation and records job lifecycle actions on the job trace.

queue_job(job): every new job record (dev_job_recovery.new_job) goes into the queue through here: agent-dev start,
the bridge's Retry tap (job_failures.py) and Sync tap (pr_sync.py). Root signs it first (`sudo ra-turn sign job`,
refused in a read-only turn: a failed job's investigation can't queue another). The job gets its trace id here
(job["trace_id"], every later event of the job uses it) and the queuing turn's (job["origin_trace_id"], RA_TRACE_ID
or the tap's own), both signed with the rest; root's turn.sign_job event carries the queuing trace.

Activity (note_activity): a job's queued (after the save, under the claim lock), done and failed (cancelled jobs
aren't) go to the owner's activity log through root (`sudo ra-turn note job`, ra_common/loop_events.py), the one
record the Feed reads; root writes its start itself (`check job`) and the owner's stop (`control job`). Best
effort: a missing line is logged and traced (dev_job.activity) and never stops the job.

root_checked(job, tg, default_chat): dev_jobs.main() before it runs a queued job: root checks the stamp
(`sudo ra-turn check job`: only from remote-agent-jobs.service, the record unchanged except "status", once per
job id). A job that fails it (written straight into the queue, edited, or a finished one set back to queued) is
marked failed and not run: one dev_job.root_check action event in the job's trace (root's own turn.check_job event
and, for a refusal, its activity entry "job run refused" are written by ra-turn). ra_common/signed.py,
docs/ARCHITECTURE.md "Read-only turns".
"""

import fcntl
import time
from contextlib import ExitStack, contextmanager, nullcontext

from ra_common.user_settings import MAX_DEV_ROUNDS, REGISTRY
from devjobs import loop_controller
from chat import dev_chat
from chat.notice_format import notice
import host_config
from tracing import tracing, turn_record


def _dj():
    from devjobs import dev_jobs  # lazily: dev_jobs imports this module
    return dev_jobs


@contextmanager
def job_claim_lock():
    """Serialize worker claims, queue cancellation and PR gate changes across processes."""
    directory = _dj().JOBS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".claim.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def job_action(job, action, outcome, reason=None, **meta):
    """Write metadata about a job using its trace. Requests without a job use the caller's trace."""
    job_id = job.get("id")
    if isinstance(job_id, str) and _dj().ID_RE.fullmatch(job_id):
        meta["job_id"] = job_id
    trace_id = tracing.valid_trace_id(job.get("trace_id")) or tracing.current_trace_id() or tracing.new_trace_id()
    tracing.write_action("dev_job", f"dev_job.{action}", outcome, reason, trace_id, **meta)


def note_activity(job, event):
    """Have root record the job's queued / done / failed in the activity log (ra_common/loop_events.py: the one
    record the Feed reads). Best effort: a problem is logged and traced (dev_job.activity), never stops the job."""
    from devjobs import dev_job_cards as cards, loop_content
    from ra_common import loop_events
    try:
        meta = {}
        if event != "queued":
            summary, pr = loop_content.summary(job), job.get("pr_number")
            meta = {"pr": loop_events.pr_number(pr), "round": summary["round"], "findings": summary["findings"],
                    "verdict": loop_events.verdict_code("failed" if event == "failed" else job.get("verdict"))}
            if job.get("loop_state") or job.get("review_rounds"):
                meta.update(cards.finish_fields(job))
        _, problem, refused = turn_record.note_job(job["id"], event, trace_id=job.get("trace_id"), **meta)
    except Exception as exc:  # noqa: BLE001 (the log never decides what a job does)
        problem, refused = type(exc).__name__, False
    if problem:
        host_config.log(f"job {job.get('id')}: no activity line for {event} ({problem})")
        job_action(job, "activity", "refused" if refused else "error",
                   "root_refused" if refused else "root_unavailable", event=event)
        return False
    job_action(job, "activity", "ok", event=event)
    return True


def ensure_job_trace(job):
    if not tracing.valid_trace_id(job.get("trace_id")):
        job["trace_id"] = tracing.new_trace_id()


def finish_job(job, status, outcome, reason=None, *, locked=False, loop_run=False, **updates):
    from devjobs import dev_job_gates as gates
    from devjobs import loop_recovery, pr_subscriptions
    ensure_job_trace(job)
    dj = _dj()
    settled = loop_run and status == "done" and job.get("settled_at") and updates.get("verdict") == job.get("verdict")
    job.update(status=status, finished=job["settled_at"] if settled else dj.now_iso(), **updates)
    pr_subscriptions.capture_head(job)
    key = gates.pr_key(job)
    changes_lease = key and gates.holds_files(job)
    with job_claim_lock() if changes_lease and not locked else nullcontext():
        state = {}
        if changes_lease:
            job["lease_decided_at"] = time.time_ns()
            state = gates.load()
        if loop_run:
            job["facts_pending"] = True
            if not settled:
                # Failures, stops and handoffs can bypass the settled review boundary.
                loop_recovery.attest(job, "prepare")
        dj.save_job(job)
        # Root can retire the last permission only after the terminal reports are durable.
        if loop_run:
            closed = loop_recovery.attest(job, "close")
        job_action(job, "state", outcome, reason, status=status)
        if changes_lease and gates.pr_status(state, key) not in ("closed", "merged"):
            job_action(job, "lease", "ok", "hold", pr=key[1], globs=len(dj.leases.lease_of(job)))
    if loop_run:
        loop_recovery.terminal_facts(job, closed=closed)
    elif status in ("done", "failed"):
        note_activity(job, status)
    pr_subscriptions.job_ended(job)  # a subscribed PR's event (never raises)


def _elapsed_ms(job, start, end):
    from devjobs.dev_job_cards import parse_time

    started = parse_time(job.get(start))
    finished = parse_time(job.get(end))
    if started is None or finished is None or finished < started:
        return None
    return int((finished - started).total_seconds() * 1000)


def trace_job_timing(job):
    """Record queue and run durations for a job that reached a terminal state in the runner."""
    status = job.get("status")
    if status in ("done", "failed", "cancelled"):
        job_action(job, "timing", "error" if status == "failed" else "ok", status=status,
                   queue_ms=_elapsed_ms(job, "created", "started"),
                   duration_ms=_elapsed_ms(job, "started", "finished"))


def trace_cancel_refusal(job_id):
    """Record the read-only CLI policy decision without entering the cancellation path."""
    try:
        job = _dj().load_job(job_id)
    except (OSError, ValueError):
        job = {}
    if not isinstance(job, dict) or job.get("id") != job_id:
        job = {"id": job_id}
    job_action(job, "cancel", "refused", "read_only")


def request_cancel(job_id, *, on_outcome=None):
    dj = _dj()
    with ExitStack() as stack:
        try:
            stack.enter_context(job_claim_lock())
            job = dj.load_job(job_id)
            if not isinstance(job, dict) or job.get("id") != job_id:
                raise ValueError("invalid job record")
        except (OSError, ValueError) as e:
            if not dj.ID_RE.fullmatch(job_id or ""):
                job_action({}, "cancel", "refused", "invalid_id")
            elif isinstance(e, FileNotFoundError):
                job_action({"id": job_id}, "cancel", "refused", "not_found")
            else:
                job_action({"id": job_id}, "cancel", "error", "job_read_failed")
            raise
        reply, outcome, reason = _cancel_job(job)
    if on_outcome:
        on_outcome(outcome, reason)
    return reply


def _cancel_job(job, *, authorized=False, timing="stop"):
    job_id = job["id"]
    if job.get("finishing") and job["status"] == "running":
        job_action(job, "cancel", "refused", "finishing")
        return f"Job {job_id} is finishing. Check /jobs for the result.", "noop", "finishing"
    if job["status"] in ("done", "failed", "cancelled"):
        job_action(job, "cancel", "refused", "already_finished")
        return f"ℹ️ Job {job_id} already {job['status']}", "noop", "already_finished"
    if not authorized:
        _, problem, refused = turn_record.control_job(job, "stop", trace_id=tracing.current_trace_id())
        if problem:
            outcome, reason = ("refused", "root_refused") if refused else ("error", "root_unavailable")
            job_action(job, "cancel", outcome, reason)
            return f"Could not stop job {job_id}. {problem}", outcome, reason
    queued = job["status"] == "queued"
    try:
        host_config.write_json(_dj().JOBS_DIR / f"{job_id}.cancel", timing, unique_temp=True)
        if queued:
            finish_job(job, "cancelled", "ok", "cancelled", locked=True)
    except OSError:
        job_action(job, "cancel", "error", "cancel_write_failed")
        raise
    job_action(job, "cancel", "ok", **({"timing": timing} if timing != "stop" else {}))
    if queued:
        return f"🚫 Job {job_id} cancelled\nIt hadn't started.", "ok", "cancelled"
    if timing == "now":
        return f"Job {job_id} received a request to stop now.", "ok", "stop_requested"
    return f"🚫 Job {job_id} stopping\nIt stops after the current step.", "ok", "stop_requested"


def request_control(job_id, rounds):
    """CLI only. The bridge's /stopjob already authenticates the owner."""
    dj = _dj()
    job = {"id": job_id}
    stopping = rounds in ("stop", "now", "after-round")
    action = "cancel" if stopping else "rounds"
    try:
        with job_claim_lock():
            job = dj.load_job(job_id)
            if (job.get("id") != job_id or job.get("status") not in ("queued", "running")
                    or job.get("finishing")):
                raise ValueError("the job has finished or is stopping. Check agent-dev status again.")
            if job.get("repo"):
                from devjobs import loop_status
                selected = loop_status.resolve(dj.list_jobs(), job_id, write=True)
                if (not selected.active or selected.job.get("finishing")
                        or any(job.get(k) != selected.job.get(k) for k in ("trace_id", "repo", "status"))):
                    raise ValueError(loop_status.STALE)
            if not job.get("trace_id"):
                raise ValueError("missing job trace")
            _, problem, refused = turn_record.control_job(job, rounds, trace_id=tracing.current_trace_id())
            if problem:
                job_action(job, action, "refused" if refused else "error", "root_refused" if refused else "root_unavailable")
                return None, problem
            if stopping and (rounds != "after-round" or job["status"] == "queued"):
                return _cancel_job(job, authorized=True, timing=rounds)[0], None
            # The file is for status only. The worker always polls root.
            host_config.write_json(dj.JOBS_DIR / f"{job_id}.rounds", rounds, unique_temp=True)
    except (ValueError, OSError) as error:
        job_action(job, action, "refused" if isinstance(error, (ValueError, FileNotFoundError)) else "error",
                   "invalid_job" if isinstance(error, ValueError) else "job_io")
        raise
    if rounds == "after-round":
        job_action(job, action, "ok", "requested", timing=rounds)
        return f"Job {job_id} received a request to stop after this round.", None
    job_action(job, action, "ok", "requested", rounds=rounds)
    return (f"Job {job_id} will have up to {rounds} round{'s' if rounds != 1 else ''} left at the next step"
            f" ({MAX_DEV_ROUNDS} total at most)."), None


def immediate_stop(job):
    """Peek while a process is live. Never signal on an unverified request or consume a step control."""
    answer, problem, refused = turn_record.control_job(job, take=True, now_only=True, trace_id=job.get("trace_id"))
    if problem:
        job_action(job, "cancel", "refused" if refused else "error", "root_refused" if refused else "root_unavailable")
        return False
    return answer.get("rounds") == "now"


def apply_control(job, *, locked=False, stop_only=False, now_only=False):
    """Poll root at every boundary. Local status files never authorize or suppress a change."""
    dj = _dj()
    with nullcontext() if locked else job_claim_lock():
        answer, problem, refused = turn_record.control_job(job, take=True, stop_only=stop_only, now_only=now_only,
                                                            trace_id=job.get("trace_id"))
        if problem:
            job_action(job, "rounds", "refused" if refused else "error", "root_refused" if refused else "root_unavailable")
            raise dj.JobError("Could not verify job controls.")
        request = answer["rounds"]
        try:
            action, value = loop_controller.control(job, request, stop_only=stop_only or now_only)
        except ValueError as error:
            job_action(job, "rounds", "refused", "invalid_control")
            raise dj.JobError(str(error)) from error
        if action == "cancel":
            raise dj.Cancelled()
        if not (stop_only or now_only):
            (dj.JOBS_DIR / f"{job['id']}.rounds").unlink(missing_ok=True)
        if action is None:
            return
        job[action] = value
        job["owner_control"] = True  # the owner stopped it or changed its rounds: no loop.extend offer
        dj.save_job(job)
        if action == "stop_after_round":
            job_action(job, "cancel", "ok", "applied", timing=request)
        else:
            job_action(job, "rounds", "ok", "applied", rounds=value - job.get("completed_rounds", 0))


def claim(job, locked=False):
    """Mark a job running with its lease (its scope) and marker; main() does it before the job's thread starts,
    so the next scheduling pass already sees the lease. A review-only job gets no lease field. Idempotent."""
    dj = _dj()
    with nullcontext() if locked else job_claim_lock():
        starting = job.get("status") != "running"
        if starting:
            try:
                saved = dj.load_job(job["id"])
            except FileNotFoundError:
                saved = job
            if saved["status"] == "cancelled":
                return False  # cancellation already wrote the terminal event
            from devjobs import dev_job_gates as gates
            jobs = dj.list_jobs()
            held = gates.held_leases(jobs, gates.load())
            job["loop_id"] = loop_controller.lineage(job, jobs)
            job.update(status="running", started=dj.now_iso(), loop_state={"stage": "starting"})
            if dj.leases.takes_lease(job):
                job["lease"] = gates.inherited_scope(job, held)
            key = "dev_job_timeout_minutes"
            job["timeout_minutes"] = host_config.operational_limit(key, REGISTRY[key].default)
            job["hold_minutes"] = dj.leases.auto_release_minutes()
            if not job.get("review_only"):
                from devjobs.dev_job_cards import default_rounds
                budget = job.get("max_rounds")
                job["review_rounds"] = (budget if type(budget) is int and 1 <= budget <= MAX_DEV_ROUNDS
                                        else default_rounds())
        ensure_job_trace(job)
        if dj.leases.takes_lease(job):
            job.setdefault("lease", dj.leases.scope_of(job))
        dj.save_job(job)
        dj.leases.mark_active(dj.JOBS_DIR, job["id"])
        if starting:
            job_action(job, "start", "ok", origin_trace_id=tracing.valid_trace_id(job.get("origin_trace_id")))
    return True


def queue_job(job, trace_id=None, *, publish_continuation=None, locked=False):
    """Have root sign the new job record, then save it. ValueError when root didn't sign it. trace_id: the queuing
    trace (a tap's own id), else this turn's RA_TRACE_ID. A continuation is signed before publishing its branch
    and enters the queue only after publication succeeds. locked: the caller already holds the claim lock."""
    origin = tracing.valid_trace_id(trace_id) or tracing.current_trace_id()
    if origin:
        job["origin_trace_id"] = origin
    ensure_job_trace(job)
    tid = origin or job["trace_id"]
    if publish_continuation is None:
        stamp, problem, refused = turn_record.sign("job", job, trace_id=tid)
    else:
        stamp, problem, refused = turn_record.sign_continuation(job, trace_id=tid)
    if problem:
        if not refused:  # ra-turn records its own refusals, but sudo or the signing exchange can fail
            job_action(job, "queue", "error", "root_unavailable", origin_trace_id=origin)
        raise ValueError(f"the job wasn't queued: root didn't sign it ({problem})")
    job["signed"] = stamp
    if publish_continuation is not None:
        publish_continuation()
    try:
        with nullcontext() if locked else job_claim_lock():
            _dj().save_job(job)
            # Before the lock goes: the worker claims (and root checks) under it, and root notes a queueing only
            # before the job ran. Best effort (never raises).
            note_activity(job, "queued")
    except OSError:
        job_action(job, "queue", "error", "queue_write_failed", origin_trace_id=origin)
        raise


def root_checked(job, tg, default_chat, locked=False):
    """True when root let the job run. On failure, mark a still-queued job failed and tell the owner.
    No investigation turn runs for a job that never started."""
    tid = tracing.valid_trace_id(job.get("trace_id"))
    ok, problem, refused = turn_record.check_job(job, trace_id=tid)
    if ok:
        return True
    dj = _dj()
    jid = job.get("id") if isinstance(job.get("id"), str) and dj.ID_RE.fullmatch(job["id"]) else "other"
    tracing.write_action("dev_job", "dev_job.root_check", "refused" if refused else "error",
                         "root_refused" if refused else "root_unavailable", tid, job_id=jid)
    if jid == "other":
        return False
    with nullcontext() if locked else job_claim_lock():
        try:
            saved = dj.load_job(jid)
        except FileNotFoundError:
            return False
        if saved["status"] != "queued":
            return False  # a cancellation can finish while root is checking the queued snapshot
        saved.update(status="failed", error=f"not run: {problem}", finished=dj.now_iso())
        dj.save_job(saved)
    note_activity(saved, "failed")
    from devjobs import pr_subscriptions
    pr_subscriptions.job_ended(saved)
    host_config.log(f"job {job.get('id')} not run: {problem}")
    if pr_subscriptions.reported(jid):
        return False
    msg = "❌ " + notice(f"Job {job.get('id')} not run", ("Reason", problem[:500]),
                         "Only jobs queued with agent-dev (or Retry / Sync) run.")
    tg and dev_chat.send(tg, saved.get("chat_id") or default_chat, msg, default_chat, jid, trace_id=tid)
    return False
