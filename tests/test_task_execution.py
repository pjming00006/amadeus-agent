"""Task preference resolution, launch translation, fallback and attempt analytics."""

from concurrent.futures import ThreadPoolExecutor
import datetime
import json
import pathlib
import subprocess
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest import mock

import support
import accounts
import execution_settings as settings
import task_alerts
support.stub_boto3()
from chat import task_execution, telegram_bridge as bridge  # noqa: E402
from test_trace_analytics import HAVE_DBT, query, run_cli  # noqa: E402
from tracing import tracing  # noqa: E402


class ExecutionSettingsTest(unittest.TestCase):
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
            env = dict(PATH=f"{bin_dir}:/usr/bin:/bin", HOME=directory, RA_WORKDIR=directory,
                       RA_REASONING_EFFORT="high", RA_TASK_KIND="task", RA_MODEL="test-alias", OUT=str(trace))
            for provider, call, cli_arg in (
                ("claude", "provider_chat", "--effort\nhigh"),
                ("codex", 'codex_chat() { printf "%s\\n" "$@" > "$OUT"; '
                 'printf "env=%s\\n" "${RA_REASONING_EFFORT-unset}" >> "$OUT"; }; provider_chat',
                 '-c\nmodel_reasoning_effort="high"'),
            ):
                command = ["bash", "-c", accounts.provider_script(provider, call, root)]
                subprocess.run(command, input="prompt", text=True, env=env, check=True, capture_output=True)
                self.assertIn(cli_arg, trace.read_text())
                self.assertIn("test-alias", trace.read_text())
                self.assertIn("env=unset", trace.read_text())


class TaskAttemptTest(unittest.TestCase):
    def test_fallback_uses_own_binding_and_keeps_preferences(self):
        stage_events = []
        root = support.ROOT / "host"
        original = {"reasoning_effort": "low", "turn_timeout_seconds": 120}
        destinations = {"claude": SimpleNamespace(ref=SimpleNamespace(id="claude-alt"), account="alt", alias=None),
                        "deepseek": SimpleNamespace(ref=SimpleNamespace(id="deepseek-pro"), account=None, alias="deepseek-pro")}
        real_prepare = task_execution.prepare
        calls = []

        def prepare(agent, binding, model, prefs, timeout, destination, defaults, root):
            # The ordered routing registry supplies this input after the dependency merges.
            return real_prepare(agent, binding, model, prefs, timeout, destinations[agent], defaults, root)

        def start(provider, account, session, env, *args, **kwargs):
            calls.append((provider, account, env))
            return SimpleNamespace(returncode=0)

        def collect(*args):
            attempt = calls[-1][2]["RA_ATTEMPT_ID"]
            stage_events.append(tracing.tool_event(calls[-1][0], "Bash", "shell", "ok", attempt_id=attempt,
                                                   trace_id=calls[-1][2]["RA_TRACE_ID"]))
            if len(calls) == 1:
                return '{"limited":true,"resets":"5pm","error":"limit"}', "", False
            return '{"session_id":"s","text":"NO_UPDATE","error":null}', "", False

        tg = support.FakeTelegram()
        task = {"id": "t1234", "agent": "claude", "account": "alt", "account_source": "inherited",
                "preferences": original}
        msg = {"chat_id": 42, "user_id": "42", "text": "prompt", "trace_id": "t_0123456789abcdef"}
        with mock.patch.object(bridge, "RA_ROOT", root), \
                mock.patch.object(bridge, "fallback_agents", return_value=["deepseek"]), \
                mock.patch.object(bridge.chat_selection, "default_model",
                                  side_effect=lambda agent, **_: "deepseek-pro" if agent == "deepseek" else None), \
                mock.patch.object(bridge, "logged_in", return_value=True), \
                mock.patch.object(bridge.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(bridge.accounts, "start_chat", side_effect=start), \
                mock.patch.object(bridge, "collect", side_effect=collect), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(bridge.turn_record, "kill_strays"), \
                mock.patch.object(task_execution, "prepare", side_effect=prepare), \
                mock.patch.object(tracing, "append", side_effect=lambda _, event: stage_events.append(event)):
            bridge.run_task(tg, ["claude", "deepseek"], msg, task)

        self.assertEqual([(p, a) for p, a, _ in calls], [("claude", "alt"), ("deepseek", "main")])
        self.assertEqual([e["RA_REASONING_EFFORT"] for _, _, e in calls], ["low", None])
        self.assertEqual(calls[-1][2]["RA_MODEL"], "deepseek-pro")
        first, second = (accounts.env(provider, binding, base={}, root=root) for provider, binding, _ in calls)
        self.assertTrue(first["RA_ACCOUNT_DIR"].endswith("/.claude-alt"))
        self.assertTrue(second["RA_ACCOUNT_DIR"].endswith("/.codex-deepseek"))
        events = [e for e in stage_events if e["type"] == "turn"]
        self.assertEqual([e["trace_id"] for e in events], [msg["trace_id"]] * 2)
        self.assertEqual([e["task_id"] for e in events], ["t1234"] * 2)
        self.assertEqual([e["account"] for e in events], ["alt", None])
        self.assertEqual(events[-1]["execution"]["model_alias"], "deepseek-pro")
        self.assertEqual([e["execution"]["requested"] for e in events], [original] * 2)
        self.assertEqual(len({e["execution_config_id"] for e in events}), 2)
        self.assertTrue(all(e["execution_config_id"] for e in events))
        self.assertEqual([e["attempt_id"] for e in events], [e["attempt_id"] for e in stage_events if e["type"] == "tool"])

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
        probe = SimpleNamespace(stdout="deepseek-pro\n900\n")
        with mock.patch.object(task_execution.subprocess, "run", return_value=probe), \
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

    def test_gateway_does_not_satisfy_explicit_work_fallback(self):
        with mock.patch.object(bridge, "fallback_agents", return_value=["deepseek"]), \
                mock.patch.object(bridge, "logged_in", return_value=True):
            self.assertEqual(bridge.pick_fallback("claude", ["deepseek"], "alt", same_account=True,
                                                  task_account_source="explicit"), (None, None))

    def test_gateway_dispatch_distinguishes_legacy_alias_from_explicit_work(self):
        task = {"id": "t1234", "agent": "deepseek"}
        msg = {"chat_id": 42, "user_id": "42", "text": "prompt"}
        with mock.patch.object(bridge, "run_agent", return_value=(None, "NO_UPDATE", None)) as launch, \
                mock.patch.object(task_alerts, "Run") as alerts, \
                mock.patch.object(tracing, "append") as append:
            for stored in ({}, {"account": "main", "account_source": "explicit"}):
                bridge.run_task(support.FakeTelegram(), ["deepseek"], msg, task | stored)
                self.assertIsNone(launch.call_args.kwargs["account"])
                recorded = append.call_args.args[1]
                self.assertEqual(recorded["action"], "route.resolve")
                self.assertIsNone(recorded["meta"]["account"])
                self.assertIsNone(alerts.call_args.args[3])
            launch.reset_mock()
            bridge.run_task(support.FakeTelegram(), ["deepseek"], msg,
                            task | {"account": "alt", "account_source": "explicit"})
            launch.assert_not_called()
            recorded = append.call_args.args[1]
            self.assertEqual((recorded["action"], recorded["reason"]), ("bridge.scheduled", "account_required"))
            self.assertEqual(recorded["meta"]["task_id"], task["id"])

    def test_legacy_gateway_personal_alias_can_fall_back_to_another_gateway(self):
        msg = {"chat_id": 42, "user_id": "42", "text": "prompt"}
        with mock.patch.object(bridge, "fallback_agents", return_value=["local"]), \
                mock.patch.object(bridge, "logged_in", return_value=True) as logged_in, \
                mock.patch.object(bridge, "run_agent", side_effect=[
                    (None, "", {"unavailable": "gateway unavailable"}), (None, "NO_UPDATE", None),
                ] * 2) as launch, mock.patch.object(task_alerts, "Run") as alerts, \
                mock.patch.object(tracing, "append"):
            alerts.return_value.use_fallback.side_effect = lambda _agent, _account, trace: dict(trace, fallback=True)
            for account in ("main", None):
                task = {"id": "t1234", "agent": "deepseek", "account": account, "account_source": "explicit"}
                bridge.run_task(support.FakeTelegram(), ["deepseek", "local"], msg, task)
                self.assertEqual(task["account"], account)
                self.assertEqual(task["account_source"], "explicit")
            self.assertEqual([(call.args[0], call.kwargs["account"]) for call in launch.call_args_list],
                             [("deepseek", None), ("local", None)] * 2)
            self.assertEqual(logged_in.call_args_list, [mock.call("local", "main")] * 2)

    def test_required_control_skip_only_marks_the_run_refused_if_it_cannot_fallback(self):
        task = {"id": "t1234", "agent": "deepseek", "account_source": "inherited",
                "preferences": {"requires": ["reasoning_effort_control"]}}
        msg = {"chat_id": 42, "user_id": "42", "text": "prompt"}
        events = []
        with mock.patch.object(bridge, "fallback_agents") as ordered, \
                mock.patch.object(bridge, "logged_in", return_value=True), \
                mock.patch.object(bridge.accounts, "start_chat", return_value=SimpleNamespace(returncode=0)) as start, \
                mock.patch.object(bridge, "collect", return_value=('{"session_id":"s","text":"NO_UPDATE"}', "", False)), \
                mock.patch.object(bridge.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(bridge.turn_record, "kill_strays"), mock.patch.object(task_alerts, "Run") as run, \
                mock.patch.object(tracing, "append", side_effect=lambda _, event: events.append(event)):
            ordered.return_value = []
            bridge.run_task(support.FakeTelegram(), ["deepseek", "claude"], msg, task)
            start.assert_not_called()
            self.assertEqual([(e["action"], e["outcome"]) for e in events[-2:]],
                             [("bridge.task_settings", "refused"), ("bridge.scheduled", "refused")])
            self.assertEqual(events[-1]["meta"]["task_id"], task["id"])
            events.clear()
            ordered.return_value = ["claude"]
            # Keep actual fallback bookkeeping while avoiding any disk writes or sends.
            run.return_value.use_fallback.side_effect = lambda _agent, _account, trace: dict(trace, fallback=True)
            bridge.run_task(support.FakeTelegram(), ["deepseek", "claude"], msg, task)
            self.assertEqual(start.call_args.args[:2], ("claude", "main"))
            self.assertEqual([e["action"] for e in events if e["type"] == "action"],
                             ["route.resolve", "bridge.task_settings"])
            turn, = [e for e in events if e["type"] == "turn"]
            self.assertEqual((turn["trace_id"], turn["task_id"], turn["outcome"], turn["fallback"]),
                             (events[-2]["trace_id"], task["id"], "ok", True))


@unittest.skipUnless(HAVE_DBT, "trace analytics venv not installed")
class AttemptAnalyticsTest(unittest.TestCase):
    def test_join_keeps_attempt_grain_and_ignores_trace_only_model_calls(self):
        trace_id = "t_0123456789abcdef"
        refusal_id = "t_0123456789abcdea"
        skip_id = "t_0123456789abcdeb"
        gateway_first_id = "t_0123456789abcdec"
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
        tools = [tracing.tool_event("claude", "Bash", "shell", "ok", trace_id=trace_id,
                                    attempt_id=turns[0]["attempt_id"], t=t) for _ in range(2)]
        model = {"v": 1, "type": "model_call", "ts": t.isoformat(), "trace_id": trace_id,
                 "alias": "deepseek-pro", "outcome": "ok", "cost_usd": 0.9, "latency_ms": 900,
                 "usage": {"input_tokens": 400, "output_tokens": 30}}
        correlated = dict(model, attempt_id=turns[1]["attempt_id"], cost_usd=0.2, latency_ms=80,
                          usage={"input_tokens": 20, "output_tokens": 8})
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            for kind, events in (("turns", [refusal, skip, skip_turn, *turns, *gateway_first]), ("tools", tools),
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
                from marts.fct_traces where trace_id in ('{refusal_id}', '{skip_id}') order by task_id
            """)
            first_binding = query(base, f"""
                select provider, account from marts.fct_traces where trace_id = '{gateway_first_id}'
            """)
        self.assertEqual(first_binding, [{"provider": "deepseek", "account": None}])
        self.assertEqual(outcomes, [
            {"task_id": "t4321", "entry": "scheduled", "outcome": "ok", "run_completed": True, "turn_count": 1},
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
