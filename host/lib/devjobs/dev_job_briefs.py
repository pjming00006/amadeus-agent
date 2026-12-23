"""Store branch briefs for development jobs that continue outside PRs."""

import json

from devjobs.dev_job_recovery import check_job_branch
import host_config
from ra_common import signed


def brief_dir(repo):
    if not signed.REPO_NAME(repo):
        raise ValueError("use the exact clone name under ~/workspace")
    from devjobs import dev_jobs
    return dev_jobs.JOBS_DIR / "briefs" / repo


def brief_path(repo, branch):
    check_job_branch(branch)
    if not signed.AGENT_BRANCH(branch):
        raise ValueError("use agent/ followed by a branch name of up to 200 characters")
    # '%' cannot occur in a job branch. Keep nested branches in a single filename.
    return brief_dir(repo) / (branch.replace("/", "%") + ".json")


def save_brief(path, source):
    if not source.is_file():
        raise ValueError("use --file with a readable text file")
    with source.open("rb") as stream:
        data = stream.read(signed.MAX_REQUEST + 1)
    too_large = f"the brief exceeds the {signed.MAX_REQUEST // 1024} KiB job limit"
    if len(data) > signed.MAX_REQUEST:
        raise ValueError(too_large)
    try:
        task = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ValueError("the brief must be UTF-8 text") from None
    if not task or "\x00" in task:
        raise ValueError("the brief must contain plain text")
    # Account for JSON escapes. Root checks the complete request once the job options are known.
    if len(json.dumps({"task": task}, ensure_ascii=False).encode()) > signed.MAX_REQUEST:
        raise ValueError(too_large)
    host_config.write_json(path, task, unique_temp=True)
    return task


def load_brief(repo, branch):
    try:
        task = json.loads(brief_path(repo, branch).read_text())
    except FileNotFoundError:
        return None
    if not isinstance(task, str) or not task.strip():
        raise ValueError("the stored brief is empty or invalid")
    return task
