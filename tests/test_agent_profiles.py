"""Exercise named profiles through the existing signed routing approval path."""

import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import named_profiles
import task_preferences
import test_job_routes as routing
from ra_common import Failed, Refused, agent_profiles, destinations
from ra_common.destinations import Ref

PRO = destinations.install_builtins()[Ref("deepseek-pro")]


class AgentProfilesTest(routing.RaRoutesBase):
    tap = routing.ProposalTest.tap

    def setUp(self):
        super().setUp()
        # Stub only the predecessor interfaces. The approval token comes from the real wake bot.
        preferences = task_preferences
        for name, replacement in {"profile_modules": lambda: (destinations, preferences),
                                  "profile_settings": lambda: preferences}.items():
            patch = mock.patch.object(self.rt, name, replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def set_profile(self, action, *args):
        code, _, err = self.run_it("profiles", "propose", action, *args)
        self.assertEqual(code, 0, err)
        [body] = self.tap()
        code, result = self.apply(body["routes_approval"])
        self.assertEqual(code, 0, result)
        line = next(line for line in result["text"].splitlines() if line.startswith("Profile: "))
        return line.split()[1]

    def test_owner_chat_can_rename_builtin_after_approval(self):
        [body], _ = self.command("/profiles rename deepseek-pro Pro")
        token = body["routes_approval"]
        self.assertEqual(self.apply(dict(token, name="wrong"))[0], 3)
        self.assertEqual(self.apply(token)[0], 0)
        self.assertEqual(self.apply(token)[0], 3)
        self.assertEqual(self.rt.load_profiles(), {})
        [tap] = self.tap()
        self.assertEqual(self.apply(tap["routes_approval"])[0], 0)
        self.assertEqual(named_profiles.resolve_pin("pRO", self.rt.load_profiles()).ref.id, "deepseek-pro")
        self.assertEqual(named_profiles.resolve_pin("deepseek-pro", self.rt.load_profiles()).label, "Pro")
        [chain], _ = self.command("/routes set chain pro claude-main")
        self.assertEqual(self.apply(chain["routes_approval"])[0], 0)
        [rule], _ = self.command("/routes set task PRO top")
        self.assertEqual(self.apply(rule["routes_approval"])[0], 0)
        self.set_profile("rename", "pro", "Long")
        self.assertEqual(self.rt.load_rules()["chain"], ["deepseek-pro", "claude-main"])
        self.assertEqual(self.rules()["task"]["ref"], "deepseek-pro")
        self.assertIn("Scheduled tasks: Long · Fallback: top", self.run_it("list")[1])
        self.assertFalse(self.command("/profiles rename Long Other", user="99")[0])
        self.assertTrue(any(e["action"] == "routes.profile.command" for e in routing.root_actions()))

    def test_old_ambiguous_names_need_the_id(self):
        a = agent_profiles.new_profile("Duplicate", PRO, {}, {})
        b = agent_profiles.new_profile("duplicate", PRO, {}, {a.id: a})
        catalog = {p.id: p for p in (a, b)}
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            named_profiles.resolve_pin("DUPLICATE", catalog)
        self.assertEqual(named_profiles.resolve_pin(a.id, catalog).ref.id, a.id)

    def test_uniqueness_at_preview_and_at_approval(self):
        self.assertEqual(self.run_it("profiles", "propose", "create", "claude-alt", "local-luna")[0], 3)
        self.assertEqual(self.run_it("profiles", "propose", "create", "claude-alt", "two words")[0], 3)
        self.assertEqual(self.run_it("profiles", "propose", "create", "claude-alt", "Review")[0], 0)
        [late] = self.tap()
        self.set_profile("create", "claude-alt", "review")
        self.assertEqual(self.apply(late["routes_approval"])[0], 3)
        self.assertEqual(self.run_it("profiles", "propose", "rename", "local", "REVIEW")[0], 3)

    def test_independent_profiles_settings_and_rename(self):
        first = self.set_profile("create", "deepseek-pro", "pro-max", '{"turn_timeout_seconds": 90}')
        second = self.set_profile("create", "deepseek-pro", "ordinary-pro")
        self.assertNotEqual(first, second)
        self.assertEqual(self.set_profile("rename", first, "more-time"), first)
        self.assertEqual(self.set_profile("settings", first, '{"turn_timeout_seconds": 45}'), first)
        profiles = self.rt.load_profiles()
        self.assertEqual(profiles[first].revision, 3)
        registry = agent_profiles.registry(profiles, destinations)
        self.assertEqual(registry[PRO.ref].ref, PRO.ref)
        a, b = registry[Ref(first)], registry[Ref(second)]
        self.assertEqual((a.agent, a.alias, a.account), (b.agent, b.alias, b.account))
        self.assertEqual(a.label, "more-time")
        self.assertEqual(named_profiles.launch_args(profiles, a)["execution_defaults"], {"turn_timeout_seconds": 45})
        self.assertEqual(named_profiles.launch_args(profiles, b)["execution_defaults"], {})
        self.assertEqual(self.rules(), {})
        self.assertIn("claude-main", self.run_it("profiles")[1])
        self.assertFalse(any("more-time" in str(e) for e in routing.root_actions()))
        self.assertTrue(any(e.get("action") == "rename" and e.get("outcome") == "done"
                            for e in routing.routes_activity()))

    def test_codex_profile_accepts_extended_reasoning_efforts(self):
        for effort in ("xhigh", "max", "ultra"):
            with self.subTest(effort=effort):
                profile = self.set_profile("create", "codex-alt", f"focused-{effort}",
                                           json.dumps({"reasoning_effort": effort}))
                self.assertEqual(self.rt.load_profiles()[profile].defaults, {"reasoning_effort": effort})

    def test_commands_and_proposals_match_a_profile_named_like_a_provider(self):
        id_ = self.set_profile("create", "claude-alt", "Codex")
        catalog = self.rt.load_profiles()
        self.assertEqual(named_profiles.resolve_pin("Codex", catalog).ref.id, id_)
        [body], _ = self.command("/routes set task Codex top")
        self.assertEqual(self.apply(body["routes_approval"])[0], 0)
        self.assertEqual(self.rules()["task"]["ref"], id_)
        code, _, err = self.run_it("propose", "followup", "Codex", "top")
        self.assertEqual(code, 0, err)
        [body] = self.tap()
        self.assertEqual(self.apply(body["routes_approval"])[0], 0)
        self.assertEqual(self.rules()["followup"]["ref"], id_)

    def test_exact_preview_owner_discard_and_replay(self):
        code, _, err = self.run_it("profiles", "propose", "create", "claude-alt", "Research")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.rt.load_profiles(), {})
        text = self.shown[-1]["text"]
        self.assertIn("New: Research", text)
        [edited] = self.tap(text=text.replace("Research", "Personal"))
        self.assertEqual(self.apply(edited["routes_approval"])[0], 3)
        self.assertEqual(self.rt.load_profiles(), {})
        [discarded] = self.tap("d")
        self.assertEqual(self.apply(discarded["routes_approval"])[0], 0)
        self.assertEqual(self.apply(discarded["routes_approval"])[0], 3)
        self.assertEqual(self.rt.load_profiles(), {})
        self.kind = "mail"
        self.assertEqual(self.run_it("profiles", "propose", "create", "claude-alt", "Research")[0], 3)

    def test_stale_proposal_and_referenced_retirement(self):
        id_ = self.set_profile("create", "deepseek-pro", "Pro")
        self.assertEqual(self.run_it("profiles", "propose", "rename", id_, "old-edit")[0], 0)
        [old] = self.tap()
        self.set_profile("rename", id_, "new-name")
        self.assertEqual(self.apply(old["routes_approval"])[0], 3)
        state = {"rules": {"task": {"ref": id_}}, "chain": ["deepseek-pro", id_]}
        with mock.patch.object(self.rt, "load_rules", return_value=state), \
                mock.patch.object(self.rt, "saved_profile_references", return_value=["Task tabcd"]):
            self.assertEqual(self.set_profile("retire", id_), id_)
            self.assertIn("Global chain rank 2", self.shown[-1]["text"])
            self.assertIn("Retired", self.run_it("profiles")[1])
        saved = self.rt.load_profiles()
        self.assertEqual(saved[id_].name, "new-name")
        self.assertNotIn(Ref(id_), agent_profiles.registry(saved, destinations))
        self.assertIn(id_, named_profiles.route_status(saved, state, named_profiles.registry(saved))[-1])
        self.assertEqual(state["rules"]["task"]["ref"], id_)
        with self.assertRaises(Refused):
            named_profiles.launch_args(saved, replace(PRO, ref=Ref(id_)))

    def test_retirement_preview_requires_fresh_references(self):
        id_ = self.set_profile("create", "deepseek-pro", "Pro")
        state = {"rules": {}}
        with mock.patch.object(self.rt, "load_rules", return_value=state), \
                mock.patch.object(self.rt, "saved_profile_references", return_value=[]):
            self.assertEqual(self.run_it("profiles", "propose", "retire", id_)[0], 0)
            [tap] = self.tap()
            state["chain"] = [id_]
            code, out = self.apply(tap["routes_approval"])
            self.assertEqual(code, 3)
            self.assertIn("Profile not changed", out["text"])
            self.assertIn("Ask for a new preview", out["text"])
            self.assertFalse(self.rt.load_profiles()[id_].retired)

    def test_large_retirement_preview_shows_count_and_rechecks_hidden_references(self):
        id_ = self.set_profile("create", "deepseek-pro", "extra-long-profile-name")
        refs = [f"Conversation {i:08x}" for i in range(800)]
        with mock.patch.object(self.rt, "saved_profile_references", return_value=refs):
            self.assertEqual(self.run_it("profiles", "propose", "retire", id_)[0], 0)
            preview = self.shown[-1]["text"]
            self.assertLessEqual(len(preview.encode("utf-16-le")) // 2, 4096)
            self.assertIn("References: 800", preview)
            self.assertNotIn(refs[-1], preview)
            self.assertIn(refs[-1], self.run_it("profiles", "references", id_)[1])
            [tap] = self.tap()
            refs[-1] = "Conversation ffffffff"
            self.assertEqual(self.apply(tap["routes_approval"])[0], 3)
            self.assertFalse(self.rt.load_profiles()[id_].retired)
            self.assertEqual(self.set_profile("retire", id_), id_)

    def test_route_proposal_acknowledges_the_profile(self):
        for builtin in ("deepseek-pro", "claude-alt"):
            id_ = self.set_profile("create", builtin, f"research-{builtin}")
            with mock.patch.object(self.rt, "routing_registry",
                                   side_effect=lambda: agent_profiles.registry(self.rt.load_profiles(), destinations)):
                code, out, err = self.run_it("propose", "task", id_)
                self.assertEqual(code, 0, err)
                self.assertIn(f"research-{builtin} · {id_}", out)
                self.assertIn(f"research-{builtin} · {id_}", self.shown[-1]["text"])
                self.assertNotIn("main", out)
                [tap] = self.tap("d")
                self.assertEqual(self.apply(tap["routes_approval"])[0], 0)

    def test_profile_creation_supports_declared_local_aliases(self):
        with mock.patch.object(self.rt, "provider_text", return_value='CHAT_MODELS="qwen=local-qwen pro=deepseek-pro"'):
            id_ = self.set_profile("create", "local-deepseek-pro", "Research")
        target = self.rt.load_profiles()[id_]
        self.assertEqual((target.agent, target.account, target.alias), ("local", None, "deepseek-pro"))
        from chat import chat_selection

        provider = 'CHAT_MODELS="pro=not=an-alias pro=deepseek-pro-v2 pro=deepseek-pro-v3"'
        changed = agent_profiles.builtins(destinations, provider)
        self.assertEqual(changed[Ref("local-deepseek-pro")].alias, "deepseek-pro-v2")
        with mock.patch.object(chat_selection.accounts, "provider_text", return_value=provider):
            self.assertEqual(chat_selection.models_of("local"), {"pro": "deepseek-pro-v2"})

    def test_native_model_probe_gates_create_and_edit(self):
        user = SimpleNamespace(pw_uid=1001, pw_gid=1001, pw_name="agent", pw_dir="/home/agent")
        with mock.patch.object(self.rt.pwd, "getpwnam", return_value=user), \
                mock.patch.object(self.rt.subprocess, "run", return_value=SimpleNamespace(returncode=3)) as probe, \
                mock.patch.dict(os.environ, RA_TRACE_ID="t_1234567890123456"):
            code, _, err = self.run_it("profiles", "propose", "create", "claude-alt", "calt-sonnet", "--model", "sonnet")
            self.assertEqual(code, 3)
            self.assertIn("claude alt account can't use model sonnet", err)
            self.assertEqual(self.shown, [])
            self.assertEqual(self.rt.pending_requests(), [])
            self.assertEqual(self.rt.load_profiles(), {})
            args, kwargs = probe.call_args
            self.assertEqual(args[0][-4:], ["probe", "claude", "alt", "sonnet"])
            self.assertEqual(kwargs["user"], user.pw_uid)
            self.assertEqual(kwargs["env"]["RA_TRACE_ID"], "t_1234567890123456")
            probe.return_value.returncode = 4
            managed = self.set_profile("create", "claude-alt", "calt-managed", "--model", "opus")
            self.assertIn("Model check: skipped", self.shown[-1]["text"])
            self.assertEqual(self.rt.load_profiles()[managed].alias, "opus")
            probe.return_value.returncode = 0
            id_ = self.set_profile("create", "claude-alt", "calt-sonnet", "--model", "sonnet")
            self.assertIn("Model: sonnet", self.shown[-1]["text"])
            self.assertNotIn("Model check", self.shown[-1]["text"])
            self.assertEqual(self.rt.load_profiles()[id_].alias, "sonnet")
            self.set_profile("model", id_, "haiku")
            self.assertEqual(self.rt.load_profiles()[id_].alias, "haiku")
            self.set_profile("rename", id_, "calt-haiku")
            self.assertEqual(self.rt.load_profiles()[id_].alias, "haiku")
            self.set_profile("model", id_, "--clear")
            self.assertIsNone(self.rt.load_profiles()[id_].alias)
            self.assertEqual(probe.call_count, 4)

    def test_invalid_native_pins_never_run_a_probe(self):
        with mock.patch.object(self.rt, "probe_profile_model") as probe:
            for source, model in (("claude-alt", "--help"), ("codex-alt", "two words"),
                                  ("deepseek-pro", "sonnet")):
                self.assertEqual(self.run_it("profiles", "propose", "create", source, "test", "--model", model)[0], 3)
            probe.assert_not_called()
        self.assertEqual(self.shown, [])

    def test_sandbox_change_waits_for_owner_approval_and_can_be_cleared(self):
        with mock.patch.object(self.rt, "probe_profile_model", return_value="checked"):
            id_ = self.set_profile("create", "codex-alt", "alt-dev", "--review-model", "gpt-review")
        args = ("profiles", "propose", "sandbox", "alt-dev", "danger-full-access")
        with mock.patch.object(self.rt, "profile_host_settings", return_value={"codex_chat_sandbox": "read-only"}):
            self.assertEqual(self.run_it(*args)[0], 0)
            self.assertIn("Sandbox: read-only (default)", self.shown[-1]["text"])
            self.assertIn("Sandbox: danger-full-access", self.shown[-1]["text"])
            self.assertIn("Review model: gpt-review", self.shown[-1]["text"])
            self.assertIsNone(self.rt.load_profiles()[id_].sandbox)
            [tap] = self.tap()
            self.assertEqual(self.apply(tap["routes_approval"])[0], 0)
            profiles = self.rt.load_profiles()
            dest = named_profiles.resolve_pin(id_, profiles)
            self.assertEqual(dest.sandbox, "danger-full-access")
            self.assertEqual(dest.review_model, "gpt-review")
            self.assertIn(f"alt-dev · {id_} · Sandbox: danger-full-access", self.run_it("profiles")[1])
            self.assertIn(f"alt-dev · {id_} · Sandbox: danger-full-access",
                          named_profiles.route_status(profiles, self.rt.load_rules(), named_profiles.registry(profiles)))
            self.set_profile("sandbox", id_, "--clear")
            cleared = self.rt.load_profiles()[id_]
            self.assertIsNone(cleared.sandbox)
            self.assertEqual(cleared.review_model, "gpt-review")
            self.assertIn(f"alt-dev · {id_} · Sandbox: read-only", self.run_it("profiles")[1])

    def test_clear_requires_fresh_preview_when_the_inherited_sandbox_changes(self):
        profile_id = "codex-alt"
        self.set_profile("sandbox", profile_id, "workspace-write")
        settings = {"codex_chat_sandbox": "workspace-write"}
        with mock.patch.object(self.rt, "profile_host_settings", return_value=settings):
            self.assertEqual(self.run_it("profiles", "propose", "sandbox", profile_id, "--clear")[0], 0)
            self.assertIn("New: codex-alt · Sandbox: workspace-write (default)", self.shown[-1]["text"])
            [tap] = self.tap()
            settings["codex_chat_sandbox"] = "danger-full-access"
            code, result = self.apply(tap["routes_approval"])
            self.assertEqual(code, 3)
            self.assertIn("Ask for a new preview.", result["text"])
            self.assertEqual(self.rt.load_profiles()[profile_id].sandbox, "workspace-write")
            self.set_profile("sandbox", profile_id, "--clear")
            self.assertIn("New: codex-alt · Sandbox: danger-full-access (default)", self.shown[-1]["text"])
            self.assertIsNone(self.rt.load_profiles()[profile_id].sandbox)

    def test_custom_and_builtin_sandbox_validation(self):
        for source, level in (("claude-alt", "danger-full-access"), ("codex-alt", "read-only"),
                              ("deepseek-pro", "--help")):
            self.assertEqual(self.run_it("profiles", "propose", "sandbox", source, level)[0], 3)
        self.assertEqual(self.shown, [])
        self.set_profile("sandbox", "deepseek-pro", "workspace-write")
        profiles = self.rt.load_profiles()
        self.assertEqual(named_profiles.resolve_pin("deepseek-pro", profiles).sandbox, "workspace-write")
        profile = agent_profiles.new_profile("dev", destinations.install_builtins()[Ref("codex-alt")], {}, {})
        legacy = profile.record()
        self.assertNotIn("sandbox", legacy)
        self.assertEqual(agent_profiles.decode(legacy, dict), profile)
        for agent, sandbox in (("claude", "workspace-write"), ("codex", "read-only"), ("codex", None), ("codex", [])):
            with self.subTest(agent=agent, sandbox=sandbox), self.assertRaises(ValueError):
                agent_profiles.decode(dict(legacy, agent=agent, sandbox=sandbox), dict)

    def test_review_model_probes_the_same_login_at_proposal_only(self):
        with mock.patch.object(self.rt, "probe_profile_model", return_value="checked") as probe:
            id_ = self.set_profile("create", "codex-alt", "xalt", "--review-model", "gpt-review", "--model", "gpt-dev")
            self.assertEqual([(p["agent"], p["account"], model) for p, model in
                              (call.args for call in probe.call_args_list)],
                             [("codex", "alt", "gpt-dev"), ("codex", "alt", "gpt-review")])
            self.assertIn("Review model: gpt-review", self.shown[-1]["text"])
            self.assertEqual(self.rt.load_profiles()[id_].review_model, "gpt-review")

            probe.side_effect = Refused("This account can't use model gpt-other.")
            self.assertEqual(self.run_it("profiles", "propose", "review-model", id_, "gpt-other")[0], 3)
            self.assertEqual(self.rt.pending_requests(), [])
            self.assertEqual(self.rt.load_profiles()[id_].review_model, "gpt-review")

            probe.side_effect = None
            self.set_profile("review-model", id_, "gpt-other")
            self.assertEqual(self.rt.load_profiles()[id_].review_model, "gpt-other")
            self.set_profile("review-model", id_, "--clear")
            profile = self.rt.load_profiles()[id_]
            self.assertIsNone(profile.review_model)
            self.assertEqual(profile.alias, "gpt-dev")
            self.assertEqual(probe.call_count, 4)

    def test_invalid_review_model_or_provider_cannot_be_proposed(self):
        with mock.patch.object(self.rt, "probe_profile_model") as probe:
            for source, model in (("claude-alt", "--help"), ("deepseek-pro", "gpt-review")):
                self.assertEqual(
                    self.run_it("profiles", "propose", "create", source, "test", "--review-model", model)[0], 3)
            self.assertEqual(self.run_it("profiles", "propose", "review-model", "codex-alt", "gpt-review")[0], 3)
            probe.assert_not_called()

    def test_invalid_names_bindings_and_files(self):
        for ref, name, settings in (("deepseek-alt", "Pro", "{}"), ("deepseek-pro", "New\nName", "{}"),
                                    ("deepseek-pro", "Pro", '{"requires": ["reasoning_effort_control"]}')):
            self.assertEqual(self.run_it("profiles", "propose", "create", ref, name, settings)[0], 3)
        self.assertEqual(self.shown, [])
        profile = self.set_profile("create", "deepseek-pro", "Pro")
        path = Path(self.rt.ROUTES_DIR) / agent_profiles.FILENAME
        self.assertEqual(self.rt.load_profiles()[profile].account, None)
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)
        path.chmod(0o666)
        with self.assertRaises(Failed):
            self.rt.load_profiles()
        path.chmod(0o644)
        path.write_text(json.dumps({"v": 2, "profiles": []}))
        with self.assertRaises(Failed):
            self.rt.load_profiles()
        path.unlink()
        os.symlink("/dev/null", path)
        with self.assertRaises(Failed):
            self.rt.load_profiles()
