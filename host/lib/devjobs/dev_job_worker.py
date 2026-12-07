"""The dev-job worker loop (remote-agent-jobs.service runs lib/devjobs/dev_jobs.py; its main() is this one).

Every 5 s: reap finished job threads; pick the first queued job dev_jobs.startable() lets start (file-scope
leases, the parallel limit and the memory gate: lib/devjobs/dev_job_leases.py), have root check it
(job_queue.root_checked), claim it (status running, lease, running marker) and run it in its own thread (spawn).
One start per pass, so the next pass sees its lease and, a minute later, its memory. With two or more jobs
running, every EARLY_CHECK the early merge-tree check (early_check). After a deploy (code_hash changed) it starts
no new job and exits once no job runs, so systemd restarts it with the new code.

Everything goes through the dev_jobs module (dj.*), so tests patch one place.
"""

import hashlib
import json
import sys
import threading
import time

from devjobs.job_queue import job_claim_lock
from tracing import turn_record


def _dj():
    from devjobs import dev_jobs  # lazily: dev_jobs imports this module
    return dev_jobs


def telegram():
    """(Telegram client, default chat id) from the bridge's SSM config, or (None, None)."""
    dj = _dj()
    try:
        sys.path.insert(0, str(dj.RA_ROOT / "lib"))
        from chat import telegram_bridge as tb
        cfg = tb.load_chat_config()
        if not cfg:
            return None, None
        users = dj.host_config.chat_users(cfg)
        # In a private chat the chat id is the user's id.
        return tb.Telegram(dj.host_config.bot_token(cfg, tb.ssm)), (users[0] if users else None)
    except Exception as e:  # noqa: BLE001
        dj.log(f"telegram unavailable: {e!r}")
        return None, None


def code_hash():
    h = hashlib.sha256()
    for p in sorted((_dj().RA_ROOT / "lib").glob("**/*.py")):
        h.update(p.read_bytes())
    return h.hexdigest()


def authorize_checkpoint(action, job):
    # Root only needs the digest. The worktree and checkpoint stay on the persistent volume.
    data = json.dumps(job, sort_keys=True, ensure_ascii=False).encode()
    return turn_record.job_checkpoint(action, job["id"], hashlib.sha256(data).hexdigest(), job.get("trace_id"))


def resumable(jobs, threads, mem_mb):
    dj = _dj()
    running = dj.running_jobs(jobs)
    active = [j for j in dj.dev_job_gates.scheduling_jobs(jobs) if not dj.leases.parked(j)]
    held = dj.dev_job_gates.held_leases(jobs, dj.dev_job_gates.load())
    for job in running:
        waiting_for = dj.leases.parked(job)
        if not job.get("checkpoint") or not waiting_for or job["id"] in threads:
            continue
        if dj.cancelled(job["id"]):
            return job
        if any(dj.leases.same_pr(waiting_for, holder) for holder in held):
            continue
        if not dj.leases.blocked(job, active, dj.leases.max_parallel(), mem_mb, dj.leases.min_free_mb()):
            return job
    return None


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
    msg = "❌ " + dj.notice(f"Job {job['id']} failed", ("Reason", error), gates.hold_notice(job) if held else None)
    buttons = {"buttons": gates.release_buttons(job, "lease")} if held else {}
    tg and dj.dev_chat.send(tg, job.get("chat_id") or default_chat, msg, default_chat, job["id"], **buttons)


def spawn(job, tg, default_chat):
    """Run the job in its own thread. -> the thread."""
    dj = _dj()
    def target():
        try:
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
                dj.leases.drop_pauses(job["id"])
    t = threading.Thread(target=target, name=f"job-{job['id']}", daemon=True)
    t.start()
    return t


def early_check():
    """Pause the younger of two running same-repo jobs whose branches conflict (lib/devjobs/dev_job_leases.py)."""
    dj = _dj()
    jobs = dj.list_jobs()
    pairs = dj.leases.early_conflicts(dj.running_jobs(jobs), lambda j: dj.WORKSPACE / j["repo"], dj.merge_conflicts)
    for older, younger, count in pairs:
        if younger.get("waiting") or dj.leases.waits_on(younger["id"], older["id"], jobs):
            continue
        dj.log(f"job {younger['id']}: its branch conflicts with {older['id']}'s ({count} file(s)); pausing it")
        dj.tracing.write_action("dev_job", "dev_job.lease", "ok", "early_conflict", younger.get("trace_id"),
                                job_id=younger["id"], holder=older["id"], files=count)
        dj.leases.request_pause(younger["id"], older["id"], "early_conflict")


def main():
    """The worker loop (module docstring); returns 0 for systemd to restart it with new code."""
    dj = _dj()
    dj.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    started_with = dj.code_hash()
    tg, default_chat = dj.telegram()
    rejected = set()
    # Preserve parked checkpoints. Other "running" records were interrupted and cannot resume.
    for j in dj.list_jobs(rejected=rejected):
        if j["status"] == "running" and not (j.get("checkpoint") and dj.leases.parked(j)):
            recover_interrupted(j, tg, default_chat, "worker_restart", "the job worker restarted mid-job")
    dj.leases.clear_active(dj.JOBS_DIR)
    dj.log(f"dev job worker up (up to {dj.leases.max_parallel()} job(s) at once)")
    threads, restart = {}, False
    last_start = last_early = time.monotonic() - dj.leases.START_GAP
    while True:
        for jid, t in list(threads.items()):
            if not t.is_alive():
                del threads[jid]
                # A deploy doesn't restart this worker mid-job; pick up new code once NO job runs.
                restart = restart or dj.code_hash() != started_with
        if restart and not threads:
            dj.log("new code deployed; exiting so systemd restarts the worker")
            return 0
        settled = time.monotonic() - last_start >= dj.leases.START_GAP
        mem_mb = dj.leases.mem_available_mb() if settled else None
        with dj.leases.LOCK, job_claim_lock():
            jobs = dj.list_jobs(rejected=rejected)
            job = resumable(jobs, threads, mem_mb) if not restart else None
            if not job:
                start, _ = dj.startable(jobs, mem_mb) if not restart else ([], {})
                job = start[0] if start else None
                if job and not dj.root_checked(job, tg, default_chat, True):
                    continue
            claimed = job and dj.claim(job, locked=True)
        if claimed:
            threads[job["id"]] = dj.spawn(job, tg, default_chat)
            last_start = time.monotonic()
            continue
        if len(threads) > 1 and time.monotonic() - last_early >= dj.leases.EARLY_CHECK:
            last_early = time.monotonic()
            try:
                dj.early_check()
            except Exception as e:  # noqa: BLE001  (a check problem mustn't stop the worker)
                dj.log(f"early conflict check failed: {e!r}")
        time.sleep(5)
