"""Per-install policy, legacy channel behavior, and startup gating without live services."""

import contextlib
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import support
from ra_common import approval, instance_switches, owner_tz, trace
import accounts
import agent_memory
import host_config
import job_routes
import named_profiles
import prompt_profile

support.stub_boto3()
from chat import slack_bridge, telegram_bridge  # noqa: E402


class SwitchPolicyTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / "instance.json"
        self.identity = self.root / "vault-identity.json"
        self.flag = self.root / "telegram.disabled"
        self.enterContext(mock.patch.multiple(instance_switches, PATH=self.file, TELEGRAM_DISABLED=self.flag,
                                             VAULT_IDENTITY=self.identity))
        self.enterContext(mock.patch.object(owner_tz, "INSTALLED_TZ", self.root / "timezone.json"))
        # The test runner can write fixtures as an ordinary user. Test UID and mode enforcement separately.
        self.enterContext(mock.patch.object(
            instance_switches, "_protected", side_effect=lambda info: not info.st_mode & 0o022))
        self.enterContext(mock.patch.object(host_config.os, "geteuid", return_value=0))
        self.trace = self.enterContext(mock.patch.object(trace, "trace_write"))

    def write(self, **channels):
        self.file.write_text(json.dumps({"channels": channels}))

    def command(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = host_config.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_legacy_effective_switches_and_manual_slack_control(self):
        self.assertIsNone(instance_switches.load())
        for enabled in (0, 1):
            with mock.patch.object(host_config.subprocess, "run", return_value=SimpleNamespace(returncode=enabled)):
                code, out, _ = self.command("instance-switches")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out), {"channels": {"telegram": True, "slack": enabled == 0},
                                              "vault": {"enabled": False},
                                              "memory": {"enabled": True, "backup": True,
                                                         "timezone": "America/Los_Angeles"}})
        self.flag.touch()
        self.assertEqual(self.command("channel-start", "telegram")[0], 3)
        self.assertEqual(self.command("channel-start", "slack")[0], 0)
        # The legacy flag only controlled the Telegram service.
        instance_switches.require_telegram()

    def test_work_install_disconnects_telegram_before_any_aws_call(self):
        self.write(telegram=False, slack=True)
        code, out, _ = self.command("instance-switches")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"channels": {"telegram": False, "slack": True},
                                          "vault": {"enabled": False},
                                          "memory": {"enabled": True, "backup": True,
                                                     "timezone": "America/Los_Angeles"}})
        self.assertEqual(self.command("channel-start", "slack")[0], 0)
        self.assertEqual(self.command("channel-start", "telegram")[0], 3)
        self.trace.assert_called_with("agentctl", 3, action="telegram.start", reason="channel_disabled")
        with mock.patch.object(host_config, "aws_client") as client, mock.patch.object(approval, "aws") as root_aws:
            for read, args in ((host_config.chat_config, ()), (host_config.bot_token, ({},)),
                               (approval.chat_config, ("/unused",))):
                with self.assertRaisesRegex((instance_switches.SwitchError, approval.Failed), "Telegram is disabled"):
                    read(*args)
            client.assert_not_called()
            root_aws.assert_not_called()
        # The check is per platform: Telegram off doesn't stop another platform's clients.
        for platform in ("slack", "fakechat"):
            instance_switches.require_channel(platform)
        with self.assertRaisesRegex(instance_switches.SwitchError, "^Telegram is disabled on this install$"):
            instance_switches.require_channel("telegram")

    def test_channel_check_reads_the_installed_switches(self):
        """The per-platform check on a validated install file: each platform's own switch decides; a platform with
        no switch there (only telegram and slack have one) is on; the file can't name another platform."""
        self.write(telegram=False, slack=True)
        for platform in ("slack", "fakechat"):
            instance_switches.require_channel(platform)
        with self.assertRaisesRegex(instance_switches.SwitchError, "^Telegram is disabled on this install$"):
            instance_switches.require_channel("telegram")
        self.write(telegram=True, slack=False)
        instance_switches.require_channel("telegram")
        with self.assertRaisesRegex(instance_switches.SwitchError, "^Slack is disabled on this install$"):
            instance_switches.require_channel("slack")
        self.write(telegram=True, fakechat=False)
        with self.assertRaisesRegex(instance_switches.SwitchError, "Unknown switch 'channels.fakechat'"):
            instance_switches.require_channel("fakechat")

    def test_memory_policy_controls_full_and_lean_prompts(self):
        for enabled, backup in ((True, True), (True, False), (False, False)):
            config = {"enabled": enabled, "backup": backup}
            if backup:
                config.update(repo="work/memory", timezone="America/New_York")
            with self.subTest(config=config), mock.patch.object(agent_memory, "memory_dir", return_value=self.root):
                self.file.write_text(json.dumps({"memory": config}))
                self.assertEqual(json.loads(self.command("instance-switches")[1])["memory"], config)
                for profile in ("lean", "full"):
                    self.assertEqual(bool(agent_memory.memory_section("codex", profile)), enabled)
                    self.assertEqual(agent_memory.memory_section("claude", profile), "")

    def test_invalid_memory_policy_fails_without_legacy_defaults(self):
        for config, error in (
            ({}, "memory.enabled"),
            ({"enabled": True, "backup": "yes"}, "JSON boolean"),
            ({"enabled": True, "backup": True}, "memory.repo"),
            ({"enabled": True, "backup": True, "repo": "owner/.."}, "memory.repo"),
            ({"enabled": False, "backup": True, "repo": "work/memory"}, "requires memory.enabled"),
            ({"enabled": True, "timezone": "Unknown/Zone"}, "memory.timezone"),
        ):
            with self.subTest(config=config):
                self.file.write_text(json.dumps({"memory": config}))
                code, out, err = self.command("channel-policy")
                self.assertEqual((code, out), (1, ""))
                self.assertIn(error, err)

    def test_chat_launcher_drops_the_shared_memory_grant_when_disabled(self):
        self.file.write_text('{"memory":{"enabled":false}}')
        with (mock.patch("accounts.subprocess.Popen") as spawn,
              mock.patch("tracing.turn_record.started", return_value=None)):
            accounts.start_chat("codex", "main", None, {"RA_SHARED_MEMORY_ENABLED": "1"})
        self.assertEqual(spawn.call_args.kwargs["env"]["RA_SHARED_MEMORY_ENABLED"], "0")

    def test_vault_policy_and_memory_prompt_profiles(self):
        vault = {"enabled": True, "repo": "owner/my-notes", "clone_path": "/srv/notes/Personal Notes"}
        with mock.patch.object(agent_memory, "memory_dir", return_value=self.root):
            for configured in (vault, {**vault, "enabled": False}, {"enabled": False}):
                self.file.write_text(json.dumps({"channels": {"slack": False}, "vault": configured}))
                self.assertEqual(json.loads(self.command("instance-switches")[1])["vault"], configured)
                for profile in ("lean", "full"):
                    prompt = agent_memory.memory_section("codex", profile)
                    for value in ("vault", "my-notes", vault["clone_path"]):
                        self.assertEqual(value in prompt, configured["enabled"], prompt)
                    self.assertNotIn("{PERSONAL_NOTES}", prompt)
            self.file.unlink()
            self.assertNotIn("vault", agent_memory.memory_section("codex", "full"))

    def test_vault_rejects_missing_or_invalid_enabled_configuration(self):
        for config, error in (
            ({}, "vault.enabled"),
            ({"enabled": "yes"}, "JSON boolean"),
            ({"enabled": True}, "vault.repo"),
            ({"enabled": True, "repo": "notes"}, "vault.repo"),
            ({"enabled": True, "repo": "owner/.."}, "vault.repo"),
            ({"enabled": True, "repo": "owner/notes"}, "vault.clone_path"),
            ({"enabled": True, "repo": "owner/notes", "clone_path": "~/notes"}, "vault.clone_path"),
            ({"enabled": True, "repo": "owner/notes", "clone_path": "/srv/../notes"}, "vault.clone_path"),
        ):
            with self.subTest(config=config):
                self.file.write_text(json.dumps({"vault": config}))
                code, out, err = self.command("channel-policy")
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn(error, err)
                with self.assertRaisesRegex(instance_switches.SwitchError, error):
                    agent_memory.memory_section("codex", "full")

    def test_applied_vault_stays_disconnected_when_section_or_file_is_removed(self):
        config = {"enabled": True, "repo": "owner/notes", "clone_path": str(self.root / "custom notes")}
        self.file.write_text(json.dumps({"vault": config}))
        self.assertEqual(self.command("channel-policy")[0], 0)
        self.assertEqual(self.command("repo-policy", "owner/project")[0], 0)
        self.assertFalse(self.identity.exists())
        self.assertEqual(self.command("apply-vault-policy")[0], 0)
        self.assertEqual(self.identity.stat().st_mode & 0o777, 0o644)
        self.trace.assert_called_with("agentctl", 0, action="vault.identity.retain", reason=None)
        disabled = {**config, "enabled": False}
        for switch in ({"vault": {"enabled": False}}, {}, None):
            with self.subTest(switch=switch):
                if switch is None:
                    self.file.unlink()
                else:
                    self.file.write_text(json.dumps(switch))
                self.assertEqual(instance_switches.disconnected_vault(), disabled)
                self.assertEqual(json.loads(self.command("instance-switches")[1])["vault"], disabled)
                code, out, err = self.command("repo-policy", "Owner/Notes")
                self.assertEqual((code, out), (3, ""))
                self.assertIn("vault is disabled", err)
                self.trace.assert_called_with("agentctl", 3, action="vault.repo.refuse", reason="vault_disabled")
                self.assertEqual(self.command("repo-policy", "owner/project")[0], 0)
        self.file.write_text(json.dumps({"vault": {**config, "repo": "owner/other"}}))
        self.assertIn("identity retained", self.command("instance-switches")[2])
        self.identity.chmod(0o666)
        self.assertIn("root-owned", self.command("instance-switches")[2])

    def test_vault_validation_reserves_the_memory_backup_checkout_and_aliases(self):
        dest = self.root / "workspace/remote-agent-memory"
        dest.mkdir(parents=True)
        alias = self.root / "notes"
        alias.symlink_to(dest, target_is_directory=True)
        with mock.patch.object(instance_switches, "MEMORY_BACKUP_PATH", dest):
            for path in (dest, alias, alias / "nested", dest.parent):
                cfg = {"enabled": True, "repo": "owner/notes", "clone_path": str(path)}
                self.file.write_text(json.dumps({"vault": cfg}))
                code, out, err = self.command("channel-policy")
                self.assertEqual((code, out), (1, ""))
                self.assertIn("reserved memory backup checkout", err)

    def test_mcp_allowlist_validation(self):
        self.assertIsNone(instance_switches.mcp_allowlist(instance_switches.load()))
        self.write(slack=True)
        self.assertIsNone(instance_switches.mcp_allowlist(instance_switches.load()))
        for names in ([], ["browser"]):
            self.file.write_text(json.dumps({"mcp": {"enabled": names}}))
            self.assertEqual(instance_switches.mcp_allowlist(instance_switches.load()), set(names))
            self.assertEqual(json.loads(self.command("channel-policy")[1])["mcp"], {"enabled": names})
        for section, error in (({}, "mcp.enabled is required"), ({"enabled": True}, "JSON list"),
                               ({"enabled": [True]}, "server names"), ({"enabled": ["browser", "browser"]}, "duplicate"),
                               ({"enabled": ["no-such-server"]}, "Unknown MCP servers")):
            with self.subTest(section=section):
                self.file.write_text(json.dumps({"mcp": section}))
                with self.assertRaisesRegex(instance_switches.SwitchError, error):
                    instance_switches.load()

    def test_only_enabled_mcp_guidance_reaches_chat_prompts(self):
        for channels in ({}, {"telegram": False}):
            for names in ([], ["google-flights"], ["browser"], ["laptop-browser"]):
                self.file.write_text(json.dumps({"mcp": {"enabled": names}, "channels": channels}))
                for agent in ("claude", "local"):
                    text = prompt_profile.instructions(agent, "UTC", "12:00", "/files", {})
                    self.assertNotIn("mcp.md", text)
                    if agent == "local" and not channels:
                        core = prompt_profile.TASKS["full"]
                        self.assertIn(str(core), text)
                        core_text = core.read_text()
                        self.assertNotIn("mcp.md", core_text)
                        self.assertIn(f"{prompt_profile.TOOLS_DIR}/", text)
                        text += core_text
                        text += "\n".join(p.read_text() for p in prompt_profile.TOOLS_DIR.glob("*.md"))
                    for server in ("google-flights", "google-hotels", "seats-aero", "nitan", "laptop-browser"):
                        self.assertEqual(server in text, server in names)
                    self.assertEqual("mcp__browser__browser_open" in text, "browser" in names)

    def test_old_flag_takes_precedence_over_explicit_true(self):
        self.write(telegram=True)
        self.flag.touch()
        self.assertEqual(self.command("channel-start", "telegram")[0], 3)

    def test_slack_only_entry_preserves_service_only_legacy_flag(self):
        self.flag.touch()
        self.write(slack=True)
        self.assertEqual(self.command("channel-start", "telegram")[0], 3)
        fake_ssm = mock.Mock()
        fake_ssm.get_parameter.return_value = {"Parameter": {"Value": '{"function_name":"test"}'}}
        self.assertEqual(host_config.chat_config(fake_ssm), {"function_name": "test"})
        boto = mock.Mock()
        boto.client.return_value = fake_ssm
        with mock.patch.object(approval, "aws", return_value=(boto, None, "test")):
            self.assertEqual(approval.chat_config("/unused"), {"function_name": "test"})

    def test_disabled_policy_omits_telegram_tools_from_both_prompt_profiles(self):
        self.write(telegram=False)
        for agent in ("claude", "local"):
            text = prompt_profile.instructions(agent, "UTC", "12:00", "/files", {})
            for term in ("Telegram", "agent-tasks", "tg-send", "tasks.md"):
                self.assertNotIn(term, text)
            self.assertIn("ra-github.md", text)

    def test_bundle_commands_refuse_even_when_called_by_path(self):
        self.write(telegram=False)
        tasks, send = support.load_tool("agent-tasks"), support.load_tool("tg-send")
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              mock.patch.object(send, "read_file") as read,
              mock.patch.object(tasks.task_execution, "task_attempts") as attempts,
              mock.patch.object(host_config.sys, "argv", ["agent-tasks", "results", "t0001"])):
            self.assertNotEqual(tasks.main(), 0)
            self.assertEqual(send.main(["unused"]), 3)
            attempts.assert_not_called()
            read.assert_not_called()
        self.assertIn("Telegram is disabled", out.getvalue())
        self.assertIn("Telegram is disabled", err.getvalue())

    def test_telegram_fallback_is_gated_but_existing_routes_and_profiles_are_retained(self):
        self.write(telegram=False)
        cfg = {"provider": "claude", "settings": {"chat_fallback": "codex, deepseek, local"}}
        config = self.root / "config.json"
        config.write_text(json.dumps(cfg))
        args = (str(config), str(host_config.RA_ROOT), "claude")
        self.assertEqual(self.command("fallback-providers", *args)[:2], (0, ""))
        self.assertEqual(
            self.command("configured-fallback-providers", *args)[:2], (0, "codex\ndeepseek\nlocal\n"))
        state = {"chain": ["codex-alt"], "rules": {"dev": {"ref": "deepseek-flash"}}}
        with (mock.patch.object(job_routes, "load", return_value=state),
              mock.patch.object(named_profiles, "load", return_value={})):
            self.assertEqual(host_config.routed_fallback_providers(cfg), ["codex", "deepseek"])
            registry = named_profiles.registry({})
            with (mock.patch.object(named_profiles, "registry", return_value=registry),
                  mock.patch.object(named_profiles, "load",
                                    return_value={"p-test": SimpleNamespace(agent="local", retired=False)})):
                self.assertEqual(host_config.routed_fallback_providers(cfg), ["codex", "deepseek", "local"])

    def test_invalid_files_fail_before_start(self):
        for data in ('{', 'null', '{"telegram": true}', '{"channels": []}', '{"channels": {"mastodon": false}}',
                     '{"channels": {"slack": "false"}}', '{"channels": {"telegram": 1}}',
                     '{"channels": {"slack": true, "slack": false}}'):
            with self.subTest(data=data):
                self.file.write_text(data)
                with self.assertRaises(instance_switches.SwitchError):
                    instance_switches.load_channels()
                for args in (("channel-start", "slack"), ("channel-start", "telegram"), ("channel-policy",)):
                    code, out, err = self.command(*args)
                    self.assertEqual(code, 1)
                    self.assertFalse(out)
                    self.assertIn(str(self.file), err)
        self.trace.assert_called_with("agentctl", 1, action="telegram.start", reason="invalid_switches")

    def test_switch_file_must_be_protected_and_regular(self):
        self.write(slack=True)
        self.file.chmod(0o664)
        self.assertIn("root-owned regular file", self.command("instance-switches")[2])
        self.file.unlink()
        self.file.symlink_to(self.root / "missing")
        self.assertIn("root-owned regular file", self.command("instance-switches")[2])
        self.file.unlink()
        self.write(slack=True)
        self.root.chmod(0o775)
        self.assertIn("root-owned directory", self.command("instance-switches")[2])

    def test_required_telegram_config_fails_instead_of_idling(self):
        self.write(telegram=True)
        with (mock.patch.object(telegram_bridge, "load_chat_config", return_value=None),
              mock.patch.object(telegram_bridge.time, "sleep") as idle):
            self.assertEqual(telegram_bridge.main(), 1)
            idle.assert_not_called()
            self.file.unlink()
            self.assertEqual(telegram_bridge.main(), 0)
            idle.assert_called_once_with(600)

    def test_slack_off_does_not_open_config_or_credentials(self):
        self.write(slack=False)
        self.assertEqual(self.command("channel-start", "slack")[0], 3)
        self.trace.assert_called_with("agentctl", 3, action="slack.start", reason="channel_disabled")
        umask = os.umask(0o077)
        self.addCleanup(os.umask, umask)
        with (mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(self.root)}),
              mock.patch.object(slack_bridge, "action") as action,
              mock.patch.object(slack_bridge, "read_object") as read):
            self.assertEqual(slack_bridge.main(), 3)
            read.assert_not_called()
            self.assertEqual(action.call_args.args[3], "channel_disabled")

    def test_slack_channel_check_skips_inaccessible_vault_identity(self):
        vault = {"enabled": True, "repo": "owner/notes", "clone_path": str(self.root / "notes")}
        self.file.write_text(json.dumps({"channels": {"telegram": False, "slack": True}, "vault": vault}))
        self.identity.write_text(json.dumps({"repo": vault["repo"], "clone_path": vault["clone_path"]}))
        lstat = Path.lstat

        def sandbox_lstat(path):
            if path == self.identity:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return lstat(path)

        umask = os.umask(0o077)
        self.addCleanup(os.umask, umask)
        with (mock.patch.object(Path, "lstat", sandbox_lstat),
              mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(self.root)}),
              mock.patch.object(slack_bridge, "load_install", side_effect=FileNotFoundError) as load_install,
              mock.patch.object(slack_bridge, "action") as action):
            self.assertEqual(slack_bridge.main(), 1)
            load_install.assert_called_once()
            self.assertEqual(action.call_args.args[3], "startup_failed")
            with self.assertRaisesRegex(instance_switches.SwitchError, "vault-identity.json.*Permission denied"):
                instance_switches.load()
            self.assertEqual(instance_switches.load_channels(), {"telegram": False, "slack": True})

    def test_explicit_slack_fails_for_missing_config_or_credentials(self):
        self.write(slack=True)
        env = {"STATE_DIRECTORY": str(self.root), "CREDENTIALS_DIRECTORY": str(self.root)}
        config = self.root / "slack.json"
        umask = os.umask(0o077)
        self.addCleanup(os.umask, umask)
        with (mock.patch.dict(os.environ, env), mock.patch.object(slack_bridge, "action") as action,
              mock.patch.object(slack_bridge, "SlackAPI") as api):
            self.assertEqual(slack_bridge.main(config), 1)
            config.write_text(json.dumps({"install_id": "test", "workspace_id": "T", "app_id": "A",
                                          "owner_user_id": "U", "channels": ["C"]}))
            self.assertEqual(slack_bridge.main(config), 1)
            (self.root / "slack.tokens").write_text('{"app_token": "xapp-test", "bot_token": "xoxb-test"}')
            self.assertEqual(slack_bridge.main(config), 1)
            self.assertEqual(action.call_args.args[3], "model_config_missing")
            api.assert_not_called()


class PolicyOwnershipTest(unittest.TestCase):
    def test_only_root_may_write_policy(self):
        self.assertTrue(instance_switches._protected(SimpleNamespace(st_uid=0, st_mode=0o644)))
        self.assertFalse(instance_switches._protected(SimpleNamespace(st_uid=2000, st_mode=0o644)))
        self.assertFalse(instance_switches._protected(SimpleNamespace(st_uid=0, st_mode=0o664)))
        self.assertFalse(instance_switches._protected(SimpleNamespace(st_uid=0, st_mode=0o646)))


class ChannelUnitsTest(unittest.TestCase):
    def apply(self, telegram, slack, *, configured="null", slack_enabled=False):
        with tempfile.TemporaryDirectory() as tmp:
            units = Path(tmp)
            for unit in ("remote-agent-chat.service", "remote-agent-slack.service"):
                (units / unit).touch()
            functions = "\n".join(support.agentctl_function(name) for name in
                                  ("remove_disabled_channels", "install_chat_units"))
            script = r"""
SYSTEMD_DIR=$1
CHAT_UNIT=remote-agent-chat.service
SLACK_UNIT=remote-agent-slack.service
TELEGRAM_SWITCH=$2
SLACK_SWITCH=$3
TELEGRAM_CONFIGURED=$4
SLACK_ENABLED=$5
systemctl() {
  case "$1" in
    cat) test -e "$SYSTEMD_DIR/$2";;
    is-enabled) test "$SLACK_ENABLED" = yes;;
    *) printf '%s\n' "$*" >&2;;
  esac
}
bridge_turns() { echo 0; }
deploy_note() { :; }
trace_channel_stop() { test "$2" -eq 0; }
""" + functions + "\nremove_disabled_channels\ninstall_chat_units\n"
            result = subprocess.run(
                ["bash", "-eu", "-c", script, "_", tmp, telegram, slack, configured,
                 "yes" if slack_enabled else "no"], check=True, capture_output=True, text=True,
            )
            return result.stderr.splitlines(), sorted(path.name for path in units.iterdir())

    def test_install_preserves_legacy_slack_enablement_and_flag(self):
        self.assertEqual(self.apply("true", "null")[0], [
            "enable remote-agent-chat.service", "restart remote-agent-chat.service",
        ])
        self.assertEqual(self.apply("false", "null", slack_enabled=True), ([
            "disable --now remote-agent-chat.service", "restart remote-agent-slack.service",
        ], ["remote-agent-chat.service", "remote-agent-slack.service"]))

    def test_install_reconciles_explicit_channel_switches(self):
        self.assertEqual(self.apply("false", "true", configured="false"), ([
            "disable --now remote-agent-chat.service",
            "enable remote-agent-slack.service", "restart remote-agent-slack.service",
        ], ["remote-agent-slack.service"]))
        self.assertEqual(self.apply("true", "false", slack_enabled=True), ([
            "disable --now remote-agent-slack.service",
            "enable remote-agent-chat.service", "restart remote-agent-chat.service",
        ], ["remote-agent-chat.service"]))
        self.assertEqual(self.apply("false", "false", configured="false"), ([
            "disable --now remote-agent-chat.service", "disable --now remote-agent-slack.service",
        ], []))

    def test_systemd_orders_policy_check_before_channel_and_its_credentials(self):
        units = support.ROOT / "host/systemd"
        gate = (units / "remote-agent-channel-check@.service").read_text()
        self.assertIn("Type=oneshot", gate)
        self.assertIn("host_config.py channel-start %i", gate)
        self.assertNotIn("LoadCredential", gate)
        for unit, channel in (("chat", "telegram"), ("slack", "slack")):
            content = (units / f"remote-agent-{unit}.service").read_text()
            self.assertIn(f"Requires=remote-agent-channel-check@{channel}.service", content)
            self.assertIn(f"After=remote-agent-channel-check@{channel}.service", content)


class InstallerTest(unittest.TestCase):
    def test_install_removes_telegram_command_links_on_transition(self):
        with tempfile.TemporaryDirectory() as tmp:
            toolbox = Path(tmp) / "bin"
            toolbox.mkdir()
            config = Path(tmp) / "config.json"
            config.write_text('{"host_telegram_access": false}')
            functions = "\n".join(support.agentctl_function(name) for name in
                                  ("cmd_install", "install_tool_links", "check_telegram_iam"))
            script = r"""
RA_ROOT=$1
LOCAL_BIN=$2
CONFIG=$3
AGENT_USER=agent
ROOT_TOOLS=(ra-github)
SLACK_SWITCH=null
UNIT=remote-agent.service
for name in need_root remove_disabled_channels remove_disabled_memory_backup ensure_needrestart_conf refresh_config refresh_owner_timezone set_hostname \
            dpkg ensure_bwrap ensure_sandbox ensure_swap ensure_host_tools ensure_no_sshd ensure_user ensure_apps prune_traces \
            ensure_shared_memory ensure_skills ensure_git_hooks refresh_extra_accounts install_unit ensure_mcp \
            ensure_gateway remove_browser_experiment ensure_home_line ensure_analytics log deploy_note; do
  eval "$name() { :; }"
done
load_channel_switches() { TELEGRAM_CONFIGURED=$mode; }
fingerprint() { echo same; }
provider_name() { echo claude; }
fallback_providers() { if [ "$mode" != false ]; then echo codex; fi; }
gateway_providers() { :; }
route_providers() { if [ "$mode" = false ]; then echo deepseek; fi; }
as_provider() { if [ "$2" = provider_install ]; then echo "$1"; fi; }
as_agent() { return 1; }
service_account() { echo main; }
""" + functions + r"""
mode=true
cmd_install
test -L "$LOCAL_BIN/tg-send"
test -L "$LOCAL_BIN/agent-tasks"
mode=false
cmd_install
test ! -e "$LOCAL_BIN/tg-send"
test ! -e "$LOCAL_BIN/agent-tasks"
test -L "$LOCAL_BIN/agent-dev"
"""
            result = subprocess.run(
                ["bash", "-eu", "-c", script, "_", str(support.ROOT / "host"), str(toolbox), str(config)],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["claude", "codex", "claude", "deepseek"])

    def test_aws_install_requires_applied_iam_revocation(self):
        func = support.agentctl_function("check_telegram_iam")
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            for raw, expected in [('{}', 1), ('{"host_telegram_access":true}', 1),
                                  ('{"host_telegram_access":"false"}', 1), ('{"host_telegram_access":false}', 0)]:
                config.write_text(raw)
                result = subprocess.run(
                    ["bash", "-eu", "-c", 'log() { echo "$*" >&2; }\n' + func
                     + '\nTELEGRAM_CONFIGURED=false CONFIG=$1 check_telegram_iam', "_", str(config)],
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, expected)


class UpdaterTest(unittest.TestCase):
    def update(self, telegram, slack, *, candidate_aware, previous_aware=True, fail=False):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bundle = self.root / "host"
        candidate = self.root / "candidate"
        local_bin = self.root / "bin"
        local_bin.mkdir()
        for target, label, aware in ((bundle, "previous", previous_aware), (candidate, "candidate", candidate_aware)):
            (target / "bin").mkdir(parents=True)
            agentctl = target / "bin/agentctl"
            status = int(label == "candidate" and fail)
            agentctl.write_text(f'#!/bin/bash\necho "{label} $*"\nexit {status}\n')
            agentctl.chmod(0o755)
            if aware:
                marker = target / "rootlib/ra_common/instance_switches.py"
                marker.parent.mkdir(parents=True)
                marker.touch()
        functions = "\n".join(support.agentctl_function(name) for name in (
            "cmd_update", "switch_aware_bundle", "compatible_bundle", "restore_previous_bundle", "rollback",
            "updated_bundle_healthy",
        ))
        script = r"""
HOST_BUNDLE=$1
LOCAL_BIN=$2
CANDIDATE=$3
need_root() { :; }
TELEGRAM_CONFIGURED=$4
SLACK_SWITCH=$5
load_channel_switches() { :; }
health_check() { echo 'legacy health check'; }
log() { echo "$*" >&2; }
activity_record() { :; }
fetch_host_bundle() { mv "$HOST_BUNDLE" "$HOST_BUNDLE.old"; mv "$CANDIDATE" "$HOST_BUNDLE"; }
"""
        return subprocess.run(
            ["bash", "-eu", "-c", script + functions + "\ncmd_update", "_",
             str(bundle), str(local_bin), str(candidate), telegram, slack],
            capture_output=True, text=True,
        )

    def test_legacy_target_runs_with_the_updaters_health_check(self):
        result = self.update("null", "null", candidate_aware=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["candidate install", "legacy health check"])

    def test_legacy_target_rejected_without_running_its_installer(self):
        result = self.update("false", "null", candidate_aware=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("current policy", result.stderr)
        self.assertIn("previous", (self.root / "host/bin/agentctl").read_text())

    def test_automatic_rollback_keeps_channel_off_and_skips_legacy_installer(self):
        result = self.update("null", "false", candidate_aware=True, previous_aware=False, fail=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.splitlines(), ["candidate install"])
        self.assertIn("current policy", result.stderr)
        self.assertIn("candidate", (self.root / "host/bin/agentctl").read_text())

    def test_automatic_rollback_reinstalls_switch_aware_previous_bundle(self):
        result = self.update("false", "null", candidate_aware=True, fail=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.splitlines(), ["candidate install", "previous install --now"])
