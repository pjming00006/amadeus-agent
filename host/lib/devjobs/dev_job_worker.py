"""The dev-job worker loop (remote-agent-jobs.service runs lib/devjobs/dev_jobs.py; its main() is this one).

Every 5 s: reap finished job threads; pick the first queued job dev_jobs.startable() lets start (file-scope
leases, the parallel limit and the memory gate: lib/devjobs/dev_job_leases.py), have root check it
(job_queue.root_checked), claim it (status running, lease, running marker) and run it in its own thread (spawn).
One start per pass, so the next pass sees its lease and, a minute later, its memory. At start, before any queued job,
recover_jobs() reconciles interrupted running jobs. The scheduler expires held leases before starting queued work.
The keep-awake thread covers running jobs and queued
jobs waiting for a scheduled lease release. A separate dependency check runs at most every 30 s
while queued jobs wait for PRs. After a deploy the worker exits once no job runs,
so systemd restarts it with the new code.

Everything goes through the dev_jobs module (dj.*), so tests patch one place.
"""

import hashlib
import json
import threading
import time

import awake_holds
from chat.notice_format import notice
from devjobs import loop_recovery
from devjobs.github_auth import GitHubRateLimited
from devjobs.job_queue import job_claim_lock
from tracing import turn_record

AWAKE = threading.Event()  # set: refresh the running jobs' keep-awake holds now (keep_awake)
DEPENDENCY_INTERVAL = 30


def _dj():
    from devjobs import dev_jobs  # lazily: dev_jobs imports this module
    return dev_jobs


def code_hash():
    h = hashlib.sha256()
    for p in sorted((_dj().RA_ROOT / "lib").glob("**/*.py")):
        h.update(p.read_bytes())
    policy = _dj().host_config.instance_policy()
    try:
        h.update(str(policy.telegram_clients_enabled()).encode())
    except policy.SwitchError:
        h.update(b"invalid")
    return h.hexdigest()


def recover_interrupted(job, tg, default_chat, reason, error):
    dj = _dj()
    job.pop("waiting", None)
    job.pop("checkpoint", None)
    dj.finish_job(job, "failed", "error", reason, error=error)
    if reason == "worker_restart":
        dj.remove_checkouts(job)  # run_job's finally already cleans up when its thread unwinds
    dj.job_failures.report(job)
    gates = dj.dev_job_gates
    held = job in gates.held_leases(dj.list_jobs(), gates.load())
    msg = notice(f"❌ Job {job['id']} failed", ("Reason", error), gates.hold_notice(job) if held else None,
                 "Release lets overlapping jobs start." if held else None)
    if tg:
        gates.send_update(job, tg, job.get("chat_id") or default_chat, default_chat, msg, held)


def spawn(job, tg, default_chat, *, recovering=False):
    """Run the job in its own thread."""
    dj = _dj()
    def target():
        try:
            if recovering:
                recover_loop(job, tg, default_chat)
            else:
                dj.run_job(job, tg, default_chat)
        except BaseException as e:  # noqa: BLE001  (run_job catches the job's errors; this is a last resort)
            dj.log(f"job {job.get('id')}: worker thread died: {e!r}")
            try:
                try:
                    saved = dj.load_job(job["id"])
                except (OSError, ValueError):
                    saved = None
                if saved and saved["status"] == "running":
                    recover_interrupted(saved, tg, default_chat, "thread_died", "the job worker thread stopped unexpectedly")
                else:
                    dj.job_action(saved or job, "worker", "error", "thread_died")
            finally:
                dj.leases.unmark_active(dj.JOBS_DIR, job["id"])
    t = threading.Thread(target=target, name=f"job-{job['id']}", daemon=True)
    t.start()
    return t


def keep_awake(stop=None):
    """Refresh holds for running jobs and for scheduled lease releases with queued waiters."""
    dj = _dj()
    while not (stop and stop.is_set()):
        AWAKE.clear()
        try:
            jobs = dj.list_jobs()
        except Exception as e:  # noqa: BLE001 (retry the lease scan on the next pass)
            dj.log(f"keep-awake holds: job list: {e!r}")
            jobs = None
        try:
            awake_holds.sync("devjob", {jid: "dev job running" for jid in dj.active_ids()})
        except Exception as e:  # noqa: BLE001 (never end the thread: the next pass retries)
            dj.log(f"keep-awake holds: {e!r}")
        try:
            if jobs is not None:
                reasons, until = dj.dev_job_gates.awake_wanted(jobs, dj.leases.legacy_hold_minutes())
                awake_holds.sync(dj.dev_job_gates.AWAKE_SOURCE, reasons, until=until)
        except Exception as e:  # noqa: BLE001
            dj.log(f"keep-awake holds for lease auto-release: {e!r}")
        AWAKE.wait(awake_holds.EVERY)


class DependencyPoll:
    """One optional read in flight, independent of running jobs, restart and keep-awake holds."""

    def __init__(self):
        self.due = time.monotonic() + DEPENDENCY_INTERVAL
        self.thread = None
        self.clients = {}

    def tick(self, jobs):
        if self.thread and self.thread.is_alive():
            return
        now = time.monotonic()
        if now < self.due:
            return
        self.due = now + DEPENDENCY_INTERVAL
        if not any(j.get("status") == "queued" and j.get("after") for j in jobs):
            self.clients.clear()
            return
        self.thread = threading.Thread(target=self.refresh, args=(jobs,), name="dependency-prs", daemon=True)
        try:
            self.thread.start()
        except RuntimeError:
            self.thread = None
            tracing = _dj().tracing
            tracing.write_action("pr_sync", "pr_sync.dependencies", "error", "thread_start_failed", tracing.new_trace_id())

    def refresh(self, jobs):
        dj = _dj()
        trace_id = dj.tracing.new_trace_id()
        try:
            from devjobs import pr_sync

            keys = set()
            for job, waiting in dj.dev_job_gates.waiting_prs(jobs):
                ok, _, refused = turn_record.check_job(job, trace_id=trace_id, inspect_only=True)
                if ok:
                    keys.update(waiting)
                else:
                    dj.tracing.write_action("pr_sync", "pr_sync.dependencies", "refused" if refused else "error",
                                            "queue_check_failed", trace_id)
            pr_sync.refresh_dependency_prs(keys, trace_id, clients=self.clients)
        except GitHubRateLimited as error:
            self.due = max(self.due, error.retry_at)
            dj.tracing.write_action("pr_sync", "pr_sync.dependencies", "error", "rate_limited", trace_id)
        except Exception as error:  # noqa: BLE001 (retry next tick)
            dj.log(f"dependency refresh: {type(error).__name__}")
            dj.tracing.write_action("pr_sync", "pr_sync.dependencies", "error", "refresh_failed", trace_id)


def auto_release(jobs):
    """Release each PR lease after its own hold window (main() holds
    job_claim_lock). -> [(job, minutes)] to announce once the lock is let go."""
    dj = _dj()
    minutes = dj.leases.legacy_hold_minutes()
    try:
        released = dj.dev_job_gates.auto_release(jobs, minutes)
    except (OSError, ValueError) as e:
        dj.log(f"lease auto-release: {e!r}")
        dj.tracing.write_action("dev_job", "dev_job.release", "error", "state_write_failed", dj.tracing.new_trace_id(),
                                kind="lease", actor="auto")
        return []
    return [(job, dj.dev_job_gates.hold_minutes(job, minutes)) for job in released]


def announce(released, tg, default_chat):
    dj = _dj()
    for job, minutes in released:
        def send(text, job=job):
            tg and dj.dev_chat.send(tg, job.get("chat_id") or default_chat, text, default_chat, job["id"],
                                    trace_id=job.get("trace_id"))
        dj.log(f"job {job['id']}: lease of PR #{job['pr_number']} auto-released after {minutes} min")
        dj.dev_job_gates.announce_auto_release(job, minutes, send)
    if released:
        AWAKE.set()  # drop the keep-awake hold now


def recover_loop(job, tg, default_chat):
    dj = _dj()
    try:
        try:
            loop_recovery.take(job)
        except loop_recovery.UnverifiedStep:
            # No execution, checkout cleanup or model-based investigation from untrusted state.
            verified = loop_recovery.verify_reports(job)
            reason = ("The worker stopped during a step. Check the saved worktree and PR reviews "
                      "before starting a continuation.")
            job.pop("waiting", None)
            if verified:
                loop_recovery.confirm_push(job)
                job["retry_facts"] = True
                try:
                    dj.apply_control(job, stop_only=True)
                except dj.Cancelled:
                    dj.finish_job(job, "cancelled", "ok", "cancelled", loop_run=True)
                    if tg:
                        dj.dev_job_gates.send_update(job, tg, default_chat, default_chat,
                                                     notice(f"🚫 Job {job['id']} cancelled"), False)
                    return
                except dj.JobError:
                    pass  # still require owner attention
                dj.finish_job(job, "done", "error", "interrupted", verdict="needs attention", attention=reason,
                              loop_run=True)
            else:
                # Do not attest a modified report, look up its repo or use its chat destination.
                job.update(status="done", finished=dj.now_iso(), verdict="needs attention", attention=reason)
                if verified is None:
                    # Root is unavailable. Retry report verification only, never dispatch.
                    job["facts_pending"] = True
                with job_claim_lock():
                    dj.save_job(job)
                dj.job_action(job, "state", "error", "unverified", status="done")
            if tg:
                msg = notice(f"⚠️ Job {job['id']} needs attention", ("Reason", reason))
                dj.dev_job_gates.send_update(job, tg, default_chat, default_chat, msg, False)
            return
        loop_recovery.write_reports(job, repair=True)
        dj.run_job(job, tg, default_chat, recovering=True)
    finally:
        dj.leases.unmark_active(dj.JOBS_DIR, job["id"])


def recover_jobs(jobs, tg, default_chat, *, threads=None):
    """Reuse existing worker slots for GitHub checks and any remaining steps."""
    if threads is None:
        loop_recovery.repair(jobs)
    dj = _dj()
    for job in dj.running_jobs(jobs):
        checkpoint = job.get("checkpoint")
        waiting = job.get("waiting")
        target = waiting.get("pr") if isinstance(waiting, dict) else None
        pr = dj.dev_job_gates.pr_key(target) if isinstance(target, dict) else None
        if pr and pr[0] == job["repo"] and isinstance(checkpoint, dict):
            holders = [other for other in jobs if dj.dev_job_gates.pr_key(other) == pr
                       and dj.dev_job_gates.holds_files(other)]
            holder = next((other for other in holders if other["id"] == waiting.get("for")),
                          holders[-1] if holders else None)
            if holder and not legacy_checkpoint_problem(job):
                dj.run_job(job, tg, default_chat, legacy_holder=holder)
                continue
        if "checkpoint" in job or target:
            recover_interrupted(job, tg, default_chat, "migration_refused",
                                "the legacy job wait could not be verified. Its worktree was kept.")
            continue
        if "loop_state" in job:
            if threads is None:
                recover_loop(job, tg, default_chat)
            else:
                dj.leases.mark_active(dj.JOBS_DIR, job["id"])
                threads[job["id"]] = spawn(job, tg, default_chat, recovering=True)
            continue
        recover_interrupted(job, tg, default_chat, "worker_restart", "the job worker restarted mid-job")
    if problem := turn_record.migrate_job({}):
        dj.log(f"could not remove the legacy job digests: {problem}")


def legacy_checkpoint_problem(job):
    dj = _dj()
    # Match the legacy worker's serialization of the entire parked record.
    digest = hashlib.sha256(json.dumps(job, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if problem := turn_record.migrate_job({"id": job["id"], "digest": digest}, trace_id=job.get("trace_id")):
        return problem
    cwd = dj.WORKTREES / job["id"] / "dev"
    try:
        if (dj.git(cwd, "rev-parse", "HEAD") == job["checkpoint"]["head"]
                and dj.git(cwd, "symbolic-ref", "--short", "HEAD") == job["branch"]):
            return None
    except (OSError, dj.JobError, KeyError):
        pass
    return "the legacy worktree head or branch changed"


def main():
    """The worker loop (module docstring); returns 0 for systemd to restart it with new code."""
    dj = _dj()
    dj.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    started_with = dj.code_hash()
    tg, default_chat = dj.notice_channel()
    rejected = set()
    threading.Thread(target=keep_awake, name="keep-awake", daemon=True).start()
    dj.leases.clear_active(dj.JOBS_DIR)
    threads, restart = {}, False
    recover_jobs(dj.list_jobs(rejected=rejected), tg, default_chat, threads=threads)
    dependencies = DependencyPoll()
    repair_thread, repair_due = None, 0

    AWAKE.set()
    dj.log(f"dev job worker up (up to {dj.leases.max_parallel()} job(s) at once)")
    last_start = time.monotonic() - dj.leases.START_GAP
    while True:
        for jid, t in list(threads.items()):
            if not t.is_alive():
                del threads[jid]
                AWAKE.set()
                # A deploy doesn't restart this worker mid-job; pick up new code once NO job runs.
                restart = restart or dj.code_hash() != started_with
        if restart and not threads:
            dj.log("new code deployed; exiting so systemd restarts the worker")
            return 0
        settled = time.monotonic() - last_start >= dj.leases.START_GAP
        mem_mb = dj.leases.mem_available_mb() if settled else None
        with dj.host_config.turn_settings(), dj.leases.LOCK, job_claim_lock():
            jobs = dj.list_jobs(rejected=rejected)
            released = auto_release(jobs)
            # A result can be visible while its worker is still removing the checkout.
            busy = any(j["id"] in threads and j["status"] != "running" for j in jobs)
            start, _ = dj.startable(jobs, mem_mb) if not (restart or busy) else ([], {})
            job = start[0] if start else None
            refused = job and not dj.root_checked(job, tg, default_chat, True)
            claimed = job and not refused and dj.claim(job, locked=True)
        if not restart:
            dependencies.tick(jobs)
            if time.monotonic() >= repair_due and not (repair_thread and repair_thread.is_alive()):
                pending = [j for j in jobs if j["id"] not in threads and loop_recovery.pending(j)]
                if pending:
                    repair_thread = threading.Thread(target=loop_recovery.repair, args=(pending,),
                                                     name="job-facts", daemon=True)
                    repair_thread.start()
                repair_due = time.monotonic() + 60
        announce(released, tg, default_chat)  # after the lock: a chat send mustn't hold up the queue
        if refused:
            continue
        if claimed:
            threads[job["id"]] = dj.spawn(job, tg, default_chat)
            AWAKE.set()
            last_start = time.monotonic()
            continue
        time.sleep(5)
