"""The pre-push guard (host/lib/git-hooks/pre-push): the agent never pushes main/master in the owner's clones;
code goes on agent/* branches and PRs. agentctl clone and agentctl install put it into every clone on root's repo
list (lib/git-hooks/install-pre-push.sh), except repos that push their main on purpose. A guardrail, not a
security boundary (README "Giving the agent repos").

Run: make test   (or: python -m unittest discover -s tests)
"""

import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

import support  # noqa: F401  (host/lib on sys.path)
from support import ROOT, agentctl_function

HOOKS = ROOT / "host/lib/git-hooks"
HOOK = HOOKS / "pre-push"
INSTALL = HOOKS / "install-pre-push.sh"
ZERO = "0" * 40
SHA = "1" * 40
# The hook hand-installed on 2026-12-03 in ~/workspace/remote-agent and ~/workspace/personalAccounting.
LEGACY = """#!/bin/sh
while read -r local_ref local_sha remote_ref remote_sha; do
  case "$remote_ref" in
    refs/heads/main|refs/heads/master)
      echo "pre-push: refusing to push to ${remote_ref#refs/heads/}. Push an agent/* branch and open a PR." >&2
      exit 1 ;;
  esac
done
exit 0
"""
GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
NEEDS = unittest.skipUnless(shutil.which("git") and shutil.which("bash") and shutil.which("sh"), "needs git + bash")


def line(remote_ref, local_ref=None, local_sha=SHA):
    return f"{local_ref or remote_ref} {local_sha} {remote_ref} {ZERO}\n"


def run_hook(stdin, hook=HOOK, **env):
    """The hook with this repo's host/lib as its tracer (not the host's installed copy)."""
    return subprocess.run([str(hook), "origin", "git@github.com:o/r.git"], input=stdin, capture_output=True,
                          text=True, env={**os.environ, "RA_LIB": str(ROOT / "host/lib"), **env})


def git(cwd, *args, check=True):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=GIT_ENV, check=check)


class HookTest(unittest.TestCase):
    @NEEDS
    def test_refuses_main_and_master(self):
        for ref in ("refs/heads/main", "refs/heads/master"):
            with self.subTest(ref=ref):
                r = run_hook(line(ref))
                self.assertEqual(r.returncode, 1)
                self.assertIn(f"refusing to push to {ref[11:]}", r.stderr)
                self.assertIn("agent/*", r.stderr)

    @NEEDS
    def test_a_refusal_is_traced_with_the_callers_trace_id(self):
        with tempfile.TemporaryDirectory() as d:
            r = run_hook(line("refs/heads/main"), RA_TRACES=d, RA_TRACE_ID="t_0123456789abcdef")
            self.assertEqual(r.returncode, 1)
            [f] = pathlib.Path(d, "turns").glob("*.jsonl")
            [event] = [json.loads(x) for x in f.read_text().splitlines()]
            self.assertEqual({k: event[k] for k in ("trace_id", "type", "writer", "tool", "action", "outcome",
                                                    "reason", "meta")},
                             {"trace_id": "t_0123456789abcdef", "type": "action", "writer": "agent", "tool": "git",
                              "action": "git.push_refused", "outcome": "refused", "reason": "protected_branch",
                              "meta": {}})
            self.assertNotIn("main", f.read_text().replace("git.push_refused", ""), "no ref names")
            # an allowed push writes nothing
            self.assertEqual(run_hook(line("refs/heads/agent/x"), RA_TRACES=d).returncode, 0)
            self.assertEqual(len(f.read_text().splitlines()), 1)

    @NEEDS
    def test_a_missing_or_failing_tracer_never_changes_the_decision(self):
        with tempfile.TemporaryDirectory() as d:
            broken = pathlib.Path(d, "lib/tracing")
            broken.mkdir(parents=True)
            (broken / "tracing.py").write_text("import sys\nsys.stdin.read()\nsys.exit(5)\n")
            for lib in (pathlib.Path(d, "lib"), pathlib.Path(d, "nowhere")):
                with self.subTest(lib=lib):
                    r = run_hook(line("refs/heads/agent/x") + line("refs/heads/main"), RA_LIB=str(lib))
                    self.assertEqual(r.returncode, 1)
                    self.assertIn("refusing to push to main", r.stderr)
                    self.assertEqual(run_hook(line("refs/heads/agent/x"), RA_LIB=str(lib)).returncode, 0)

    @NEEDS
    def test_refuses_deleting_main(self):
        self.assertEqual(run_hook(f"(delete) {ZERO} refs/heads/main {SHA}\n").returncode, 1)

    @NEEDS
    def test_allows_agent_branches_and_tags(self):
        self.assertEqual(run_hook(line("refs/heads/agent/x")).returncode, 0)
        self.assertEqual(run_hook(line("refs/heads/agent/x") + line("refs/tags/v1")).returncode, 0)
        self.assertEqual(run_hook("").returncode, 0)  # nothing to push
        # names that only contain main
        self.assertEqual(run_hook(line("refs/heads/agent/main") + line("refs/heads/mainline")).returncode, 0)

    @NEEDS
    def test_several_refs_at_once(self):
        for refs in (["refs/heads/agent/x", "refs/heads/main"], ["refs/heads/master", "refs/heads/agent/y"],
                     ["refs/heads/agent/a", "refs/heads/agent/b", "refs/heads/main", "refs/heads/agent/c"]):
            with self.subTest(refs=refs):
                self.assertEqual(run_hook("".join(line(r) for r in refs)).returncode, 1)

    @NEEDS
    def test_chains_a_local_hook_with_the_same_input(self):
        with tempfile.TemporaryDirectory() as d:
            hook = pathlib.Path(d, "pre-push")
            shutil.copy(HOOK, hook)
            local = pathlib.Path(d, "pre-push.local")
            local.write_text(f'#!/bin/sh\necho "$@" > {d}/args\ncat > {d}/input\nexit 7\n')
            local.chmod(0o755)
            stdin = line("refs/heads/agent/x") + line("refs/tags/v1")
            self.assertEqual(run_hook(stdin, hook).returncode, 7)
            self.assertEqual(pathlib.Path(d, "input").read_text(), stdin)
            self.assertEqual(pathlib.Path(d, "args").read_text(), "origin git@github.com:o/r.git\n")
            # the guard's refusal comes first: the local hook doesn't run
            pathlib.Path(d, "input").unlink()
            self.assertEqual(run_hook(line("refs/heads/main"), hook).returncode, 1)
            self.assertFalse(pathlib.Path(d, "input").exists())
            local.write_text("#!/bin/sh\ncat >/dev/null\nexit 0\n")
            self.assertEqual(run_hook(line("refs/heads/agent/x"), hook).returncode, 0)

    @NEEDS
    def test_real_push(self):
        """With the guard installed, `git push` of main fails and an agent/* branch goes through."""
        with tempfile.TemporaryDirectory() as d:
            remote, clone = pathlib.Path(d, "remote.git"), pathlib.Path(d, "repo")
            git(d, "init", "-q", "--bare", "-b", "main", str(remote))
            git(d, "init", "-q", "-b", "main", str(clone))
            git(clone, "commit", "-q", "--allow-empty", "-m", "one")
            git(clone, "remote", "add", "origin", str(remote))
            subprocess.run(["bash", str(INSTALL), str(clone), "repo"], check=True, capture_output=True, env=GIT_ENV)
            r = git(clone, "push", "origin", "main", check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("refusing to push to main", r.stderr)
            r = git(clone, "push", "origin", "main:refs/heads/agent/x", "HEAD:refs/heads/main", check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(git(remote, "for-each-ref").stdout, "")  # nothing went through
            git(clone, "push", "-q", "origin", "main:refs/heads/agent/x")
            self.assertIn("refs/heads/agent/x", git(remote, "for-each-ref").stdout)

    @NEEDS
    def test_write_access_check_is_not_blocked_and_pushes_nothing(self):
        """cmd_clone's write-access probe (run here with HEAD on main) gets past the guard and stays a dry run."""
        body = (ROOT / "host/bin/agentctl").read_text().split("cmd_clone() {", 1)[1].split("\n}\n", 1)[0]
        probe = re.search(r'^\s*(git -C "\$DEST" push --dry-run [^>]*?)\s*>/dev/null', body, re.M).group(1)
        self.assertIn("--no-verify", probe)
        self.assertNotRegex(probe, r"\b(main|master)\b")
        with tempfile.TemporaryDirectory() as d:
            remote, clone = pathlib.Path(d, "remote.git"), pathlib.Path(d, "repo")
            git(d, "init", "-q", "--bare", "-b", "main", str(remote))
            git(d, "init", "-q", "-b", "main", str(clone))
            git(clone, "commit", "-q", "--allow-empty", "-m", "one")
            git(clone, "remote", "add", "origin", str(remote))
            subprocess.run(["bash", str(INSTALL), str(clone), "repo"], check=True, capture_output=True, env=GIT_ENV)
            # the old probe would now report "write access: NO"
            self.assertNotEqual(git(clone, "push", "--dry-run", "origin", "HEAD", check=False).returncode, 0)
            r = subprocess.run(["bash", "-c", probe], env={**GIT_ENV, "DEST": str(clone), "url": str(remote)},
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(git(remote, "for-each-ref").stdout, "")


@NEEDS
class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = pathlib.Path(self.tmp.name)

    def clone(self, name):
        path = self.d / name
        git(self.d, "init", "-q", "-b", "main", str(path))
        return path

    def install(self, path, name=None):
        return subprocess.run(["bash", str(INSTALL), str(path), name or path.name], capture_output=True, text=True,
                              env=GIT_ENV)

    def hook(self, path, suffix=""):
        return path / ".git/hooks" / f"pre-push{suffix}"

    def test_installs_the_repo_copy(self):
        repo = self.clone("remote-agent")
        r = self.install(repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("installed in remote-agent", r.stdout)
        self.assertEqual(self.hook(repo).read_bytes(), HOOK.read_bytes())
        self.assertEqual(stat.S_IMODE(self.hook(repo).stat().st_mode), 0o755)
        # again: nothing to do, nothing printed
        r = self.install(repo)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_replaces_the_hand_installed_hook(self):
        repo = self.clone("personalAccounting")
        self.hook(repo).write_text(LEGACY)
        self.hook(repo).chmod(0o755)
        self.assertEqual(self.install(repo).returncode, 0)
        self.assertEqual(self.hook(repo).read_bytes(), HOOK.read_bytes())
        self.assertFalse(self.hook(repo, ".local").exists())

    def test_replaces_an_older_copy_of_the_guard(self):
        repo = self.clone("r")
        self.hook(repo).write_text("#!/bin/sh\n# remote-agent pre-push guard (old)\nexit 0\n")
        self.install(repo)
        self.assertEqual(self.hook(repo).read_bytes(), HOOK.read_bytes())
        self.assertFalse(self.hook(repo, ".local").exists())

    def test_keeps_an_unrelated_hook_by_chaining(self):
        repo = self.clone("r")
        own = "#!/bin/sh\necho owner-hook\n"
        self.hook(repo).write_text(own)
        r = self.install(repo)
        self.assertIn("kept r's own pre-push as pre-push.local", r.stdout)
        self.assertEqual(self.hook(repo, ".local").read_text(), own)
        self.assertEqual(self.hook(repo).read_bytes(), HOOK.read_bytes())
        self.install(repo)  # a second run doesn't move the guard onto the owner's hook
        self.assertEqual(self.hook(repo, ".local").read_text(), own)

    def test_leaves_both_when_pre_push_local_exists_too(self):
        repo = self.clone("r")
        self.hook(repo).write_text("#!/bin/sh\necho a\n")
        self.hook(repo, ".local").write_text("#!/bin/sh\necho b\n")
        r = self.install(repo)
        self.assertEqual(r.returncode, 0)
        self.assertIn("guard NOT installed", r.stderr)
        self.assertEqual(self.hook(repo).read_text(), "#!/bin/sh\necho a\n")
        self.assertEqual(self.hook(repo, ".local").read_text(), "#!/bin/sh\necho b\n")

    def test_backup_basename_alone_does_not_exempt_a_clone(self):
        repo = self.clone("remote-agent-memory")
        result = self.install(repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.hook(repo).exists())

    def test_personal_repo_name_no_longer_exempts_a_clone(self):
        repo = self.clone("reading-companion")
        remote = self.d / "origin.git"
        git(self.d, "init", "--bare", str(remote))
        git(repo, "remote", "add", "origin", str(remote))
        git(repo, "commit", "--allow-empty", "-m", "Reading entry")
        self.assertEqual(self.install(repo).returncode, 0)
        self.assertTrue(self.hook(repo).exists())
        self.assertNotEqual(git(repo, "push", "--dry-run", "origin", "HEAD:refs/heads/main", check=False).returncode, 0)
        git(repo, "config", "--local", "remote-agent.allowMainPush", "true")
        self.assertEqual(self.install(repo).returncode, 0)
        self.assertFalse(self.hook(repo).exists())
        git(repo, "push", "--dry-run", "origin", "HEAD:refs/heads/main")

    def test_exempt_repo_loses_an_earlier_guard_and_gets_its_own_hook_back(self):
        repo = self.clone("direct-push")
        git(repo, "config", "--local", "remote-agent.allowMainPush", "true")
        self.hook(repo).write_text(LEGACY)
        self.assertIn("removed from direct-push", self.install(repo).stdout)
        self.assertFalse(self.hook(repo).exists())
        shutil.copy(HOOK, self.hook(repo))
        self.hook(repo, ".local").write_text("#!/bin/sh\necho mine\n")
        self.install(repo)
        self.assertEqual(self.hook(repo).read_text(), "#!/bin/sh\necho mine\n")
        self.assertFalse(self.hook(repo, ".local").exists())
        # an exempt repo's own hook is left alone
        self.install(repo)
        self.assertEqual(self.hook(repo).read_text(), "#!/bin/sh\necho mine\n")

    def test_legacy_backup_pushes_main(self):
        # memory-backup.sh pushes the backup clone's main
        backup = (ROOT / "host/lib/memory-backup.sh").read_text()
        self.assertIn("workspace/remote-agent-memory", backup)
        self.assertIn('push -q origin "HEAD:refs/heads/$BRANCH"', backup)

    def test_not_a_clone(self):
        r = self.install(self.d / "missing", "missing")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a git clone", r.stderr)


@NEEDS
class AgentctlTest(unittest.TestCase):
    def test_clone_installs_the_guard_before_allowing_the_repo(self):
        body = (ROOT / "host/bin/agentctl").read_text().split("cmd_clone() {", 1)[1].split("\n}\n", 1)[0]
        self.assertTrue(body.rstrip().endswith(
            'install_pre_push "$1" "$dest" || return 1\n'
            '  [ "$memory_clone" = false ] || return 0\n'
            '  github_repo_allow "$1"'
        ))
        install = (ROOT / "host/bin/agentctl").read_text().split("cmd_install() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("\n  ensure_git_hooks || return 1\n", install)

    def test_install_reapplies_to_every_listed_clone(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d, "home")
            ws = home / "workspace"
            ws.mkdir(parents=True)
            for name in ("remote-agent", "personalAccounting", "personal-notes"):
                git(d, "init", "-q", "-b", "main", str(ws / name))
            (ws / "personalAccounting/.git/hooks/pre-push").write_text(LEGACY)
            (ws / "personal-notes/.git/hooks/pre-push").write_text(LEGACY)
            repos = pathlib.Path(d, "repos")
            repos.write_text("o/remote-agent\no/personalAccounting\no/personal-notes\no/not-cloned\no/..\nbad line\n")
            script = (f"AGENT_USER=agent; AGENT_HOME='{home}'; RA_ROOT='{ROOT / 'host'}'; GITHUB_REPOS_FILE='{repos}'\n"
                      'log() { echo "LOG $*"; }\n'
                      'sudo() { [ "$1 $2 $3" = "-u agent -H" ] || exit 9; shift 3; "$@"; }\n'
                      + agentctl_function("install_pre_push") + agentctl_function("ensure_git_hooks")
                      + "ensure_git_hooks\n")
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=GIT_ENV)
            self.assertEqual(r.returncode, 0, r.stderr)
            for name in ("remote-agent", "personalAccounting"):
                self.assertEqual((ws / name / ".git/hooks/pre-push").read_bytes(), HOOK.read_bytes())
            self.assertEqual((ws / "personal-notes/.git/hooks/pre-push").read_bytes(), HOOK.read_bytes())
            self.assertNotIn("LOG", r.stdout)  # no warnings: not-cloned and bad lines are skipped quietly

    def test_install_without_a_repo_list(self):
        script = ("GITHUB_REPOS_FILE=/nonexistent/repos\n" + agentctl_function("ensure_git_hooks")
                  + "ensure_git_hooks && echo ok\n")
        self.assertEqual(subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout, "ok\n")

    def test_install_exempts_the_legacy_path_or_the_configured_backup(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            legacy = home / "workspace/remote-agent-memory"
            configured = home / ".local/state/remote-agent/memory-backups/team/private-backup"
            sibling = home / "workspace/private-backup"
            for path in (legacy, configured, sibling):
                path.parent.mkdir(parents=True, exist_ok=True)
                git(home, "init", "-q", str(path))
            for path in (legacy, configured):
                (path / ".git/hooks/pre-push").write_text(LEGACY)
            functions = agentctl_function("install_pre_push") + "\n" + agentctl_function("ensure_git_hooks")
            script = r"""
AGENT_USER=agent AGENT_HOME=$1 RA_ROOT=$2 GITHUB_REPOS_FILE="$1/repos"
LEGACY_MEMORY_BACKUP_PATH="$1/workspace/remote-agent-memory"
sudo() { shift 3; "$@"; }
printf '%s\n' old/remote-agent-memory other/private-backup >"$GITHUB_REPOS_FILE"
""" + functions + r"""
ensure_git_hooks
test ! -e "$LEGACY_MEMORY_BACKUP_PATH/.git/hooks/pre-push"
MEMORY_CONFIGURED=true MEMORY_REPO=team/private-backup
MEMORY_BACKUP_SUBDIR=.local/state/remote-agent/memory-backups/team/private-backup
ensure_git_hooks
test ! -e "$AGENT_HOME/$MEMORY_BACKUP_SUBDIR/.git/hooks/pre-push"
test -x "$LEGACY_MEMORY_BACKUP_PATH/.git/hooks/pre-push"
test -x "$AGENT_HOME/workspace/private-backup/.git/hooks/pre-push"
"""
            result = subprocess.run(["bash", "-eu", "-c", script, "_", d, str(ROOT / "host")],
                                    capture_output=True, text=True, env=GIT_ENV)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_only_the_configured_vault_clone_is_exempt(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            workspace = root / "workspace"
            workspace.mkdir()
            for clone in (root / "custom notes", workspace / "notes"):
                git(root, "init", "-q", str(clone))
                git(clone, "remote", "add", "origin", "git@github.com:owner/notes.git")
            repo_list = root / "repos"
            repo_list.write_text("other/notes\n")
            vault_hook = root / "custom notes/.git/hooks/pre-push"
            vault_hook.write_text(LEGACY)
            env = {**GIT_ENV, "RA_TRACES": str(root / "traces"), "RA_TRACE_ID": "t_0123456789abcdef"}
            functions = agentctl_function("install_pre_push") + agentctl_function("ensure_git_hooks")
            script = r"""
AGENT_HOME=$1 RA_ROOT=$2 GITHUB_REPOS_FILE="$1/repos" AGENT_USER=agent
VAULT_REPO=$4 VAULT_PATH="$1/custom notes" VAULT_ENABLED=$3
log() { echo "$*" >&2; }
sudo() { shift 3; "$@"; }
load_channel_switches() {
  [ "$*" = apply-vault-policy ] || return 9
  echo "$VAULT_REPO" > "$AGENT_HOME/retained"
}
""" + functions + "\nensure_git_hooks"
            shell = ["bash", "-eu", "-c", script, "_", d, str(ROOT / "host")]
            r = subprocess.run([*shell, "true", "Other/Notes"], capture_output=True, text=True, env=env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("clone of vault.repo", r.stderr)
            self.assertTrue(vault_hook.exists())
            self.assertFalse((root / "retained").exists())
            for enabled in ("true", "false"):
                r = subprocess.run([*shell, enabled, "Owner/Notes"],
                                   capture_output=True, text=True, env=env)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual((root / "retained").read_text(), "Owner/Notes\n")
                self.assertEqual(vault_hook.exists(), enabled == "false")
                self.assertEqual((workspace / "notes/.git/hooks/pre-push").read_bytes(), HOOK.read_bytes())
            [log] = (root / "traces/turns").glob("*.jsonl")
            events = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual([e["outcome"] for e in events], ["error", "ok", "ok"])
            for event in events:
                self.assertEqual((event["action"], event["trace_id"], event["meta"]),
                                 ("vault.hook.reconcile", "t_0123456789abcdef", {}))

    def test_disabled_vault_provisioning_stops_before_access(self):
        script = r"""
AGENT_HOME=/home/agent
repo_check() { :; }
load_channel_switches() { [ "$*" = "repo-policy OWNER/Notes" ] || return 9; return 3; }
as_agent_repo() { echo "would run as agent"; }
install_pre_push() { echo "would set hook"; }
github_repo_allow() { echo "would add to allowlist"; }
"""
        for func in ("cmd_clone", "cmd_repo_key"):
            result = subprocess.run(["bash", "-eu", "-c", script + agentctl_function(func) + f"\n{func} OWNER/Notes"],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 3, result.stderr)
            self.assertEqual(result.stdout, "")

    def clone_with_fake_github(self, d, prepare):
        """cmd_clone owner/notes against a fake ssh that serves local bare repos and logs every target."""
        root = pathlib.Path(d)
        remotes, home = root / "remotes", root / "home"
        for name in ("notes", "vault"):
            seed = root / f"seed-{name}"
            git(root, "init", "-q", "-b", "main", str(seed))
            git(seed, "commit", "-q", "--allow-empty", "-m", name)
            git(root, "clone", "-q", "--bare", str(seed), str(remotes / f"owner/{name}.git"))
        dest = home / "workspace/notes"
        git(root, "clone", "-q", str(remotes / "owner/notes.git"), str(dest))
        git(root / "seed-notes", "commit", "-q", "--allow-empty", "-m", "newer")
        git(root / "seed-notes", "push", "-q", str(remotes / "owner/notes.git"), "main")
        prepare(dest)
        (home / ".ssh").mkdir(parents=True)
        (home / ".ssh/deploy_owner__notes").write_text("key")
        ssh_log = root / "ssh.log"
        fake_ssh = root / "fake-ssh"
        fake_ssh.write_text(f'#!/bin/bash\necho "$*" >> "{ssh_log}"\ncd "{remotes}" && exec sh -c "${{@: -1}}"\n')
        fake_ssh.chmod(0o755)
        script = r"""
AGENT_HOME=$1 AGENT_USER=agent VAULT_REPO=owner/vault VAULT_PATH="$1/vault"
repo_check() { :; }
load_channel_switches() { :; }
install_pre_push() { :; }
github_repo_allow() { echo allowed; }
die() { echo "$*" >&2; exit 1; }
sudo() { shift 3; "$@"; }
""" + agentctl_function("as_agent_repo") + agentctl_function("cmd_clone") + "\ncmd_clone owner/notes"
        env = {**GIT_ENV, "HOME": str(home), "GIT_SSH_COMMAND": str(fake_ssh)}
        r = subprocess.run(["bash", "-eu", "-c", script, "_", str(home)], capture_output=True, text=True, env=env)
        return r, dest, (ssh_log.read_text() if ssh_log.exists() else ""), remotes

    @NEEDS
    def test_existing_clone_reaches_only_the_approved_repo(self):
        """An agent-writable .git/config cannot point the pull or the write probe at the disconnected vault."""
        vault = "git@github.com:owner/vault.git"

        def redirect(dest):
            git(dest, "remote", "add", "vault", vault)
            git(dest, "config", "branch.main.remote", "vault")
            git(dest, "config", "remote.origin.pushurl", vault)

        with tempfile.TemporaryDirectory() as d:
            r, dest, ssh_log, remotes = self.clone_with_fake_github(d, redirect)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("allowed", r.stdout)
            self.assertIn("git-upload-pack 'owner/notes.git'", ssh_log)
            self.assertIn("git-receive-pack 'owner/notes.git'", ssh_log)
            self.assertNotIn("vault", ssh_log)
            self.assertEqual(git(dest, "rev-parse", "HEAD").stdout,
                             git(remotes / "owner/notes.git", "rev-parse", "main").stdout)
            self.assertEqual(git(dest, "config", "--get-all", "remote.origin.pushurl", check=False).stdout, "")

    @NEEDS
    def test_url_rewrites_to_another_repo_are_refused(self):
        approved, vault = "git@github.com:owner/notes.git", "git@github.com:owner/vault.git"
        for key in ("insteadOf", "pushInsteadOf"):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as d:
                r, _, ssh_log, _ = self.clone_with_fake_github(
                    d, lambda dest, key=key: git(dest, "config", f"url.{vault}.{key}", approved))
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("refusing", r.stderr)
                self.assertNotIn("vault", ssh_log)
                self.assertNotIn("allowed", r.stdout)


class DevJobPushTest(unittest.TestCase):
    """Dev jobs push only their agent/* branch (never the default branch): the guard never gets in their way."""

    def test_every_dev_job_push_is_the_job_branch(self):
        pushes, stages = [], set()
        for f in sorted((ROOT / "host/lib/devjobs").glob("*.py")):
            source = f.read_text()
            for m in re.finditer(r'git\([^\n]*"push"[^\n]*', source):
                pushes.append((f.name, m.group(0)))
            for m in re.finditer(r'\.push_branch\([^\n]*', source):
                with self.subTest(file=f.name, call=m.group(0)):
                    self.assertRegex(m.group(0), r', (?:self\.)?branch, "[a-z]+"')
                    stages.add(re.search(r'"([a-z]+)"', m.group(0)).group(1))
        self.assertEqual(stages, {"initial", "fix", "continue", "sync", "salvage", "defer", "accept"})
        self.assertEqual([name for name, _ in pushes], ["dev_jobs.py"])
        for name, call in pushes:
            with self.subTest(file=name, call=call):
                self.assertRegex(call, r'"origin", ref\)')
        self.assertIn('ref = f"{head}:refs/heads/{branch}" if head else branch',
                      (ROOT / "host/lib/devjobs/dev_jobs.py").read_text())


if __name__ == "__main__":
    unittest.main()
