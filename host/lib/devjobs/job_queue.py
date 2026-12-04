"""Root-signed dev jobs: the queue is the agent user's own directory, so the runner runs only jobs root signed.

queue_job(job): every new job record (dev_job_recovery.new_job) goes into the queue through here: agent-dev start,
the bridge's Retry tap (job_failures.py) and Sync tap (pr_sync.py). Root signs it first (`sudo ra-turn sign job`,
refused in a read-only turn: a failed job's investigation can't queue another). The job gets its trace id here
(job["trace_id"], every later event of the job uses it) and the queuing turn's (job["origin_trace_id"], RA_TRACE_ID
or the tap's own), both signed with the rest; root's turn.sign_job event carries the queuing trace.

root_checked(job, tg, default_chat): dev_jobs.main() before it runs a queued job: root checks the stamp
(`sudo ra-turn check job`: only from remote-agent-jobs.service, the record unchanged except "status", once per
job id). A job that fails it (written straight into the queue, edited, or a finished one set back to queued) is
marked failed and not run: one dev_job.root_check action event in the job's trace (root's own turn.check_job event
and, for a refusal, its activity entry "job run refused" are written by ra-turn). ra_common/signed.py,
docs/ARCHITECTURE.md "Read-only turns".
"""

from chat import dev_chat
from chat.telegram_format import notice
import host_config
from tracing import tracing, turn_record


def _dj():
    from devjobs import dev_jobs  # lazily: dev_jobs imports this module
    return dev_jobs


def queue_job(job, trace_id=None):
    """Have root sign the new job record, then save it. ValueError when root didn't sign it. trace_id: the queuing
    trace (a tap's own id), else this turn's RA_TRACE_ID."""
    origin = tracing.valid_trace_id(trace_id) or tracing.current_trace_id()
    if origin:
        job["origin_trace_id"] = origin
    if not tracing.valid_trace_id(job.get("trace_id")):
        job["trace_id"] = tracing.new_trace_id()
    stamp, problem, _ = turn_record.sign("job", job, trace_id=origin or job["trace_id"])
    if problem:
        raise ValueError(f"the job wasn't queued: root didn't sign it ({problem})")
    job["signed"] = stamp
    _dj().save_job(job)


def root_checked(job, tg, default_chat):
    """True when root let the job run. False: it's marked failed (no investigation turn: no job of the owner's
    failed) and the owner is told."""
    tid = tracing.valid_trace_id(job.get("trace_id"))
    ok, problem, refused = turn_record.check_job(job, trace_id=tid)
    if ok:
        return True
    dj = _dj()
    jid = job.get("id") if isinstance(job.get("id"), str) and dj.ID_RE.match(job["id"]) else "other"
    tracing.write_action("dev_job", "dev_job.root_check", "refused" if refused else "error",
                         "root_refused" if refused else "root_unavailable", tid, job_id=jid)
    job.update(status="failed", error=f"not run: {problem}", finished=dj.now_iso())
    dj.save_job(job)
    host_config.log(f"job {job.get('id')} not run: {problem}")
    msg = "❌ " + notice(f"Job {job.get('id')} not run", ("Reason", problem[:500]),
                         "Only jobs queued with agent-dev (or Retry / Sync) run.")
    tg and dev_chat.send(tg, job.get("chat_id") or default_chat, msg, default_chat, job.get("id"))
    return False
