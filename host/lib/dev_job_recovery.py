"""Dev jobs (lib/dev_jobs.py) that stop early or pick up where another left off.

Deadline: JOB_TIMEOUT for the whole job (dev + every review and fix round). When a dev or fix turn
hits it, or the usage limit (provider_chat "limited"), run_job calls Runner.salvage() before cleanup:
commits the agent made since the last push are pushed to the job branch (uncommitted files are never
committed for it, only counted as discarded), the PR gets a comment (what was pushed, the last review
findings, how to continue) and, if a fix pushed, a refreshed description with a note on top. A timeout
in a review turn only comments. Salvage failures are logged and never replace the job's own error.

Continuing (agent-dev start --continue PR_OR_BRANCH, job["continues"]): instead of steps 1-3 of
lib/dev_jobs.py the job checks out that existing agent/* branch (never the default branch or another prefix; a PR number
is looked up on GitHub, same repo only, open only), reuses its open PR (looked up by head branch;
none open: a compare link, never a new PR) and starts at review round 1 of the branch tip. The first
review prompt says it's a continued PR and carries the PR's last comment; if the branch conflicts
with the default branch (git merge-tree), the prompt and a PR comment say so (no rebase, no failure).

Retry (lib/job_failures.py, the owner's Retry tap on a failed job): the same task again as a new job,
continuing the failed job's branch when it is on origin (branch_on_origin), else from scratch.

Here: the --continue ref checks, the git queries (ancestry, conflicts, uncommitted files, a branch on
origin), the PR comments and prompts for both, and new_job() (the one place a job record is made:
agent-dev start and retry; origin_from_env() for the queuing chat conversation). The Runner steps that use
them (salvage, push_unpushed, checkout_continued) stay in dev_jobs.py.
"""

import os
import re
import secrets
import string
import subprocess
from datetime import datetime, timezone

from dev_job_pr import extract_pr_body, format_findings  # same directory

# Branches a job may work on (new ones are named agent/<slug>-<id>; --continue takes only these).
JOB_BRANCH_PREFIX = "agent/"
# A continued job's first review prompt: at most this much of the PR's last comment.
LAST_COMMENT_CHARS = 3000


# RA_CONV_ID: the bridge's conversation id (lib/conversations.py new_id: 8 hex characters).
CONV_ID = re.compile(r"[0-9a-f]{1,16}")


def new_job(repo, task, title, agent, account, chat_id=None, origin=None, continues=None, **extra):
    """A new "queued" job record with a fresh id (the caller saves it: dev_jobs.save_job). origin: where it
    was queued from (origin_from_env); extra: e.g. retry_of. None values are left out."""
    alphabet = string.ascii_lowercase + string.digits
    job = {"id": "".join(secrets.choice(alphabet) for _ in range(6)), "repo": repo, "task": task,
           "title": (title or "")[:70], "agent": agent, "account": account, "chat_id": chat_id or None,
           "status": "queued", "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    job.update({k: v for k, v in dict(origin=origin, continues=continues, **extra).items() if v})
    return job


def origin_from_env(environ=None):
    """The chat conversation queuing a job (agent-dev start in a bridge turn): {"conv_id", "agent", "account",
    "kind"} from RA_CONV_ID, RA_AGENT, RA_ACCOUNT and RA_TASK_KIND, or None outside a chat conversation.
    lib/job_failures.py resumes that conversation when the job fails."""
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


def merge_conflicts(cwd, base_ref):
    """Files that conflict when HEAD is merged into base_ref ([] if none), or None when git can't tell
    (git merge-tree --write-tree needs git >= 2.38). Changes nothing: no worktree, no refs."""
    p = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", base_ref, "HEAD"],
                       cwd=cwd, capture_output=True, text=True, timeout=300)
    if p.returncode not in (0, 1):
        return None
    files = []
    for line in p.stdout.splitlines()[1:]:  # first line: the merged tree's id
        if not line.strip():
            break
        files.append(line.strip())
    return files if p.returncode == 1 else []


def uncommitted_files(cwd):
    """How many files `git status` reports as changed or untracked (the shared .venv link aside)."""
    lines = subprocess.run(["git", "status", "--porcelain"], cwd=cwd, check=True, capture_output=True,
                           text=True, timeout=300).stdout.splitlines()
    return len([ln for ln in lines if ln.strip() and ln[3:].rstrip("/") != ".venv"])


def continue_hint(job):
    """The agent-dev command that picks the job's PR (or branch) up again."""
    ref = job.get("pr_number") or job.get("branch")
    return f"agent-dev start --repo {job['repo']} --continue {ref}" if ref else None


def salvage_comment(job, reason, phase, rnd, facts, result, result_round):
    """PR comment after a timeout / usage limit: where it stopped, what was pushed, the last findings."""
    why = "Timed out" if reason == "timeout" else "Stopped at the usage limit"
    where = {"dev": "the first dev round", "fix": f"fix round {rnd} after review round {rnd}",
             "review": f"review round {rnd}"}[phase]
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
                + ". The job doesn't rebase; resolve it before merging."]
    return "\n".join(out)


def continued_review_prompt(job, branch, base_ref, pr_number, summary, last_comment, conflicts, rounds):
    """The first review prompt of a continued job: no dev round ran, so it says where the work came from."""
    where = f"branch `{branch}`" + (f" (PR #{pr_number})" if pr_number else "")
    parts = [f"Task the change is for:\n{job['task']}",
             f"Review round 1 of {rounds}. This is a continued PR: {where} already has work from an earlier "
             "job (which may have stopped mid-fix) or by hand. Review the whole change as it stands now "
             f"(git diff {base_ref}...HEAD), including whether it does the whole task."]
    if conflicts:
        parts.append(f"The branch conflicts with {base_ref} in: {', '.join(conflicts)}. The job doesn't rebase; "
                     "mention it in your summary, but it isn't a finding by itself.")
    if pr_number:
        parts.append(f"Last comment on the PR:\n{last_comment}" if last_comment else "The PR has no comments yet.")
    body = extract_pr_body(summary) or (summary or "").strip()
    parts.append(f"Current PR description:\n{body}" if body else "There's no PR description yet.")
    return "\n\n".join(parts)
