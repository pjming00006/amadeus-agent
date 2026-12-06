#!/usr/bin/env python3
"""Background dev jobs: a dev agent writes a change, a reviewer agent reviews it.

Runs on the host as the agent user, via remote-agent-jobs.service, separate from
the Telegram chat bridge so chatting isn't blocked while a job runs. Up to dev_jobs_parallel (default 2) jobs at
once, one thread each (lib/devjobs/dev_job_worker.py), on file-scope leases (lib/devjobs/dev_job_leases.py).
Queue order (queue_order): sync jobs (lib/devjobs/pr_sync.py) first, then oldest first; never preempts a job.

A job (queued with bin/agent-dev):
  1. gets its own git worktree on a new agent/<slug>-<id> branch off the default branch (zdiff3 + rerere set
     in it: dev_job_sync.MERGE_CONFIG);
  2. a dev session (any provider with provider_chat) makes the change and commits;
  3. the branch is pushed with the repo's deploy key and a GitHub PR is opened
     (as the GitHub App bot if /<name>/secrets/github-app-{id,private-key} are in SSM, else with
     the owner's fine-grained token /<name>/secrets/github-pr-token; with neither, the job reports
     a compare link instead);
  4. a reviewer session with read-only tools (provider RA_READONLY) reviews the diff and answers
     with a JSON verdict; the review is posted on the PR. The verdict is read from the whole review
     turn (provider_chat's "texts", RA_REPLY_TEXTS=1), not only its final message; with none at all
     the same review session is asked once for just the block (lib/devjobs/dev_job_review.py);
  5. on "changes", a NEW dev session (fix round N) gets a self-contained prompt: the task, the
     reviewer's findings, the commits and diffstat so far and the previous PR description; it reads
     the branch with git, commits fixes, and the branch is pushed again with an updated PR
     description; back to 4. At most MAX_ROUNDS reviews. A fresh session, not a resumed one: a
     resumed dev session re-reads its whole first-round context (~170k tokens) on every step, which
     made fix rounds cost more than the first round. The reviewer keeps resuming its own session
     (small context, and it remembers its earlier findings).
Dev and reviewer sessions get RA_CLI_GUARD (lib/cli_guard.py): a directory of stubs named after the
other agent CLIs that refuse to run; providers put it first on the agent's PATH and may add their
own deny rules (claude: --disallowedTools). Jobs don't hand work to other agents; built-in
subagents (e.g. Claude's Agent tool) stay available.
The PR description is the dev agent's final reply in a fixed format (## Why / What / Validation /
Deployment, see lib/prompts/dev-job-rules.md); a reply without it is wrapped, never a reason to fail the job.
It never merges, never pushes the default branch and never deploys: the owner
merges the PR and runs /deploy.

Mergeable: lib/devjobs/dev_job_sync.py (sync turns against the fresh default branch, "needs attention"). Open agent/* PRs
that start to conflict later are lib/devjobs/pr_sync.py's (GitHub webhook + bridge start), not the job's.

Deadline: JOB_TIMEOUT for the whole job (dev + every review and fix round). A timeout or usage limit in
an agent turn is salvaged before cleanup (Runner.salvage()), and agent-dev --continue starts a job on
an existing agent/* branch at review round 1, reusing its open PR or opening one when credentials are
available. Recovery helpers are in lib/devjobs/dev_job_recovery.py.

Failure (lib/devjobs/job_failures.py): a job that ends "failed" (an error, a salvaged timeout or usage limit, or a
worker restart mid-job) is spooled for one read-only investigation turn in the chat bridge; never cancelled
or done jobs. job["origin"] (agent-dev) is the chat conversation that queued it, which the bridge resumes.

Account (lib/accounts.py): job["account"] (main | alt) is fixed when the job is queued
(agent-dev --account, else the account of the chat that queued it); the dev and reviewer
sessions both run on it. Jobs from before accounts existed have none: main.

Job files live in ~/.local/state/remote-agent/jobs/ (<id>.json, <id>.log).
"""

import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))  # host/lib (run as a script from its package dir)
import accounts  # same directory
import cli_guard
from chat import dev_chat
# GitHub identity + PR client; re-exported (other code and agent notes use dev_jobs.GitHubAuth(repo).token()).
from devjobs.github_auth import GitHub, GitHubAuth  # noqa: F401
import host_config  # same directory
from tracing import tracing
from devjobs import dev_job_cards
# Root-signed jobs: queue_job (agent-dev, Retry, Sync) and root_checked (main(), before a job runs).
from devjobs.job_queue import (claim, ensure_job_trace, finish_job, job_action, queue_job,  # noqa: F401
                               request_cancel, root_checked, trace_cancel_refusal)
from devjobs.dev_job_cards import RECENT_FINISHED, job_account, job_card, local_tz_name  # noqa: F401  (agent-dev: local_tz_name)
from chat.telegram_format import notice, shorten
# PR bodies + review verdicts; re-exported for the bridge and tests (dev_jobs.pr_body, parse_review, ...).
from devjobs.dev_job_pr import (PR_FOOTER, PR_SECTIONS, extract_pr_body, format_findings,  # noqa: F401
                        has_pr_sections, parse_review, pr_body)
# Review turns: the verdict from the whole turn or one re-ask, posted on the PR.
from devjobs.dev_job_review import ReviewSteps, format_review  # noqa: F401
# Salvage/continue helpers; re-exported for bin/agent-dev and tests (dev_jobs.parse_continue_ref, ...).
from devjobs.dev_job_recovery import (JOB_BRANCH_PREFIX, ContinueSteps, SalvageSteps,  # noqa: F401
                              check_job_branch, continue_hint, continued_comment, continued_review_prompt,
                              continues_label, find_earlier_job, merge_conflicts, new_job,
                              origin_from_env, parse_continue_ref, salvage_comment, uncommitted_files)
# Keeping the branch mergeable with the fresh default branch (sync turns, final check, sync jobs).
from devjobs.dev_job_sync import NeedsAttention, SyncSteps, files_line, set_worktree_config
from devjobs import job_failures
from devjobs import dev_job_leases as leases
from devjobs.dev_job_leases import LeaseSteps
from devjobs import dev_job_worker

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
HOME = pathlib.Path.home()
JOBS_DIR = HOME / ".local/state/remote-agent/jobs"
# Running jobs: one marker per job in JOBS_DIR/active/ (dev_job_leases.mark_active); agentctl (idle auto-stop,
# deploy restarts), ra-sleep and /host read them.
WORKTREES = HOME / ".local/state/remote-agent/worktrees"
WORKSPACE = HOME / "workspace"
MAX_ROUNDS = dev_job_cards.MAX_ROUNDS  # review rounds per job
JOB_TIMEOUT = 120 * 60  # whole job: dev + all review/fix rounds
ID_RE = re.compile(r"^[a-z0-9]{6}$")
# Stubs that stand in for the other agent CLIs in dev-job sessions (RA_CLI_GUARD, lib/cli_guard.py).
CLI_GUARD_DIR = HOME / ".local/state/remote-agent/cli-guard"
# Fix-round prompt: at most this much of `git diff --stat` and `git log --oneline` inline.
FIX_CONTEXT_CHARS = 4000


log = host_config.log


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- Job store (shared with bin/agent-dev and the chat bridge) ---------------

def job_path(job_id):
    if not ID_RE.match(job_id or ""):
        raise ValueError(f"bad job id '{job_id}'")
    return JOBS_DIR / f"{job_id}.json"


def load_job(job_id):
    return json.loads(job_path(job_id).read_text())


def save_job(job):
    host_config.write_json(job_path(job["id"]), job, indent=1)


def list_jobs(*, rejected=None):
    """Read records whose IDs match their queue filenames. The worker tracks refusals across scans."""
    jobs = []
    for p in JOBS_DIR.glob("*.json"):
        try:
            job = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(job, dict) and ID_RE.fullmatch(p.stem) and job.get("id") == p.stem:
            jobs.append(job)
        elif rejected is not None and p not in rejected:
            rejected.add(p)
            trace_id = job.get("trace_id") if isinstance(job, dict) else None
            job_action({"trace_id": trace_id}, "start", "refused", "invalid_queue_id")
    return sorted(jobs, key=lambda j: j.get("created", ""))


def queue_order(jobs):
    """Queued jobs in the order main() runs them: sync jobs (lib/devjobs/pr_sync.py) first, oldest first within each."""
    return sorted((j for j in jobs if j.get("status") == "queued"), key=lambda j: (not j.get("sync"), j.get("created", "")))


def next_job(jobs):  # the first job in queue order, or None
    return next(iter(queue_order(jobs)), None)


def running_jobs(jobs):
    return [j for j in jobs if j.get("status") == "running"]


def startable(jobs, mem_mb=None, limit=None):
    """dev_job_leases.schedule() over the job records: (queued jobs that may start now in queue order,
    {job id: why it waits}). mem_mb: MemAvailable now (None: not measured yet)."""
    return leases.schedule(queue_order(jobs), running_jobs(jobs), limit or leases.max_parallel(), mem_mb,
                           leases.min_free_mb())


def active_ids():
    """Ids of the running jobs' markers (dev_job_leases.active_ids)."""
    return leases.active_ids(JOBS_DIR)


def jobs_ahead(jobs, job_id):
    """The jobs ahead of queued job `job_id`: the running ones, then the queued ones before it."""
    queued = queue_order(jobs)
    cut = next((n for n, j in enumerate(queued) if j.get("id") == job_id), len(queued))
    return [j for j in jobs if j.get("status") == "running"] + queued[:cut]


def cancelled(job_id):
    return (JOBS_DIR / f"{job_id}.cancel").exists()


def describe(job, verbose=False, tz_name=None, now=None):
    """One job's card (lib/devjobs/dev_job_cards.py); verbose (/job <id>, agent-dev show): details + the log's tail."""
    return dev_job_cards.describe(job, verbose, tz_name, now, JOBS_DIR / f"{job.get('id')}.log")


def telegram_command(text, tz_name=None, *, on_outcome=None):
    """Telegram /jobs, /job <id>, /stopjob <id> (the chat bridge's job_command). tz_name: the owner's zone."""
    parts = text.split()
    cmd = "/" + parts[0].split("@")[0].lstrip("/").lower()
    try:
        if cmd == "/jobs":
            return jobs_summary(tz_name)
        if len(parts) < 2:
            if on_outcome:
                on_outcome("noop", "usage")
            elif cmd == "/stopjob":
                job_action({}, "cancel", "refused", "missing_id")
            return f"ℹ️ {cmd}\nUsage: {cmd} <job id> (see /jobs)"
        if cmd == "/job":
            return "🛠 Dev job\n" + describe(load_job(parts[1]), verbose=True, tz_name=tz_name)
        result = request_cancel(parts[1])
        if on_outcome:
            # The queue returns the reply from the cancellation decision made under its lock.
            heading = result.split("\n", 1)[0]
            if heading.endswith(" stopping"):
                on_outcome("ok", "stop_requested")
            elif heading == f"🚫 Job {parts[1]} cancelled":
                on_outcome("ok", "cancelled")
            else:
                on_outcome("noop", "already_finished")
        return result
    except (ValueError, FileNotFoundError):
        if on_outcome:
            on_outcome("refused", "not_found")
        return f"❓ Job not found\nJob: {parts[1]}\nSee /jobs."


def jobs_summary(tz_name=None, now=None):
    """/jobs and agent-dev list: running, queued (with their place in line), the last few finished (newest
    finish first)."""
    jobs = list_jobs()
    if not jobs:
        return "🛠 Dev jobs\nNo jobs yet."
    running = running_jobs(jobs)
    queued = queue_order(jobs)  # the order main() runs them: sync jobs first
    finished = sorted((j for j in jobs if j not in running and j not in queued),
                      key=lambda j: j.get("finished") or j.get("created") or "", reverse=True)[:RECENT_FINISHED]
    try:
        _, waits = startable(jobs, leases.mem_available_mb())
    except Exception:  # noqa: BLE001  (a settings or /proc problem mustn't break /jobs)
        waits = {}
    cards = [job_card(j, now, tz_name) for j in running]
    cards += [job_card(j, now, tz_name, position=n, waits=waits.get(j["id"])) for n, j in enumerate(queued, 1)]
    cards += [job_card(j, now, tz_name) for j in finished]
    return "🛠 Dev jobs\n\n" + "\n\n".join(cards)


# --- Shell helpers -----------------------------------------------------------

class JobError(Exception):
    """A job failure with an optional reason for recovery."""

    def __init__(self, msg, reason=None):
        super().__init__(msg)
        self.reason = reason


class Cancelled(Exception):
    pass


def git(cwd, *args, check=True):
    """git in cwd; writes to a clone's shared .git (dev_job_leases.LOCKED_GIT) under the repo's lock."""
    if leases.needs_git_lock(args):
        try:
            with leases.git_lock(leases.repo_name(str(cwd))):
                p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=300)
        except TimeoutError as e:
            raise JobError(f"git {args[0]}: {e}") from None
    else:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=300)
    if check and p.returncode != 0:
        raise JobError(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()[-400:]}")
    return p.stdout.strip()


def github_repo(repo_dir):
    url = git(repo_dir, "remote", "get-url", "origin")
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(\.git)?$", url)
    if not m:
        raise JobError(f"origin isn't a GitHub repo: {url}")
    return m.group(1)


def default_branch(repo_dir):
    ref = git(repo_dir, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    return ref.split("/", 1)[1] if "/" in ref else "main"


def share_venv(repo_dir, worktree):
    """Link the clone's .venv (make dev) into a job worktree, so `make validate` works there
    without a fresh 250 MB install per job. .gitignore's `.venv` keeps the link out of commits."""
    venv = repo_dir / ".venv"
    if venv.is_dir() and not (worktree / ".venv").exists():
        (worktree / ".venv").symlink_to(venv)


def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:40].rstrip("-") or "change"


def set_git_identity(repo_dir, worktree, identity):
    """Commit as `identity` in this worktree only (per-worktree config; the clone's own identity is untouched)."""
    name, email = identity
    set_worktree_config(git, repo_dir, worktree, (("user.name", name), ("user.email", email)))


def delete_local_branch(repo_dir, job, note=log):
    """Delete a finished job's local branch (its worktrees must be gone). Never the remote branch: the
    PR lives there. Kept when it has commits that aren't on origin (e.g. a failed push), so no work is lost."""
    branch = job.get("branch")
    if not branch:
        return
    ref = f"refs/heads/{branch}"
    try:
        if ref not in git(repo_dir, "for-each-ref", "--format=%(refname)", ref).splitlines():
            return
        if git(repo_dir, "rev-list", "--max-count=1", ref, "--not", "--remotes=origin"):
            job_action(job, "delete_local_branch", "refused", "unpushed_commits")
            note(f"kept local branch {branch}: it has commits that aren't on origin")
            return
        git(repo_dir, "branch", "-D", branch)
    except Exception:  # noqa: BLE001  (cleanup logs the error and keeps the branch)
        job_action(job, "delete_local_branch", "error", "git_error")
        raise
    job_action(job, "delete_local_branch", "ok")
    note(f"deleted local branch {branch} (the remote branch stays)")


def remove_checkouts(job, note=log):
    """After a job: remove its worktrees, then its local branch (delete_local_branch). Never raises."""
    repo_dir = WORKSPACE / job["repo"]
    root = WORKTREES / job["id"]
    try:
        for d in ("review", "dev"):
            if (root / d).exists():
                git(repo_dir, "worktree", "remove", "--force", str(root / d), check=False)
        git(repo_dir, "worktree", "prune", check=False)
        try:
            root.rmdir()
        except OSError:
            pass
        delete_local_branch(repo_dir, job, note)
    except Exception as e:  # noqa: BLE001  (missing clone, git timeout: cleanup mustn't fail the worker)
        note(f"cleanup: {str(e)[:300]}")


# --- Agent turns -------------------------------------------------------------

# Generic job rules, read fresh for every job (a deploy changes them without a worker restart).
# Repo-specific rules come from the target repo's own AGENTS.md / CLAUDE.md, which the rules tell
# both agents to read.
DEV_RULES_FILE = RA_ROOT / "lib/prompts/dev-job-rules.md"
REVIEW_RULES_FILE = RA_ROOT / "lib/prompts/review-rules.md"
# Prompts of the sync steps (lib/devjobs/dev_job_sync.py): the sync turn, the fix turn after a failed repo check and
# the review of a merge resolution; and the re-ask for a review turn that ended without its verdict.
PROMPT_FILES = {"sync": RA_ROOT / "lib/prompts/dev-job-sync.md", "check_fix": RA_ROOT / "lib/prompts/dev-job-check-fix.md",
                "review_merge": RA_ROOT / "lib/prompts/review-merge.md", "verdict": RA_ROOT / "lib/prompts/review-verdict.md"}


def load_rules(path, **values):
    """A rules file with its {NAME} placeholders filled in (branch -> {BRANCH}, as lib/prompts/agent-tasks.md)."""
    text = path.read_text()
    for name, value in values.items():
        text = text.replace("{" + name.upper() + "}", value)
    return text


class Runner(ContinueSteps, SalvageSteps, SyncSteps, ReviewSteps, LeaseSteps):
    def __init__(self, job, tg, chat_id, owner=None):  # owner: the owner's chat; updates: lib/chat/dev_chat.py
        self.job, self.tg, self.chat_id, self.owner = job, tg, chat_id, owner
        self.deadline = time.monotonic() + JOB_TIMEOUT
        self.logf = (JOBS_DIR / f"{job['id']}.log").open("a")
        # Where the job is, for salvage(): phase ("dev" | "review" | "fix" | "sync", round), the dev worktree,
        # the PR client, the last PR description and review result.
        self.phase, self.dev_dir, self.base_ref, self.gh, self.summary, self.result = None, None, None, None, "", None
        self.repo_dir = self.review_dir = self.base = self.branch = self.pr_number = None
        self.dev_rules = self.review_rules = self.review_session = None
        self.last_texts = []  # every assistant message of the last agent turn (provider_chat "texts"), if given

    def _git(self, cwd, *args, check=True):
        return git(cwd, *args, check=check)

    def push_branch(self, cwd, branch, stage, *, upstream=False):
        options = ("-u",) if upstream else ()
        try:
            self._git(cwd, "push", "--quiet", *options, "origin", branch)
        except Exception:  # noqa: BLE001  (Git failures include timeouts and process errors)
            job_action(self.job, "push", "error", "git_error", stage=stage)
            raise
        job_action(self.job, "push", "ok", stage=stage)

    def _list_jobs(self):  # for LeaseSteps (lib/devjobs/dev_job_leases.py)
        return list_jobs()

    def _load_job(self, job_id):
        return load_job(job_id)

    def load(self, name, **values):
        return load_rules(PROMPT_FILES[name], **values)

    def note(self, msg):
        self.logf.write(f"[{now_iso()}] {msg}\n")
        self.logf.flush()
        log(f"job {self.job['id']}: {msg.splitlines()[0] if msg else ''}")

    def tell(self, title, *lines, emoji="🛠", head=None):
        """A job update: "<emoji> Job <id> <title>" (or "<emoji> <head>") + "Label: value" lines (telegram_format)."""
        msg = notice(head or f"Job {self.job['id']} {title}", *lines)
        self.note(msg)
        if self.tg:
            dev_chat.send(self.tg, self.chat_id, f"{emoji} {msg}", self.owner, self.job["id"])

    def update(self, **kw):
        self.job.update(kw)
        save_job(self.job)

    def fail(self, msg, reason=None):
        raise JobError(msg, reason=reason)

    def check_cancel(self):
        if cancelled(self.job["id"]):
            raise Cancelled()

    def agent_turn(self, session, text, workdir, rules, readonly=False):
        """One provider_chat turn in workdir; returns (session_id, text). Killable by cancel/timeout.
        Every turn of a job shares the job's trace id (RA_TRACE_ID) and writes one turn trace event."""
        self.check_cancel()
        job = self.job
        ensure_job_trace(job)
        started, state = time.monotonic(), {"outcome": "error", "reason": None, "out": "", "session": None}
        try:
            sid, reply = self._agent_turn(session, text, workdir, rules, readonly, state)
            state["outcome"] = "ok"  # _agent_turn already noted the session id
            return sid, reply
        except Cancelled:
            state.update(outcome="aborted", reason="cancelled")
            raise
        finally:
            role = "review" if readonly else "sync" if self.phase and self.phase[0] == "sync" else "dev"
            tracing.write_turn(job["trace_id"], "dev_job", job.get("agent"), state["outcome"],
                               tracing.metrics_from_reply(state["out"]), session_id=state["session"],
                               account=job_account(job), role=role, resumed=bool(session),
                               round=job.get("round") or 0, job_id=job.get("id"), message_chars=len(text or ""),
                               reason=state["reason"], wall_ms=int((time.monotonic() - started) * 1000))

    def wait_killable(self, p, text=None, limit=None):
        """communicate() in short slices: keeps draining the pipes (a full pipe would hang the process)
        while checking for cancel, the job deadline and `limit` (a time.monotonic() value) in between; the
        process group is killed on any of them. -> (stdout, stderr), or None when `limit` passed first.
        Cancel -> Cancelled; the job deadline -> JobError reason "timeout"."""
        pending_input = text
        while True:
            try:
                return p.communicate(input=pending_input, timeout=2)
            except subprocess.TimeoutExpired:
                pending_input = None
            late = limit is not None and time.monotonic() > limit
            if cancelled(self.job["id"]) or time.monotonic() > self.deadline or late:
                os.killpg(p.pid, signal.SIGTERM)
                try:
                    p.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.communicate()
                self.check_cancel()
                if time.monotonic() <= self.deadline:
                    return None
                raise JobError(f"job took longer than {JOB_TIMEOUT // 60} min", reason="timeout")

    def _agent_turn(self, session, text, workdir, rules, readonly, state):
        agent = self.job["agent"]
        # RA_REPLY_TEXTS: reviews get every assistant message of the turn ("texts"), for the verdict (review_turn).
        extra = dict(RA_INSTRUCTIONS=rules, RA_AGENT=agent, RA_WORKDIR=str(workdir), RA_TRACE_ID=self.job["trace_id"],
                     RA_READONLY="1" if readonly else "", RA_REPLY_TEXTS="1" if readonly else "",
                     RA_CHAT_ID="", RA_USER_ID="", RA_CONV_ID="", RA_CLI_GUARD=str(cli_guard.ensure(CLI_GUARD_DIR)))
        self.last_texts = []
        try:
            p = accounts.start_chat(agent, job_account(self.job), session, extra, RA_ROOT)
        except ValueError as e:
            raise JobError(str(e)) from None
        try:
            out_s, err_s = self.wait_killable(p, text)
        except JobError:
            state["reason"] = "timeout"
            raise
        state["out"] = out_s
        lines = [ln for ln in out_s.strip().splitlines() if ln.startswith("{")]
        if not lines:
            state["reason"] = "provider_error"
            raise JobError(f"{agent} failed (exit {p.returncode}): {(err_s or out_s).strip()[-400:]}")
        out = json.loads(lines[-1])
        state["session"] = out.get("session_id")
        if out.get("error"):  # provider_chat's "limited" flag: the usage limit (as the bridge's reply_outcome)
            state.update({"outcome": "limited"} if out.get("limited") else {"reason": "provider_error"})
            raise JobError(f"{agent} error: {out['error']}", reason="limited" if out.get("limited") else None)
        texts = out.get("texts")
        self.last_texts = [t for t in texts if isinstance(t, str)] if isinstance(texts, list) else []
        return out.get("session_id"), out.get("text") or ""

    def run(self):
        job = self.job
        repo_dir = WORKSPACE / job["repo"]
        if not (repo_dir / ".git").exists():
            raise JobError(f"no git repo at {repo_dir}")
        git(repo_dir, "fetch", "--quiet", "origin")
        base = default_branch(repo_dir)
        base_ref = f"origin/{base}"
        gh_repo = github_repo(repo_dir)
        root = WORKTREES / job["id"]
        dev_dir, review_dir = root / "dev", root / "review"
        root.mkdir(parents=True, exist_ok=True)
        auth = GitHubAuth(gh_repo, self.note)
        gh = GitHub(auth, gh_repo) if auth.mode else None
        cont, pr = job.get("continues"), None
        if cont:
            branch, pr = self.checkout_continued(repo_dir, gh, base, dev_dir)
        else:
            branch = f"agent/{slugify(job.get('title') or job['task'])}-{job['id']}"
            git(repo_dir, "worktree", "add", "--quiet", "-b", branch, str(dev_dir), base_ref)
        share_venv(repo_dir, dev_dir)
        self.merge_settings(repo_dir, dev_dir)  # zdiff3 + rerere (lib/devjobs/dev_job_sync.py)
        self.update(branch=branch, base=base, base_sha=git(repo_dir, "rev-parse", base_ref))
        self.dev_dir, self.base_ref, self.gh = dev_dir, base_ref, gh
        self.repo_dir, self.review_dir, self.base, self.branch = repo_dir, review_dir, base, branch
        identity = auth.git_identity()
        if identity:
            try:
                set_git_identity(repo_dir, dev_dir, identity)
                self.update(git_identity=identity[0])
                self.note(f"commits as {identity[0]}")
            except JobError as e:
                self.note(f"couldn't set the commit identity ({e}); commits keep the default identity")
        self.tell("started", ("Repo", job["repo"]), ("Branch", branch),
                  ("Continues", continues_label(cont) if cont else None))

        dev_rules = load_rules(DEV_RULES_FILE, branch=branch, repo=gh_repo)
        try:
            import agent_memory  # same directory; lazy, a memory bug mustn't stop the job
            dev_rules = agent_memory.with_memory(job["agent"], dev_rules)
        except Exception as e:  # noqa: BLE001
            self.note(f"shared memory section skipped: {e}")
        self.dev_rules = dev_rules
        self.review_rules = load_rules(REVIEW_RULES_FILE, branch=branch, repo=gh_repo, base_ref=base_ref)
        last_comment = None
        if cont:
            # Review the branch as it stands, after a sync turn if it conflicts with the default branch.
            created = False
            if pr is None:
                pr, created = self.continued_pr()
            if pr:
                self.record_pr(pr)
                self.verify_pr("continue", pr)
                summary = pr.get("body") or ""
                if not job.get("sync") and not created:
                    last_comment = self.pr_last_comment(gh, self.pr_number)
                    self.pr_comment(self.pr_number, continued_comment(job, base, merge_conflicts(dev_dir, base_ref)),
                                    stage="continue")
            else:
                summary = ""
            self.summary = summary
        else:
            self.phase = ("dev", 0)
            dev_session, summary = self.agent_turn(None, f"Task:\n{job['task']}", dev_dir, dev_rules)
            # dev_session: the first round's; dev_sessions: one per dev turn (round 0, then each fix round).
            self.update(dev_session=dev_session, dev_sessions=[dev_session])
            self.note(f"dev:\n{summary}")
            self.summary = summary
            if not git(dev_dir, "rev-list", f"{base_ref}..HEAD"):
                raise JobError(f"the dev agent made no commits. It said:\n{summary[:1500]}")

            self.lease_check("push")  # the changed files inside the lease, or wait (lib/devjobs/dev_job_leases.py)
            self.push_branch(dev_dir, branch, "initial", upstream=True)
            if gh:
                if extract_pr_body(summary) is None:
                    self.note("dev reply lacks the PR body headings; wrapping it under ## What")
                try:
                    pr = gh.open_pr(branch, base, job.get("title") or shorten(job["task"], 70), pr_body(summary, job))
                except Exception:  # noqa: BLE001  (HTTP, transport or token refresh)
                    job_action(job, "open_pr", "error", "github_error")
                    raise
                job_action(job, "open_pr", "ok", pr=pr["number"])
                self.record_pr(pr)
            else:
                job_action(job, "open_pr", "refused", "no_github_identity")
                self.update(compare_url=f"https://github.com/{gh_repo}/compare/{base}...{branch}")
        if job.get("sync"):
            return self.run_sync_job()
        self.tell("in review", ("Link", job.get("pr_url") or job.get("compare_url")))

        verdict = None
        for rnd in range(1, MAX_ROUNDS + 1):
            self.update(round=rnd)
            # The fresh default branch: a sync turn first when the branch conflicts with it (lib/devjobs/dev_job_sync.py).
            sync = self.ensure_synced(rnd)
            self.review_checkout()
            if rnd == 1 and cont:
                ask = continued_review_prompt(job, branch, base_ref, self.pr_number, summary, last_comment, MAX_ROUNDS)
            elif rnd == 1:
                ask = (f"Task the change is for:\n{job['task']}\n\nReview round {rnd} of {MAX_ROUNDS}.\n\n"
                       f"PR description by the dev agent:\n{summary}")
            else:
                ask = (f"Review round {rnd} of {MAX_ROUNDS}: the dev agent pushed fixes for your findings. "
                       f"Review the whole change again (git diff {base_ref}...HEAD). Dev agent says:\n{summary}")
            ask += (f"\n\n{self.merge_note(sync)}" if sync else "") + f"\n\nMerge check: {self.merge_check()}"
            result = self.review_turn(rnd, ask)  # JobError when there's no verdict, even after the re-ask
            verdict = result["verdict"]
            self.update(verdict=verdict)
            if verdict == "approve":
                self.tell(f"review {rnd} approved", emoji="✅")
                break
            if rnd == MAX_ROUNDS:
                self.tell(f"review {rnd} has findings", f"Stopping after {MAX_ROUNDS} rounds.", emoji="⚠️")
                break
            self.tell(f"review {rnd} has findings", ("Findings", len(result["findings"])), "The dev agent is fixing them.",
                      emoji="🔁")
            head = git(dev_dir, "rev-parse", "HEAD")
            # A fresh dev session per fix round (module docstring, step 5): the prompt carries everything.
            ask = self.fix_prompt(rnd, dev_dir, base_ref, branch, summary, result)
            self.phase = ("fix", rnd)
            fix_session, summary = self.agent_turn(None, ask, dev_dir, dev_rules)
            self.update(dev_sessions=(job.get("dev_sessions") or []) + [fix_session])
            self.note(f"dev fix {rnd}:\n{summary}")
            self.publish_fix(dev_dir, branch, head, gh, self.pr_number, summary)
            self.summary = summary
        if verdict == "approve":
            self.final_check()  # the default branch may have moved since the last round (lib/devjobs/dev_job_sync.py)
        self.phase = None
        return verdict, result

    def review_checkout(self):
        """A fresh checkout of the branch tip for the reviewer, so it can't see or keep dev leftovers."""
        git(self.repo_dir, "worktree", "remove", "--force", str(self.review_dir), check=False)
        git(self.repo_dir, "worktree", "add", "--quiet", "--detach", str(self.review_dir), self.branch)
        share_venv(self.repo_dir, self.review_dir)

    def record_pr(self, pr):
        self.pr_number = pr["number"]
        self.update(pr_url=pr["html_url"], pr_number=self.pr_number)

    def pr_comment(self, number, body, *, stage):
        """A continue, salvage or sync note. Never fails the job."""
        if not (self.gh and number):
            job_action(self.job, "comment", "refused", "no_pr" if not number else "no_github_identity", stage=stage)
            return False
        try:
            self.gh.comment(number, body)
        except Exception as e:  # noqa: BLE001
            job_action(self.job, "comment", "error", "github_error", stage=stage, pr=number)
            self.note(f"couldn't comment on the PR: {str(e)[:300]}")
            return False
        job_action(self.job, "comment", "ok", stage=stage, pr=number)
        return True

    def fix_prompt(self, rnd, dev_dir, base_ref, branch, summary, result):
        """Self-contained prompt for the new dev session of fix round `rnd`: the task, where the work
        is and how to see it (plus the commits and diffstat so far), the previous PR description and
        the reviewer's findings in full."""
        def inline(*args):
            out = git(dev_dir, *args, check=False)
            if len(out) > FIX_CONTEXT_CHARS:
                out = out[:FIX_CONTEXT_CHARS].rstrip() + "\n… (cut; run the command for the rest)"
            return out or "(none)"

        return (
            f"Task:\n{self.job['task']}\n\n"
            f"This is fix round {rnd} of at most {MAX_ROUNDS - 1}, after review round {rnd} of {MAX_ROUNDS}. "
            f"An earlier dev session already did the task on branch `{branch}`, which is checked out in "
            "your current directory, and a reviewer asked for changes. You start without that session's "
            f"memory: before changing anything, look at what was done with `git log {base_ref}..HEAD` and "
            f"`git diff {base_ref}...HEAD`, and read the files involved.\n\n"
            f"Commits so far (git log --oneline {base_ref}..HEAD):\n{inline('log', '--oneline', f'{base_ref}..HEAD')}\n\n"
            f"Files changed (git diff --stat {base_ref}...HEAD):\n{inline('diff', '--stat', f'{base_ref}...HEAD')}\n\n"
            f"PR description from the previous round:\n{extract_pr_body(summary) or summary}\n\n"
            f"The reviewer's findings (review round {rnd}):\n{format_findings(result)}\n\n"
            "Fix what you agree with, commit on this branch, and say briefly what you changed and what you "
            "disagree with (and why). After that, end your reply with the updated PR body for the whole "
            "change as it now stands, in the same format (## Why, ## What, ## Validation, ## Deployment), "
            "starting at the ## Why heading. A fix to the PR description alone needs no commit.")

    def publish_fix(self, dev_dir, branch, head, gh, pr_number, reply):
        """After a dev fix turn: push new commits, if any, and update the PR description either way
        (a finding may be about the description alone)."""
        if git(dev_dir, "rev-parse", "HEAD") == head:
            self.note("dev agent made no new commits")
        else:
            self.lease_check("push")
            self.push_branch(dev_dir, branch, "fix")
        self.refresh_pr_body(gh, pr_number, reply)

    def refresh_pr_body(self, gh, pr_number, reply):
        """PATCH the PR description with the PR body at the end of a dev fix reply. Never fails the job."""
        if not (gh and pr_number):
            return
        body = extract_pr_body(reply)
        if not body:
            self.note("dev fix reply has no updated PR body; PR description left as it was")
            return
        if self.patch_pr_body(gh, pr_number, pr_body(body, self.job), stage="fix"):
            self.note("PR description updated")

    def patch_pr_body(self, gh, number, body, *, stage):
        try:
            gh.update_pr_body(number, body)
        except Exception as e:  # noqa: BLE001
            job_action(self.job, "update_pr_body", "error", "github_error", stage=stage, pr=number)
            self.note(f"couldn't update the PR description: {str(e)[:300]}")
            return False
        job_action(self.job, "update_pr_body", "ok", stage=stage, pr=number)
        return True

    def gh_repo(self):
        return self.gh.repo if self.gh else github_repo(WORKSPACE / self.job["repo"])

    def cleanup(self):
        remove_checkouts(self.job, self.note)
        self.logf.close()


# --- Worker ------------------------------------------------------------------

def elapsed_ms(job, start, end):
    started = dev_job_cards.parse_time(job.get(start))
    finished = dev_job_cards.parse_time(job.get(end))
    if started is None or finished is None or finished < started:
        return None
    return int((finished - started).total_seconds() * 1000)


def run_job(job, tg, default_chat):
    if not claim(job):
        return
    runner = Runner(job, tg, job.get("chat_id") or default_chat, default_chat)
    runner.lease_event("grant", globs=len(job["lease"]), whole=leases.WHOLE_REPO in job["lease"])
    try:
        verdict, result = runner.run()
        target = job.get("pr_url") or job.get("compare_url")
        published_approval = (verdict == "approve" and job.get("pr_number") and job.get("pr_url")
                              and job.get("review_published"))
        if published_approval:
            runner.verify_pr("final")
    except NeedsAttention as e:
        # Done, but not mergeable without the owner (lib/devjobs/dev_job_sync.py): never "Merge, then /deploy".
        finish_job(job, "done", "error", "needs_attention", verdict="needs attention", attention=str(e),
                   conflicts=e.files)
        runner.tell("needs attention", ("Reason", str(e)), ("Conflicts", files_line(e.files) if e.files else None),
                    ("Link", job.get("pr_url") or job.get("compare_url")),
                    e.details, "Not ready to merge: the branch must merge cleanly first.", emoji="⚠️")
    except Cancelled:
        finish_job(job, "cancelled", "ok", "cancelled")
        runner.tell("cancelled", ("Branch", f"{job['branch']} (stays on GitHub)" if job.get("branch") else None),
                    emoji="🚫")
    except Exception as e:  # noqa: BLE001
        try:
            salvaged = runner.salvage(e)  # before cleanup removes the worktree (module docstring)
        except Exception as e2:  # noqa: BLE001  (salvage never masks the job's own error)
            runner.note(f"salvage failed: {str(e2)[:300]}")
            salvaged = None
        reason = e.reason if isinstance(e, JobError) and e.reason in (
            "timeout", "limited", "pr_lookup", "pr_creation", "review_publication", "pr_closed",
            "pr_head_changed", "pr_base_mismatch",
        ) else "job_failed"
        finish_job(job, "failed", "error", reason, error=str(e)[:2000])
        job_failures.report(job, runner.note)  # the bridge's investigation turn
        if salvaged:
            runner.tell("failed", ("Reason", str(e)[:1500]), ("Salvaged", salvaged),
                        ("Link", job.get("pr_url") or job.get("compare_url")),
                        f"To finish it, ask for a dev job that continues it ({continue_hint(job)}).", emoji="❌")
        elif getattr(e, "reason", None) in ("pr_lookup", "pr_creation", "review_publication"):
            runner.tell("failed", ("Reason", str(e)), ("Link", job.get("pr_url") or job.get("compare_url")),
                        ("Retry", continue_hint(job)), "Check GitHub access before retrying.", emoji="❌")
        elif getattr(e, "reason", None) in ("pr_closed", "pr_head_changed", "pr_base_mismatch"):
            runner.tell("failed", ("Reason", str(e)), ("Link", job.get("pr_url")),
                        ("Retry", continue_hint(job) if e.reason != "pr_closed" else None), emoji="❌")
        else:
            runner.tell("failed", ("Reason", str(e)[:1500]), emoji="❌")
    else:
        finish_job(job, "done", "ok")
        review_note = ("GitHub PR credentials were unavailable. The review was not published."
                       if not job.get("pr_number") else "The review was not published to GitHub.")
        pr = f"PR #{job['pr_number']}" if job.get("pr_number") else "The branch"
        if job.get("sync"):  # lib/devjobs/pr_sync.py's sync job
            clean = verdict == "clean"
            detail = "Nothing to sync." if clean else "Ready to merge." if published_approval else review_note
            runner.tell(None, ("Job", job["id"]), ("Link", target), detail,
                        emoji="✅", head=f"{pr} merges cleanly" if clean else f"{pr} synced")
        elif published_approval:
            runner.tell("done", ("Review", f"approved after {job['round']} round(s)"), ("Link", target),
                        "Merge, then /deploy.", emoji="✅")
        elif verdict == "approve":
            runner.tell("review complete", ("Review", f"approved after {job['round']} round(s)"), ("Link", target),
                        review_note, emoji="⚠️")
        else:
            runner.tell("done with findings", ("Review", f"still has findings after {MAX_ROUNDS} rounds"),
                        ("Link", target), None if job.get("review_published") else review_note,
                        format_findings(result)[:2500], emoji="⚠️")
    finally:
        status = job.get("status")
        if status in ("done", "failed", "cancelled"):
            tracing.write_action("dev_job", "dev_job.timing", "error" if status == "failed" else "ok",
                                 trace_id=job["trace_id"], job_id=job["id"], status=status,
                                 queue_ms=elapsed_ms(job, "created", "started"),
                                 duration_ms=elapsed_ms(job, "started", "finished"))
        runner.cleanup()
        leases.unmark_active(JOBS_DIR, job["id"])
        leases.drop_pauses(job["id"])
        (JOBS_DIR / f"{job['id']}.cancel").unlink(missing_ok=True)


# The worker loop (threads, scheduling, early check, restart after a deploy): lib/devjobs/dev_job_worker.py.
spawn, early_check, main = dev_job_worker.spawn, dev_job_worker.early_check, dev_job_worker.main
telegram, code_hash = dev_job_worker.telegram, dev_job_worker.code_hash


if __name__ == "__main__":
    sys.exit(main())
