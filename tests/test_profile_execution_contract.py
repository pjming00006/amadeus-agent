"""Cross-stage profile checks. Run after the predecessor modules are available."""

from dataclasses import replace
from importlib.util import find_spec
import json
from pathlib import Path
import re
import unittest
from unittest import mock

from support import notice_sender
import support
import host_config
import job_routes
import named_profiles
from ra_common import agent_profiles

HAS_PREDECESSORS = all(find_spec(name) is not None for name in (
    "ra_common.destinations", "model_capabilities", "execution_settings", "task_preferences",
))
MODELS = support.ROOT / "host/analytics/models"


@unittest.skipUnless(HAS_PREDECESSORS, "requires ordered routing, capabilities and execution settings")
class ProfileContractTest(unittest.TestCase):
    def setUp(self):
        from ra_common import destinations

        self.destinations = destinations
        pro = destinations.install_builtins()[destinations.Ref("deepseek-pro")]
        first = agent_profiles.new_profile("Pro Max", pro, {"turn_timeout_seconds": 120}, {})
        second = agent_profiles.new_profile("Ordinary Pro", pro, {}, {first.id: first})
        self.first, self.second = first, second
        self.catalog = {p.id: p for p in (first, second)}
        self.registry = named_profiles.registry(self.catalog)

    def test_route_ranks_binding_and_eligibility(self):
        state = {"rules": {"task": {"ref": self.first.id}},
                 "chain": ["claude-alt", self.first.id, self.second.id, "deepseek-flash"]}
        plan = job_routes.plan("task", "claude", state=state, registry=self.registry)
        self.assertEqual([step.candidate.id for step in plan],
                         [self.first.id, self.second.id, "deepseek-flash"])
        gateway = named_profiles.report(plan[0].destination, {})
        self.assertIsNone(gateway.destination.account)
        self.assertEqual(gateway.destination.id, self.first.id)
        self.assertEqual(gateway.selectable_logins, ())
        self.assertEqual(gateway.observed_model_alias, "deepseek-pro")

        from chat import chat_selection
        with mock.patch.object(named_profiles, "load", return_value=self.catalog), \
                mock.patch.object(job_routes, "load", return_value=state):
            report = chat_selection.agent_report({"profile_id": self.first.id}, ["deepseek"], "claude",
                                                 checker=lambda *_: True)
        self.assertIn("▶ Pro Max · Ready", report)
        self.assertIn("Chat fallback (down): Ordinary Pro → deepseek-flash", report)

        state["rules"]["task"]["ref"] = self.second.id
        state["chain"] = ["claude-alt", self.first.id]
        plan = job_routes.plan("task", "claude", state=state, registry=self.registry)
        self.assertEqual([step.candidate.id for step in plan], [self.second.id, "claude-alt", self.first.id])
        self.assertEqual([step.destination.account for step in plan], [None, "alt", None])
        state["rules"] = {"dev": {"ref": self.second.id}}
        dev = job_routes.plan("dev", "claude", state=state, registry=self.registry)[0]
        self.assertIn("dev jobs", job_routes.problem(dev, check_login=False))
        with mock.patch.object(host_config, "load", return_value={}):
            legacy = job_routes.from_rule({"agent": "deepseek", "account": "main"})
        self.assertIsNone(legacy.account)
        self.assertIn(legacy.ref, self.destinations.install_builtins())

    def identity(self, profile, task=None):
        import execution_settings

        catalog = {profile.id: profile}
        dest = named_profiles.registry(catalog)[self.destinations.Ref(profile.id)]
        args = named_profiles.launch_args(catalog, dest)
        resolved = execution_settings.resolve(args["execution_defaults"], task or {}, execution_settings.Policy(180))
        config = execution_settings.snapshot(dest.ref.id, dest.agent, dest.account, dest.alias, resolved.effective)
        return execution_settings.fingerprint(config), config

    def test_effective_config_changes_and_overrides(self):
        first, second = self.first, self.second
        first_id, first_config = self.identity(first)
        self.assertEqual(self.identity(replace(first, name="Renamed"))[0], first_id)
        self.assertNotEqual(self.identity(replace(first, defaults={"turn_timeout_seconds": 40}))[0], first_id)
        self.assertNotEqual(self.identity(replace(second, defaults=first.defaults))[0], first_id)
        self.assertIsNone(first_config["effective"]["reasoning_effort"])
        task = {"turn_timeout_seconds": 80}
        for profile in (first, second):
            _, config = self.identity(profile, task)
            self.assertEqual(config["effective"]["turn_timeout_seconds"], 80)
        self.assertEqual(self.identity(first, {"turn_timeout_seconds": 181})[0],
                         self.identity(first, {"turn_timeout_seconds": 190})[0])

    def test_attempt_producer_records_config_and_attempt_identity(self):
        from chat import task_execution
        from gateway import model_gateway

        trace = {"trace_id": "a" * 32, "task_id": "t", "preferences": {"turn_timeout_seconds": 45}}
        attempts = []
        client = {"base_url": "http://localhost", "api_key": "fake", "aliases": {"deepseek-pro": None},
                  "context_windows": {"deepseek-pro": 4096}}
        with mock.patch.object(model_gateway, "client", return_value=client), \
                mock.patch.object(host_config, "load", return_value={}):
            for profile in (self.first, self.second):
                dest = self.registry[self.destinations.Ref(profile.id)]
                opts = named_profiles.launch_args(self.catalog, dest)
                account, alias, refused = task_execution.begin(trace, None, dest.agent, "alt", None,
                                                               opts["destination"], 180, opts["execution_defaults"],
                                                               job_routes.RA_ROOT)
                self.assertIsNone(account)
                self.assertEqual(alias, "deepseek-pro")
                self.assertIsNone(refused)
                attempts.append(trace["execution"])
        self.assertEqual([a["destination_id"] for a in attempts], [self.first.id, self.second.id])
        self.assertEqual([a["effective"]["turn_timeout_seconds"] for a in attempts], [45, 45])
        self.assertEqual([a["effective"]["context_window_tokens"] for a in attempts], [4096, 4096])
        self.assertNotEqual(attempts[0]["attempt_id"], attempts[1]["attempt_id"])
        self.assertNotEqual(attempts[0]["execution_config_id"], attempts[1]["execution_config_id"])

    @unittest.skipUnless(find_spec("duckdb") is not None, "requires the analytics DuckDB runtime")
    def test_attempt_marts_join_two_profiles_and_versions_without_fanning_out(self):
        import duckdb

        def sql(name):
            """The model's select, reading the unqualified tables this test makes."""
            (path,) = Path(MODELS).glob(f"[0-9]*_{name}.sql")
            query = re.split(r"create or replace table \S+ as", path.read_text(), maxsplit=1)[1]
            return re.sub(r"\b(?:staging|marts)\.(\w+)", r"\1", query)

        with duckdb.connect() as db:
            db.execute("""
                create table stg_turns (
                    trace_id varchar, attempt_id varchar, task_id varchar, event_at bigint,
                    execution_config_id varchar, destination_id varchar, provider varchar, account varchar,
                    execution json, is_fallback boolean, outcome varchar, reason varchar,
                    wall_ms bigint, duration_ms bigint, cost_usd double, reported_input_tokens bigint,
                    output_tokens bigint
                );
                create table stg_tool_calls (trace_id varchar, attempt_id varchar);
                create table stg_model_calls (
                    trace_id varchar, attempt_id varchar, alias varchar, latency_ms bigint,
                    input_tokens bigint, output_tokens bigint, cost_usd double
                );
            """)
            updated = replace(self.first, defaults={"turn_timeout_seconds": 60})
            for trace, attempt, profile, fallback in (("t1", "a1", self.first, False), ("t1", "a2", self.second, True),
                                                      ("t2", "a1", updated, False)):
                config_id, config = self.identity(profile)
                row = (trace, attempt, config_id, profile.id, json.dumps(config), fallback,
                       "error" if trace == "t1" and not fallback else "ok")
                db.execute("""insert into stg_turns values(?, ?, 'task', 0, ?, ?, 'deepseek', null, ?, ?, ?, null,
                              10, 10, 1, 10, 2)""", row)
                db.execute("""insert into stg_model_calls values
                              (?, ?, 'deepseek-pro', 10, 5, 2, 0.125),
                              (?, ?, 'deepseek-pro', 10, 7, 3, 0.125)""", (trace, attempt) * 2)
                db.execute("insert into stg_tool_calls values (?, ?), (?, ?), (?, ?)", (trace, attempt) * 3)
            db.execute("insert into stg_turns (trace_id, provider) values ('historical', 'deepseek')")
            db.execute("create view attempts as " + sql("fct_execution_attempts"))
            db.execute("create view configs as " + sql("dim_execution_configs"))
            self.assertEqual(db.execute("""
                select count(*), count(distinct trace_id), count_if(is_fallback),
                       sum(cost_usd), sum(reported_input_tokens), sum(output_tokens), sum(tool_calls)
                from attempts join configs using(execution_config_id)
            """).fetchone(), (3, 2, 1, .75, 36, 15, 9))
            self.assertEqual(db.execute("select count(*) from configs where destination_id = ?",
                                        (self.first.id,)).fetchone(), (2,))


@unittest.skipUnless(HAS_PREDECESSORS, "requires ordered routing, capabilities and execution settings")
class ProfileDispatchTest(unittest.TestCase):
    def test_local_profile_in_fresh_mail_uses_exact_alias_and_ordered_suffix(self):
        self.check_ordered_fresh_mail()

    def test_fresh_mail_does_not_launch_a_profile_retired_after_planning(self):
        self.check_ordered_fresh_mail(retire=True)

    def check_ordered_fresh_mail(self, retire=False):
        from types import SimpleNamespace

        support.stub_boto3()
        import model_capabilities
        from chat import mail_turns, turn_core as bridge
        from ra_common import destinations
        from tracing import tracing

        target = named_profiles.registry({})[destinations.Ref("local-luna")]
        declared = {(d.id, d.alias) for d in model_capabilities.all_destinations() if d.provider == "local"}
        self.assertIn((target.ref.id, target.alias), declared)
        self.assertIn(destinations.Ref("local"), named_profiles.registry({}))
        first = agent_profiles.new_profile("Research", target, {"turn_timeout_seconds": 90}, {})
        second = agent_profiles.new_profile("Review", target, {"turn_timeout_seconds": 60}, {first.id: first})
        catalog = {p.id: p for p in (first, second)}
        state = {"rules": {"email": {"ref": first.id}}, "chain": ["claude-alt", first.id, second.id]}
        launches, events = [], []

        def start(agent, account, session, env, *args, **kwargs):
            launches.append((agent, account, env["RA_MODEL"], env["RA_ATTEMPT_ID"]))
            return SimpleNamespace(returncode=0)

        def collect(_proc, _text, _turn, timeout, _kill_wait):
            self.assertEqual(timeout, 90 if len(launches) == 1 else 60)
            if len(launches) == 1:
                if retire:
                    catalog[second.id] = replace(second, retired=True)
                return '{"limited":true,"error":"quota","safe_retry":"quota"}', "", False
            return '{"session_id":"s","text":"NO_UPDATE","error":null}', "", False

        batch = {"id": "mail-1", "forwards": [{"id": "m1", "kind": "direct", "subject": "Notes", "note": "test"}]}
        with mock.patch.object(job_routes, "load", return_value=state), \
                mock.patch.object(named_profiles, "load", return_value=catalog), \
                mock.patch.object(mail_turns, "prompt", return_value="Handle the email"), \
                mock.patch.object(bridge.accounts, "logged_in", return_value=True), \
                mock.patch.object(bridge.accounts, "start_chat", side_effect=start), \
                mock.patch.object(bridge.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(bridge, "collect", side_effect=collect), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(bridge.turn_record, "kill_strays"), \
                mock.patch.object(tracing, "append", side_effect=lambda _, event: events.append(event)):
            mail_turns.run(bridge, notice_sender(support.FakeTelegram()), ["local", "claude"],
                           {"chat_id": 42, "user_id": 42, "mail": batch})

        expected = [first] if retire else [first, second]
        self.assertEqual([launch[:3] for launch in launches], [("local", "main", "luna")] * len(expected))
        attempts = [e for e in events if e["type"] == "turn"]
        self.assertEqual([(e["destination_id"], e["account"]) for e in attempts],
                         [(profile.id, None) for profile in expected])
        self.assertEqual(len({e["trace_id"] for e in attempts}), 1)
        self.assertEqual([e["attempt_id"] for e in attempts], [launch[3] for launch in launches])
        self.assertEqual(len({e["attempt_id"] for e in attempts}), len(expected))
        if retire:
            self.assertTrue(any(e.get("reason") == "profile_unavailable" and e["meta"]["candidate"] == second.id
                                for e in events))

    def test_alt_profile_handoff_uses_gateway_alias_and_preserves_return_id(self):
        from types import SimpleNamespace

        support.stub_boto3()
        from chat import turn_core as bridge
        from chat import chat_turn
        from ra_common import destinations
        from tracing import tracing

        target = destinations.install_builtins()[destinations.Ref("claude-alt")]
        profile = agent_profiles.new_profile("Work Research", target, {}, {})
        trace_id = tracing.new_trace_id()
        state, launches, events = {"42": {}}, [], []
        bridge.conversations.start_new(state["42"], profile.id,
                                       history=[{"role": "user", "text": "past work context"}])
        state["42"]["stalled"] = {"text": "question", "message": "question", "trace_id": trace_id,
                                  "route": {"target": "deepseek-pro", "remaining": [],
                                            "mode": "top", "reason": "quota"}}
        tg = support.FakeTelegram()

        def start(agent, account, session, env, *args, **kwargs):
            launches.append((agent, account, env["RA_MODEL"], env["RA_ATTEMPT_ID"]))
            return SimpleNamespace(returncode=0)

        def collect(_proc, prompt, _turn, _timeout, _kill_wait):
            self.assertNotIn("past work context", prompt)
            return '{"session_id":"s","text":"Reply","error":null}', "", False

        with mock.patch.object(host_config, "load", return_value={"settings": {"deepseek_model_alias": "deepseek-pro"}}), \
                mock.patch.object(bridge, "save_state"), \
                mock.patch.object(named_profiles, "load", return_value={profile.id: profile}), \
                mock.patch.object(bridge.accounts, "logged_in", return_value=True), \
                mock.patch.object(bridge.accounts, "start_chat", side_effect=start), \
                mock.patch.object(bridge.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(bridge, "collect", side_effect=collect), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(bridge.turn_record, "kill_strays"), \
                mock.patch.object(tracing, "append", side_effect=lambda _, event: events.append(event)):
            chat_turn.switch_agent(bridge, notice_sender(tg), state, "42", {"chat_id": 42, "user_id": 42}, ["deepseek"],
                                   bridge.Turn("42"), "deepseek-pro", "Work Research hit its usage limit", trace_id)

        self.assertIn("/new Work Research switches back.", tg.texts()[0])
        self.assertNotIn("main", tg.texts()[0])
        launch, = launches
        self.assertEqual(launch[:3], ("deepseek", "main", "deepseek-pro"))
        self.assertTrue(tracing.valid_trace_id(launch[3]))
        attempt, = [e for e in events if e["type"] == "turn"]
        self.assertEqual((attempt["trace_id"], attempt["destination_id"], attempt["account"], attempt["attempt_id"]),
                         (trace_id, "deepseek-pro", None, launch[3]))
        self.assertTrue(attempt["fallback"])
        self.assertEqual(state["42"]["profile_id"], "deepseek-pro")

    def test_saved_profiles_dispatch_concurrently_with_one_alias(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from types import SimpleNamespace

        support.stub_boto3()
        from chat import turn_core as bridge
        from ra_common import destinations
        from tracing import tracing

        alias = "deepseek-pro"
        target = destinations.install_builtins()[destinations.Ref(alias)]
        maximum = agent_profiles.new_profile("Pro Max", target, {"turn_timeout_seconds": 90}, {})
        ordinary = agent_profiles.new_profile("Pro", target, {"turn_timeout_seconds": 60}, {maximum.id: maximum})
        catalog = {p.id: p for p in (maximum, ordinary)}
        overlap = Barrier(2)

        def start(agent, account, session, env, *args, **kwargs):
            overlap.wait(5)
            return SimpleNamespace(returncode=0, env=env, account=account)

        actual = {}

        def collect(proc, _text, _turn, timeout, _kill_wait):
            actual[proc.env["RA_TRACE_ID"]] = (proc.account, proc.env["RA_MODEL"], timeout, proc.env["RA_ATTEMPT_ID"])
            return '{"session_id":"s","text":"NO_UPDATE","error":null}', "", False

        events = []
        state = {"rules": {}, "chain": [maximum.id, ordinary.id]}
        with mock.patch.object(job_routes, "load", return_value=state), \
                mock.patch.object(named_profiles, "load", return_value=catalog), \
                mock.patch.object(bridge.accounts, "logged_in", return_value=True), \
                mock.patch.object(bridge.accounts, "start_chat", side_effect=start), \
                mock.patch.object(bridge.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(bridge, "collect", side_effect=collect), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(bridge.turn_record, "kill_strays"), \
                mock.patch.object(tracing, "append", side_effect=lambda _, event: events.append(event)), \
                ThreadPoolExecutor(max_workers=2) as pool:
            def run(p):
                trace_id = tracing.new_trace_id()
                task = {"id": "t1234", "agent": p.id, "account_source": "inherited"}
                msg = {"chat_id": 42, "user_id": "42", "text": "test", "trace_id": trace_id}
                bridge.run_task(notice_sender(support.FakeTelegram()), ["deepseek"], msg, task)
                return trace_id

            first, second = pool.map(run, (maximum, ordinary))

        self.assertEqual(actual[first][:3], ("main", alias, 90))
        self.assertEqual(actual[second][:3], ("main", alias, 60))
        attempts = {e["trace_id"]: e for e in events if e["type"] == "turn"}
        self.assertEqual([attempts[t]["destination_id"] for t in (first, second)], [maximum.id, ordinary.id])
        self.assertEqual([attempts[t]["attempt_id"] for t in (first, second)], [actual[t][3] for t in (first, second)])
        self.assertTrue(all(e["account"] is None for e in attempts.values()))

    def test_fallback_attempt_events_build_into_one_logical_result(self):
        import os
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace

        from test_trace_analytics import HAVE_DUCKDB, query, run_cli

        if not HAVE_DUCKDB:
            self.skipTest("requires the installed trace analytics runtime")
        support.stub_boto3()
        from chat import turn_core as bridge
        from gateway import gateway_hooks
        from ra_common import destinations
        from tracing import tracing

        alias = "deepseek-pro"
        target = destinations.install_builtins()[destinations.Ref(alias)]
        first = agent_profiles.new_profile("Pro Max", target, {"turn_timeout_seconds": 90}, {})
        second = agent_profiles.new_profile("Pro", target, {"turn_timeout_seconds": 60}, {first.id: first})
        catalog = {p.id: p for p in (first, second)}
        state = {"rules": {"task": {"ref": first.id}}, "chain": ["claude-alt", first.id, second.id]}
        launches = []

        def start(agent, account, session, env, *args, **kwargs):
            self.assertEqual((agent, account, env["RA_MODEL"]), ("deepseek", "main", alias))
            launches.append(env)
            return SimpleNamespace(returncode=0, env=env)

        def collect(proc, _text, _turn, timeout, _kill_wait):
            self.assertIn(timeout, (45, 80))
            trace_id, attempt_id = (proc.env[k] for k in ("RA_TRACE_ID", "RA_ATTEMPT_ID"))
            for _ in range(2):
                tracing.write_tool("deepseek", "Bash", "shell", "ok", trace_id=trace_id, attempt_id=attempt_id)
            model = gateway_hooks.call_event({"prompt_tokens": 5, "completion_tokens": 2, "response_cost": .125},
                                             True, {alias: {}}, trace_id, alias, attempt_id=attempt_id)
            tracing.append("models", model)
            if len(launches) == 1:
                return '{"limited":true,"error":"quota","safe_retry":"quota"}', "", False
            return '{"session_id":"s","text":"NO_UPDATE","error":null}', "", False

        with TemporaryDirectory() as raw, mock.patch.dict(os.environ, {"RA_TRACES": raw}), \
                mock.patch.object(job_routes, "load", return_value=state), \
                mock.patch.object(named_profiles, "load", return_value=catalog), \
                mock.patch.object(bridge.accounts, "logged_in", return_value=True), \
                mock.patch.object(bridge.accounts, "start_chat", side_effect=start), \
                mock.patch.object(bridge.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(bridge, "collect", side_effect=collect), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(bridge.turn_record, "kill_strays"):
            task = {"id": "t1234", "agent": "auto", "account_source": "inherited",
                    "account": "alt", "preferences": {"turn_timeout_seconds": 45}}
            for preferences in (task["preferences"], {}):
                msg = {"chat_id": 42, "user_id": "42", "text": "test", "trace_id": tracing.new_trace_id()}
                bridge.run_task(notice_sender(support.FakeTelegram()), ["deepseek"], msg, dict(task, preferences=preferences))
                catalog[first.id] = replace(first, defaults={"turn_timeout_seconds": 80})
            self.assertEqual(len(launches), 3)
            built = run_cli(raw, "build")
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            self.assertEqual(query(raw, """
                select count(*) as attempts, count(distinct trace_id) as runs, count_if(is_fallback) as fallbacks,
                       sum(cost_usd) as cost, sum(reported_input_tokens) as input_tokens, sum(output_tokens) as output_tokens,
                       sum(tool_calls) as tools
                from marts.fct_execution_attempts join marts.dim_execution_configs using (execution_config_id)
            """), [dict(attempts=3, runs=2, fallbacks=1, cost=.375, input_tokens=15, output_tokens=6, tools=6)])
            self.assertEqual(query(raw, f"""
                select count(*) as configs from marts.dim_execution_configs where destination_id = '{first.id}'
            """), [{"configs": 2}])
            self.assertEqual(query(raw, """
                select count(*) as runs, count_if(outcome = 'ok') as successful, sum(gateway_cost_usd) as cost
                from marts.fct_traces where workload = 'scheduled'
            """), [dict(runs=2, successful=2, cost=.375)])
