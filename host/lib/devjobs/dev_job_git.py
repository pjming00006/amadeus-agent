"""Git operations for dev jobs and PR scans on the host."""

import pathlib
import re
import subprocess

import host_config
from devjobs import dev_job_leases as leases


class JobError(Exception):
    """A job failure with an optional reason for recovery."""

    def __init__(self, msg, reason=None):
        super().__init__(msg)
        self.reason = reason


def git(cwd, *args, check=True):
    """git in cwd; writes to a clone's shared .git (dev_job_leases.LOCKED_GIT) under the repo's lock."""
    if args and args[0] in ("fetch", "push") and vault_git_disabled(cwd):
        raise JobError("The personal knowledge vault is disabled on this install")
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


def github_repo_from_url(url):
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(\.git)?$", url)
    if not m:
        raise JobError(f"origin isn't a GitHub repo: {url}")
    return m.group(1)


def vault_git_disabled(repo_dir):
    config = host_config.instance_policy().disconnected_vault()
    if config is None:
        return False
    if pathlib.Path(repo_dir).resolve() == pathlib.Path(config["clone_path"]).resolve():
        return True
    try:
        url = git(repo_dir, "remote", "get-url", "origin")
        return github_repo_from_url(url).lower() == config["repo"].lower()
    except JobError:
        return False
