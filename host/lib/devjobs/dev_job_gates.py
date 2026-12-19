"""Persistent PR status and owner releases for the dev-job scheduler, and the auto-release of held leases nobody
decided on (auto_release_due / auto_release, run by the worker loop; docs/architecture/dev-jobs.md "Hold")."""

import hashlib
import json
import re
import time

from chat import dev_chat, owner_notice
from chat.notice_format import BUTTON, Detailed, notice
from devjobs import dev_job_leases as leases
from devjobs.dev_job_cards import parse_time
from devjobs.dev_job_decision import NEEDS_DECISION, deadline, pending
from devjobs.job_queue import job_action, job_claim_lock
import host_config
from tracing import tracing


def _path():
    from devjobs import dev_jobs
    return dev_jobs.JOBS_DIR / "gates" / "prs.json"


def load():
    try:
        return json.loads(_path().read_text())
    except FileNotFoundError:
        return {}


def pr_key(job):
    number = job.get("pr_number")
    return (job.get("repo"), number) if type(number) is int and number > 0 and job.get("repo") else None


def pr_status(state, key):
    return state.get("prs", {}).get(key[0], {}).get(str(key[1])) if key else None


def github_status(pr):
    if pr.get("merged"):
        return "merged"
    return pr.get("state") if pr.get("state") in ("open", "closed") else None


def unresolved(job):
    if job.get("expected_head"):  # A granted review has no say over the PR's lease.
        return False
    return (job.get("status") == "failed" or
            (job.get("status") == "done" and
             (bool(job.get("continuation_id")) or job.get("verdict") in ("changes", "needs attention", NEEDS_DECISION))))


def full_approval(job):
    """An approved job, or one the owner accepted with follow-ups (lib/devjobs/dev_job_decision.py): its PR's
    lease is released like an approval's."""
    return (not job.get("sync") and not job.get("expected_head") and job.get("status") == "done"
            and job.get("verdict") in ("approve", "accepted"))


def held_leases(jobs, state):
    """The most recent resolution decision for each PR. Old records already have the required fields."""
    decisions = {}
    finished = sorted(jobs, key=lambda j: (j.get("finished") or j.get("created", ""), j.get("lease_decided_at", 0),
                                          j.get("started") or "", j.get("created") or "", j["id"]))
    for job in finished:
        key = pr_key(job)
        if key and (unresolved(job) or full_approval(job)):
            decisions[key] = job
    released = state.get("released_leases", {})
    return [job for key, job in decisions.items()
            if unresolved(job) and job["id"] not in released and not (job.get("decision") or {}).get("files_released")
            and pr_status(state, key) not in ("merged", "closed")]


def dependency_wait(job, by_id, state):
    if job["id"] in state.get("released_dependencies", {}):
        return None
    closed = state.get("closed_dependencies", {}).get(job["id"], {})
    waiting = None
    for jid in job.get("after", ()):
        dep = by_id.get(jid)
        if dep is None:
            return "Blocked", f"{jid} is missing"
        if dep.get("status") == "cancelled":
            return "Blocked", f"{jid} cancelled"
        if jid in closed:
            return "Blocked", f"{jid} (#{closed[jid]} closed without merging)"
        key = pr_key(dep)
        status = pr_status(state, key)
        if status == "closed":
            return "Blocked", f"{jid} (#{key[1]} closed without merging)"
        if key and job.get("continuation_of") and (
                state.get("released_leases", {}).get(jid) == "owner"
                or (dep.get("decision") or {}).get("state") == "stopped"):
            return "Blocked", f"{jid} (#{key[1]} lease released)"
        if status != "merged" and waiting is None:
            waiting = ("Waits", f"after {jid} (#{key[1]} not merged)" if key else f"after {jid} (waiting for a PR)")
    return waiting


def waiting_prs(jobs):
    """Yield queued waiters and their unresolved PRs. A blocked job needs an owner decision."""
    state = load()
    by_id = {job["id"]: job for job in jobs}
    for job in queue_order(jobs):
        wait = dependency_wait(job, by_id, state)
        if wait and wait[0] == "Waits":
            keys = {key for jid in job["after"] if (key := pr_key(by_id[jid]))
                    and pr_status(state, key) != "merged"}
            if keys:
                yield job, keys


def tracked_prs(jobs, state):
    """Only PRs with a held lease, running jobs with PRs, and active dependencies need GitHub reads."""
    by_id = {job["id"]: job for job in jobs}
    tracked = held_leases(jobs, state) + [job for job in jobs if job.get("status") == "running"]
    for job in jobs:
        if job.get("status") == "queued" and job["id"] not in state.get("released_dependencies", {}):
            tracked.extend(by_id[jid] for jid in job.get("after", ()) if jid in by_id)
    return {key for job in tracked if (key := pr_key(job)) and pr_status(state, key) != "merged"}


def record_unmerged_close(repo, number, closed_at, trace_id):
    record_pr_states(repo, {number: "closed"}, closed_at, trace_id, webhook_close=number)


def record_pr_states(repo, statuses, observed, trace_id, *, webhook_close=None, closures=None):
    """Apply verified GitHub states atomically with owner releases, discarding older observations."""
    if not statuses:
        return
    from devjobs import dev_jobs

    with job_claim_lock():
        state = load()
        jobs = dev_jobs.list_jobs()
        held = {job["pr_number"]: job for job in held_leases(jobs, state) if job["repo"] == repo}
        prs = state.setdefault("prs", {}).setdefault(repo, {})
        seen = state.setdefault("observed", {}).setdefault(repo, {})
        releases, dependency_cutoffs, closure_times = [], {}, {}
        for number, status in statuses.items():
            key = str(number)
            if prs.get(key) == "merged" or (status != "merged" and seen.get(key, 0) > observed):
                continue
            if status == "closed":
                dependency_cutoffs[number] = observed
            prs[key], seen[key] = status, observed
            if status in ("closed", "merged") and number in held and number != webhook_close:
                job = held.pop(number)
                state.setdefault("released_leases", {})[job["id"]] = True
                releases.append((job, status))
        if webhook_close is not None:
            dependency_cutoffs[webhook_close] = closure_times[webhook_close] = observed
        # A recovered closure releases the old lease. Jobs queued before reopening stay blocked.
        for number, windows in (closures or {}).items():
            for close_stamp, reopen_stamp in windows:
                closed_at, reopened_at = parse_time(close_stamp), parse_time(reopen_stamp)
                if closed_at and reopened_at:
                    closure_times[number] = max(closure_times.get(number, 0), closed_at.timestamp())
                    dependency_cutoffs[number] = max(dependency_cutoffs.get(number, 0), reopened_at.timestamp())
        remember_closed_dependencies(jobs, state, repo, dependency_cutoffs)
        for number, at in closure_times.items():
            holder = held.get(number)
            finished = parse_time(holder.get("finished")) if holder else None
            if finished and finished.timestamp() <= at:
                state.setdefault("released_leases", {})[holder["id"]] = True
                releases.append((holder, "closed"))
        host_config.write_json(_path(), state)
    if webhook_close is not None:
        tracing.write_action("pr_sync", "pr_sync.job_pr", "ok", "unmerged_close", trace_id, pr=webhook_close)
    for job, status in releases:
        job_action(job, "lease", "ok", "release", pr=job["pr_number"], trigger=status, origin_trace_id=trace_id)


def remember_closed_dependencies(jobs, state, repo, cutoffs):
    if not cutoffs:
        return
    by_id = {job["id"]: job for job in jobs}
    for job in queue_order(jobs):
        created = parse_time(job.get("created"))
        if job["id"] in state.get("released_dependencies", {}):
            continue
        for jid in job.get("after", ()):
            key = pr_key(by_id.get(jid, {}))
            if key and key[0] == repo and key[1] in cutoffs and (created is None or created.timestamp() < cutoffs[key[1]]):
                state.setdefault("closed_dependencies", {}).setdefault(job["id"], {})[jid] = key[1]


# --- Auto-release ----------------------------------------------------------------------------------------

AWAKE_SOURCE = "dev-jobs"  # keep-awake holds while an auto-release is pending and a queued job waits for it
AWAKE_GRACE = 5 * 60      # such a hold lasts this long past the release time


def hold_started(holder, jobs):
    """Epoch seconds when the hold's auto-release window began: the holder's finish, or the end of a later job on
    the same PR (an owner continuation or Sync that was cancelled leaves the hold but restarts the window)."""
    times = [parse_time(j.get("finished")) for j in jobs
             if j["id"] == holder["id"] or (j.get("status") in ("done", "failed", "cancelled") and leases.same_pr(j, holder))]
    times = [t.timestamp() for t in times if t]
    return max(times) if times else None


def auto_release_due(jobs, state, minutes):
    """[(holder, release time in epoch seconds)] for held leases the auto-release applies to: not --keep-hold, and
    no continuation or Sync of that PR queued or running (the owner acted). minutes <= 0: none."""
    if minutes <= 0:
        return []
    # Only owner work can pause or restart the release timer.
    jobs = [job for job in jobs if not job.get("expected_head")]
    out = []
    for holder in held_leases(jobs, state):
        if pending(holder) or holder.get("keep_hold") or any(j.get("status") in ("queued", "running") and leases.same_pr(j, holder)
                                          for j in jobs):
            continue
        started = hold_started(holder, jobs)
        if started is not None:
            out.append((holder, started + minutes * 60))
    return out


def lease_waiters(holder, jobs, state, held=None):
    """Queued jobs that wait only on `holder`'s lease or would after its release: same repo, overlapping scope,
    no unmet --after dependency."""
    held = held_leases(jobs, state) if held is None else held
    by_id = {j["id"]: j for j in jobs}
    return [job for job in queue_order(jobs)
            if job.get("repo") == holder.get("repo") and not leases.same_pr(job, holder)
            and not dependency_wait(job, by_id, state)
            and leases.leases_overlap(leases.lease_of(holder), inherited_scope(job, held))]


def awake_key(holder):
    """The keep-awake hold key for a held PR: `pr-<number>-<repo>` in the hold-name alphabet, at most 40."""
    repo = re.sub(r"[^a-z0-9_.-]+", "-", str(holder.get("repo") or "").lower()).strip("-")
    return f"pr-{holder['pr_number']}-{repo}"[:40].rstrip("-")


def awake_wanted(jobs, minutes, now=None):
    """({key: reason}, {key: until}) for the keep-awake holds of pending auto-releases a queued job waits for."""
    now = time.time() if now is None else now
    state = load()
    held = held_leases(jobs, state)
    reasons, until = {}, {}
    decision_holds = [(holder, at) for holder in held if (at := deadline(holder)) is not None]
    for holder, release_at in decision_holds + auto_release_due(jobs, state, minutes):
        if release_at + AWAKE_GRACE > now and lease_waiters(holder, jobs, state, held):
            key = awake_key(holder)
            reasons[key] = f"lease auto-release for #{holder['pr_number']}"
            until[key] = int(release_at + AWAKE_GRACE)
    return reasons, until


def auto_release(jobs, minutes, now=None):
    """Release every held lease whose window passed, like an owner Release (same record, lease only: --after
    dependencies stay). The caller holds job_claim_lock and calls announce_auto_release for each after it.
    -> the released holders."""
    now = time.time() if now is None else now
    state = load()
    due = [holder for holder, release_at in auto_release_due(jobs, state, minutes) if release_at <= now]
    if due:
        for holder in due:
            state.setdefault("released_leases", {})[holder["id"]] = "auto"
        host_config.write_json(_path(), state)
    return due


def announce_auto_release(job, minutes, send=None):
    """The trace events of a Release tap with actor auto, and one notice. send(text): to where the job's result
    notice went (None: no chat)."""
    tid = tracing.valid_trace_id(job.get("trace_id")) or tracing.new_trace_id()
    tracing.write_action("dev_job", "dev_job.release", "ok", None, tid, job_id=job["id"], kind="lease", actor="auto")
    job_action(job, "lease", "ok", "release", pr=job["pr_number"], trigger="auto")
    if send:
        span = f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"
        send(notice(f"🛠 Job {job['id']} lease released",
                    f"PR #{job['pr_number']} had no decision for {span}, so overlapping jobs may start now. "
                    "The PR may need a Sync later."))


def hold_notice(job):
    return notice(f"Lease: held by PR #{job['pr_number']}", ("Repo", job.get("repo")))


def auto_release_line(job, jobs, state, minutes=None):
    """The held lease's auto-release, for /job ID and agent-dev show: kept (--keep-hold), off, or when."""
    if at := deadline(job):
        left = max(0, int(at - time.time()) // 60)
        return f"Auto-release: in {left // 60}h {left % 60}m with no decision"
    if job.get("keep_hold"):
        return "Auto-release: off for this job (--keep-hold)"
    minutes = leases.auto_release_minutes() if minutes is None else minutes
    if minutes <= 0:
        return "Auto-release: off"
    due = next((at for holder, at in auto_release_due(jobs, state, minutes) if holder["id"] == job["id"]), None)
    if due is None:
        return "Auto-release: paused while a continuation or Sync of this PR is queued or running"
    left = max(0, int(due - time.time()) // 60)
    return f"Auto-release: in {left // 60}h{left % 60:02d}m with no decision" if left >= 60 else \
        f"Auto-release: in {left}m with no decision"


def _card_path(job_id, kind, chat, message):
    # Several /job requests can be live. Keep each delivery separate without storing chat IDs.
    ref = hashlib.sha256(json.dumps([str(chat), str(message)]).encode()).hexdigest()
    return _path().parent / f"{job_id}.{kind}.{ref}.card"


def remember_card(job_id, kind, sent, target, labels, card):
    """Bind a job action to what was delivered, including routing notes and any marked omission.
    Known limitation (owner decision 2026-12-19, followup): this receipt is agent-writable, so a compromised
    agent could change the compared presentation; the acted-on target stays bound by the root attestation."""
    if len(sent.parts) != 1:
        return
    part = sent.parts[0]
    receipt = {"digest": hashlib.sha256(part["text"].encode()).hexdigest(), "target": target, "labels": labels,
               "foldable": isinstance(card, Detailed)}
    host_config.write_json(_card_path(job_id, kind, sent.chat_id, part["id"]), receipt, unique_temp=True)


def matches_card(job_id, kind, body, target):
    try:
        path = _card_path(job_id, kind, body.get("chat_id"), body.get("message_id"))
        receipt = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return (isinstance(receipt, dict) and receipt.get("target") == target
            and (not body.get("card_folded") or receipt.get("foldable"))
            and body.get("card_label") and receipt.get("labels", {}).get(body.get("token")) == body["card_label"]
            and isinstance(body.get("card_text"), str)
            and receipt.get("digest") == hashlib.sha256(body["card_text"].encode()).hexdigest())


def send_update(job, notices, chat, owner, card, held):
    options = {"buttons": release_buttons(job, "lease")} if held else {}
    sent = dev_chat.send(notices, chat, card, owner, job["id"], trace_id=job.get("trace_id"), **options)
    if held:
        remember_card(job["id"], "lease", sent, list(pr_key(job)), {job["id"]: BUTTON["release"]}, card)


def release_buttons(job, kind):
    return [(BUTTON["release"], f"joblease:{kind}:{job['id']}")]


def release_card(job_id):
    """Offer the owner a release from /job, including jobs queued before this feature."""
    from devjobs import dev_jobs
    jobs, state = dev_jobs.list_jobs(), load()
    job = next((j for j in jobs if j["id"] == job_id), None)
    if not job:
        return None
    return current_release_card(job, jobs, state)


def send_release_card(notices, chat, job_id):
    card = release_card(job_id)
    if card:
        message, buttons = card
        sent = notices.send_text(owner_notice.Origin(chat), message, buttons=buttons, silent=True)
        remember_card(job_id, "report", sent, job_id, {job_id: BUTTON["release"]}, message)


def current_release_card(job, jobs, state):
    job_id = job["id"]
    by_id = {j["id"]: j for j in jobs}
    if job in held_leases(jobs, state):
        return (notice(f"🛠 Job {job_id} lease", hold_notice(job),
                       "Release lets overlapping jobs start."), release_buttons(job, "lease"))
    if job.get("status") == "queued" and (wait := dependency_wait(job, by_id, state)):
        return (notice(f"🛠 Job {job_id} dependencies", wait,
                       "Release lets this job start without waiting for its dependencies."), release_buttons(job, "after"))
    return None


def request_release(card):
    """Owner tap. A stale tap cannot release a successor's lease or a different kind of wait."""
    from devjobs import dev_jobs
    job_id, kind, trace_id = str(card.get("token") or ""), card.get("release_kind"), card.get("trace_id")

    def result(outcome, reason, title):
        tracing.write_action("dev_job", "dev_job.release", outcome, reason, trace_id,
                             job_id=job_id if dev_jobs.ID_RE.fullmatch(job_id) else None,
                             kind=kind if kind in ("lease", "after") else None)
        return notice(title, ("Job", job_id))

    if kind not in ("lease", "after") or not dev_jobs.ID_RE.fullmatch(job_id):
        return result("refused", "invalid_request", "❌ Release failed")
    try:
        with job_claim_lock():
            jobs, state = dev_jobs.list_jobs(), load()
            job = next((record for record in jobs if record["id"] == job_id), None)
            if not job:
                return result("refused", "not_found", "❓ Job not found")
            if kind == "lease" and job in held_leases(jobs, state):
                field, title = "released_leases", "✅ Lease released"
            elif (kind == "after" and job["status"] == "queued"
                  and dependency_wait(job, {j["id"]: j for j in jobs}, state)):
                field, title = "released_dependencies", "✅ Dependencies released"
            else:
                return result("refused", "nothing_to_release", "ℹ️ Nothing to release")
            # /job produces a deterministic card. Terminal notices include the original failure or review.
            current = current_release_card(job, jobs, state)
            direct = (current and current[1] == release_buttons(job, kind) and card.get("card_text") == current[0]
                      and matches_card(job_id, "report", card, job_id))
            if not direct and not (kind == "lease" and matches_card(job_id, kind, card, list(pr_key(job)))):
                return result("refused", "wrong_card", "❌ Card changed. Request /job again.")
            state.setdefault(field, {})[job_id] = "owner" if kind == "lease" else True
            if kind == "after":
                state.get("closed_dependencies", {}).pop(job_id, None)
            host_config.write_json(_path(), state)
    except (OSError, ValueError):
        return result("error", "state_write_failed", "❌ Release failed")
    if kind == "lease":
        job_action(job, "lease", "ok", "release", pr=job["pr_number"], trigger="owner", origin_trace_id=trace_id)
    return result("ok", None, title)


def inherited_scope(job, held):
    scope = list(job.get("scope") or ())
    for holder in held:
        if leases.same_pr(job, holder):
            scope.extend(leases.lease_of(holder))
    return [leases.WHOLE_REPO] if not scope or leases.WHOLE_REPO in scope else list(dict.fromkeys(scope))


def queue_order(jobs):
    """Queue sync jobs first, then continuations, then new jobs. Keep FIFO within each group."""
    return sorted((j for j in jobs if j.get("status") == "queued"),
                  key=lambda j: (not j.get("sync"), not j.get("continues"), j.get("created", "")))


def running_jobs(jobs):
    return [j for j in jobs if j.get("status") == "running"]


def startable(jobs, mem_mb=None, limit=None):
    """dev_job_leases.schedule() over the job records: (queued jobs that may start now in queue order,
    {job id: why it waits}). mem_mb: MemAvailable now (None: not measured yet)."""
    state = load()
    held = held_leases(jobs, state)
    by_id = {j["id"]: j for j in jobs}
    ready, waits = [], {}
    for job in queue_order(jobs):
        wait = dependency_wait(job, by_id, state)
        if wait:
            waits[job["id"]] = wait[1] if wait[0] == "Waits" else f"Blocked: {wait[1]}"
        else:
            ready.append(dict(job, lease=inherited_scope(job, held)))
    running = running_jobs(jobs)
    start, lease_waits = leases.schedule(ready, running, limit or leases.max_parallel(), mem_mb,
                                        leases.min_free_mb(), held=held)
    # The worker sends the unchanged, signed queue record to root before claiming it.
    return [by_id[j["id"]] for j in start], {**waits, **lease_waits}
