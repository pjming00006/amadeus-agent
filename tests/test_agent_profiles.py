"""Exercise named profiles through the existing signed routing approval path."""

from collections import namedtuple
from importlib.util import find_spec
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_job_routes as routing
import named_profiles
from ra_common import Failed, Refused, agent_profiles

Ref = namedtuple("Ref", "id")
Destination = namedtuple("Destination", "ref agent account alias label")
PRO = Destination(Ref("deepseek-pro"), "deepseek", None, "deepseek-pro", "DeepSeek Pro")
WORK = Destination(Ref("claude-alt"), "claude", "alt", None, "claude (alt)")
DESTINATIONS = SimpleNamespace(Ref=Ref, Destination=Destination, BUILTINS={d.ref: d for d in (PRO, WORK)})


class AgentProfilesTest(routing.RaRoutesBase):
    tap = routing.ProposalTest.tap

    def setUp(self):
        super().setUp()
        # Stub only the predecessor interfaces. The approval token comes from the real wake bot.
        preferences = SimpleNamespace(validate=dict, summary=lambda value: json.dumps(value, sort_keys=True))
        for name, replacement in {"profile_modules": lambda: (DESTINATIONS, preferences),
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

    def test_independent_profiles_settings_and_rename(self):
        first = self.set_profile("create", "deepseek-pro", "DeepSeek Pro Max", '{"turn_timeout_seconds": 90}')
        second = self.set_profile("create", "deepseek-pro", "Ordinary DeepSeek Pro")
        self.assertNotEqual(first, second)
        self.assertEqual(self.set_profile("rename", first, "More time"), first)
        self.assertEqual(self.set_profile("settings", first, '{"turn_timeout_seconds": 45}'), first)
        profiles = self.rt.load_profiles()
        self.assertEqual(profiles[first].revision, 3)
        registry = agent_profiles.registry(profiles, DESTINATIONS)
        self.assertEqual(registry[PRO.ref], PRO)
        a, b = registry[Ref(first)], registry[Ref(second)]
        self.assertEqual((a.agent, a.alias, a.account), (b.agent, b.alias, b.account))
        self.assertEqual(a.label, "More time")
        self.assertEqual(named_profiles.launch_args(profiles, a)["execution_defaults"], {"turn_timeout_seconds": 45})
        self.assertEqual(named_profiles.launch_args(profiles, b)["execution_defaults"], {})
        self.assertEqual(self.rules(), {})
        self.assertNotIn("main", self.run_it("profiles")[1])
        self.assertFalse(any("More time" in str(e) for e in routing.root_actions()))
        self.assertTrue(any(e.get("action") == "rename" and e.get("outcome") == "done"
                            for e in routing.routes_activity()))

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
        self.assertIn("claude (alt)", text)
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
        self.assertEqual(self.run_it("profiles", "propose", "rename", id_, "Old edit")[0], 0)
        [old] = self.tap()
        self.set_profile("rename", id_, "New name")
        self.assertEqual(self.apply(old["routes_approval"])[0], 3)
        state = {"rules": {"task": {"ref": id_}}, "chain": ["deepseek-pro", id_]}
        with mock.patch.object(self.rt, "load_rules", return_value=state), \
                mock.patch.object(self.rt, "saved_profile_references", return_value=["Task tabcd"]):
            self.assertEqual(self.set_profile("retire", id_), id_)
            self.assertIn("Global chain rank 2", self.shown[-1]["text"])
            self.assertIn("Retired", self.run_it("profiles")[1])
        saved = self.rt.load_profiles()
        self.assertEqual(saved[id_].name, "New name")
        self.assertNotIn(Ref(id_), agent_profiles.registry(saved, DESTINATIONS))
        self.assertIn(id_, named_profiles.route_status(saved, state)[-1])
        self.assertEqual(state["rules"]["task"]["ref"], id_)
        with self.assertRaises(Refused):
            named_profiles.launch_args(saved, PRO._replace(ref=Ref(id_)))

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
        id_ = self.set_profile("create", "deepseek-pro", "🤖" * 60)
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
        if find_spec("ra_common.destinations"):
            from ra_common import destinations
        else:
            destinations = DESTINATIONS
        for builtin in ("deepseek-pro", "claude-alt"):
            id_ = self.set_profile("create", builtin, "Research")
            with mock.patch.object(self.rt, "routing_registry",
                                   side_effect=lambda: agent_profiles.registry(self.rt.load_profiles(), destinations)):
                code, out, err = self.run_it("propose", "task", id_)
                self.assertEqual(code, 0, err)
                self.assertIn(f"Research · {id_}", out)
                self.assertIn(f"Research · {id_}", self.shown[-1]["text"])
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
        changed = agent_profiles.builtins(DESTINATIONS, provider)
        self.assertEqual(changed[Ref("local-deepseek-pro")].alias, "deepseek-pro-v2")
        with mock.patch.object(chat_selection.accounts, "provider_text", return_value=provider):
            self.assertEqual(chat_selection.models_of("local"), {"pro": "deepseek-pro-v2"})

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
