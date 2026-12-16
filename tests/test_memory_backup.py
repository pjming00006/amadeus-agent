"""Offline tests for the nightly memory backup: host/lib/memory-backup.sh run against a temporary
HOME, with a local bare repo as "origin" (no GitHub, no network), plus its systemd units and the
README template.

Run: make test   (or: python -m unittest discover -s tests)
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

from support import LIB, ROOT, ROOTLIB, agentctl_function

SCRIPT = LIB / "memory-backup.sh"
SYSTEMD = ROOT / "host/systemd"


def git(*args, cwd=None, check=True):
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    p = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    if check:
        assert p.returncode == 0, p.stderr
    return p.stdout.strip()


class MemoryBackup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name)
        self.mem = self.home / "agent-memory"
        self.mem.mkdir()
        (self.mem / "MEMORY.md").write_text("- [A](a.md) — a\n")
        (self.mem / "a.md").write_text("A\n")
        (self.mem / "INSTRUCTIONS.md").write_text("be nice\n")
        self.repo = self.home / "workspace/remote-agent-memory"
        self.origin = self.home / "origin.git"
        self.status = self.home / ".local/state/remote-agent/memory-backup.status"
        # Run the real backup and loader against private policy files, independently of this host's switches.
        bundle = self.home / "bundle"
        lib = bundle / "lib"
        lib.mkdir(parents=True)
        for name in (SCRIPT.name, "agent_memory.py", "host_config.py"):
            shutil.copyfile(LIB / name, lib / name)
        env_file = self.home / "host.env"
        env_file.write_text("RA_NAME=work-host\nAWS_REGION=eu-west-2\n")
        host_config = lib / "host_config.py"
        host_config.write_text(host_config.read_text().replace('"/etc/remote-agent/env"', repr(str(env_file))))
        for name in ("prompts", "tracing"):
            (lib / name).symlink_to(LIB / name, target_is_directory=True)
        (lib / "trace_id.py").symlink_to(LIB / "trace_id.py")
        (lib / "devjobs").mkdir()
        (lib / "boto3.py").write_text(
            'import os\n'
            'class SSM:\n'
            '    def get_parameter(self, *, Name, WithDecryption):\n'
            '        assert WithDecryption\n'
            '        token = ""\n'
            '        if Name == "/work-host/secrets/github-pr-token" and os.environ["TEST_VISIBILITY"] != "no-token":\n'
            '            token = "test-token"\n'
            '        return {"Parameter": {"Value": token}}\n'
            'def client(service, *, region_name):\n'
            '    assert service == "ssm" and region_name == "eu-west-2"\n'
            '    return SSM()\n'
        )
        (lib / "devjobs/github_auth.py").write_text(
            (LIB / "devjobs/github_auth.py").read_text() + '\n\n'
            'def github_request(method, path, token):\n'
            '    import os\n'
            '    assert method == "GET" and token == "test-token"\n'
            '    visibility = os.environ["TEST_VISIBILITY"]\n'
            '    if visibility == "unavailable":\n'
            '        raise OSError("network down")\n'
            '    full_name = "moved/repo" if visibility == "redirected" else path.removeprefix("/repos/")\n'
            '    return {"full_name": full_name, "visibility": visibility, "private": visibility != "public"}\n'
        )
        common = bundle / "rootlib/ra_common"
        common.mkdir(parents=True)
        shutil.copyfile(ROOTLIB / "ra_common/owner_tz.py", common / "owner_tz.py")
        source = (ROOTLIB / "ra_common/instance_switches.py").read_text()
        self.policy = self.home / "instance.json"
        (common / "instance_switches.py").write_text(
            source.replace('Path("/etc/remote-agent/instance.json")', f"Path({str(self.policy)!r})")
            .replace('Path("/srv/agent/vault-identity.json")', f"Path({str(self.home / 'identity.json')!r})")
            .replace('Path("/srv/agent/home/workspace/remote-agent-memory")', f"Path({str(self.repo)!r})")
            .replace("st_uid == 0", f"st_uid == {os.getuid()}"))
        self.script = lib / SCRIPT.name

    def tearDown(self):
        self.tmp.cleanup()

    def setup_remote(self, initial_commit=True):
        """Like GitHub's auto_init repo + `agentctl clone`: a bare origin with one README commit."""
        git("init", "-q", "--bare", "-b", "main", str(self.origin))
        if initial_commit:
            seed = self.home / "seed"
            git("clone", "-q", str(self.origin), str(seed))
            (seed / "README.md").write_text("# remote-agent-memory\n")
            git("add", "-A", cwd=seed)
            git("commit", "-q", "-m", "Initial commit", cwd=seed)
            git("push", "-q", "origin", "HEAD:main", cwd=seed)
        self.repo.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "-q", str(self.origin), str(self.repo))

    def run_backup(self, code=0, **overrides):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("RA_MEMORY", "GIT_"))}
        env.pop("RA_NAME", None)
        env.pop("AWS_REGION", None)
        env.update(HOME=str(self.home), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                   RA_TRACES=str(self.home / "traces"), RA_TRACE_ID="t_12345678", TEST_VISIBILITY="private")
        env.update(overrides)
        p = subprocess.run(["bash", str(self.script)], env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, code, p.stderr)
        return p.stderr

    def actions(self):
        return [json.loads(line) for p in sorted((self.home / "traces/turns").glob("*.jsonl"))
                for line in p.read_text().splitlines()]

    def origin_log(self):
        return git("--git-dir", str(self.origin), "log", "--format=%s", "main").splitlines()

    def origin_files(self):
        return sorted(git("--git-dir", str(self.origin), "ls-tree", "-r", "--name-only", "main").splitlines())

    def test_remote_not_set_up_exits_zero(self):
        err = self.run_backup(0)
        self.assertIn("remote not set up", err)
        self.assertIn("skipped: remote not set up", self.status.read_text())
        # The README is still created in the live folder.
        readme = (self.mem / "README.md").read_text()
        self.assertIn("where the owner specifies", readme)
        self.assertNotIn("vault", readme)

    def setup_explicit_remote(self, repo="team/team-memory"):
        self.setup_remote()
        destination = self.home / ".local/state/remote-agent/memory-backups" / repo.lower()
        destination.parent.mkdir(parents=True)
        self.repo.rename(destination)
        self.policy.write_text(json.dumps({"memory": {"enabled": True, "backup": True, "repo": repo}}))
        git("remote", "set-url", "origin", f"git@github.com:{repo}.git", cwd=destination)
        ssh = self.home / "local-ssh"
        ssh.write_text(
            '#!/bin/bash\ncase "${*: -1}" in\n'
            'git-upload-pack*) exec git-upload-pack "$HOME/origin.git";;\n'
            'git-receive-pack*) exec git-receive-pack "$HOME/origin.git";;\n'
            'esac\nexit 1\n'
        )
        ssh.chmod(0o755)
        git("config", "core.sshCommand", str(ssh), cwd=destination)
        return destination

    def test_explicit_backup_uses_configured_checkout_and_pushes(self):
        self.setup_explicit_remote("Team/team-memory")
        self.run_backup(RA_MEMORY_BACKUP_DIR=str(self.home / "unused"))
        self.assertIn("a.md", self.origin_files())
        self.assertIn("pushed", self.status.read_text())
        self.assertFalse(self.repo.exists())

    def test_explicit_backup_rejects_wrong_remote_before_mirroring(self):
        destination = self.setup_explicit_remote()
        git("remote", "set-url", "--push", "origin", str(self.origin), cwd=destination)
        self.assertIn("fetch from and push only to memory.repo", self.run_backup(1))
        self.assertEqual(self.origin_log(), ["Initial commit"])
        self.assertFalse((destination / "a.md").exists())

    def test_provisioning_keeps_same_named_checkout_for_another_owner(self):
        self.setup_remote()
        git("remote", "set-url", "origin", "git@github.com:personal/remote-agent-memory.git", cwd=self.repo)
        git("config", "core.sshCommand", "ssh -i personal-key", cwd=self.repo)
        (self.repo / "keep.md").write_text("Personal checkout")
        (self.home / ".ssh").mkdir()
        (self.home / ".ssh/deploy_team__remote-agent-memory").touch()
        tools = self.home / "bin"
        tools.mkdir()
        ssh = tools / "ssh"
        ssh.write_text(
            '#!/bin/bash\ncase "${*: -1}" in\n'
            '"git-upload-pack \'team/remote-agent-memory.git\'") exec git-upload-pack "$HOME/origin.git";;\n'
            '"git-receive-pack \'team/remote-agent-memory.git\'") exec git-receive-pack "$HOME/origin.git";;\n'
            'esac\nexit 1\n'
        )
        ssh.chmod(0o755)
        script = r"""
AGENT_HOME=$HOME AGENT_USER=agent VAULT_REPO= VAULT_PATH=
MEMORY_REPO=team/remote-agent-memory
MEMORY_BACKUP_SUBDIR=.local/state/remote-agent/memory-backups/team/remote-agent-memory
load_channel_switches() { :; }
install_pre_push() { :; }
github_repo_allow() { return 99; }
sudo() { shift 3; "$@"; }
""" + "\n".join(agentctl_function(name) for name in ("repo_check", "as_agent_repo", "cmd_clone"))
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(HOME=str(self.home), PATH=f"{tools}{os.pathsep}{os.environ['PATH']}",
                   GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        command = ["bash", "-eu", "-c", script + '\ncmd_clone "$MEMORY_REPO"']
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        destination = self.home / ".local/state/remote-agent/memory-backups/team/remote-agent-memory"
        self.assertEqual(git("remote", "get-url", "origin", cwd=destination),
                         "git@github.com:team/remote-agent-memory.git")
        self.assertEqual(git("remote", "get-url", "origin", cwd=self.repo),
                         "git@github.com:personal/remote-agent-memory.git")
        self.assertEqual(git("config", "core.sshCommand", cwd=self.repo), "ssh -i personal-key")
        self.assertEqual((self.repo / "keep.md").read_text(), "Personal checkout")
        git("remote", "set-url", "origin", "git@github.com:other/remote-agent-memory.git", cwd=destination)
        git("config", "core.sshCommand", "ssh -i other-key", cwd=destination)
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(git("remote", "get-url", "origin", cwd=destination),
                         "git@github.com:other/remote-agent-memory.git")
        self.assertEqual(git("config", "core.sshCommand", cwd=destination), "ssh -i other-key")

    def test_explicit_backup_rejects_public_or_unverified_repo_before_mirroring(self):
        destination = self.setup_explicit_remote()
        (destination / "keep.md").write_text("Do not delete")
        for visibility in ("public", "internal", "no-token", "unavailable", "redirected"):
            with self.subTest(visibility=visibility):
                err = self.run_backup(1, TEST_VISIBILITY=visibility)
                expected = "must be a private GitHub repository" if visibility in {"public", "internal"} else (
                    "Could not verify memory.repo visibility"
                )
                self.assertIn(expected, err)
                self.assertEqual((destination / "keep.md").read_text(), "Do not delete")
                self.assertFalse((destination / "a.md").exists())
                self.assertEqual(self.origin_log(), ["Initial commit"])

    def test_off_switches_never_sync_even_if_backup_script_is_run(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.policy.write_text(json.dumps({"memory": {
                    "enabled": enabled, "backup": False, "repo": "team/team-memory",
                }}))
                self.assertIn("backup is disabled", self.run_backup())
                self.assertFalse(self.repo.exists())
                self.assertFalse((self.mem / "README.md").exists())
        for event in self.actions():
            self.assertEqual((event["action"], event["outcome"], event["reason"]),
                             ("memory_backup.prepare", "refused", "backup_disabled"))

    def test_agentctl_export_records_outcome_without_the_destination(self):
        self.policy.write_text('{"memory":{"enabled":true,"backup":false}}')
        script = r"""
RA_ROOT=$1 AGENT_USER=agent
id() { echo 0; }
sudo() { shift 3; "$@"; }
trace_memory_action() { printf 'trace %s\n' "$*" >&2; }
activity_record() { printf 'activity %s\n' "$*" >&2; }
""" + agentctl_function("cmd_memory_export") + '\ncmd_memory_export export "$2"'
        result = subprocess.run(
            ["bash", "-eu", "-c", script, "_", str(self.script.parents[1]), str(self.home)],
            env=dict(os.environ, RA_MEMORY_DIR=str(self.mem)), capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        archive, = self.home.glob("agent-memory-*.tar.gz")
        self.assertEqual(result.stdout.strip(), f"Exported shared memory to {archive}")
        self.assertEqual(result.stderr.splitlines(), [
            "trace memory_backup.export 0", "activity memory export done owner shared memory export",
        ])

    def set_vault(self, path, enabled=True):
        self.policy.write_text(json.dumps({"vault": {
            "enabled": enabled, "repo": "owner/personal-notes", "clone_path": str(path),
        }}))

    def test_fresh_enabled_readme_and_generated_guidance_removed_on_disable(self):
        self.setup_remote()
        self.set_vault(self.home / "notes")
        self.run_backup()
        readme = self.mem / "README.md"
        self.assertIn(f"`personal-notes` notes vault at `{self.home / 'notes'}`", readme.read_text())
        self.policy.write_text('{"vault": {"enabled": false}}')
        self.run_backup()
        self.assertNotIn("vault", readme.read_text())
        self.assertEqual(git("--git-dir", str(self.origin), "show", "main:README.md"), readme.read_text().strip())

    def test_legacy_readme_refreshes_generated_paragraph_and_keeps_owner_edits(self):
        self.setup_remote()
        readme = self.mem / "README.md"
        legacy = (
            b"It is **not** the owner's personal knowledge base. Diaries, learning notes, reflections, experiences and\n"
            b"reading notes belong in the owner's separate notes vault (the `personal-notes` Obsidian repo). Memory holds\n"
            b"at most a short pointer to such a note, never the note itself."
        )
        original = b"# M\xe9moire\n\n" + legacy + b"\n\nOwner edits: caf\xe9.\n"
        expected = (b"# M\xe9moire\n\n"
                    b"Keep diaries, learning notes, reflections, experiences and reading notes where the owner "
                    b"specifies.\nAgent memory holds at most a short pointer to each note.\n\nOwner edits: caf\xe9.\n")
        readme.write_bytes(original)
        subprocess.run(["python3", "-I", str(self.script.with_name("agent_memory.py")), str(self.mem)], check=True)
        self.assertEqual(readme.read_bytes(), expected)

        readme.write_bytes(original)
        self.run_backup()
        self.assertEqual(readme.read_bytes(), expected)
        self.assertEqual((self.repo / "README.md").read_bytes(), expected)
        self.assertIn("pushed", self.status.read_text())

    def test_backup_refuses_vault_alias_before_git_or_rsync(self):
        self.setup_remote()
        vault = self.home / "notes"
        self.repo.rename(vault)
        alias = self.home / "alias"
        alias.symlink_to(vault, target_is_directory=True)
        self.set_vault(vault)
        note = vault / "untracked.md"
        note.write_text("Private notes\n")
        blocked = self.home / "blocked"
        blocked.mkdir()
        for name in ("git", "rsync"):
            command = blocked / name
            command.write_text("#!/bin/sh\ntouch \"$HOME/ran-command\"\nexit 9\n")
            command.chmod(0o755)
        err = self.run_backup(1, RA_MEMORY_BACKUP_DIR=str(alias), PATH=f"{blocked}:{os.environ['PATH']}")
        self.assertIn("backup destination is the configured", err)
        self.assertFalse((self.home / "ran-command").exists())
        self.assertEqual(note.read_text(), "Private notes\n")
        event, = self.actions()
        self.assertEqual((event["action"], event["outcome"], event["reason"], event["meta"]),
                         ("memory_backup.prepare", "refused", "vault_destination", {}))

    def test_backup_refuses_another_clone_with_vault_push_remote(self):
        self.setup_remote()
        self.set_vault(self.home / "notes", enabled=False)
        git("remote", "set-url", "--push", "origin", "git@github.com:Owner/Personal-Notes.git", cwd=self.repo)
        self.assertIn("backup destination is the configured", self.run_backup(1))
        self.assertEqual(self.origin_log(), ["Initial commit"])
        self.assertFalse((self.repo / "a.md").exists())

    def test_first_sync_commits_and_pushes(self):
        self.setup_remote()
        (self.mem / ".migration").mkdir()
        (self.mem / ".migration/x.MEMORY.md").write_text("old\n")
        (self.mem / "a.md.swp").write_text("tmp")
        self.run_backup()
        log = self.origin_log()
        self.assertRegex(log[0], r"^sync \d{4}-\d{2}-\d{2}: 5 changed$")  # 4 memory files + .gitignore
        self.assertEqual(self.origin_files(),
                         [".gitignore", "INSTRUCTIONS.md", "MEMORY.md", "README.md", "a.md"])
        # The live README (from the template) replaced GitHub's auto-init one.
        self.assertIn("Agent memory", git("--git-dir", str(self.origin), "show", "main:README.md"))
        self.assertIn("ok: sync", self.status.read_text())
        self.assertIn("pushed", self.status.read_text())
        # The live folder is not a git tree.
        self.assertFalse((self.mem / ".git").exists())
        readme, commit, push = self.actions()
        self.assertEqual([(e["action"], e["outcome"]) for e in (readme, commit, push)],
                         [("memory_backup.readme", "ok"), ("memory_backup.commit", "ok"), ("memory_backup.push", "ok")])
        self.assertEqual(readme["trace_id"], commit["trace_id"])
        self.assertEqual(commit["trace_id"], push["trace_id"])
        self.assertNotIn(commit["trace_id"], (None, "t_12345678"))
        self.assertTrue(all(e["meta"] == {} for e in (commit, push)))

    def test_no_change_no_commit_then_counts_changes(self):
        self.setup_remote()
        self.run_backup()
        n = len(self.origin_log())
        self.run_backup()
        self.assertEqual(len(self.origin_log()), n)
        self.assertIn("ok: no changes", self.status.read_text())

        (self.mem / "a.md").write_text("A2\n")
        (self.mem / "b.md").write_text("B\n")
        (self.mem / "INSTRUCTIONS.md").unlink()
        self.run_backup()
        self.assertRegex(self.origin_log()[0], r": 3 changed$")
        self.assertNotIn("INSTRUCTIONS.md", self.origin_files())

    def test_custom_readme_preserved(self):
        (self.mem / "README.md").write_text("mine\n")
        self.run_backup()
        self.assertEqual((self.mem / "README.md").read_text(), "mine\n")

    def test_secret_files_held_back(self):
        self.setup_remote()
        self.run_backup()
        (self.mem / "leak.md").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nsecretkeybody\n")
        (self.mem / "a.md").write_text("token ghp_" + "x" * 36 + "\n")
        (self.mem / "ok.md").write_text("fine\n")
        err = self.run_backup(1)
        self.assertIn("refused to commit secret-looking file(s)", err)
        refused, = [e for e in self.actions() if e["outcome"] == "refused"]
        self.assertEqual((refused["reason"], refused["meta"]), ("files_held", {}))
        self.assertIn("leak.md", err)
        self.assertNotIn("secretkeybody", err)  # names only, never content (not hex: a commit sha can contain "abc")
        files = self.origin_files()
        self.assertIn("ok.md", files)
        self.assertNotIn("leak.md", files)
        self.assertEqual(git("--git-dir", str(self.origin), "show", "main:a.md"), "A")
        self.assertIn("warning:", self.status.read_text())

    def test_empty_remote(self):
        self.setup_remote(initial_commit=False)
        self.run_backup()
        self.assertEqual(len(self.origin_log()), 1)
        self.assertIn("a.md", self.origin_files())

    def test_remote_ahead_fast_forwards_live_copy_wins(self):
        self.setup_remote()
        self.run_backup()
        other = self.home / "other"
        git("clone", "-q", str(self.origin), str(other))
        (other / "a.md").write_text("edited on github\n")
        git("commit", "-q", "-am", "web edit", cwd=other)
        git("push", "-q", "origin", "HEAD:main", cwd=other)
        self.run_backup()
        self.assertEqual(git("--git-dir", str(self.origin), "show", "main:a.md"), "A")
        self.assertEqual(self.origin_log()[1], "web edit")

    def test_diverged_fails_without_force(self):
        self.setup_remote()
        self.run_backup()
        other = self.home / "other"
        git("clone", "-q", str(self.origin), str(other))
        (other / "x.md").write_text("x\n")
        git("add", "-A", cwd=other)
        git("commit", "-q", "-m", "remote side", cwd=other)
        git("push", "-q", "origin", "HEAD:main", cwd=other)
        (self.repo / "y.md").write_text("y\n")
        git("add", "-A", cwd=self.repo)
        git("commit", "-q", "-m", "local side", cwd=self.repo)
        err = self.run_backup(1)
        self.assertIn("diverged", err)
        self.assertEqual(self.origin_log()[0], "remote side")

    def test_failed_push_is_retried(self):
        self.setup_remote()
        self.run_backup()
        good = git("remote", "get-url", "origin", cwd=self.repo)
        git("remote", "set-url", "--push", "origin", str(self.home / "missing.git"), cwd=self.repo)
        (self.mem / "b.md").write_text("B\n")
        self.run_backup(1)
        self.assertIn("push failed", self.status.read_text())
        git("remote", "set-url", "--push", "origin", good, cwd=self.repo)
        self.run_backup()
        self.assertIn("b.md", self.origin_files())
        self.assertIn("ok: no changes, pushed", self.status.read_text())
        commit, failed, retry = self.actions()[-3:]
        self.assertEqual((failed["outcome"], failed["reason"], retry["outcome"]), ("error", "push_failed", "ok"))
        self.assertEqual(commit["trace_id"], failed["trace_id"])
        self.assertNotEqual(failed["trace_id"], retry["trace_id"])

    def test_failed_commit_is_traced(self):
        self.setup_remote()
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.run_backup(1)
        _, event = self.actions()
        self.assertEqual((event["action"], event["outcome"], event["reason"]),
                         ("memory_backup.commit", "error", "commit_failed"))

    def test_never_force_pushes(self):
        pushes = [ln for ln in SCRIPT.read_text().splitlines() if " push " in ln and not ln.lstrip().startswith("#")]
        self.assertTrue(pushes)
        for ln in pushes:
            self.assertNotRegex(ln, r"--force|\s-f\b|\+HEAD|\+refs")


class Units(unittest.TestCase):
    def test_timer_is_nightly_persistent(self):
        timer = (SYSTEMD / "remote-agent-memory-backup.timer").read_text()
        self.assertIn("OnCalendar=*-*-* 23:30:00@MEMORY_TIMEZONE@", timer)
        self.assertIn("Persistent=true", timer)

    def test_service_runs_as_agent_without_llm(self):
        svc = (SYSTEMD / "remote-agent-memory-backup.service").read_text()
        self.assertIn("User=@AGENT_USER@", svc)
        self.assertIn("lib/memory-backup.sh", svc)
        self.assertNotRegex(SCRIPT.read_text(), r"\b(claude|codex|agent-tasks|provider_chat)\b")

    def test_agentctl_enables_and_removes_backup_units(self):
        functions = "\n".join(agentctl_function(name) for name in ("install_unit", "remove_disabled_memory_backup"))
        script = r"""
RA_ROOT=$1 SYSTEMD_DIR=$2 AGENT_USER=agent TMUX_SOCKET=agent
UNIT=remote-agent.service
IDLE_UNITS=(remote-agent-idle.service remote-agent-idle.timer)
BACKUP_UNITS=(remote-agent-memory-backup.service remote-agent-memory-backup.timer)
CHANNEL_CHECK_UNIT=remote-agent-channel-check@.service JOBS_UNIT=remote-agent-jobs.service
EVAL_UNIT=remote-agent-llm-eval.service EVAL_PATH=remote-agent-llm-eval.path
TELEGRAM_CONFIGURED=false SLACK_SWITCH=false MEMORY_TIMEZONE=America/New_York MEMORY_BACKUP=true
systemctl() {
  if [ "$1" = cat ]; then test -f "$SYSTEMD_DIR/$2"; else printf '%s\n' "$*" >&2; fi
}
for fn in install_chat_units deploy_note install_report_timer install_mail_archive_timer install_retention_timer install_gpu_stop_unit; do
  eval "$fn() { :; }"
done
running_jobs() { return 1; }
provider_name() { echo claude; }
trace_memory_action() { printf 'trace %s\n' "$*" >&2; }
""" + functions + r"""
install_unit
grep -F 'OnCalendar=*-*-* 23:30:00 America/New_York' "$SYSTEMD_DIR/${BACKUP_UNITS[1]}"
MEMORY_BACKUP=false
remove_disabled_memory_backup
install_unit
for unit in "${BACKUP_UNITS[@]}"; do test ! -e "$SYSTEMD_DIR/$unit"; done
"""
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(["bash", "-eu", "-c", script, "_", str(ROOT / "host"), directory],
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count("enable --now remote-agent-memory-backup.timer"), 1)
        self.assertIn("disable --now remote-agent-memory-backup.timer", result.stderr)
        self.assertIn("disable --now remote-agent-memory-backup.service", result.stderr)
        self.assertIn("trace memory_backup.disable 0 remote-agent-memory-backup.service", result.stderr)


class ReadmeTemplate(unittest.TestCase):
    def test_format_matches_agent_memory_rules(self):
        """The README's file format is the one lib/prompts/agent-memory.md teaches (copied, provider-neutral)."""
        block = re.compile(r"```markdown\n.*?```", re.S)
        readme = (LIB / "prompts/agent-memory-readme.md").read_text()
        rules = (LIB / "prompts/agent-memory.md").read_text()
        self.assertEqual(block.search(readme).group(0), block.search(rules).group(0))
        self.assertNotIn("{MEMORY_DIR}", readme)
        for word in ("INSTRUCTIONS.md", "MEMORY.md", "nightly"):
            self.assertIn(word, readme)
        self.assertNotIn("vault", readme)

    def test_boundary_in_agent_rules(self):
        rules = (LIB / "prompts/agent-memory.md").read_text()
        self.assertIn("{PERSONAL_NOTES}", rules)
        self.assertIn("nightly backup", rules)
        self.assertNotIn("or commit it to a repo.", rules)


if __name__ == "__main__":
    unittest.main()
