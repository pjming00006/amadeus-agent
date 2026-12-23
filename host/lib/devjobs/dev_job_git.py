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


def git(cwd, *args, check=True, raw=False, push_repo=None):
    """Run git in cwd, locking shared .git writes. raw=True preserves stdout as bytes."""
    if leases.needs_git_lock(args):
        try:
            with leases.git_lock(leases.repo_name(str(cwd))):
                if args[0] in ("fetch", "push") and vault_git_disabled(cwd, push=args[0] == "push"):
                    raise JobError("The personal knowledge vault is disabled on this install")
                if args[0] == "push" and push_repo:
                    target_repo(cwd, push_repo)
                p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=not raw, timeout=300)
        except TimeoutError as e:
            raise JobError(f"git {args[0]}: {e}") from None
    else:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=not raw, timeout=300)
    if check and p.returncode != 0:
        error = (p.stderr or p.stdout).strip()[-400:]
        raise JobError(f"git {' '.join(args)}: {error.decode(errors='replace') if raw else error}")
    return p.stdout if raw else p.stdout.strip()


def github_repo_from_url(url):
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(\.git)?$", url)
    if not m:
        raise JobError(f"origin isn't a GitHub repo: {url}")
    return m.group(1)


def target_repo(repo_dir, expected):
    """Check the saved repository or bind a first run on this PR to the clone's origin."""
    from ra_common import instance_switches
    try:
        url = git(repo_dir, "remote", "get-url", "origin")
        if expected is None:
            expected = github_repo_from_url(url)
        pushes = git(repo_dir, "remote", "get-url", "--push", "--all", "origin").splitlines()
        if pushes and all(instance_switches.matches_github_repo(dest, expected) for dest in (url, *pushes)):
            return expected
    except (OSError, JobError, subprocess.TimeoutExpired, ValueError):
        pass
    raise JobError("The clone changed or is unavailable. Check its GitHub origin.", reason="pr_head_changed")


def subscription_repo(repo_dir):
    """The allowed GitHub owner/name for this clone. Never include the remote URL in an error."""
    from ra_common import instance_switches, signed
    try:
        url = git(repo_dir, "remote", "get-url", "origin")
        name = github_repo_from_url(url)
        if instance_switches.matches_github_repo(url, name) and signed.allowed_repo(name):
            return name
    except (OSError, JobError, subprocess.TimeoutExpired, ValueError):
        pass
    raise JobError("The clone needs a GitHub origin on the webhook allowlist.")


def vault_git_disabled(repo_dir, *, push=False):
    switches = host_config.instance_policy()
    config = switches.disconnected_vault()
    if config is None:
        return False
    if pathlib.Path(repo_dir).resolve() == pathlib.Path(config["clone_path"]).resolve():
        return True
    flags = [(), ("--push", "--all")] if push else [()]
    for options in flags:
        urls = git(repo_dir, "remote", "get-url", *options, "origin", check=push)
        if any(switches.matches_github_repo(url, config["repo"]) for url in urls.splitlines()):
            return True
    return False
