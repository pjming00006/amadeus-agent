"""Per-install policy, legacy channel behavior, and startup gating without live services."""

import contextlib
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
from ra_common import approval, instance_switches, trace
import host_config

support.stub_boto3()
from chat import slack_bridge, telegram_bridge  # noqa: E402


class SwitchPolicyTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / "instance.json"
        self.flag = self.root / "telegram.disabled"
        self.enterContext(mock.patch.multiple(instance_switches, PATH=self.file, TELEGRAM_DISABLED=self.flag))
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
            self.assertEqual(json.loads(out), {"channels": {"telegram": True, "slack": enabled == 0}})
        self.flag.touch()
        self.assertEqual(self.command("channel-start", "telegram")[0], 3)
        self.assertEqual(self.command("channel-start", "slack")[0], 0)
        # The legacy flag only controlled the Telegram service.
        instance_switches.require_telegram()

    def test_work_install_disconnects_telegram_before_any_aws_call(self):
        self.write(telegram=False, slack=True)
        code, out, _ = self.command("instance-switches")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"channels": {"telegram": False, "slack": True}})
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

    def test_old_flag_takes_precedence_over_explicit_true(self):
        self.write(telegram=True)
        self.flag.touch()
        self.assertEqual(self.command("channel-start", "telegram")[0], 3)

    def test_invalid_files_fail_before_start(self):
        for data in ('{', 'null', '{"telegram": true}', '{"channels": []}', '{"channels": {"mastodon": false}}',
                     '{"channels": {"slack": "false"}}', '{"channels": {"telegram": 1}}',
                     '{"channels": {"slack": true, "slack": false}}'):
            with self.subTest(data=data):
                self.file.write_text(data)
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
