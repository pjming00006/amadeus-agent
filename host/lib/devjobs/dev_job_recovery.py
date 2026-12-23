"""Dev jobs (lib/devjobs/dev_jobs.py) that stop early or pick up where another left off.

Deadline: one timeout for the whole job (dev + every review and fix round). When a dev or fix turn
hits it, or the usage limit (provider_chat "limited"), run_job calls Runner.salvage() before cleanup:
commits the agent made since the last push are pushed to the job branch (uncommitted files are never
committed for it, only counted as discarded), the PR gets a comment (what was pushed, the last review
findings, how to continue) and, if a fix pushed, a refreshed description with a note on top. A timeout
in a review turn only comments. Salvage failures are logged and never replace the job's own error.

Continuing (agent-dev start --continue PR_OR_BRANCH, job["continues"]): check out the existing agent/* branch
and reuse its open PR, looking it up by number or head branch within the repo. If it has no open PR, a normal
job creates one with a snapshot of the branch. Without GitHub credentials, it uses a compare link.
Matching findings can start a fix before review round 1. The review includes the PR's last comment if available. When the branch
conflicts with the default branch, the sync turn (lib/devjobs/dev_job_sync.py) merges the base before review.

Review only (agent-dev --continue PR --review-only, job["review_only"]): the PR must already be open (looked up,
never opened), the local branch may not be ahead of origin, and the job runs one review round with no dev, fix or
sync turn and no push (lib/devjobs/dev_job_steps.py begin_review_only). The PR's author makes the fixes.

Retry (lib/devjobs/job_failures.py, the owner's Retry tap on a failed job): the same task again as a new job,
continuing the failed job's branch when it is on origin (branch_on_origin), else from scratch.

Here: the --continue ref checks, the git queries (ancestry, conflicts, uncommitted files, a branch on
origin), the PR comments and prompts for both, new_job() (the one place a job record is made:
agent-dev start and retry; origin_from_env() for the queuing chat conversation), and the Runner's
ContinueSteps and SalvageSteps mixins.
"""

import os
import re
import secrets
import string
import subprocess
from datetime import datetime, timezone

from devjobs.dev_job_pr import FOLLOWUPS_SECTION, extract_pr_body, format_findings, pr_body
from chat.notice_format import shorten
from ra_common import overrides
from tracing import tracing

# Branches a job may work on (new ones are named agent/<slug>-<id>; --continue takes only these).
JOB_BRANCH_PREFIX = "agent/"
# A continued job's first review prompt: at most this much of the PR's last comment.
LAST_COMMENT_CHARS = 3000
GITHUB_TITLE_MAX = 250  # GitHub allows 256; titles are kept whole below that (no mid-word cut)


# RA_CONV_ID: the bridge's conversation id (lib/chat/conversations.py new_id: 8 hex characters).
CONV_ID = re.compile(r"[0-9a-f]{1,16}")


def new_job(repo, task, title, agent, account, chat_id=None, origin=None, continues=None, **extra):
    """A new "queued" job record with a fresh id (the caller saves it: dev_jobs.save_job). origin: where it
    was queued from (origin_from_env); extra: e.g. retry_of. None values are left out."""
    alphabet = string.ascii_lowercase + string.digits
    job = {"id": "".join(secrets.choice(alphabet) for _ in range(6)), "repo": repo, "task": task,
           "title": shorten(title or "", GITHUB_TITLE_MAX), "agent": agent, "account": account, "chat_id": chat_id or None,
           "status": "queued", "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    job.update({k: v for k, v in dict(origin=origin, continues=continues, **extra).items() if v})
    return job


def origin_from_env(environ=None):
    """The chat conversation queuing a job (agent-dev start in a bridge turn): {"conv_id", "agent", "account",
    "kind"} from RA_CONV_ID, RA_AGENT, RA_ACCOUNT and RA_TASK_KIND, or None outside a chat conversation.
    lib/devjobs/job_failures.py resumes that conversation when the job fails."""
    env = os.environ if environ is None else environ
    conv, kind = env.get("RA_CONV_ID") or "", env.get("RA_TASK_KIND") or None
    origin = {"conv_id": conv, "agent": env.get("RA_AGENT") or None, "account": env.get("RA_ACCOUNT") or None,
              "kind": kind} if CONV_ID.fullmatch(conv) else {"kind": kind}
    return {k: v for k, v in origin.items() if v} or None


def branch_on_origin(repo_dir, branch, timeout=60):
    """True when `branch` is on origin: `git ls-remote`, or the clone's remote-tracking ref when GitHub
    can't be asked."""
    try:
        p = subprocess.run(["git", "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}"],
                           cwd=repo_dir, capture_output=True, text=True, timeout=timeout)
        if p.returncode in (0, 2):  # 2: no such ref
            return p.returncode == 0
        p = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"],
                           cwd=repo_dir, capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def continues_label(cont):
    """`#49` or the branch name, for a continued job's job["continues"]."""
    return f"#{cont['pr']}" if cont.get("pr") else (cont.get("branch") or "?")


def parse_continue_ref(ref):
    """agent-dev --continue value -> {"pr": N} or {"branch": name}. ValueError for anything else."""
    ref = (ref or "").strip()
    if re.fullmatch(r"#?\d+", ref):
        return {"pr": int(ref.lstrip("#"))}
    check_job_branch(ref)
    return {"branch": ref}


def check_job_branch(branch, default=None):
    """ValueError unless `branch` is an agent/* branch a job may push to (never the default branch)."""
    if not branch or not branch.startswith(JOB_BRANCH_PREFIX) or branch == default \
            or not re.fullmatch(r"[A-Za-z0-9._/-]+", branch) or ".." in branch:
        raise ValueError(f"'{branch}' isn't a job branch: only {JOB_BRANCH_PREFIX}* branches can be continued")


def find_earlier_job(jobs, repo, cont):
    """The newest of `jobs` (oldest first, as dev_jobs.list_jobs()) on `repo` that worked on the PR or
    branch in `cont` (for its task and title), or None."""
    def matches(j):
        # A subscription review's fixed brief must never replace the owner's task or lease settings.
        if j.get("repo") != repo or j.get("expected_head"):
            return False
        if cont.get("pr"):
            return j.get("pr_number") == cont["pr"] or (j.get("continues") or {}).get("pr") == cont["pr"]
        return j.get("branch") == cont.get("branch")
    found = [j for j in jobs if matches(j)]
    return found[-1] if found else None


def is_ancestor(cwd, older, newer):
    """True when commit `older` is `newer` or one of its ancestors."""
    p = subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=cwd, capture_output=True,
                       text=True, timeout=300)
    return p.returncode == 0


def merge_conflicts(cwd, base_ref, head="HEAD"):
    """Files that conflict when `head` is merged into base_ref ([] if none), or None when git can't tell
    (git merge-tree --write-tree needs git >= 2.38). Changes nothing: no worktree, no refs."""
    try:
        p = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", base_ref, head],
                           cwd=cwd, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode not in (0, 1):
        return None
    files = []
    for line in p.stdout.splitlines()[1:]:  # first line: the merged tree's id
        if not line.strip():
            break
        files.append(line.strip())
    return files if p.returncode == 1 else []


def merge_in_progress(cwd):
    """True while a `git merge` in `cwd` waits for its conflicts to be resolved (MERGE_HEAD exists)."""
    p = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "MERGE_HEAD"], cwd=cwd, capture_output=True,
                       text=True, timeout=300)
    return p.returncode == 0


def uncommitted_paths(cwd):
    """`git status --porcelain` lines for files changed or untracked (the shared .venv link aside)."""
    lines = subprocess.run(["git", "status", "--porcelain"], cwd=cwd, check=True, capture_output=True,
                           text=True, timeout=300).stdout.splitlines()
    return [ln for ln in lines if ln.strip() and ln[3:].rstrip("/") != ".venv"]


def uncommitted_files(cwd):
    """How many files `git status` reports as changed or untracked (the shared .venv link aside)."""
    return len(uncommitted_paths(cwd))


def continue_hint(job):
    """The agent-dev command that picks the job's PR (or branch) up again (a review-only job: with --review-only)."""
    ref = job.get("pr_number") or job.get("branch")
    flag = " --review-only" if job.get("review_only") else ""
    return f"agent-dev start --repo {job['repo']} --continue {ref}{flag}" if ref else None


def salvage_comment(job, reason, phase, rnd, facts, result, result_round):
    """PR comment after a timeout / usage limit: where it stopped, what was pushed, the last findings."""
    why = "Timed out" if reason == "timeout" else "Stopped at the usage limit"
    where = {"dev": "the first dev round", "fix": f"fix round {rnd} after review round {rnd}",
             "review": f"review round {rnd}",
             "sync": "the final merge of the default branch" if rnd == "final" else
             f"the merge of the default branch before review round {rnd}"}[phase]
    out = [f"**Dev job {job['id']}: {why} during {where}**", "", *facts]
    if continue_hint(job):
        out += ["", f"To finish it, a new job can continue this PR: `{continue_hint(job)}`"]
    if result:
        out += ["", f"Last review findings (round {result_round}):", "", format_findings(result)]
    return "\n".join(out)


def continued_comment(job, base, conflicts):
    """PR comment when a job picks the PR up again (agent-dev --continue)."""
    if job.get("review_only"):
        out = [f"**Dev job {job['id']} reviews this PR once (review only)**", "",
               "One review of the branch as it is now. The job makes no fixes and pushes nothing: "
               "the PR's author pushes the fixes."]
        if conflicts:
            out += ["", f"⚠️ The branch conflicts with `{base}` in: " + ", ".join(f"`{f}`" for f in conflicts[:20])
                    + f". The job doesn't merge `{base}`: the author does, before this PR can merge."]
        return "\n".join(out)
    out = [f"**Dev job {job['id']} continues this PR**", "",
           "The job fixes open findings first if they match this commit, then reviews the whole change."]
    if conflicts:
        out += ["", f"⚠️ The branch conflicts with `{base}` in: " + ", ".join(f"`{f}`" for f in conflicts[:20])
                + f". The job merges `{base}` into it first (a merge commit, no rebase), then reviews."]
    return "\n".join(out)


def continued_review_prompt(job, branch, pr_number, summary, last_comment, rounds):
    """The first review of a continued job covers the full change, including any initial fix."""
    where = f"branch `{branch}`" + (f" (PR #{pr_number})" if pr_number else "")
    subject = "PR" if pr_number else "branch"
    parts = [f"Task the change is for:\n{job['task']}",
             f"Review round 1 of {rounds}. This is a continued {subject}: {where} already has work from an earlier "
             "job (which may have stopped mid-fix) or by hand. Review the whole change as it stands now, "
             "including whether it does the whole task."]
    if job.get("review_only"):
        parts.append("This is a review-only job: no dev agent fixes your findings. The PR's author reads your "
                     "review on the PR, pushes fixes and asks for another review. Write each finding so that "
                     "author can act on it without this job's context.")
    if pr_number:
        parts.append(f"Last comment on the PR:\n{last_comment}" if last_comment else "The PR has no comments yet.")
    description, _, followups = (summary or "").partition(FOLLOWUPS_SECTION)
    body = extract_pr_body(description) or description.strip()
    parts.append(f"Current PR description:\n{body}" if body else "There's no PR description yet.")
    if followups := followups.strip():
        parts.append(f"Follow-ups from the previous job:\n{followups}")
    return "\n\n".join(parts)


class ContinueSteps:
    """Check out a continued job and find or open its PR before review."""

    def starts_at(self):
        """A loop extension's signed start_head (ra_common/signed.py extend_request): the PR, origin and checkout
        must be at it before the continuation starts. A lease handoff (continuation_of) or the owner's Retry tap
        (retry_of) resumes later work, so it isn't held to it; nor are later fixes in the extension."""
        return None if self.job.get("continuation_of") or self.job.get("retry_of") else self.job.get("start_head")

    def checkout_continued(self, repo_dir, gh, base, dev_dir, cont):
        """Check out an existing branch on origin. Return the branch and its open PR, if named."""
        pr = None
        branch = cont.get("branch")
        if cont.get("pr"):
            if not gh:
                self.fail(f"can't look up PR #{cont['pr']} without a GitHub identity; "
                          "continue it by branch name instead")
            pr = gh.get_pr(cont["pr"])
            if self.job.get("target_repo") and (pr.get("number") != cont["pr"]
                                                or (branch and branch != pr["head"]["ref"])):
                self.fail("The selected PR or branch changed.", reason="pr_head_changed")
            if self.job.get("expected_head") and (pr.get("number") != cont["pr"]
                                                  or pr.get("head", {}).get("sha") != self.job["expected_head"]):
                self.fail(f"PR #{cont['pr']} changed before the review started.", reason="pr_head_changed")
            if self.starts_at() and pr.get("head", {}).get("sha") != self.starts_at():
                self.fail(f"PR #{cont['pr']} changed after the loop ended.", reason="pr_head_changed")
            if pr.get("state") != "open":
                self.fail(f"PR #{cont['pr']} is {pr.get('state')}; only open PRs can be continued")
            if ((pr.get("head", {}).get("repo") or {}).get("full_name") or "").lower() != gh.repo.lower():
                self.fail(f"PR #{cont['pr']} comes from another repo; only this repo's branches can be continued")
            if self.job.get("continuation_of") and branch != pr["head"]["ref"]:
                self.fail(f"PR #{cont['pr']} has a different branch.", reason="pr_head_changed")
            branch = pr["head"]["ref"]
        try:
            check_job_branch(branch, base)
        except ValueError as e:
            self.fail(str(e))
        remote = f"refs/remotes/origin/{branch}"
        remote_head = self._git(repo_dir, "rev-parse", "--verify", "--quiet", remote, check=False)
        if not remote_head:
            self.fail(f"branch {branch} isn't on origin")
        if self.starts_at() and remote_head != self.starts_at():
            self.fail(f"origin/{branch} changed after the loop ended.", reason="pr_head_changed")
        self.job["initial_head"] = remote_head  # the default branch tip isn't a continuation's starting point
        local = f"refs/heads/{branch}"
        if self._git(repo_dir, "rev-parse", "--verify", "--quiet", local, check=False):
            if self.starts_at() and not is_ancestor(repo_dir, local, remote):
                # A loop extension starts exactly where the loop ended: no unpublished local commits ride along.
                self.fail(f"local branch {branch} has commits that aren't on origin; sort it out by hand first",
                          reason="pr_head_changed")
            # A local branch left by an earlier job (e.g. a failed push): keep its extra commits, never drop them.
            if is_ancestor(repo_dir, local, remote):  # behind (or equal): move it up to origin's tip
                self._git(repo_dir, "branch", "--force", branch, remote)
            elif not is_ancestor(repo_dir, remote, local):
                self.fail(f"local branch {branch} and origin/{branch} have diverged; sort it out by hand first")
            self._git(repo_dir, "worktree", "add", "--quiet", str(dev_dir), branch)
        else:
            self._git(repo_dir, "worktree", "add", "--quiet", "-b", branch, str(dev_dir), remote)
        self.note(f"continuing {branch}" + (f" (PR #{pr['number']})" if pr else ""))
        return branch, pr

    def compare_url(self):
        return f"https://github.com/{self.gh_repo()}/compare/{self.base}...{self.branch}"

    def lookup_continued_pr(self):
        """Find the open PR before running any check fix on recovered commits."""
        job, gh = self.job, self.gh
        action, trace = "dev_job.open_continued_pr", job.get("trace_id")
        if not gh:
            tracing.write_action("dev_job", action, "refused", "no_github_identity", trace, job_id=job["id"])
            self.update(compare_url=self.compare_url())
            return None
        try:
            pr = gh.open_pr_for(self.branch)
        except Exception as e:  # noqa: BLE001  (HTTP, transport or token refresh)
            self.update(compare_url=self.compare_url())
            self.fail(f"Could not look up the open PR on GitHub. {str(e)[:300]}", reason="pr_lookup")
        if not pr and job.get("sync"):
            self.update(compare_url=self.compare_url())
        return pr

    def open_continued_pr(self):
        """Open a PR after checking the lease. Return (PR, created here)."""
        job, gh = self.job, self.gh
        action, trace = "dev_job.open_continued_pr", job.get("trace_id")
        summary = self.continued_pr_body()
        title = job.get("title") or shorten(job["task"], 70)
        self.check_cancel()
        try:
            pr = gh.open_pr(self.branch, self.base, title, summary)
        except Exception as e:  # noqa: BLE001  (including a duplicate or a lost response after creation)
            try:
                self.check_cancel()
            except Exception:  # Record the failed POST even if cancellation precludes the lookup.
                tracing.write_action("dev_job", action, "error", "github_error", trace, job_id=job["id"])
                raise
            try:
                pr = gh.open_pr_for(self.branch)
            except Exception as lookup_error:  # noqa: BLE001  (report the original creation error)
                self.note(f"couldn't recheck for an open PR: {str(lookup_error)[:300]}")
                pr = None
            if pr:
                tracing.write_action("dev_job", action, "ok", trace_id=trace, job_id=job["id"], reused=True)
                return pr, False
            tracing.write_action("dev_job", action, "error", "github_error", trace, job_id=job["id"])
            self.update(compare_url=self.compare_url())
            self.fail(f"Could not open the PR on GitHub. {str(e)[:300]}", reason="pr_creation")
        tracing.write_action("dev_job", action, "ok", trace_id=trace, job_id=job["id"], reused=False)
        return pr, True

    def continued_pr_body(self):
        """Describe the current commits and diff without assuming the earlier job finished."""
        history = self._git(self.dev_dir, "log", "--no-color", "--format=%h %s", "-21", f"{self.base_ref}..HEAD")
        commits = history.splitlines()
        diff = self._git(self.dev_dir, "diff", "--no-color", "--stat=80,50,25", f"{self.base_ref}...HEAD")
        if len(commits) > 20:
            commits = [*commits[:20], "… See the Commits tab for the rest."]
        snapshot = "\n".join(f"    {line}" for line in [*(commits or ["No branch commits."]), "", *diff.splitlines()])
        body = (
            f"## Why\n\nContinue the task below using the work already on `{self.branch}`.\n\n"
            f"## What\n\nBranch commits and diff against `{self.base}` when this PR opened.\n\n{snapshot}\n\n"
            "## Validation\n\nEarlier validation is unverified. See the PR reviews for findings.\n\n"
            "## Deployment\n\nCheck the repository's deployment instructions for these changes."
        )
        return pr_body(body, self.job)

    def review_only_pr(self):
        """A review-only job's open PR for its checked-out branch (by head branch, within the repo). Never opens
        one: no GitHub identity, a failed lookup or no open PR fails the job."""
        if not self.gh:
            self.fail("--review-only needs the PR on GitHub, and the host has no GitHub identity for this repo")
        try:
            pr = self.gh.open_pr_for(self.branch)
        except Exception as e:  # noqa: BLE001  (HTTP, transport or token refresh)
            self.fail(f"Could not look up the open PR on GitHub. {str(e)[:300]}", reason="pr_lookup")
        if not pr:
            self.fail(f"{self.branch} has no open PR. --review-only reviews an open PR and never opens one")
        return pr

    def pr_last_comment(self, gh, number):
        try:
            text = gh.last_comment(number, overrides.MARKER)  # that list comes from root (pr_overrides.py)
        except Exception as e:  # noqa: BLE001  (a missing comment mustn't stop the review)
            self.note(f"couldn't read the PR's comments: {str(e)[:300]}")
            return None
        if text and len(text) > LAST_COMMENT_CHARS:
            text = text[:LAST_COMMENT_CHARS].rstrip() + "\n… (cut; the full comment is on the PR)"
        return text


class SalvageSteps:
    """The Runner's salvage after a timeout / usage limit (module docstring). Needs from the Runner: job, phase,
    dev_dir, base_ref, gh, summary, result, _git(), note(), update(), gh_repo(), push_branch(), patch_pr_body(),
    pr_comment()."""

    def salvage(self, err):
        """After a timeout or usage limit (err.reason) in an agent turn: push what the dev agent committed
        since the last push (never its uncommitted files), and tell the PR. Returns what was done, for the
        failure message, or None when there was nothing to salvage. Never raises."""
        if getattr(err, "reason", None) not in ("timeout", "limited") or not self.phase:
            return None
        phase, rnd = self.phase
        job, facts, pushed = self.job, [], 0
        try:
            if phase != "review" and self.dev_dir and not job.get("review_only"):  # review only: never pushes
                pushed = self.push_unpushed()
                facts.append(f"Pushed {pushed} commit(s) to {job['branch']}." if pushed else "Nothing new to push.")
        except Exception as e:  # noqa: BLE001
            self.note(f"salvage push failed: {str(e)[:300]}")
            facts.append("Couldn't push the unpushed commits; the local branch is kept on the host.")
        try:
            if phase != "review" and self.dev_dir:
                dirty = uncommitted_files(self.dev_dir)
                if dirty:
                    facts.append(f"{dirty} uncommitted file(s) discarded.")
        except Exception as e:  # noqa: BLE001
            self.note(f"salvage status failed: {str(e)[:300]}")
        try:
            if pushed and not job.get("pr_url") and not job.get("compare_url"):
                self.update(compare_url=f"https://github.com/{self.gh_repo()}/compare/{job['base']}...{job['branch']}")
            pr_number = job.get("pr_number")
            if pr_number:
                why = "timed out" if err.reason == "timeout" else "stopped at the usage limit"
                if pushed and phase == "fix":
                    note = (f"⚠️ Dev job {job['id']} {why} during fix round {rnd}: {pushed} commit(s) from that "
                            "round were pushed, but this description is from before them. See the last comment.")
                    if self.patch_pr_body(self.gh, pr_number, pr_body(self.summary, job, note=note), stage="salvage"):
                        self.note("PR description refreshed with the salvage note")
                result_round = rnd if phase == "fix" else (rnd - 1 if isinstance(rnd, int) else 0)
                if self.pr_comment(pr_number, salvage_comment(job, err.reason, phase, rnd, facts,
                                                              self.result if result_round else None, result_round),
                                   stage="salvage"):
                    facts.append("Comment posted on the PR.")
        except Exception as e:  # noqa: BLE001
            self.note(f"salvage: {str(e)[:300]}")
        summary = " ".join(facts) or None
        if summary:
            self.note(f"salvage: {summary}")
        return summary

    def push_unpushed(self):
        """Push the job branch if it has commits that aren't on origin yet; returns how many."""
        branch = self.job["branch"]
        remote = f"refs/remotes/origin/{branch}"
        since = remote if self._git(self.dev_dir, "rev-parse", "--verify", "--quiet", remote, check=False) else self.base_ref
        count = int(self._git(self.dev_dir, "rev-list", "--count", f"{since}..refs/heads/{branch}") or 0)
        if count:
            holder, why = self._decide("salvage", record_wait=False)
            if holder:
                self.fail(why)
            self.push_branch(self.dev_dir, branch, "salvage", upstream=True)
        return count
