"""Parallel dev jobs on file-scope leases: who may run next to whom, and the runner's checks while a job runs.

A job declares the files it expects to touch (agent-dev start --scope GLOB, repeatable): job["scope"], a list of
globs relative to the repo root, signed with the rest of the record (lib/devjobs/job_queue.py). No --scope =
["**"], the whole repo. Sync jobs get the PR's changed files. Leases are keyed by repo, so jobs in different
repos never overlap. Review-only jobs (job["review_only"]) never edit, commit or push, so they stay out of leases
entirely (takes_lease()): no lease field, no lease events, no PR hold, and no lease wait in either direction.

Globs: `/`-separated; `*`, `?` and `[...]` within one path segment, `**` for any number of segments; a pattern
without wildcards also covers everything under it (`host/lib` = `host/lib` and `host/lib/**`). The overlap test
is conservative: when it can't rule out a path both globs match, they overlap. A wrong guess costs waiting,
never a conflict.

Scheduling (schedule(), lib/devjobs/dev_jobs.py main()): queue order is sync, continue, then new jobs, oldest first within each.
A queued job starts when (a) fewer than max_parallel() jobs run (dev_jobs_parallel, default 2;
1 = one job at a time), (b) no running job or other PR in the same repo holds an overlapping lease, and
(c) when another job already runs: MemAvailable is at least min_free_mb() (agent_settings.dev_jobs_min_free_mb,
default 1200 MB), read at least START_GAP after the last start so the first job's sessions show in it. A job that
can't start doesn't block a later one that can; it keeps its place and goes first once it can.

While a job runs (LeaseSteps, a mixin of the Runner): job["lease"] starts as its scope. Before the branch is pushed
(first PR, every fix round) and at every sync, lease_check() compares `git diff --name-only <base>...HEAD` with it:
  - files held by another PR: end this job and queue a continuation after that PR merges;
  - files inside the lease: fine;
  - outside, and no other job of the repo holds them: the lease widens to those files (logged);
  - outside and held by another running job: the job pauses after the current step (job["waiting"]: whom it waits
    for and why; the worktree stays) until that job ends, then syncs with the fresh default branch and checks again.
    The job deadline stops while it waits. A job never waits for a job that (directly or through others) waits
    for it: then it widens anyway and the waiting one syncs when it resumes. The wait is recorded under LOCK in
    the same step as that check, so two jobs holding each other's files never both wait.

Every grant, widen, pause and resume writes a `dev_job.lease` action event (metadata only: counts, job ids, fixed
reason codes; never globs or file names).

Running jobs: one marker per job in jobs/active/<id> (mark_active), read by agentctl (deploy restarts), ra-sleep,
/host and the worker's keep-awake holds for idle auto-stop.
jobs/ACTIVE is the single marker of workers from before parallel jobs; readers still count it, so a deploy during
such a worker's job doesn't restart it mid-job.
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
from ra_common import user_settings
from tracing import tracing

WHOLE_REPO = "**"
DEFAULT_MIN_FREE_MB = 1200  # MemAvailable needed to start a job while another runs (UNVERIFIED on the host)
START_GAP = 60  # s after a start before the memory reading counts for the next one
WAIT_POLL = 5  # s between checks while a job waits for another
GIT_LOCK_WAIT = 300  # s to wait for a repo's git lock
GIT_LOCK = "/tmp/ra-git-{}.lock"  # the lock chat agents take too (lib/prompts/agent-tasks.md)
LOCKED_GIT = {"fetch", "worktree", "branch", "push", "gc", "prune", "pack-refs"}  # shared .git writers
SHOWN = 3  # globs shown on a card
MEMINFO = pathlib.Path("/proc/meminfo")
REPO_NAME = re.compile(r"^[A-Za-z0-9._-]+$")

# The worker's in-process state, shared by the job threads (lib/devjobs/dev_jobs.py main()).
LOCK = threading.Lock()  # lease check + widen, so two jobs never take the same file at once


class PRHeld(Exception):
    """A terminal job's PR holds files this job changed."""

    def __init__(self, holder):
        self.holder = holder
        super().__init__(f"PR #{holder['pr_number']} holds changed files")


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


def matches_path(segs, pattern):
    """Match split repo paths and glob patterns, with ** spanning zero or more segments."""
    def match(i, j):
        if i == len(pattern):
            return j == len(segs)
        if pattern[i] == WHOLE_REPO:
            return any(match(i + 1, k) for k in range(j, len(segs) + 1))
        return j < len(segs) and fnmatch.fnmatchcase(segs[j], pattern[i]) and match(i + 1, j + 1)

    return match(0, 0)


def covers(globs, path):
    """True when one of `globs` matches file `path` (a repo-relative path from git)."""
    segs = tuple(s for s in path.split("/") if s)
    return any(matches_path(segs, _segments(g)) for g in globs)


def leases_overlap(a, b):
    return any(globs_overlap(x, y) for x in a for y in b)


# --- Jobs and settings ------------------------------------------------------------------------------------

def takes_lease(job):
    """Whether the job takes part in leases at all. Review-only jobs don't (module docstring)."""
    return not job.get("review_only")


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


def _lease_limit(key, cfg):
    """Use the bounded install setting offline or when inspecting an explicit config."""
    installed = user_settings.dev_install_default(key, host_config.settings(cfg))
    return installed if cfg is not None else host_config.operational_limit(key, installed)


def max_parallel(cfg=None):
    """The next scheduling pass uses the current limit, without stopping running jobs."""
    return _lease_limit("dev_jobs_parallel", cfg)


def min_free_mb(cfg=None):
    """agent_settings.dev_jobs_min_free_mb: MemAvailable needed to start a job while another runs."""
    return int_setting("dev_jobs_min_free_mb", DEFAULT_MIN_FREE_MB, 0, cfg)


def auto_release_minutes(cfg=None):
    """Pin the effective duration at claim, before the job starts work."""
    return _lease_limit("dev_jobs_auto_release_minutes", cfg)


def legacy_hold_minutes():
    """Installed duration for holds from before the worker saved each job's limit."""
    # Preserve existing deadlines even when the old install duration exceeds today's input range.
    key = "dev_jobs_auto_release_minutes"
    return int_setting(key, user_settings.REGISTRY[key].default, 0)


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


def blocked(job, running, limit, mem_mb, min_mb):
    """Why queued `job` can't start next to `running` now (a "waits: …" text), or None."""
    count = len(running)
    if count >= limit:
        return "a job is running" if limit == 1 else f"{count} jobs running (limit {limit})"
    for other in running if takes_lease(job) else ():
        if takes_lease(other) and (same_pr(job, other) or (other.get("repo") == job.get("repo")
                                                           and leases_overlap(lease_of(other), lease_of(job)))):
            return f"lease overlap with {other.get('id')} in {job.get('repo')}"
    if running and mem_mb is None:
        return "memory (checked a minute after the last start)"
    if running and mem_mb < min_mb:
        return f"memory ({mem_mb} MB free, needs {min_mb} MB)"
    return None


def schedule(queued, running, limit, mem_mb=None, min_mb=DEFAULT_MIN_FREE_MB, *, held=()):
    """Which queued jobs (in queue order) may start, as if each started in turn. -> (startable jobs,
    {job id: why it waits}). A job that can't start never blocks a later one that can. A review-only job skips
    the lease checks both ways; the limit and memory checks still count it."""
    running, start, waits = list(running), [], {}
    for job in queued:
        holder = next((other for other in (held if takes_lease(job) else ()) if other.get("repo") == job.get("repo")
                       and not same_pr(job, other) and leases_overlap(lease_of(other), lease_of(job))), None)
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

    def lease_check(self, stage, *, resync=True, ignore_pr_holds=False):
        """Before a push or a sync (module docstring): widen the lease, or pause until the job holding the
        files ends (then sync with the fresh default branch and check again). -> True when it waited.
        A wait is recorded (job["waiting"]) under LOCK in the same step that checked for a cycle, so two
        jobs that each hold files the other needs never both wait: the second one sees the first's wait."""
        waited = False
        while True:
            self.check_cancel()
            holder, why = self._decide(stage, ignore_pr_holds=ignore_pr_holds)
            if not holder:
                return waited
            self.wait_for(holder, why, ignore_pr_holds=ignore_pr_holds)
            waited = True
            if resync:
                self.resync()

    def _held_pr(self, jobs, changed):
        return next((other for other in self._held_prs(jobs)
                     if any(covers(lease_of(other), path) for path in changed)), None)

    def _held_prs(self, jobs):
        from devjobs import dev_job_gates as gates

        return [other for other in gates.held_leases(jobs, gates.load())
                if other["repo"] == self.job["repo"] and not same_pr(self.job, other)]

    def deferred_lease(self, original, holder):
        """Retain owned paths, leaving files borrowed for the saving push with their PR holders."""
        borrowed = [glob for other in [holder, *self._held_prs(self._list_jobs())] for glob in lease_of(other)]
        return original + [literal(path) for path in self.changed_files()
                           if not covers(original, path) and not covers(borrowed, path)]

    def _decide(self, stage, *, record_wait=True, ignore_pr_holds=False):
        """Under LOCK, widen to unheld files or return the holder's ID and the reason for waiting."""
        from devjobs import dev_job_gates as gates

        job = self.job
        changed = self.changed_files()
        with LOCK:
            jobs = self._list_jobs()
            holder = None if ignore_pr_holds else self._held_pr(jobs, changed)
            if holder:
                if record_wait:
                    raise PRHeld(holder)
                return holder["id"], str(PRHeld(holder))
            lease = lease_of(job)
            outside = [f for f in changed if not covers(lease, f)]
            if not outside:
                return None, ""
            others = [j for j in gates.running_jobs(jobs) if j.get("id") != job["id"]
                      and j.get("repo") == job.get("repo") and takes_lease(j)]
            for other in others:
                held = [f for f in outside if covers(lease_of(other), f)]
                if not held:
                    continue
                if waits_on(job["id"], other["id"], jobs):
                    self.note(f"lease: {len(held)} file(s) are in {other['id']}'s lease, but {other['id']} waits "
                              "for this job; taking them (it syncs when it resumes)")
                    self.lease_event("overlap", holder=other["id"], files=len(held), stage=stage)
                    continue
                why = (f"{len(held)} changed file(s) are in {other['id']}'s lease: "
                       + ", ".join(held[:SHOWN]) + ("…" if len(held) > SHOWN else ""))
                if record_wait:
                    self._record_wait(other["id"], why)
                return other["id"], why
            self.update(lease=lease + [literal(f) for f in outside])
        self.note(f"lease widened by {len(outside)} file(s) ({stage}): {', '.join(outside[:20])}")
        self.lease_event("widen", files=len(outside), globs=len(lease) + len(outside), stage=stage)
        return None, ""

    def _record_wait(self, holder, why):
        """Caller holds LOCK so other jobs' cycle checks see the wait."""
        since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.update(waiting={"for": holder, "reason": why, "since": since})

    def wait_for(self, holder, why, *, ignore_pr_holds=False):
        """Pause until the running holder ends. Stop the deadline while waiting."""
        started = time.monotonic()
        self.lease_event("pause", holder=holder, cause="held")
        self.tell("paused", ("Reason", why), "It continues when the files are free.", emoji="⏸️")
        try:
            changed = [] if ignore_pr_holds else self.changed_files()
            while True:
                self.check_cancel()
                with LOCK:
                    jobs = self._list_jobs()
                    if not any(j["id"] == holder and j["status"] == "running" for j in jobs):
                        if changed and (pr := self._held_pr(jobs, changed)):
                            raise PRHeld(pr)
                        break
                time.sleep(WAIT_POLL)
        finally:
            waited = time.monotonic() - started
            self.deadline += waited
            with LOCK:
                self.job.pop("waiting", None)
                self.update()
        self.lease_event("resume", holder=holder, waited_ms=int(waited * 1000))
        self.tell("resumed", emoji="▶️")

    def resync(self):
        """After a pause: sync with the fresh default branch when the branch conflicts with it."""
        conflicts = self.refresh_conflicts()
        if conflicts:
            self.sync_turn(conflicts, self.job.get("round") or 0)
