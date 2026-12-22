#!/usr/bin/env python3
"""Background dev jobs: a dev agent writes a change, a reviewer agent reviews it.

Runs on the host as the agent user, via remote-agent-jobs.service, separate from
the Telegram chat bridge so chatting isn't blocked while a job runs. Up to dev_jobs_parallel (default 2) jobs at
once, one thread each (lib/devjobs/dev_job_worker.py), on file-scope leases (lib/devjobs/dev_job_leases.py).
Queue order (queue_order): sync jobs (lib/devjobs/pr_sync.py), continuations, then new jobs, oldest first in each group.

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
     description. Repeat until approval or the round limit.
     A fresh session, not a resumed one: a resumed dev session re-reads its whole first-round context (~170k tokens) on every step, which
     made fix rounds cost more than the first round. The reviewer keeps resuming its own session
     (small context, and it remembers its earlier findings).
Dev and reviewer sessions get RA_CLI_GUARD (lib/cli_guard.py): a directory of stubs named after the
other agent CLIs that refuse to run; providers put it first on the agent's PATH and may add their
own deny rules (claude: --disallowedTools). Jobs don't hand work to other agents; built-in
subagents (e.g. Claude's Agent tool) stay available.
The PR description is the dev agent's final reply in a fixed format (## Why / What / Validation /
Deployment, see lib/prompts/dev-job-rules.md); a reply without it is wrapped, never a reason to fail the job.
It never merges, never pushes the default branch and never deploys: the owner merges the PR and runs /deploy.

Mergeable: lib/devjobs/dev_job_sync.py (sync turns against the fresh default branch, "needs attention"). Open agent/* PRs
that start to conflict later are lib/devjobs/pr_sync.py's (GitHub webhook + bridge start), not the job's.

Deadline: one timeout for the whole job (dev + every review and fix round). A timeout or usage limit in
an agent turn is salvaged before cleanup (Runner.salvage()), and agent-dev --continue starts a job on
an existing agent/* branch at review round 1, reusing its open PR or opening one when credentials are
available. Recovery helpers are in lib/devjobs/dev_job_recovery.py; --review-only is dev_job_steps.py's.

Failure (lib/devjobs/job_failures.py): a job that ends "failed" (an error, a salvaged timeout or usage limit, or a
worker restart mid-job) is spooled for one read-only investigation turn in the chat bridge; never cancelled
or done jobs. job["origin"] (agent-dev) is the chat conversation that queued it, which the bridge resumes.

Routing: a new job records its profile pin and route; from its first dev turn, dev and reviewer use that login.

Job files live in ~/.local/state/remote-agent/jobs/ (<id>.json, <id>.log).
"""

import json
import pathlib
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))  # host/lib (run as a script from its package dir)
import accounts  # same directory
import cli_guard
from chat import chat_turn, dev_chat, owner_notice  # noqa: F401  (worker uses dev_chat)
from chat.chat_reply import parse_reply
# GitHub identity + PR client; re-exported (other code and agent notes use dev_jobs.GitHubAuth(repo).token()).
from devjobs.github_auth import GitHub, GitHubAuth  # noqa: F401
import host_config  # same directory
from tracing import tracing
from devjobs import dev_job_cards, dev_job_gates, dev_job_git, loop_controller, loop_recovery
from devjobs.dev_job_gates import queue_order, running_jobs, startable  # noqa: F401 (CLI and worker)
# Root-signed jobs: queue_job (agent-dev, Retry, Sync) and root_checked (main(), before a job runs).
from devjobs.job_queue import (apply_control, claim, ensure_job_trace, finish_job, immediate_stop, job_action,  # noqa: F401
                               queue_job, request_cancel, root_checked, trace_cancel_refusal, trace_job_timing)
from devjobs.dev_job_cards import job_account, job_card, local_tz_name  # noqa: F401  (agent-dev: local_tz_name)
from chat.notice_format import Detailed
from ra_common.text import clip_units
# PR bodies + review verdicts; re-exported for the bridge and tests (dev_jobs.pr_body, parse_review, ...).
from devjobs.dev_job_pr import (FOLLOWUPS_SECTION, PR_FOOTER, PR_SECTIONS, blocking_findings,  # noqa: F401
                              extract_pr_body, finding_texts, format_findings, has_pr_sections, parse_review, pr_body)
# Review turns: the verdict from the whole turn or one re-ask, posted on the PR.
from devjobs.dev_job_review import ReviewSteps, format_review  # noqa: F401
# Salvage/continue helpers; re-exported for bin/agent-dev and tests (dev_jobs.parse_continue_ref, ...).
from devjobs.dev_job_recovery import (JOB_BRANCH_PREFIX, ContinueSteps, SalvageSteps,  # noqa: F401
                              check_job_branch, continue_hint,
                              continues_label, find_earlier_job, merge_conflicts, new_job,
                              origin_from_env, parse_continue_ref, salvage_comment, uncommitted_files)
# Keeping the branch mergeable with the fresh default branch (sync turns, final check, sync jobs).
from devjobs.dev_job_sync import NeedsAttention, SyncSteps, set_worktree_config
from devjobs import job_failures
from devjobs import dev_job_leases as leases
from devjobs.dev_job_leases import LeaseSteps
from devjobs.dev_job_git import JobError, git, github_repo_from_url
from devjobs.dev_job_steps import JobSteps
from devjobs.dev_job_routing import RouteSteps, SafeStartFailure, route_fields
from devjobs import dev_job_worker
from ra_common.signed import job_branch
from ra_common import user_settings

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
HOME = pathlib.Path.home()
JOBS_DIR = HOME / ".local/state/remote-agent/jobs"
# Running jobs: one marker per job in JOBS_DIR/active/ (dev_job_leases.mark_active); agentctl (idle auto-stop,
# deploy restarts), ra-sleep and /host read them.
WORKTREES = HOME / ".local/state/remote-agent/worktrees"
WORKSPACE = HOME / "workspace"
ID_RE = re.compile(r"^[a-z0-9]{6}$")
# Stubs that stand in for the other agent CLIs in dev-job sessions (RA_CLI_GUARD, lib/cli_guard.py).
CLI_GUARD_DIR = HOME / ".local/state/remote-agent/cli-guard"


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


def next_job(jobs):  # the first job in queue order, or None
    return next(iter(queue_order(jobs)), None)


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


def with_control_status(job):
    if job.get("status") in ("running", "queued"):
        if cancelled(job["id"]):
            try:
                timing = json.loads((JOBS_DIR / f"{job['id']}.cancel").read_text())
            except (ValueError, OSError):
                timing = "stop"
            return dict(job, stopping=timing if timing == "now" else "stop")
        try:
            requested = json.loads((JOBS_DIR / f"{job['id']}.rounds").read_text())
            if requested == "after-round":
                return dict(job, stop_after_round=True)
            if type(requested) is int and 1 <= requested <= dev_job_cards.MAX_DEV_ROUNDS:
                return dict(job, requested_rounds=requested)
        except (ValueError, OSError):
            pass
    return job


def describe(job, verbose=False, tz_name=None, now=None):
    """One job's card (lib/devjobs/dev_job_cards.py); verbose (/job <id>, agent-dev show): details + the log's tail."""
    jobs = list_jobs()
    _, waits = startable(jobs, leases.mem_available_mb()) if job.get("status") == "queued" else ([], {})
    state = dev_job_gates.load()
    held = job in dev_job_gates.held_leases(jobs, state)
    auto = dev_job_gates.auto_release_line(job, jobs, state) if held and verbose else None
    return dev_job_cards.describe(with_control_status(job), verbose, tz_name, now, JOBS_DIR / f"{job.get('id')}.log",
                                  waits=waits.get(job["id"]), held=held, auto_release=auto)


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
            if cmd == "/stopjob":
                job_action({}, "cancel", "refused", "missing_id")
            return f"ℹ️ {cmd}\nUsage: {cmd} <job id> (see /jobs)"
        if cmd == "/job":
            return Detailed.restore("🛠 Dev job\n" + describe(load_job(parts[1]), verbose=True, tz_name=tz_name))
        return request_cancel(parts[1], on_outcome=on_outcome)
    except (ValueError, FileNotFoundError):
        if on_outcome:
            on_outcome("refused", "not_found")
        return f"❓ Job not found\nJob: {parts[1]}\nSee /jobs."


@host_config.turn_settings()
def jobs_summary(tz_name=None, now=None):
    """/jobs and agent-dev list: running, queued (with their place in line), the last few finished (newest
    finish first)."""
    jobs = list_jobs()
    if not jobs:
        return "🛠 Dev jobs\nNo jobs yet."
    running = running_jobs(jobs)
    queued = queue_order(jobs)
    key = "dev_jobs_recent_count"
    count = host_config.operational_limit(key, user_settings.REGISTRY[key].default)
    finished = sorted((j for j in jobs if j not in running and j not in queued),
                      key=lambda j: j.get("finished") or j.get("created") or "", reverse=True)[:count]
    try:
        _, waits = startable(jobs, leases.mem_available_mb())
    except Exception:  # noqa: BLE001  (a settings or /proc problem mustn't break /jobs)
        waits = {}
    cards = [job_card(with_control_status(j), now, tz_name) for j in running]
    cards += [job_card(with_control_status(j), now, tz_name, position=n, waits=waits.get(j["id"])) for n, j in enumerate(queued, 1)]
    held_ids = {j["id"] for j in dev_job_gates.held_leases(jobs, dev_job_gates.load())}
    for j in finished:
        cards.append(job_card(with_control_status(j), now, tz_name, held=j["id"] in held_ids))
    return "🛠 Dev jobs\n\n" + "\n\n".join(cards)


# --- Shell helpers -----------------------------------------------------------

class Cancelled(Exception):
    pass


def github_repo(repo_dir):
    return github_repo_from_url(git(repo_dir, "remote", "get-url", "origin"))


def default_branch(repo_dir):
    ref = git(repo_dir, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    return ref.split("/", 1)[1] if "/" in ref else "main"


def share_venv(repo_dir, worktree):
    """Link the clone's .venv (make dev) into a job worktree, so `make validate` works there
    without a fresh 250 MB install per job. .gitignore's `.venv` keeps the link out of commits."""
    venv = repo_dir / ".venv"
    if venv.is_dir() and not (worktree / ".venv").exists():
        (worktree / ".venv").symlink_to(venv)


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
# Prompts for sync, check fixes, and reviews, including the re-ask when the reviewer gives no verdict.
PROMPT_FILES = {"sync": RA_ROOT / "lib/prompts/dev-job-sync.md", "check_fix": RA_ROOT / "lib/prompts/dev-job-check-fix.md",
                "turn_check_fix": RA_ROOT / "lib/prompts/dev-job-turn-check-fix.md",
                "review_merge": RA_ROOT / "lib/prompts/review-merge.md", "verdict": RA_ROOT / "lib/prompts/review-verdict.md",
                "review_rules": REVIEW_RULES_FILE, "review_memory": RA_ROOT / "lib/prompts/review-memory.md",
                "review_diff": RA_ROOT / "lib/prompts/review-diff.md",
                "review_receipts": RA_ROOT / "lib/prompts/review-receipts.md"}


def load_rules(path, **values):
    """A rules file with its {NAME} placeholders filled in (branch -> {BRANCH}, as lib/prompts/agent-tasks.md)."""
    text = path.read_text()
    for name, value in values.items():
        text = text.replace("{" + name.upper() + "}", value)
    return text


class Runner(JobSteps, ContinueSteps, SalvageSteps, SyncSteps, ReviewSteps, LeaseSteps, RouteSteps):
    def __init__(self, job, tg, chat_id, owner=None):  # owner: the owner's chat; updates: lib/chat/dev_chat.py
        self.job, self.tg, self.chat_id, self.owner = job, tg, chat_id, owner
        self.loop = loop_controller.start(job)
        self.timeout_minutes = job.get("timeout_minutes", user_settings.REGISTRY["dev_job_timeout_minutes"].default)
        self.deadline = time.monotonic() + self.timeout_minutes * 60
        self.logf = (JOBS_DIR / f"{job['id']}.log").open("a")
        # Where the job is, for salvage(): phase ("dev" | "review" | "fix" | "sync", round), the dev worktree,
        # the PR client, the last PR description and review result.
        self.phase, self.dev_dir, self.base_ref, self.gh, self.summary, self.result = None, None, None, None, "", None
        self.repo_dir = self.review_dir = self.base = self.branch = self.pr_number = None
        self.last_comment = self.review_session = None
        self.unread_patches = []
        self.init_route(job, RA_ROOT)
        self.pending_merge_review = None
        self.pending_step = None  # a checked fix may publish through defer_for_pr instead of publish_fix
        self.pending_review = False  # the last review normally travels with the job result
        self.check_line = None  # the runner's repo check after the last dev/fix turn, for the review (turn_check)
        self.followup_findings = []
        self.first_review_commit = None  # the commit review round 1 read, for the later rounds' prompts
        self.last_texts = []  # every assistant message of the last agent turn (provider_chat "texts"), if given

    def _git(self, cwd, *args, check=True):
        return git(cwd, *args, check=check)

    def _list_jobs(self):  # for LeaseSteps (lib/devjobs/dev_job_leases.py)
        return list_jobs()

    def load(self, name, **values):
        return load_rules(PROMPT_FILES[name], **values)

    def note(self, msg):
        self.logf.write(f"[{now_iso()}] {msg}\n")
        self.logf.flush()
        log(f"job {self.job['id']}: {msg.splitlines()[0] if msg else ''}")

    def tell(self, title, *lines, emoji="🛠", head=None, terminal=False, detail=None):
        """A job update: "<emoji> Job <id> <title>" (or "<emoji> <head>") + "Label: value" lines (notice_format)."""
        held = terminal and self.job in dev_job_gates.held_leases(list_jobs(), dev_job_gates.load())
        if held:
            lines = (dev_job_gates.hold_notice(self.job), "Release lets overlapping jobs start.", *lines)
        msg, detail = dev_job_cards.job_update(self.job, title, lines, head, detail)
        self.note(f"{msg}\n{detail.rstrip()}" if detail and detail.strip() else msg)  # no card delimiters in the log
        if self.tg:
            card = Detailed.build(f"{emoji} {msg}", clip_units(detail, 2500) if detail else "")
            dev_job_gates.send_update(self.job, self.tg, self.chat_id, self.owner, card, held)

    def update(self, **kw):
        self.job.update(kw)
        save_job(self.job)

    def fail(self, msg, reason=None):
        raise JobError(msg, reason=reason)

    def attempt(self, session, text, workdir, rules, readonly, sandbox):
        """One provider_chat turn in workdir; returns (session_id, text). Killable on timeout.
        Every turn of a job shares the job's trace id (RA_TRACE_ID) and writes one turn trace event."""
        self.check_cancel()
        job = self.job
        ensure_job_trace(job)
        started, state = time.monotonic(), {"outcome": "error", "reason": None, "out": "", "session": None,
                                           "sandbox": sandbox, "execution": None,
                                           "requested_model": self.review_model if readonly else self.model}
        try:
            state["execution"] = self.turn_execution(readonly)
            sid, reply = self._agent_turn(session, text, workdir, rules, readonly, state)
            state["outcome"] = "ok"  # _agent_turn already noted the session id
            return sid, reply
        finally:
            role = "review" if readonly else "sync" if self.phase and self.phase[0] == "sync" else "dev"
            metrics = tracing.metrics_from_reply(state["out"])
            tracing.write_turn(job["trace_id"], "dev_job", self.agent, state["outcome"], metrics, session_id=state["session"],
                               account=self.account, role=role, resumed=bool(session),
                               round=job.get("round") or 0, job_id=job.get("id"), message_chars=len(text or ""),
                               reason=state["reason"], wall_ms=int((time.monotonic() - started) * 1000),
                               requested_model=state["requested_model"], sandbox=sandbox, execution=state["execution"])
            if state["outcome"] == "ok" and (model := metrics.get("model") or state["requested_model"]):
                field = "run_review_model" if readonly else "run_dev_model"
                if job.get(field) != model:
                    self.update(**{field: model})

    def wait_killable(self, p, text=None, limit=None):
        """communicate() in short slices: keeps draining the pipes (a full pipe would hang the process)
        while checking deadlines and immediate stops. A local hint speeds up the next root check."""
        pending_input = text
        poll_at = time.monotonic() + 10
        while True:
            try:
                result = p.communicate(input=pending_input, timeout=2)
            except subprocess.TimeoutExpired:
                pending_input = None
            else:
                if immediate_stop(self.job):
                    chat_turn.kill_group(p, grace=10, wait=True)
                    raise Cancelled()
                return result
            now = time.monotonic()
            late = now > self.deadline or (limit is not None and now > limit)
            if not (late or now >= poll_at or cancelled(self.job["id"])):
                continue
            stop = immediate_stop(self.job)
            poll_at = now + 10
            if stop or late:
                chat_turn.kill_group(p, grace=10, wait=True)
                if stop:
                    raise Cancelled()
                if time.monotonic() <= self.deadline:
                    return None
                raise JobError(f"job took longer than {self.timeout_minutes} min", reason="timeout")

    def _agent_turn(self, session, text, workdir, rules, readonly, state):
        agent = self.agent
        launch = self.turn_launch_env(state)
        # RA_REPLY_TEXTS: reviews get every assistant message of the turn ("texts"), for the verdict (review_turn).
        # A dev turn can write the shared index. Keep its contents out of the reviewer's instructions.
        instructions = rules if readonly else self.with_dev_memory(rules)
        extra = dict(RA_INSTRUCTIONS=instructions, RA_AGENT=agent, RA_WORKDIR=str(workdir), RA_TRACE_ID=self.job["trace_id"],
                     RA_READONLY="1" if accounts.read_only(readonly) else "", RA_REPLY_TEXTS="1" if readonly else "",
                     RA_CHAT_ID="", RA_USER_ID="", RA_CONV_ID="", RA_CLI_GUARD=str(cli_guard.ensure(CLI_GUARD_DIR)),
                     TF_PLUGIN_CACHE_DIR=host_config.tf_plugin_cache())  # the agents' own `make validate`
        extra.update(launch,
                     RA_ORDERED_ROUTE="1" if self.ordered_start else None,
                     RA_UNATTENDED_ROUTE="1" if self.ordered_start else None,
                     RA_CODEX_SANDBOX=state["sandbox"],
                     RA_MODEL=self.model, RA_REVIEW_MODEL=self.review_model if readonly else None)
        self.last_texts = []
        try:
            p = accounts.start_chat(agent, self.account, session, extra, RA_ROOT)
        except (ValueError, OSError) as e:
            if self.ordered_start:
                state["reason"] = "start_failed"
                raise SafeStartFailure(str(e), "start_failed") from None
            raise JobError(str(e)) from None
        try:
            out_s, err_s = self.wait_killable(p, text)
        except Cancelled:
            state["reason"] = "cancelled"
            raise
        except JobError:
            state["reason"] = "timeout"
            raise
        state["out"] = out_s
        if self.ordered_start:
            _, message, limit = parse_reply(agent, p.returncode, out_s, err_s)
            retry = (limit or {}).get("safe_retry")
            if retry and not (readonly and retry == "model_refused"):
                state.update(reason=retry, outcome="limited" if retry == "quota" else "error")
                raise SafeStartFailure(message, retry)
        lines = [ln for ln in out_s.strip().splitlines() if ln.startswith("{")]
        if not lines:
            state["reason"] = "provider_error"
            raise JobError(f"{agent} failed (exit {p.returncode}): {(err_s or out_s).strip()[-400:]}")
        out = json.loads(lines[-1])
        state["session"] = out.get("session_id")
        if out.get("error"):  # provider_chat's "limited" flag: the usage limit (as the bridge's reply_outcome)
            reason = "model_refused" if out.get("model_refused") else "provider_error"
            state.update({"outcome": "limited"} if out.get("limited") else {"reason": reason})
            raise JobError(f"{agent} error: {out['error']}", reason="limited" if out.get("limited") else None)
        texts = out.get("texts")
        self.last_texts = [t for t in texts if isinstance(t, str)] if isinstance(texts, list) else []
        return out.get("session_id"), out.get("text") or ""

    def prepare(self, cont):
        """Prepare the shared dev and review worktrees before any turn."""
        job = self.job
        repo_dir = WORKSPACE / job["repo"]
        if not (repo_dir / ".git").exists():
            raise JobError(f"no git repo at {repo_dir}")
        if job.get("expected_repo"):
            gh_repo = dev_job_git.subscription_repo(repo_dir)
            if gh_repo.lower() != job["expected_repo"].lower():
                self.fail("The clone no longer matches the subscribed repository.", reason="pr_head_changed")
        else:
            gh_repo = github_repo(repo_dir)
        self.repo_dir = repo_dir
        git(repo_dir, "fetch", "--quiet", "origin")
        base = default_branch(repo_dir)
        base_ref = f"origin/{base}"
        root = WORKTREES / job["id"]
        dev_dir, review_dir = root / "dev", root / "review"
        root.mkdir(parents=True, exist_ok=True)
        auth = GitHubAuth(gh_repo, self.note)
        gh = GitHub(auth, gh_repo) if auth.mode else None
        pr = None
        if cont:
            branch, pr = self.checkout_continued(repo_dir, gh, base, dev_dir, cont)
        else:
            branch = job_branch(job)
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
        self.dev_rules = load_rules(DEV_RULES_FILE, branch=branch, repo=gh_repo)
        return pr

    def run(self):
        job = self.job
        cont = job.get("continues")
        self.check_cancel()
        pr = self.prepare(cont)
        self.tell("started", ("Repo", job["repo"]), ("Branch", self.branch),
                  ("Continues", continues_label(cont) if cont else None))
        self.loop = self.loop.refresh(job)
        loop_recovery.save(self, "started")
        return self.run_steps(pr)

    def run_steps(self, pr=None, result=None):
        job = self.job
        while True:
            step = self.loop.step
            if step.action == "review_only":
                return self.begin_review_only(pr)
            if step.action == "sync":
                self.begin_continuation(pr)
                return self.run_sync_job()
            if step.action in ("continue", "resume"):
                self.last_comment = self.begin_continuation(pr)
                prior = self.open_review() if self.pr_number and step.action == "continue" else None
                head = self._git(self.dev_dir, "rev-parse", "HEAD")
                self.loop = self.loop.refresh(job).complete(step, head=head,
                                                           verified_head=prior and prior["review_commit"])
                if self.loop.action == "fix":
                    self.update(previous_round=prior["published_round"])
                    result = {"summary": "Open findings from the previous review.", "findings": prior["open_findings"]}
                    self.result = result
                if self.pr_number:
                    loop_recovery.save(self, "continued", resume=True)
                    loop_recovery.take(job)
            elif step.action in ("dev", "fix"):
                if step.action == "dev":
                    self.run_dev()
                else:
                    self.report_pending_review(resume=True)
                    self.run_review_fix(step.round, self.summary, result)
                self.loop = self.loop.complete(step, head=self._git(self.dev_dir, "rev-parse", "HEAD")).refresh(job)
                if self.pending_step:
                    self.report_published_step(resume=True)
                elif self.pr_number:
                    loop_recovery.save(self, "developed", resume=True)
                    loop_recovery.take(job)
            elif step.action == "review":
                if step.round == 1:
                    self.tell("in review", ("Link", job.get("pr_url") or job.get("compare_url")))
                result = self.review_round(self.last_comment)
            elif step.action == "final_check":
                self.tell(f"review {step.round} approved", emoji="✅")
                if not self.final_check():  # A final sync reports its own merge review.
                    self.loop = self.loop.complete(step)
            elif step.action == "finish":
                self.phase = None
                return self.loop.verdict, result
            else:
                raise JobError("Unknown development step.")

    def resume_steps(self):
        """Continue a claimed boundary. A published review still needs its normal acceptance checks."""
        job, result = self.job, self.result
        stage = job["loop_state"]["stage"]
        if stage == "settled":
            return job["verdict"], result
        if stage == "accepted":
            if self.loop.kind == "review_only":
                return self.finish_review_only(result)
            if self.loop.action != "final_check":
                self.finish_steps(after_review=True)
        if stage == "published":
            rnd = job["published_round"]
            step = self.loop.step if self.loop.kind == "development" else None
            self.phase = ("review", job.get("round", 0))
            self.accept_review(step, rnd, result, job["review_commit"], self.recovered_pr)
            if self.loop.kind == "review_only":
                return self.finish_review_only(result)
            if rnd == "merge":
                if result["verdict"] != "approve":
                    raise NeedsAttention("The reviewer found issues in the merge resolution.")
                if self.refresh_conflicts():
                    raise NeedsAttention("The base branch changed. Check the merge again.")
                return "approve", result
            self.finish_review(rnd, result)
        return self.run_steps(result=result)

    def review_checkout(self):
        """A fresh checkout of the branch tip for the reviewer, so it can't see or keep dev leftovers."""
        git(self.repo_dir, "worktree", "remove", "--force", str(self.review_dir), check=False)
        git(self.repo_dir, "worktree", "add", "--quiet", "--detach", str(self.review_dir), self.branch)
        share_venv(self.repo_dir, self.review_dir)

    def gh_repo(self):
        return self.gh.repo if self.gh else github_repo(WORKSPACE / self.job["repo"])

    def defer_for_pr(self, holder, *, saved_head=None):
        """Publish the branch, returning the continuation ID and the lease the PR keeps."""
        from devjobs import pr_sync

        job, jid = self.job, self.job["id"]
        self.check_cancel()
        original_lease = leases.lease_of(job)
        if saved_head:
            # If the worker stopped during migration, the queued child already has the branch.
            for child in self._list_jobs():
                if child.get("continuation_of") == jid:
                    pr_sync.refresh_dependencies(child["after"], child["trace_id"])
                    return child["id"], self.deferred_lease(original_lease, holder)
        branch, repo = job["branch"], job["repo"]
        repo_dir = WORKSPACE / repo
        check_job_branch(branch, default_branch(repo_dir))
        # Startup migration runs before any job starts. Live jobs still acquire running-job leases.
        if not saved_head:
            self.lease_check("defer", resync=False, ignore_pr_holds=True)
        sync = self.pending_merge_review
        head = saved_head or (sync and sync["head"])
        if head and self._git(self.dev_dir, "rev-parse", "HEAD") != head:
            self.fail("The saved worktree head changed.", reason="pr_head_changed")
        target = {"branch": branch}
        if job.get("pr_number"):
            target["pr"] = job["pr_number"]
        self.finish_steps()
        remaining = self.loop.handoff_rounds(self.phase and self.phase[0] == "review")
        if remaining == 0:
            raise NeedsAttention("No rounds left to review after the file conflict.")
        child = new_job(job["repo"], job["task"], job.get("title"), job.get("agent"), job.get("account"),
                        job.get("chat_id"), job.get("origin"), continues=target, scope=job.get("scope"),
                        max_rounds=remaining,
                        selection=job.get("selection"), **route_fields(job), after=[holder["id"]], continuation_of=jid,
                        sync=job.get("sync"), merge_review=sync, keep_hold=job.get("keep_hold"),
                        review_only=job.get("review_only"), expected_repo=job.get("expected_repo"),
                        expected_head=job.get("expected_head"))

        def publish():  # review only never pushes: begin_review_only refused a branch ahead of origin
            if not job.get("review_only"):
                self.push_branch(self.dev_dir, branch, "defer", upstream=not head, head=head)
                self.report_published_step()

        retained_lease = self.deferred_lease(original_lease, holder)
        queue_job(child, trace_id=job["trace_id"], publish_continuation=publish)
        job_action(child, "queue", "ok", "pr_wait", origin_trace_id=job["trace_id"])
        pr_sync.refresh_dependencies(child["after"], child["trace_id"])
        return child["id"], retained_lease

    def cleanup(self):
        remove_checkouts(self.job, self.note)
        self.logf.close()


# --- Worker ------------------------------------------------------------------

def review_words(job):
    return f"approved after {job['round']} round{'s' if job['round'] != 1 else ''}"


def run_job(job, tg, default_chat, *, legacy_holder=None, recovering=False):
    if not claim(job):
        return
    runner = Runner(job, tg, job.get("chat_id") or default_chat, default_chat)
    runner.lease_event("grant", globs=len(job["lease"]), whole=leases.WHOLE_REPO in job["lease"])
    continuation_id = None
    keep_checkout = False
    try:
        try:
            if legacy_holder:
                runner.dev_dir = WORKTREES / job["id"] / "dev"
                runner.base_ref = f"origin/{job['base']}"
                checkpoint = job["checkpoint"]
                if job.get("sync") and (sync := checkpoint.get("pending_sync")):
                    runner.pending_merge_review = dict(sync, head=checkpoint["head"])
                raise leases.PRHeld(legacy_holder)
            if recovering:
                try:
                    problem = loop_recovery.restore(runner)
                except Cancelled:
                    raise
                except Exception:  # noqa: BLE001 (unavailable Git, credentials or GitHub)
                    problem = "verification_failed"
                if problem:
                    job_action(job, "recovery", "error", problem)
                    raise loop_recovery.UnverifiedStep(
                        "Could not verify the interrupted step. Check the saved worktree and PR before continuing.")
                verdict, result = runner.resume_steps()
            else:
                verdict, result = runner.run()
        except JobError as e:
            # Serialize a deadline or usage-limit salvage with the owner's last chance to cancel.
            if e.reason in ("timeout", "limited"):
                runner.finish_steps()
            raise
        except leases.PRHeld as e:
            holder = e.holder
            runner.note(str(e))
            continuation_id, retained_lease = runner.defer_for_pr(
                holder, saved_head=job["checkpoint"]["head"] if legacy_holder else None)
            runner.report_pending_review()  # a waiting job has no result event
        if not continuation_id:
            if not job.get("finishing"):
                runner.finish_steps()
            target = job.get("pr_url") or job.get("compare_url")
            published_approval = (verdict == "approve" and job.get("pr_number") and job.get("pr_url")
                                  and job.get("review_published"))
            if recovering and job["loop_state"]["stage"] == "settled":
                followups = job["followups"]
            else:
                pr_details = runner.verify_pr("final") if published_approval else None
                followups = runner.publish_followups(pr_details)
                if job.get("review_published"):
                    job.update(verdict=verdict, followups=followups)
                    loop_recovery.save(runner, "settled", resume=True)
    except loop_recovery.UnverifiedStep as e:
        keep_checkout = True
        job["retry_facts"] = True
        runner.end_loop("needs_attention", verdict="needs attention", attention=str(e))
        runner.tell("needs attention", ("Reason", str(e)), ("Link", job.get("pr_url")), emoji="⚠️", terminal=True)
    except NeedsAttention as e:
        runner.finish_needs_attention(e)
    except Cancelled:
        runner.report_pending_review()
        runner.end_loop("cancelled")
        findings = job.get("open_findings") or []
        runner.tell("cancelled", ("Branch", job.get("branch")), ("Link", job.get("pr_url") or job.get("compare_url")),
                    ("Findings", len(findings) or None), detail="\n".join(finding_texts(findings)),
                    terminal=True, emoji="🚫")
    except Exception as e:  # noqa: BLE001
        try:
            salvaged = runner.salvage(e)  # before cleanup removes the worktree (module docstring)
        except Exception as e2:  # noqa: BLE001  (salvage never masks the job's own error)
            runner.note(f"salvage failed: {str(e2)[:300]}")
            salvaged = None
        reason = e.reason if isinstance(e, JobError) and e.reason in (
            "timeout", "limited", "pr_lookup", "pr_creation", "review_publication", "pr_closed",
            "pr_head_changed", "pr_base_mismatch", "unsupported_effort",
        ) else "job_failed"
        followups = runner.publish_followups()
        runner.end_loop("failed", reason=reason, error=str(e)[:2000], followups=followups)
        followups_detail = dev_job_cards.followups_line(job)
        job_failures.report(job, runner.note)  # the bridge's investigation turn
        if salvaged:
            runner.tell("failed", ("Reason", str(e)[:1500]), ("Salvaged", salvaged),
                        ("Link", job.get("pr_url") or job.get("compare_url")), followups_detail,
                        f"To finish it, ask for a dev job that continues it ({continue_hint(job)}).", emoji="❌", terminal=True)
        elif getattr(e, "reason", None) in ("pr_lookup", "pr_creation", "review_publication"):
            runner.tell("failed", ("Reason", str(e)), ("Link", job.get("pr_url") or job.get("compare_url")),
                        followups_detail, ("Retry", continue_hint(job)), "Check GitHub access before retrying.",
                        emoji="❌", terminal=True)
        elif getattr(e, "reason", None) in ("pr_closed", "pr_head_changed", "pr_base_mismatch"):
            runner.tell("failed", ("Reason", str(e)), ("Link", job.get("pr_url")), followups_detail,
                        ("Retry", continue_hint(job) if e.reason != "pr_closed" else None), emoji="❌", terminal=True)
        else:
            runner.tell("failed", ("Reason", str(e)[:1500]), followups_detail, emoji="❌", terminal=True)
    else:
        if continuation_id:
            job.pop("checkpoint", None)
            job.pop("waiting", None)
            # Startup migration runs before scheduling, so keep its checkout until the terminal record is saved.
            if not legacy_holder:
                remove_checkouts(job, runner.note)
            pr_number = holder["pr_number"]
            runner.end_loop("waiting", reason="pr_wait", verdict=f"waiting for #{pr_number}",
                            continuation_id=continuation_id, lease=retained_lease)
            runner.tell(f"waiting for #{pr_number}", ("Continuation", continuation_id),
                        ("Link", holder.get("pr_url")), f"Cancel with /stopjob {continuation_id}.",
                        emoji="⏳", terminal=True)
            return
        runner.end_loop("done", verdict=verdict, followups=followups)
        followups_detail = dev_job_cards.followups_line(job)
        review_note = ("GitHub PR credentials were unavailable. The review was not published."
                       if not job.get("pr_number") else "The review was not published to GitHub.")
        pr = f"PR #{job['pr_number']}" if job.get("pr_number") else "The branch"
        if job.get("sync"):  # lib/devjobs/pr_sync.py's sync job
            clean = verdict == "clean"
            detail = "Nothing to sync." if clean else "Ready to merge." if published_approval else review_note
            runner.tell(None, ("Job", job["id"]), ("Link", target), followups_detail, detail,
                        emoji="✅", head=f"{pr} merges cleanly" if clean else f"{pr} synced")
        elif published_approval:
            runner.tell("done", ("Review", review_words(job)), ("Link", target),
                        followups_detail, "Merge, then /deploy.", emoji="✅", terminal=True)
        elif verdict == "approve":
            runner.tell("review complete", ("Review", review_words(job)), ("Link", target),
                        followups_detail, review_note, emoji="⚠️", terminal=True)
        elif job.get("review_only"):
            runner.review_only_findings(target, followups_detail, result)
        else:
            runner.tell("done with findings", ("Reviews", job["round"]),
                        ("Findings", len(blocking_findings(result))),
                        ("Link", target), followups_detail, None if job.get("review_published") else review_note,
                        "Review the findings before merging.", detail=format_findings(result, blocking_only=True),
                        emoji="⚠️", terminal=True)
    finally:
        if job.pop("checkpoint", None) or job.get("waiting"):
            job.pop("waiting", None)
            save_job(job)
        trace_job_timing(job)
        if keep_checkout or (continuation_id and not legacy_holder):
            runner.logf.close()
        else:
            runner.cleanup()
        (JOBS_DIR / f"{job['id']}.cancel").unlink(missing_ok=True)
        (JOBS_DIR / f"{job['id']}.rounds").unlink(missing_ok=True)
        leases.unmark_active(JOBS_DIR, job["id"])


# The worker loop (threads, scheduling, restart after a deploy): lib/devjobs/dev_job_worker.py.
spawn, main = dev_job_worker.spawn, dev_job_worker.main
notice_channel, code_hash = owner_notice.worker_channel, dev_job_worker.code_hash


if __name__ == "__main__":
    sys.exit(main())
