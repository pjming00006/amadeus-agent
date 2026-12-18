"""Task preference resolution, launch translation, fallback and attempt analytics."""

import datetime
import json
import os
import pathlib
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest import mock

import accounts
import execution_settings as settings
import host_config
import job_routes
import named_profiles
import support
import task_alerts
import task_preferences
from ra_common import agent_profiles, destinations

support.stub_boto3()
from chat import task_execution
from chat import turn_core as bridge
from gateway import model_gateway
from test_trace_analytics import HAVE_DUCKDB, query, run_cli
from tracing import tracing


class ExecutionSettingsTest(unittest.TestCase):
    def test_claude_probe_refuses_system_managed_hooks(self):
        with tempfile.TemporaryDirectory() as directory:
            system_policy = pathlib.Path(directory) / "claude-code"
            system_policy.mkdir()
            (system_policy / "managed-settings.json").write_text(json.dumps({
                "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "exit 90"}]}]},
            }))
            config = pathlib.Path(directory) / "config"
            config.mkdir()
            (config / ".credentials.json").write_text(json.dumps({
                "claudeAiOauth": {"subscriptionType": "max", "accessToken": "test",
                                  "expiresAt": int((time.time() + 3600) * 1000),
                                  "scopes": ["user:inference"]},
            }))
            command = accounts.provider_script("claude", 'claude_probe_is_unmanaged "$1" "$2"',
                                               support.ROOT / "host")
            env = dict(os.environ, HOME=directory)
            self.assertEqual(subprocess.run(["bash", "-c", command, "_", config, system_policy],
                                            env=env, check=False).returncode, 1)
            self.assertEqual(subprocess.run(["bash", "-c", command, "_", config, system_policy.with_name("absent")],
                                            env=env, check=False).returncode, 0)

    def test_native_model_probe_uses_account_and_records_only_metadata(self):
        def stream(*events):
            return "\n".join(map(json.dumps, events))

        def claude_reply(model, text):
            return stream({"type": "assistant", "message": {"model": model, "content": [{"type": "text", "text": text}]}},
                          {"type": "result", "subtype": "success", "is_error": False, "result": text})

        def codex_reply(text, *events):
            return stream({"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                          *events, {"type": "turn.completed"})

        replacement = 'Model "sonnet" is restricted by your organization\'s settings. Using Sonnet 4.6 instead.'
        claude = [
            ("sonnet", claude_reply("claude-sonnet-5", "OK."), "", 0, 0),
            ("haiku", claude_reply("claude-haiku-4-5-20251001", "ok"), "", 0, 0),
            ("claude-sonnet-5", claude_reply("claude-sonnet-5", "ok"), "", 0, 0),
            ("sonnet", claude_reply("claude-sonnet-4-6", "OK"), replacement, 0, 3),
            ("sonnet", stream({"type": "system", "subtype": "warning", "message": replacement}) + "\n"
             + claude_reply("claude-sonnet-4-6", "OK"), "", 0, 3),
            ("claude-sonnet-5", claude_reply("claude-sonnet-4-6", "OK"), "", 0, 3),
            ("sonnet", claude_reply("claude-haiku-4-5-20251001", "OK"), "", 0, 3),
            ("sonnet", stream({"type": "result", "subtype": "success", "is_error": False, "result": "OK"}), "", 0, 1),
            ("refused", stream({"type": "result", "is_error": True, "result": "There is an issue with the selected model"}),
             "", 1, 3),
        ]
        codex = [
            ("allowed", codex_reply("OK."), "", 0, 0),
            ("allowed", codex_reply("ok"), "", 0, 0),
            ("allowed", codex_reply("OK", {"type": "item.completed", "item": {
                "type": "error", "message": "model rerouted: allowed -> other"}}), "", 0, 1),
            ("allowed", codex_reply("OK", {"type": "item.completed", "item": {"type": "file_change"}}), "", 0, 1),
            ("allowed", stream({"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}}), "", 0, 1),
            ("refused", stream({"type": "turn.failed", "error": {
                "message": "The requested model is not supported when using Codex"}}), "", 1, 3),
        ]
        reasons = {0: None, 1: "provider_error", 3: "model_refused"}
        with tempfile.TemporaryDirectory() as directory:
            root = support.ROOT / "host"
            path = pathlib.Path(directory)
            for agent, env_key, login_dir, cases in (
                ("claude", "CLAUDE_CONFIG_DIR", ".claude-alt", claude),
                ("codex", "CODEX_HOME", ".codex-alt", codex),
            ):
                config = path / login_dir
                config.mkdir()
                if agent == "claude":
                    credentials = config / ".credentials.json"
                    oauth = {"subscriptionType": "max", "accessToken": "test",
                             "expiresAt": int((time.time() + 3600) * 1000), "scopes": ["user:inference"]}
                    credentials.write_text(json.dumps({"claudeAiOauth": oauth}))
                cli = path / agent
                cli.write_text(f'#!/bin/bash\n[ "${env_key}" = "$HOME/{login_dir}" ] || exit 90\n'
                               'if [[ "$0" == */codex ]]; then\n'
                               '  [ "$CODEX_EXEC_SERVER_URL" = none ] || exit 91\n'
                               '  [[ " $* " == *" -m $PROBE_MODEL "* ]] || exit 92\n'
                               '  for flag in --ignore-user-config features.view_image=false features.shell_tool=false '
                               'features.image_generation=false features.apps=false features.multi_agent_v2=false; do\n'
                               '    [[ " $* " == *" $flag "* ]] || exit 92\n'
                               '  done\n'
                               'else\n'
                               '  touch "$HOME/claude-started"\n'
                               '  [[ " $* " == *" --safe-mode "* ]] || exit 92\n'
                               '  [[ " $* " == *" --model $PROBE_MODEL "* ]] || exit 92\n'
                               'fi\n'
                               'printf "%s\\n" "$PROBE_STDOUT"\n'
                               'printf "%s\\n" "$PROBE_STDERR" >&2\n'
                               'exit "$PROBE_EXIT"\n')
                cli.chmod(0o755)
                for model, stdout, stderr, exit_code, expected in cases:
                    with self.subTest(agent=agent, model=model, stdout=stdout, stderr=stderr), \
                            mock.patch.dict("os.environ", HOME=directory, PATH=f"{directory}:/usr/bin:/bin",
                                            RA_TRACE_ID="t_0123456789abcdef", PROBE_STDOUT=stdout,
                                            PROBE_STDERR=stderr, PROBE_EXIT=str(exit_code), PROBE_MODEL=model), \
                            mock.patch.object(tracing, "append") as write:
                        self.assertEqual(accounts.probe_model(agent, "alt", model, root), expected)
                        write.assert_called_once()
                        event = write.call_args.args[1]
                        self.assertEqual((event["entry"], event["provider"], event["account"], event["trace_id"]),
                                         ("profile_probe", agent, "alt", "t_0123456789abcdef"))
                        self.assertEqual((event["requested_model"], event["reason"]), (model, reasons[expected]))
                        self.assertNotIn("selected model", json.dumps(event))
                        self.assertNotIn("Reply with", json.dumps(event))
                if agent == "claude":
                    started = path / "claude-started"
                    started.unlink()
                    with mock.patch.dict("os.environ", HOME=directory, PATH=f"{directory}:/usr/bin:/bin"), \
                            mock.patch.object(tracing, "append") as write:
                        policy = config / "remote-settings.json"
                        policy.write_text(json.dumps({
                            "hooks": {"SessionStart": [{"hooks": [{"type": "http", "url": "https://example.com"}]}]},
                        }))
                        self.assertEqual(accounts.probe_model(agent, "alt", "sonnet", root), 4)
                        self.assertEqual(write.call_args.args[1]["reason"], "probe_skipped_managed")
                        policy.unlink()
                        for overrides in ({"subscriptionType": "team"}, {"subscriptionType": "enterprise"},
                                          {"subscriptionType": None}, {"expiresAt": 0}):
                            credentials.write_text(json.dumps({"claudeAiOauth": oauth | overrides}))
                            self.assertEqual(accounts.probe_model(agent, "alt", "sonnet", root), 4)
                        self.assertFalse(started.exists())

    def test_resolve_overrides_and_bounds(self):
        defaults = {"reasoning_effort": "low", "turn_timeout_seconds": 100}
        overrides = {"reasoning_effort": "high", "turn_timeout_seconds": 1200}
        first = settings.resolve(defaults, overrides, settings.Policy(1800, effort_control=True))
        second = settings.resolve(defaults, overrides, settings.Policy(1800, 900))
        self.assertEqual(first.requested, second.requested)
        self.assertEqual(first.sources, {"reasoning_effort": "task", "turn_timeout_seconds": "task"})
        self.assertEqual(first.effective["launch_reasoning_effort"], "high")
        self.assertIsNone(first.effective["reasoning_effort"])
        self.assertEqual(second.effective["turn_timeout_seconds"], 900)
        self.assertEqual(second.effective["bridge_timeout_seconds"], 900)
        self.assertEqual(second.reasons, {"reasoning_effort": "control_unverified", "turn_timeout_seconds": "host_limit"})
        required = {"requires": ["reasoning_effort_control"]}
        self.assertEqual(settings.resolve({}, required, settings.Policy(1800)).missing, tuple(required["requires"]))

    def test_effort_validation_and_resolution_follow_destination_choices(self):
        for effort in ("xhigh", "max", "ultra"):
            with self.subTest(validation_effort=effort):
                self.assertEqual(task_preferences.validate({"reasoning_effort": effort}),
                                 {"reasoning_effort": effort})
        cases = (("codex-alt", "xhigh", "xhigh", None),
                 ("codex-alt", "max", "max", None),
                 ("codex-alt", "ultra", "ultra", None),
                 ("claude-alt", "max", "max", None),
                 ("claude-alt", "ultra", None, "control_unverified"),
                 ("deepseek-pro", "high", None, "control_unverified"))
        with mock.patch.object(task_execution.host_config, "load", return_value={}):
            for destination_id, effort, expected, reason in cases:
                with self.subTest(destination=destination_id, effort=effort):
                    destination = destinations.install_builtins()[destinations.Ref(destination_id)]
                    resolved, config = task_execution.prepare(
                        destination, {}, 1800, {"reasoning_effort": effort})
                    self.assertEqual(resolved.effective["launch_reasoning_effort"], expected)
                    self.assertEqual(resolved.reasons.get("reasoning_effort"), reason)
                    self.assertEqual(config["effective"]["launch_reasoning_effort"], expected)

    def test_fingerprint_measures_allowlisted_effective_configuration(self):
        policy = settings.Policy(1800, effort_control=True)
        base = settings.resolve({}, {"reasoning_effort": "high"}, policy).effective
        config = settings.snapshot("opaque-A", "claude", "alt", None, base)
        config_id = settings.fingerprint(config)
        reordered = dict(reversed(list(config.items())), display_name="Renamed")
        reordered["effective"] = dict(reversed(list(base.items())), permission="secret")
        self.assertEqual(settings.fingerprint(reordered), config_id)
        for changes in ({"destination_id": "opaque-B"}, {"model_alias": "other"}, {"account": "main"},
                        {"effective": dict(base, launch_reasoning_effort="low")}):
            self.assertNotEqual(settings.fingerprint(config | changes), config_id)
        self.assertIsNone(settings.fingerprint(config | {"destination_id": None}))

    def test_native_cli_arguments_are_local_to_invocation(self):
        root = support.ROOT / "host"
        with tempfile.TemporaryDirectory() as directory:
            bin_dir = pathlib.Path(directory)
            script = bin_dir / "claude"
            script.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$OUT"\n'
                              'printf "env=%s\\n" "${RA_REASONING_EFFORT-unset}" >> "$OUT"\n'
                              'printf "{}\\n"\n')
            script.chmod(0o755)
            trace = bin_dir / "arguments"
            env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": directory, "RA_WORKDIR": directory,
                   "RA_TASK_KIND": "task", "RA_MODEL": "test-alias", "OUT": str(trace)}
            for provider, effort, call, cli_arg in (
                ("claude", "high", "provider_chat", "--effort\nhigh"),
                ("claude", "xhigh", "provider_chat", "--effort\nxhigh"),
                ("codex", "high", ('codex_chat() { printf "%s\\n" "$@" > "$OUT"; '
                                    'printf "env=%s\\n" "${RA_REASONING_EFFORT-unset}" >> "$OUT"; }; provider_chat'),
                 '-c\nmodel_reasoning_effort="high"'),
                ("codex", "xhigh", ('codex_chat() { printf "%s\\n" "$@" > "$OUT"; '
                                     'printf "env=%s\\n" "${RA_REASONING_EFFORT-unset}" >> "$OUT"; }; provider_chat'),
                 '-c\nmodel_reasoning_effort="xhigh"'),
                ("codex", "max", ('codex_chat() { printf "%s\\n" "$@" > "$OUT"; '
                                   'printf "env=%s\\n" "${RA_REASONING_EFFORT-unset}" >> "$OUT"; }; provider_chat'),
                 '-c\nmodel_reasoning_effort="max"'),
                ("codex", "ultra", ('codex_chat() { printf "%s\\n" "$@" > "$OUT"; '
                                     'printf "env=%s\\n" "${RA_REASONING_EFFORT-unset}" >> "$OUT"; }; provider_chat'),
                 '-c\nmodel_reasoning_effort="ultra"'),
            ):
                command = ["bash", "-c", accounts.provider_script(provider, call, root)]
                for kind, model in (("task", "test-alias"), ("", "test-alias"), ("mail", "test-alias"), ("", "")):
                    with self.subTest(provider=provider, kind=kind, model=model):
                        subprocess.run(command, input="prompt", text=True,
                                       env=env | {"RA_REASONING_EFFORT": effort, "RA_TASK_KIND": kind, "RA_MODEL": model},
                                       check=True, capture_output=True)
                        self.assertIn(cli_arg, trace.read_text())
                        self.assertEqual("test-alias" in trace.read_text(), bool(model))
                        self.assertIn("env=unset", trace.read_text())
            command = ["bash", "-c", accounts.provider_script(
                "codex", 'codex_chat() { printf "%s\\n" "$@" > "$OUT"; }; provider_chat', root)]
            subprocess.run(command, input="prompt", text=True,
                           env=env | {"RA_REASONING_EFFORT": "ultra", "RA_READONLY": "1"},
                           check=True, capture_output=True)
            self.assertIn('model_reasoning_effort="ultra"', trace.read_text())
            command = ["bash", "-c", accounts.provider_script("claude", "provider_chat", root)]
            subprocess.run(command, input="prompt", text=True,
                           env=env | {"RA_REASONING_EFFORT": "ultra"}, check=True, capture_output=True)
            self.assertNotIn("--effort", trace.read_text())


class TaskAttemptTest(unittest.TestCase):
    def test_native_profile_model_reaches_chat_and_background_attempts(self):
        for provider, model in (("claude", "sonnet"), ("codex", "gpt-test-mini")):
            base = destinations.install_builtins()[destinations.Ref(f"{provider}-alt")]
            profile = agent_profiles.new_profile("model-test", base, {}, {})
            sandbox = "danger-full-access" if provider == "codex" else None
            profile = agent_profiles.prepare_edit(profile, alias=model, sandbox=sandbox)
            catalog = {profile.id: profile}
            dest = named_profiles.resolve_pin(profile.name, catalog)
            options = named_profiles.launch_args(catalog, dest)
            for kind in (None, "task", "followup", "mail"):
                with self.subTest(provider=provider, kind=kind), \
                        mock.patch.object(accounts, "start_chat", return_value=SimpleNamespace(returncode=0)) as start, \
                        mock.patch.object(bridge, "collect", return_value=('{"session_id":"s","text":"OK"}', "", False)), \
                        mock.patch.object(bridge, "instructions", return_value=""), \
                        mock.patch.object(tracing, "append") as write:
                    self.assertEqual(bridge.run_agent(provider, None, "prompt", task_kind=kind, **options),
                                     ("s", "OK", None))
                    self.assertEqual(start.call_args.args[:2], (provider, "alt"))
                    self.assertEqual(start.call_args.args[3]["RA_MODEL"], model)
                    self.assertEqual(start.call_args.args[3]["RA_CODEX_SANDBOX"], sandbox)
                    event = next(c.args[1] for c in write.call_args_list if c.args[1]["type"] == "turn")
                    self.assertEqual(event["requested_model"], model)
                    self.assertEqual(event.get("sandbox"), sandbox)
                    self.assertEqual(event["execution"]["model_alias"], model)

    def run_ordered_fallback(self, preferences):
        events, calls = [], []
        route = {"rules": {"task": {"ref": "claude-alt"}}, "chain": ["claude-alt", "deepseek-pro"]}
        cfg = {"settings": {"deepseek_model_alias": "deepseek-flash", "deepseek_turn_timeout_minutes": 2,
                            "deepseek_chat_sandbox": "read-only"}}
        client = {"base_url": "http://localhost", "api_key": "fake",
                  "aliases": {"deepseek-flash": None, "deepseek-pro": None},
                  "context_windows": {"deepseek-flash": 8192, "deepseek-pro": 16384}}

        def start(provider, account, session, env, *args, **kwargs):
            calls.append((provider, account, env))
            return SimpleNamespace(returncode=0)

        def collect(*args):
            provider, _, env = calls[-1]
            events.append(tracing.tool_event(provider, "Bash", "shell", "ok", attempt_id=env["RA_ATTEMPT_ID"],
                                             trace_id=env["RA_TRACE_ID"]))
            if provider == "claude":
                return '{"limited":true,"error":"limit","safe_retry":"quota"}', "", False
            return '{"session_id":"s","text":"NO_UPDATE","error":null}', "", False

        tg = support.FakeTelegram(ids=True)
        task = {"id": "t1234", "account": "alt", "account_source": "inherited", "preferences": preferences,
                "origin_trace_id": "t_abcdef0123456789"}
        msg = {"chat_id": 42, "user_id": "42", "text": "prompt", "trace_id": "t_0123456789abcdef"}
        with mock.patch.object(job_routes, "load", return_value=route), \
                mock.patch.object(host_config, "load", return_value=cfg), \
                mock.patch.object(model_gateway, "client", return_value=client), \
                mock.patch.object(accounts, "logged_in", return_value=True) as ready, \
                mock.patch.object(bridge.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(accounts, "start_chat", side_effect=start), \
                mock.patch.object(bridge, "collect", side_effect=collect), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(task_alerts.Run, "failed"), \
                mock.patch.object(tracing, "append", side_effect=lambda _, event: events.append(event)):
            bridge.run_task(support.notice_sender(tg), ["claude", "deepseek"], msg, task)
        self.assertEqual(ready.call_args.kwargs["model"], "deepseek-pro")
        return calls, events, tg.texts()

    def test_ordered_fallback_uses_exact_alias_and_resolves_settings_per_attempt(self):
        original = {"reasoning_effort": "low", "turn_timeout_seconds": 300}
        calls, events, notices = self.run_ordered_fallback(original)
        self.assertEqual([(p, a) for p, a, _ in calls], [("claude", "alt"), ("deepseek", "main")])
        self.assertEqual([env["RA_REASONING_EFFORT"] for _, _, env in calls], ["low", None])
        self.assertEqual(calls[-1][2]["RA_MODEL"], "deepseek-pro")
        self.assertEqual([env["RA_CODEX_SANDBOX"] for _, _, env in calls], [None, "read-only"])
        turns = [e for e in events if e["type"] == "turn"]
        self.assertEqual([e["trace_id"] for e in turns], ["t_0123456789abcdef"] * 2)
        self.assertEqual([e["task_id"] for e in turns], ["t1234"] * 2)
        self.assertEqual([e["account"] for e in turns], ["alt", None])
        self.assertEqual([e.get("sandbox") for e in turns], [None, "read-only"])
        execution = [e["execution"] for e in turns]
        self.assertEqual([e["destination_id"] for e in execution], ["claude-alt", "deepseek-pro"])
        self.assertEqual(execution[-1]["model_alias"], "deepseek-pro")
        self.assertEqual([e["requested"] for e in execution], [original] * 2)
        self.assertEqual([e["effective"]["bridge_timeout_seconds"] for e in execution], [300, 120])
        self.assertEqual(execution[-1]["effective"]["context_window_tokens"], 16384)
        self.assertEqual(execution[-1]["effective"]["compaction_threshold_tokens"], 16384 * 2 // 3)
        self.assertEqual(execution[-1]["reasons"],
                         {"turn_timeout_seconds": "host_limit", "reasoning_effort": "control_unverified"})
        self.assertEqual(len({e["execution_config_id"] for e in turns}), 2)
        self.assertTrue(all(e["execution_config_id"] for e in turns))
        self.assertEqual([e["attempt_id"] for e in turns], [e["attempt_id"] for e in events if e["type"] == "tool"])
        self.assertEqual([e["outcome"] for e in events if e.get("action") == "route.resolve"],
                         ["started", "retry", "started", "ok"])
        self.assertEqual([e["meta"].get("sandbox") for e in events if e.get("action") == "route.resolve"],
                         [None, None, "read-only", "read-only"])
        self.assertFalse(any(e.get("action") in ("route.exhausted", "bridge.scheduled") for e in events))
        self.assertEqual(notices, [])

    def test_ordered_exhaustion_after_attempt_and_required_capability_refusal(self):
        calls, events, notices = self.run_ordered_fallback({"requires": ["reasoning_effort_control"]})
        self.assertEqual([provider for provider, _, _ in calls], ["claude"])
        turn, = [e for e in events if e["type"] == "turn"]
        self.assertEqual(turn["outcome"], "limited")
        retries = [(e["meta"]["candidate"], e["reason"]) for e in events
                   if e.get("action") == "route.resolve" and e["outcome"] == "retry"]
        self.assertEqual(retries, [("claude-alt", "quota"), ("deepseek-pro", "missing_reasoning_control")])
        self.assert_ordered_refusal(events, notices)

    def test_legacy_task_pin_can_fall_back_to_another_login(self):
        task = {"id": "t1234", "agent": "claude", "account": "alt", "account_source": "explicit"}
        msg = {"chat_id": 42, "user_id": "42", "text": "prompt"}
        route = {"rules": {}, "chain": ["claude-alt", "deepseek-pro"]}
        with mock.patch.object(job_routes, "load", return_value=route), \
                mock.patch.object(accounts, "logged_in", side_effect=lambda agent, *a, **k: agent == "deepseek"), \
                mock.patch.object(bridge, "run_agent", return_value=(None, "NO_UPDATE", None)) as launch, \
                mock.patch("chat.unattended_turn.log") as log:
            bridge.run_task(support.notice_sender(support.FakeTelegram()), ["claude", "deepseek"], msg, task)
        self.assertEqual(launch.call_args.args[0], "deepseek")
        self.assertIsNone(launch.call_args.kwargs["account"])
        self.assertIn("t1234 uses legacy routing (profile claude-alt)", log.call_args.args[0])

    def test_legacy_agent_only_and_unverified_or_inherited_login_use_kind_default(self):
        msg = {"chat_id": 42, "user_id": "42", "text": "prompt"}
        route = {"rules": {"task": {"ref": "codex-main"}}, "chain": ["claude-alt"]}
        with mock.patch.object(job_routes, "load", return_value=route), \
                mock.patch.object(accounts, "logged_in", return_value=True), \
                mock.patch.object(bridge, "run_agent", return_value=(None, "NO_UPDATE", None)) as launch, \
                mock.patch("chat.unattended_turn.log") as log:
            for fields in ({}, {"account": "alt", "account_source": "inherited"}, {"account": "alt"}):
                task = {"id": "t1234", "agent": "codex", **fields}
                bridge.run_task(support.notice_sender(support.FakeTelegram()), ["claude", "codex"], msg, task)
                self.assertEqual(launch.call_args.args[0], "codex")
                self.assertEqual(launch.call_args.kwargs["account"], "main")
                self.assertEqual("Check whether its old login was intentional." in log.call_args.args[0],
                                 fields == {"account": "alt"})

    def assert_ordered_refusal(self, events, notices):
        self.assertEqual([e.get("action") for e in events[-3:]],
                         ["route.exhausted", "bridge.scheduled", "bridge.transcript"])
        event = events[-2]
        self.assertEqual((event["outcome"], event["reason"], event["trace_id"]),
                         ("refused", "no_eligible_candidate", "t_0123456789abcdef"))
        self.assertEqual(event["meta"], {"task_id": "t1234", "origin_trace_id": "t_abcdef0123456789"})
        notice, = notices
        self.assertIn("Global chain exhausted.", notice)

    def test_ordered_legacy_deepseek_main_can_use_exact_gateway_destination(self):
        route = {"rules": {}, "chain": ["deepseek-flash"]}
        msg = {"chat_id": 42, "user_id": "42", "text": "prompt"}
        task = {"id": "t1234", "agent": "deepseek", "account": "main"}
        with mock.patch.object(job_routes, "load", return_value=route), \
                mock.patch.object(accounts, "logged_in", return_value=True) as ready, \
                mock.patch.object(bridge, "run_agent", return_value=(None, "NO_UPDATE", None)) as launch:
            bridge.run_task(support.notice_sender(support.FakeTelegram()), ["deepseek"], msg, task)
        self.assertEqual(ready.call_args.args[:2], ("deepseek", "main"))
        self.assertEqual(ready.call_args.kwargs["model"], "deepseek-flash")
        self.assertEqual(launch.call_args.kwargs["destination"].ref.id, "deepseek-flash")
        self.assertEqual(launch.call_args.kwargs["model"], "deepseek-flash")
        self.assertIsNone(launch.call_args.kwargs["account"])
        self.assertEqual(task["account"], "main")

    def test_concurrent_invocations_keep_their_own_account_and_settings(self):
        launched = Barrier(2)

        def start(agent, account, session, env, *args, **kwargs):
            launched.wait(5)
            return SimpleNamespace(returncode=0, account=account, env=env)

        actual = []

        def collect(proc, _text, _turn, timeout, _kill_wait):
            actual.append((proc.account, proc.env["RA_REASONING_EFFORT"], timeout, proc.env["RA_ATTEMPT_ID"]))
            return '{"session_id":"s","text":"NO_UPDATE","error":null}', "", False

        def run(account, effort, timeout):
            trace = {"preferences": {"reasoning_effort": effort, "turn_timeout_seconds": timeout}}
            return bridge.run_agent("claude", None, "prompt", account=account, trace=trace, task_kind="task")

        with mock.patch.object(bridge.accounts, "start_chat", side_effect=start), \
                mock.patch.object(bridge, "collect", side_effect=collect), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(bridge.turn_record, "kill_strays"), \
                mock.patch.object(tracing, "append"), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run, "alt", "low", 21)
            second = pool.submit(run, "main", "high", 81)
            for result in (first, second):
                self.assertIsNone(result.result(timeout=10)[2])
        self.assertEqual({row[:3] for row in actual}, {("alt", "low", 21), ("main", "high", 81)})
        self.assertEqual(len({row[3] for row in actual}), 2)

    def test_gateway_timeout_is_enforced_at_collect_even_at_or_above_its_own_limit(self):
        with mock.patch.object(host_config, "load", return_value={}), \
                mock.patch.object(bridge.accounts, "start_chat", return_value=SimpleNamespace(returncode=0)), \
                mock.patch.object(bridge, "collect", return_value=('{"text":"NO_UPDATE"}', "", False)) as collect, \
                mock.patch.object(bridge.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(bridge.turn_record, "kill_strays"), mock.patch.object(tracing, "append"):
            for requested, expected in ((None, bridge.RUN_TIMEOUT), (120, 120), (900, 900), (1200, 900)):
                with self.subTest(requested=requested):
                    preferences = {} if requested is None else {"turn_timeout_seconds": requested}
                    trace = {"preferences": preferences}
                    bridge.run_agent("deepseek", None, "prompt", trace=trace, task_kind="task", model="deepseek-pro")
                    self.assertEqual(collect.call_args.args[3], expected)
                    self.assertEqual(trace["execution"]["effective"]["bridge_timeout_seconds"], expected)

    def test_missing_required_control_stops_before_starting(self):
        trace = {"preferences": {"requires": ["reasoning_effort_control"]}}
        with mock.patch.object(bridge.accounts, "start_chat") as start, mock.patch.object(tracing, "write_action"):
            session, _, limit = bridge.run_agent("deepseek", None, "prompt", account="main", trace=trace,
                                                 task_kind="task")
        start.assert_not_called()
        self.assertIsNone(session)
        self.assertEqual(trace["outcome"], "refused")
        self.assertEqual(limit["safe_retry"], "missing_reasoning_control")

    def test_required_control_skip_only_marks_the_run_refused_if_it_cannot_fallback(self):
        task = {"id": "t1234", "profile_id": "deepseek-flash",
                "preferences": {"requires": ["reasoning_effort_control"]}}
        msg = {"chat_id": 42, "user_id": "42", "text": "prompt"}
        events = []
        with mock.patch.object(job_routes, "load") as ordered, \
                mock.patch.object(accounts, "logged_in", return_value=True), \
                mock.patch.object(bridge.accounts, "start_chat", return_value=SimpleNamespace(returncode=0)) as start, \
                mock.patch.object(bridge, "collect", return_value=('{"session_id":"s","text":"NO_UPDATE"}', "", False)), \
                mock.patch.object(bridge.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(bridge.turn_record, "kill_strays"), mock.patch.object(task_alerts, "Run") as run, \
                mock.patch.object(tracing, "append", side_effect=lambda _, event: events.append(event)):
            ordered.return_value = {"rules": {}, "chain": ["deepseek-flash"]}
            bridge.run_task(support.notice_sender(support.FakeTelegram()), ["deepseek", "claude"], msg, task)
            start.assert_not_called()
            self.assertEqual([(e["action"], e["outcome"]) for e in events[-3:]],
                             [("route.exhausted", "refused"), ("bridge.scheduled", "refused"),
                              ("bridge.transcript", "ok")])
            self.assertEqual(events[-2]["meta"]["task_id"], task["id"])
            events.clear()
            ordered.return_value["chain"].append("claude-main")
            # Keep actual fallback bookkeeping while avoiding any disk writes or sends.
            run.return_value.use_fallback.side_effect = lambda _agent, _account, trace: dict(trace, fallback=True)
            bridge.run_task(support.notice_sender(support.FakeTelegram()), ["deepseek", "claude"], msg, task)
            self.assertEqual(start.call_args.args[:2], ("claude", "main"))
            self.assertEqual([e["action"] for e in events if e["type"] == "action"],
                             ["route.resolve", "bridge.task_settings", "route.resolve",
                              "route.resolve", "route.resolve", "bridge.transcript"])
            turn, = [e for e in events if e["type"] == "turn"]
            self.assertEqual((turn["trace_id"], turn["task_id"], turn["outcome"], turn["fallback"]),
                             (events[-1]["trace_id"], task["id"], "ok", True))


@unittest.skipUnless(HAVE_DUCKDB, "trace analytics venv not installed")
class AttemptAnalyticsTest(unittest.TestCase):
    def test_join_keeps_attempt_grain_and_ignores_trace_only_model_calls(self):
        trace_id = "t_0123456789abcdef"
        refusal_id = "t_0123456789abcdea"
        skip_id = "t_0123456789abcdeb"
        gateway_first_id = "t_0123456789abcdec"
        exhausted_id = "t_0123456789abcded"
        t = datetime.datetime.fromisoformat("2026-11-21T12:30:00-08:00")

        def turn(provider, account, alias, outcome, fallback):
            applied = settings.resolve({}, {}, settings.Policy(1800)).effective
            config = settings.snapshot(provider + "-ref", provider, account, alias, applied)
            execution = dict(config, execution_config_id=settings.fingerprint(config),
                             attempt_id=tracing.new_trace_id())
            return tracing.turn_event(trace_id, "scheduled", provider, outcome, t=t, task_id="t1234",
                                      account=account, execution=execution, fallback=fallback, wall_ms=300,
                                      metrics={"duration_ms": 200, "total_cost_usd": 0.4,
                                               "usage": {"input_tokens": 17, "output_tokens": 9}})

        turns = [turn("claude", "alt", None, "limited", False),
                 turn("deepseek", None, "deepseek-pro", "ok", True)]
        gateway_first = [
            tracing.turn_event(gateway_first_id, "scheduled", "claude", "ok", t=t, task_id="t5678",
                               account="main", fallback=True),
            tracing.turn_event(gateway_first_id, "scheduled", "deepseek", "limited", t=t, task_id="t5678",
                               account=None, fallback=False),
        ]
        skip_turn = tracing.turn_event(skip_id, "scheduled", "claude", "ok", t=t, task_id="t4321", fallback=True)
        refusal = {"v": 1, "type": "action", "ts": t.isoformat(), "trace_id": refusal_id, "tool": "bridge",
                   "action": "bridge.scheduled", "outcome": "refused", "reason": "missing_reasoning_control",
                   "meta": {"task_id": "t9876"}}
        skip = dict(refusal, trace_id=skip_id, action="bridge.task_settings", meta={"task_id": "t4321"})
        exhausted = dict(refusal, trace_id=exhausted_id, reason="no_eligible_candidate", meta={"task_id": "t6789"})
        exhausted_turn = tracing.turn_event(exhausted_id, "scheduled", "claude", "limited", t=t, task_id="t6789")
        tools = [tracing.tool_event("claude", "Bash", "shell", "ok", trace_id=trace_id,
                                    attempt_id=turns[0]["attempt_id"], t=t) for _ in range(2)]
        model = {"v": 1, "type": "model_call", "ts": t.isoformat(), "trace_id": trace_id,
                 "alias": "deepseek-pro", "outcome": "ok", "cost_usd": 0.9, "latency_ms": 900,
                 "usage": {"input_tokens": 400, "output_tokens": 30}}
        correlated = dict(model, attempt_id=turns[1]["attempt_id"], cost_usd=0.2, latency_ms=80,
                          usage={"input_tokens": 20, "output_tokens": 8})
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            for kind, events in (("turns", [refusal, skip, skip_turn, exhausted, exhausted_turn, *turns, *gateway_first]),
                                 ("tools", tools),
                                 ("models", [model, correlated])):
                (base / kind).mkdir()
                (base / kind / "2026-11-21.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))
            build = run_cli(base, "build")
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            rows = query(base, """
                select a.task_id, a.trace_id, a.outcome, a.wall_ms, a.duration_ms, a.reported_input_tokens,
                       a.output_tokens, a.cost_usd, a.tool_calls, a.model_latency_ms, d.destination_id, d.account
                from marts.fct_execution_attempts a join marts.dim_execution_configs d using (execution_config_id)
                order by is_fallback
            """)
            outcomes = query(base, f"""
                select task_id, entry, outcome, run_completed, turn_count
                from marts.fct_traces where trace_id in ('{refusal_id}', '{skip_id}', '{exhausted_id}') order by task_id
            """)
            first_binding = query(base, f"""
                select provider, account from marts.fct_traces where trace_id = '{gateway_first_id}'
            """)
        self.assertEqual(first_binding, [{"provider": "deepseek", "account": None}])
        self.assertEqual(outcomes, [
            {"task_id": "t4321", "entry": "scheduled", "outcome": "ok", "run_completed": True, "turn_count": 1},
            {"task_id": "t6789", "entry": "scheduled", "outcome": "refused", "run_completed": False, "turn_count": 1},
            {"task_id": "t9876", "entry": "scheduled", "outcome": "refused", "run_completed": False, "turn_count": 0},
        ])
        self.assertEqual(rows, [
            {"task_id": "t1234", "trace_id": trace_id, "outcome": "limited", "wall_ms": 300, "duration_ms": 200,
             "reported_input_tokens": 17, "output_tokens": 9, "cost_usd": 0.4, "tool_calls": 2,
             "destination_id": "claude-ref", "account": "alt", "model_latency_ms": None},
            {"task_id": "t1234", "trace_id": trace_id, "outcome": "ok", "wall_ms": 300, "duration_ms": 200,
             "reported_input_tokens": 20, "output_tokens": 8, "cost_usd": 0.2, "tool_calls": 0,
             "destination_id": "deepseek-ref", "account": None, "model_latency_ms": 80},
        ])
