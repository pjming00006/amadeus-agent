"""Cross-stage profile checks. Run after the predecessor modules are available."""

from dataclasses import replace
from importlib.util import find_spec
import json
from pathlib import Path
import re
import unittest
from unittest import mock

import support
import host_config
import job_routes
import named_profiles
from ra_common import agent_profiles

HAS_PREDECESSORS = all(find_spec(name) is not None for name in (
    "ra_common.destinations", "model_capabilities", "execution_settings", "task_preferences",
))
MARTS = support.ROOT / "host/analytics/models/marts"


@unittest.skipUnless(HAS_PREDECESSORS, "requires ordered routing, capabilities and execution settings")
class ProfileContractTest(unittest.TestCase):
    def setUp(self):
        from ra_common import destinations

        self.destinations = destinations
        pro = destinations.BUILTINS[destinations.Ref("deepseek-pro")]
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

        state["rules"]["task"]["ref"] = self.second.id
        state["chain"] = ["claude-alt", self.first.id]
        plan = job_routes.plan("task", "claude", inherited_account="alt", state=state, registry=self.registry)
        self.assertEqual([step.candidate.id for step in plan], [self.second.id, "claude-alt", self.first.id])
        self.assertEqual([step.destination.account for step in plan], [None, "alt", None])
        plan = job_routes.plan("task", "claude", account="alt", state=state, registry=self.registry)
        self.assertIsNotNone(plan[0].blocked)
        self.assertIsNone(plan[1].blocked)

        state["rules"] = {"dev": {"ref": self.second.id}}
        dev = job_routes.plan("dev", "claude", state=state, registry=self.registry)[0]
        self.assertIn("dev jobs", job_routes.problem(dev, check_login=False))
        with mock.patch.object(host_config, "load", return_value={}):
            legacy = job_routes.from_rule({"agent": "deepseek", "account": "main"})
        self.assertIsNone(legacy.account)
        self.assertIn(legacy.ref, self.destinations.BUILTINS)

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
        from chat import chat_selection, task_execution

        trace = {"trace_id": "a" * 32, "task_id": "t", "preferences": {"turn_timeout_seconds": 45}}
        attempts = []
        provider_meta = mock.Mock(stdout="deepseek-pro\n900\nmodel_context_window=4096\n"
                                         "model_auto_compact_token_limit=2730\n")
        with mock.patch.object(task_execution.accounts, "env", return_value={}), \
                mock.patch.object(task_execution.subprocess, "run", return_value=provider_meta), \
                mock.patch.object(host_config, "load", return_value={}):
            for profile in (self.first, self.second):
                dest = self.registry[self.destinations.Ref(profile.id)]
                opts = named_profiles.launch_args(self.catalog, dest)
                account, alias = task_execution.launch_target(dest.agent, "alt", None, dest,
                                                               True, chat_selection, job_routes.RA_ROOT)
                self.assertIsNone(account)
                self.assertEqual(alias, "deepseek-pro")
                refused = task_execution.begin(trace, None, dest.agent, account, alias, 180,
                                               opts["destination"], opts["execution_defaults"], job_routes.RA_ROOT)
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
            template = (Path(MARTS) / (name + ".sql")).read_text()
            template = re.sub(r"{{ ref\('([a-z_]+)'\) }}", r"\1", template)
            return template.replace("{{ gateway_providers() }}", "('deepseek', 'local')")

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
