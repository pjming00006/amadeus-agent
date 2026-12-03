"""Dev jobs (lib/devjobs/dev_jobs.py) that stop early or pick up where another left off.

Deadline: JOB_TIMEOUT for the whole job (dev + every review and fix round). When a dev or fix turn
hits it, or the usage limit (provider_chat "limited"), run_job calls Runner.salvage() before cleanup:
commits the agent made since the last push are pushed to the job branch (uncommitted files are never
committed for it, only counted as discarded), the PR gets a comment (what was pushed, the last review
findings, how to continue) and, if a fix pushed, a refreshed description with a note on top. A timeout
in a review turn only comments. Salvage failures are logged and never replace the job's own error.

Continuing (agent-dev start --continue PR_OR_BRANCH, job["continues"]): instead of steps 1-3 of
lib/devjobs/dev_jobs.py the job checks out that existing agent/* branch (never the default branch or another prefix; a PR number
is looked up on GitHub, same repo only, open only), reuses its open PR (looked up by head branch;
none open: a compare link, never a new PR) and starts at review round 1 of the branch tip. The first
review prompt says it's a continued PR and carries the PR's last comment; if the branch conflicts
with the default branch (git merge-tree), a PR comment says so and the job's sync turn
(lib/devjobs/dev_job_sync.py) merges the default branch in before that review.

Retry (lib/devjobs/job_failures.py, the owner's Retry tap on a failed job): the same task again as a new job,
continuing the failed job's branch when it is on origin (branch_on_origin), else from scratch.

Here: the --continue ref checks, the git queries (ancestry, conflicts, uncommitted files, a branch on
origin), the PR comments and prompts for both, new_job() (the one place a job record is made:
agent-dev start and retry; origin_from_env() for the queuing chat conversation), and SalvageSteps, the
Runner's salvage() and push_unpushed() (a mixin; checkout_continued stays in dev_jobs.py).
"""

import os
import re
import secrets
import string
import subprocess
from datetime import datetime, timezone

from devjobs.dev_job_pr import extract_pr_body, format_findings, pr_body
from chat.telegram_format import shorten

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
        if j.get("repo") != repo:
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
    """The agent-dev command that picks the job's PR (or branch) up again."""
    ref = job.get("pr_number") or job.get("branch")
    return f"agent-dev start --repo {job['repo']} --continue {ref}" if ref else None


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
    out = [f"**Dev job {job['id']} continues this PR**", "",
           "Review round 1 looks at the branch as it is now, then the usual fix and review rounds."]
    if conflicts:
        out += ["", f"⚠️ The branch conflicts with `{base}` in: " + ", ".join(f"`{f}`" for f in conflicts[:20])
                + f". The job merges `{base}` into it first (a merge commit, no rebase), then reviews."]
    return "\n".join(out)


def continued_review_prompt(job, branch, base_ref, pr_number, summary, last_comment, rounds):
    """The first review prompt of a continued job: no dev round ran, so it says where the work came from."""
    where = f"branch `{branch}`" + (f" (PR #{pr_number})" if pr_number else "")
    parts = [f"Task the change is for:\n{job['task']}",
             f"Review round 1 of {rounds}. This is a continued PR: {where} already has work from an earlier "
             "job (which may have stopped mid-fix) or by hand. Review the whole change as it stands now "
             f"(git diff {base_ref}...HEAD), including whether it does the whole task."]
    if pr_number:
        parts.append(f"Last comment on the PR:\n{last_comment}" if last_comment else "The PR has no comments yet.")
    body = extract_pr_body(summary) or (summary or "").strip()
    parts.append(f"Current PR description:\n{body}" if body else "There's no PR description yet.")
    return "\n\n".join(parts)


class SalvageSteps:
    """The Runner's salvage after a timeout / usage limit (module docstring). Needs from the Runner: job, phase,
    dev_dir, base_ref, gh, summary, result, _git(), note(), update(), gh_repo(), pr_comment()."""

    def salvage(self, err):
        """After a timeout or usage limit (err.reason) in an agent turn: push what the dev agent committed
        since the last push (never its uncommitted files), and tell the PR. Returns what was done, for the
        failure message, or None when there was nothing to salvage. Never raises."""
        if getattr(err, "reason", None) not in ("timeout", "limited") or not self.phase:
            return None
        phase, rnd = self.phase
        job, facts, pushed = self.job, [], 0
        try:
            if phase != "review" and self.dev_dir:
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
                    try:
                        self.gh.update_pr_body(pr_number, pr_body(self.summary, job, note=note))
                        self.note("PR description refreshed with the salvage note")
                    except Exception as e:  # noqa: BLE001
                        self.note(f"couldn't update the PR description: {str(e)[:300]}")
                result_round = rnd if phase == "fix" else (rnd - 1 if isinstance(rnd, int) else 0)
                if self.pr_comment(pr_number, salvage_comment(job, err.reason, phase, rnd, facts,
                                                              self.result if result_round else None, result_round)):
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
            self._git(self.dev_dir, "push", "--quiet", "-u", "origin", branch)
        return count
