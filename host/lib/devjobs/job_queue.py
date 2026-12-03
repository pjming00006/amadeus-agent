"""Root-signed dev jobs: the queue is the agent user's own directory, so the runner runs only jobs root signed.

queue_job(job): every new job record (dev_job_recovery.new_job) goes into the queue through here: agent-dev start,
the bridge's Retry tap (job_failures.py) and Sync tap (pr_sync.py). Root signs it first (`sudo ra-turn sign job`,
refused in a read-only turn: a failed job's investigation can't queue another).

root_checked(job, tg, default_chat): dev_jobs.main() before it runs a queued job: root checks the stamp
(`sudo ra-turn check job`: only from remote-agent-jobs.service, the record unchanged except "status", once per
job id). A job that fails it (written straight into the queue, edited, or a finished one set back to queued) is
marked failed and not run. ra_common/signed.py, docs/ARCHITECTURE.md "Read-only turns".
"""

from chat import dev_chat
from chat.telegram_format import notice
import host_config
from tracing import turn_record


def _dj():
    from devjobs import dev_jobs  # lazily: dev_jobs imports this module
    return dev_jobs


def queue_job(job):
    """Have root sign the new job record, then save it. ValueError when root didn't sign it."""
    stamp, problem, _ = turn_record.sign("job", job)
    if problem:
        raise ValueError(f"the job wasn't queued: root didn't sign it ({problem})")
    job["signed"] = stamp
    _dj().save_job(job)


def root_checked(job, tg, default_chat):
    """True when root let the job run. False: it's marked failed (no investigation turn: no job of the owner's
    failed) and the owner is told."""
    ok, problem, _ = turn_record.check_job(job)
    if ok:
        return True
    dj = _dj()
    job.update(status="failed", error=f"not run: {problem}", finished=dj.now_iso())
    dj.save_job(job)
    host_config.log(f"job {job.get('id')} not run: {problem}")
    msg = "❌ " + notice(f"Job {job.get('id')} not run", ("Reason", problem[:500]),
                         "Only jobs queued with agent-dev (or Retry / Sync) run.")
    tg and dev_chat.send(tg, job.get("chat_id") or default_chat, msg, default_chat, job.get("id"))
    return False
