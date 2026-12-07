"""Parallel dev jobs on file-scope leases: who may run next to whom, and the runner's checks while a job runs.

A job declares the files it expects to touch (agent-dev start --scope GLOB, repeatable): job["scope"], a list of
globs relative to the repo root, signed with the rest of the record (lib/devjobs/job_queue.py). No --scope =
["**"], the whole repo. Sync jobs get the PR's changed files. Leases are keyed by repo, so jobs in different
repos never overlap.

Globs: `/`-separated; `*`, `?` and `[...]` within one path segment, `**` for any number of segments; a pattern
without wildcards also covers everything under it (`host/lib` = `host/lib` and `host/lib/**`). The overlap test
is conservative: when it can't rule out a path both globs match, they overlap. A wrong guess costs waiting,
never a conflict.

Scheduling (schedule(), lib/devjobs/dev_jobs.py main()): queue order is sync, continue, then new jobs, oldest first within each.
A queued job starts when (a) fewer than max_parallel() jobs run (agent_settings.dev_jobs_parallel, default 2;
1 = one job at a time), (b) no running job or other PR in the same repo holds an overlapping lease, and
(c) when another job already runs: MemAvailable is at least min_free_mb() (agent_settings.dev_jobs_min_free_mb,
default 1200 MB), read at least START_GAP after the last start so the first job's sessions show in it. A job that
can't start doesn't block a later one that can; it keeps its place and goes first once it can.

While a job runs (LeaseSteps, a mixin of the Runner): job["lease"] starts as its scope. Before the branch is pushed
(first PR, every fix round) and at every sync, lease_check() compares `git diff --name-only <base>...HEAD` with it:
  - files held by another PR: pause with the worktree intact and yield a slot to that PR's resolver;
  - files inside the lease: fine;
  - outside, and no other job of the repo holds them: the lease widens to those files (logged);
  - outside and held by another running job: the job pauses after the current step (job["waiting"]: whom it waits
    for and why; the worktree stays) until that job ends, then syncs with the fresh default branch and checks again.
    The job deadline stops while it waits. A job never waits for a job that (directly or through others) waits
    for it: then it widens anyway and the waiting one syncs when it resumes. The wait is recorded under LOCK in
    the same step as that check, so two jobs holding each other's files never both wait.
Early check (early_conflicts(), every EARLY_CHECK in main()): `git merge-tree` of each pair of running same-repo
branches; a real textual conflict asks the younger job to pause at its next check (request_pause()).

Every grant, widen, pause and resume writes a `dev_job.lease` action event (metadata only: counts, job ids, fixed
reason codes; never globs or file names).

Running jobs: one marker per job in jobs/active/<id> (mark_active), read by agentctl (idle auto-stop, deploy
restarts), ra-sleep and /host. jobs/ACTIVE is the single marker of workers from before parallel jobs; readers
still count it, so a deploy during such a worker's job doesn't restart it mid-job.
"""

import fcntl
import fnmatch
import functools
import pathlib
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import host_config
from tracing import tracing

WHOLE_REPO = "**"
DEFAULT_PARALLEL = 2
DEFAULT_MIN_FREE_MB = 1200  # MemAvailable needed to start a job while another runs (UNVERIFIED on the host)
START_GAP = 60  # s after a start before the memory reading counts for the next one
EARLY_CHECK = 10 * 60  # s between git merge-tree checks of running same-repo branches
WAIT_POLL = 5  # s between checks while a job waits for another
GIT_LOCK_WAIT = 300  # s to wait for a repo's git lock
GIT_LOCK = "/tmp/ra-git-{}.lock"  # the lock chat agents take too (lib/prompts/agent-tasks.md)
LOCKED_GIT = {"fetch", "worktree", "branch", "push", "gc", "prune", "pack-refs"}  # shared .git writers
SHOWN = 3  # globs shown on a card
MEMINFO = pathlib.Path("/proc/meminfo")
REPO_NAME = re.compile(r"^[A-Za-z0-9._-]+$")

# The worker's in-process state, shared by the job threads (lib/devjobs/dev_jobs.py main()).
LOCK = threading.Lock()  # lease check + widen, so two jobs never take the same file at once
PAUSES = {}  # job id -> {"for": job id, "cause": "early_conflict"}: asked to pause at its next check


class Parked(Exception):
    """A job saved its worktree and can give its worker slot back."""


# --- Globs ------------------------------------------------------------------------------------------------

def normalize(pattern):
    """A scope glob as stored: stripped, no leading "./" or "/", "dir/" -> "dir/**". ValueError when empty or
    when it leaves the repo ("..")."""
    p = str(pattern or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")
    if p.endswith("/"):
        p += WHOLE_REPO
    p = re.sub(r"/+", "/", p)
    if not p or p in (".",):
        raise ValueError("empty scope glob")
    if ".." in p.split("/"):
        raise ValueError(f"scope glob leaves the repo: {pattern}")
    return p


def literal(path):
    """A file path from git as a glob that matches only that file ("[id].js" -> "[[]id].js")."""
    return re.sub(r"([*?[])", r"[\1]", path)


def has_magic(segment):
    return any(c in segment for c in "*?[")


def _segments(pattern):
    segs = [s for s in pattern.split("/") if s]
    if segs and not any(has_magic(s) for s in segs):
        segs.append(WHOLE_REPO)  # a plain path covers what's under it
    return tuple(segs)


def _literal_ends(segment):
    """(literal prefix before the first wildcard, literal suffix after the last one)."""
    first = min(i for i, c in enumerate(segment) if c in "*?[")
    last = max(i for i, c in enumerate(segment) if c in "*?]")
    return segment[:first], segment[last + 1:]


def segment_overlap(a, b):
    """Could one path segment match both a and b? Exact for literals; for two wildcards, only the literal
    prefixes and suffixes are compared (conservative: anything else counts as overlap)."""
    if not has_magic(a) and not has_magic(b):
        return a == b
    if not has_magic(a):
        return fnmatch.fnmatchcase(a, b)
    if not has_magic(b):
        return fnmatch.fnmatchcase(b, a)
    (pa, sa), (pb, sb) = _literal_ends(a), _literal_ends(b)
    return (pa.startswith(pb) or pb.startswith(pa)) and (sa.endswith(sb) or sb.endswith(sa))


@functools.lru_cache(maxsize=4096)
def globs_overlap(a, b):
    """True when a path may match both globs (conservative)."""
    sa, sb = _segments(a), _segments(b)

    @functools.lru_cache(maxsize=None)
    def ov(i, j):
        if i == len(sa) and j == len(sb):
            return True
        if i < len(sa) and sa[i] == WHOLE_REPO and (ov(i + 1, j) or (j < len(sb) and ov(i, j + 1))):
            return True
        if j < len(sb) and sb[j] == WHOLE_REPO and (ov(i, j + 1) or (i < len(sa) and ov(i + 1, j))):
            return True
        if i == len(sa) or j == len(sb) or WHOLE_REPO in (sa[i], sb[j]):
            return False
        return segment_overlap(sa[i], sb[j]) and ov(i + 1, j + 1)

    return ov(0, 0)


def covers(globs, path):
    """True when one of `globs` matches file `path` (a repo-relative path from git)."""
    segs = tuple(s for s in path.split("/") if s)

    def match(pat, i, j):
        if i == len(pat):
            return j == len(segs)
        if pat[i] == WHOLE_REPO:
            return any(match(pat, i + 1, k) for k in range(j, len(segs) + 1))
        return j < len(segs) and fnmatch.fnmatchcase(segs[j], pat[i]) and match(pat, i + 1, j + 1)

    return any(match(_segments(g), 0, 0) for g in globs)


def leases_overlap(a, b):
    return any(globs_overlap(x, y) for x in a for y in b)


# --- Jobs and settings ------------------------------------------------------------------------------------

def scope_of(job):
    """The job's declared scope (old jobs and no --scope: the whole repo)."""
    return list(job.get("scope") or [WHOLE_REPO])


def lease_of(job):
    """A running job's lease: its scope, widened while it runs."""
    return list(job.get("lease") or scope_of(job))


def short_lease(globs, shown=SHOWN):
    """`whole repo`, or `a, b, c (+2)` for a card."""
    globs = list(globs or [WHOLE_REPO])
    if WHOLE_REPO in globs:
        return "whole repo"
    return ", ".join(globs[:shown]) + (f" (+{len(globs) - shown})" if len(globs) > shown else "")


def int_setting(key, default, minimum, cfg=None):
    raw = str(host_config.settings(cfg).get(key, "")).strip()
    try:
        return max(int(raw), minimum)
    except ValueError:
        return default


def max_parallel(cfg=None):
    """agent_settings.dev_jobs_parallel: jobs at once (default 2; 1 = one at a time)."""
    return int_setting("dev_jobs_parallel", DEFAULT_PARALLEL, 1, cfg)


def min_free_mb(cfg=None):
    """agent_settings.dev_jobs_min_free_mb: MemAvailable needed to start a job while another runs."""
    return int_setting("dev_jobs_min_free_mb", DEFAULT_MIN_FREE_MB, 0, cfg)


def mem_available_mb(path=None):
    """MemAvailable from /proc/meminfo in MB, or None when it can't be read."""
    try:
        for line in (path or MEMINFO).read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


# --- Scheduler --------------------------------------------------------------------------------------------

def same_pr(job, other):
    if job.get("repo") != other.get("repo"):
        return False
    cont, other_cont = job.get("continues") or {}, other.get("continues") or {}
    number, other_number = job.get("pr_number") or cont.get("pr"), other.get("pr_number") or other_cont.get("pr")
    if number and other_number:
        return number == other_number
    branch, other_branch = job.get("branch") or cont.get("branch"), other.get("branch") or other_cont.get("branch")
    return bool(branch and branch == other_branch)


def parked(job):
    return (job.get("waiting") or {}).get("pr")


def resolves_wait(job, other):
    """A resolver can borrow the slot and scope of a job parked for that PR."""
    return parked(other) and not same_pr(job, other) and same_pr(job, parked(other))


def blocked(job, running, limit, mem_mb, min_mb):
    """Why queued `job` can't start next to `running` now (a "waits: …" text), or None."""
    active = [other for other in running if not parked(other)]
    count = (len(active) if any(resolves_wait(job, other) for other in running)
             else sum(not other.get("checkpoint") for other in running))
    if count >= limit:
        return "a job is running" if limit == 1 else f"{count} jobs running (limit {limit})"
    for other in running:
        if resolves_wait(job, other):
            continue
        if same_pr(job, other) or (other.get("repo") == job.get("repo")
                                   and leases_overlap(lease_of(other), lease_of(job))):
            return f"lease overlap with {other.get('id')} in {job.get('repo')}"
    if active and mem_mb is None:
        return "memory (checked a minute after the last start)"
    if active and mem_mb < min_mb:
        return f"memory ({mem_mb} MB free, needs {min_mb} MB)"
    return None


def schedule(queued, running, limit, mem_mb=None, min_mb=DEFAULT_MIN_FREE_MB, *, held=()):
    """Which queued jobs (in queue order) may start, as if each started in turn. -> (startable jobs,
    {job id: why it waits}). A job that can't start never blocks a later one that can."""
    running, start, waits = list(running), [], {}
    for job in queued:
        holder = next((other for other in held if other.get("repo") == job.get("repo") and not same_pr(job, other)
                       and leases_overlap(lease_of(other), lease_of(job))), None)
        why = (f"#{holder['pr_number']} not merged (held lease)" if holder
               else blocked(job, running, limit, mem_mb, min_mb))
        if why:
            waits[job["id"]] = why
        else:
            start.append(job)
            running.append(job)
    return start, waits


# --- Running-job markers ----------------------------------------------------------------------------------

def mark_active(jobs_dir, job_id):
    (jobs_dir / "active").mkdir(parents=True, exist_ok=True)
    (jobs_dir / "active" / job_id).write_text(job_id)


def unmark_active(jobs_dir, job_id):
    (jobs_dir / "active" / job_id).unlink(missing_ok=True)


def active_ids(jobs_dir):
    """Ids of the jobs with a running marker (jobs/active/<id>, plus an old worker's jobs/ACTIVE)."""
    ids = sorted(p.name for p in (jobs_dir / "active").glob("*") if p.is_file())
    try:
        legacy = (jobs_dir / "ACTIVE").read_text().strip()
    except OSError:
        legacy = None
    return ids + [legacy or "ACTIVE"] if legacy is not None else ids


def clear_active(jobs_dir):
    for p in (jobs_dir / "active").glob("*"):
        p.unlink(missing_ok=True)
    (jobs_dir / "ACTIVE").unlink(missing_ok=True)


# --- Per-repo git lock ------------------------------------------------------------------------------------

@functools.lru_cache(maxsize=256)
def repo_name(cwd):
    """The clone's name (~/workspace/<name>) for a clone or one of its worktrees, or None."""
    try:
        p = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd,
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    common = pathlib.Path(p.stdout.strip()) if p.returncode == 0 else None
    name = common.parent.name if common and common.name == ".git" else None
    return name if name and REPO_NAME.match(name) else None


@contextmanager
def git_lock(name, wait=GIT_LOCK_WAIT):
    """flock /tmp/ra-git-<name>.lock (as the chat agents do) so two jobs never write the same .git at once.
    TimeoutError after `wait` seconds."""
    if not name:
        yield
        return
    with open(GIT_LOCK.format(name), "a") as f:
        until = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > until:
                    raise TimeoutError(f"git lock of {name} still held after {wait} s") from None
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def needs_git_lock(args):
    return bool(args) and args[0] in LOCKED_GIT


# --- Pauses -----------------------------------------------------------------------------------------------

def request_pause(job_id, holder, cause):
    with LOCK:
        PAUSES.setdefault(job_id, {"for": holder, "cause": cause})


def take_pause(job_id):
    with LOCK:
        return PAUSES.pop(job_id, None)


def drop_pauses(finished_id):
    """A job ended: forget its own pause request and the ones waiting for it."""
    with LOCK:
        for jid in [j for j, p in PAUSES.items() if j == finished_id or p["for"] == finished_id]:
            PAUSES.pop(jid, None)


def waits_on(job_id, holder_id, jobs):
    """True when `holder_id` waits (directly or through others) for `job_id` (job["waiting"]["for"])."""
    by_id = {j.get("id"): j for j in jobs}
    seen, cur = set(), holder_id
    while cur and cur not in seen:
        seen.add(cur)
        cur = ((by_id.get(cur) or {}).get("waiting") or {}).get("for")
        if cur == job_id:
            return True
    return False


def early_conflicts(running, repo_dir_of, conflicts_of):
    """Pairs of running same-repo jobs whose branches conflict textually: [(older, younger, file count)].
    repo_dir_of(job) -> the clone; conflicts_of(repo_dir, ref_a, ref_b) -> files or None (git can't tell)."""
    out = []
    by_repo = {}
    for j in running:
        if j.get("branch") and not parked(j):
            by_repo.setdefault(j.get("repo"), []).append(j)
    for repo, jobs in by_repo.items():
        jobs.sort(key=lambda j: (j.get("started") or "", j.get("id")))
        for n, older in enumerate(jobs):
            for younger in jobs[n + 1:]:
                files = conflicts_of(repo_dir_of(older), f"refs/heads/{older['branch']}",
                                     f"refs/heads/{younger['branch']}")
                if files:
                    out.append((older, younger, len(files)))
    return out


# --- The Runner's side ------------------------------------------------------------------------------------

class LeaseSteps:
    """Needs from the Runner: job, dev_dir, base_ref, _git(), note(), tell(), update(), check_cancel(),
    refresh_conflicts(), sync_turn(), deadline, and _list_jobs() from lib/devjobs/dev_jobs.py."""

    def lease_event(self, reason, **meta):
        tracing.write_action("dev_job", "dev_job.lease", "ok", reason, self.job.get("trace_id"),
                             job_id=self.job.get("id"), **meta)

    def changed_files(self):
        out = self._git(self.dev_dir, "diff", "--name-only", f"{self.base_ref}...HEAD", check=False)
        return sorted({ln.strip() for ln in (out or "").splitlines() if ln.strip()})

    def lease_check(self, stage, *, resync=True):
        """Before a push or a sync (module docstring): widen the lease, or pause until the job holding the
        files ends (then sync with the fresh default branch and check again). -> True when it waited.
        A wait is recorded (job["waiting"]) under LOCK in the same step that checked for a cycle, so two
        jobs that each hold files the other needs never both wait: the second one sees the first's wait."""
        waited = False
        if getattr(self, "resync_on_resume", False):
            self.resync_on_resume = False
            if resync:
                self.resync()
            waited = True
        while True:
            self.check_cancel()
            pause = take_pause(self.job["id"])
            if pause:
                why = f"its branch conflicts with {pause['for']}'s; waiting for that job to end"
                with LOCK:
                    jobs = self._list_jobs()
                    other = next((j for j in jobs if j["id"] == pause["for"] and j["status"] == "running"), None)
                    recorded = (other and not parked(other)
                                and not waits_on(self.job["id"], pause["for"], jobs)
                                and self._record_wait(pause["for"], why))
                if recorded:
                    self.wait_for(pause["for"], pause["cause"], why, resync=resync)
                    waited = True
                    if resync:
                        self.resync()
                    continue
            holder, why = self._decide(stage)
            if not holder:
                return waited
            self.wait_for(holder, "held", why, resync=resync)
            waited = True
            if resync:
                self.resync()

    def _held_pr(self, jobs, changed, *, through=None):
        from devjobs import dev_job_gates as gates

        return next((other for other in gates.held_leases(jobs, gates.load())
                     if other["repo"] == self.job["repo"] and not same_pr(self.job, other)
                     and (same_pr(through, other) if through else any(covers(lease_of(other), path) for path in changed))),
                    None)

    def _decide(self, stage, *, record_wait=True):
        """Under LOCK, widen to unheld files or return the holder's ID and the reason for waiting."""
        from devjobs import dev_job_gates as gates

        job = self.job
        changed = self.changed_files()
        with LOCK:
            jobs = self._list_jobs()
            holder = self._held_pr(jobs, changed)
            if holder:
                why = f"PR #{holder['pr_number']} holds changed files"
                if record_wait:
                    self._record_wait(holder["id"], why, pr=holder)
                return holder["id"], why
            lease = lease_of(job)
            outside = [f for f in changed if not covers(lease, f)]
            if not outside:
                return None, ""
            others = [j for j in gates.scheduling_jobs(jobs) if j.get("id") != job["id"]
                      and j.get("repo") == job.get("repo")]
            for other in others:
                held = [f for f in outside if covers(lease_of(other), f)]
                if not held:
                    continue
                if resolves_wait(job, other) or waits_on(job["id"], other["id"], jobs):
                    self.note(f"lease: {len(held)} file(s) are in {other['id']}'s lease, but {other['id']} waits "
                              "for this job; taking them (it syncs when it resumes)")
                    self.lease_event("overlap", holder=other["id"], files=len(held), stage=stage)
                    continue
                pr = None
                if other.get("checkpoint"):
                    pr = self._held_pr(jobs, changed, through=parked(other))
                    if not pr:
                        # This holder can resume and recheck its branch once this job frees the slot.
                        continue
                why = (f"{len(held)} changed file(s) are in {other['id']}'s lease: "
                       + ", ".join(held[:SHOWN]) + ("…" if len(held) > SHOWN else ""))
                if record_wait:
                    self._record_wait(other["id"], why, pr=pr)
                return other["id"], why
            self.update(lease=lease + [literal(f) for f in outside])
        self.note(f"lease widened by {len(outside)} file(s) ({stage}): {', '.join(outside[:20])}")
        self.lease_event("widen", files=len(outside), globs=len(lease) + len(outside), stage=stage)
        return None, ""

    def _record_wait(self, holder, why, *, pr=None):
        """Caller holds LOCK: save job["waiting"] so other jobs' cycle checks see it. -> True."""
        since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        waiting = {"for": holder, "reason": why, "since": since}
        if pr:
            waiting["pr"] = {key: pr.get(key) for key in ("repo", "pr_number", "branch")}
        self.update(waiting=waiting)
        return True

    def park_if_needed(self, resync, remaining):
        """The production runner overrides this to hand a durable PR wait back to the worker."""

    def wait_for(self, holder, cause, why, *, resync):
        """Pause until the running holder and any PR holds clear. Stop the deadline while parked."""
        started = time.monotonic()
        remaining = max(0, self.deadline - started)
        self.lease_event("pause", holder=holder, cause=cause)
        self.tell("paused", ("Reason", why), "It continues when the files are free.", emoji="⏸️")
        try:
            changed = self.changed_files()
            while True:
                self.check_cancel()
                self.park_if_needed(resync, remaining)
                with LOCK:
                    if self._can_resume(holder, changed):
                        self.job.pop("waiting", None)
                        self.update()
                        break
                time.sleep(WAIT_POLL)
        finally:
            waited = time.monotonic() - started
            self.deadline += waited
            if self.job.get("waiting") and not self.job.get("checkpoint"):
                with LOCK:
                    self.job.pop("waiting", None)
                    self.update()
        self.lease_event("resume", holder=holder, waited_ms=int(waited * 1000))
        self.tell("resumed", emoji="▶️")

    def _can_resume(self, holder, changed):
        """Caller holds LOCK so a resumed job and a new claim cannot take the same slot."""
        jobs = self._list_jobs()
        running = [j for j in jobs if j.get("status") == "running" and j["id"] != self.job["id"]]
        if any(j["id"] == holder and not parked(j) for j in running):
            return False
        pr = self._held_pr(jobs, changed)
        if pr:
            if not same_pr(pr, parked(self.job) or {}):
                self._record_wait(pr["id"], f"PR #{pr['pr_number']} holds changed files", pr=pr)
            return False
        if parked(self.job):
            active = [other for other in running if not parked(other)]
            return not blocked(self.job, active, max_parallel(), 0, 0)
        return True

    def resync(self):
        """After a pause: sync with the fresh default branch when the branch conflicts with it."""
        self.resyncing = True
        try:
            pending = getattr(self, "pending_sync", None)
            conflicts = pending["files"] if pending else self.refresh_conflicts()
            if conflicts:
                self.sync_turn(conflicts, self.job.get("round") or 0)
        finally:
            self.resyncing = False

