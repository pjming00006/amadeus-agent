"""Offline calibration and decision coverage for structured dev-job reviews."""

import json
import unittest

import support
from devjobs.dev_job_pr import format_findings, parse_review
from devjobs.review_policy import POLICY_PATH, ReviewPolicy

POLICY = ReviewPolicy((support.ROOT / POLICY_PATH).read_text())
CASES = json.loads((support.ROOT / "scripts/llm-eval/review_cases.json").read_text())


class ReviewPolicyTest(unittest.TestCase):
    def test_calibration(self):
        self.assertTrue(20 <= len(CASES) <= 40)
        self.assertEqual(len(CASES), len({case["id"] for case in CASES}))
        self.assertEqual({case["expected"] for case in CASES}, {"followup", "minor", "major", "blocker"})
        for case in CASES:
            with self.subTest(pr=case["pr"], finding=case["id"]):
                facts = case["facts"]
                self.assertEqual(POLICY.grade(facts, case.get("task", "")), case["expected"])
                self.assertIn(facts["rule"], POLICY.select([facts["file"]]) | {"none"})

    def test_selects_multiple_areas_and_keeps_global_rules(self):
        global_rules = {"R-LEGACY-1", "R-PRIV-1", "R-STRICT-1", "R-TEST-1"}
        self.assertEqual(POLICY.select([]), global_rules)
        self.assertEqual(POLICY.select(["README.md", "host/bin/activity.bak", "host/lib/prompts/folder/review-fix.md"]),
                         global_rules)
        self.assertEqual(POLICY.select(["host/bin/activity/nested"]), global_rules)
        selected = POLICY.select(["host/lib/chat/bridge.py", "host/lib/devjobs/ci_results.py"])
        self.assertEqual(selected, global_rules | {"R-API-1", "R-CHAT-1", "R-DEV-1", "R-OBS-1"})
        self.assertEqual(POLICY.select(["host/lib/prompts/review-fix.md"]), global_rules | {"R-DEV-1"})
        self.assertEqual(POLICY.select(["host/lib/tracing/nested/reader.py"]), global_rules | {"R-OBS-1"})
        prompt = POLICY.prompt(POLICY.select(["host/lib/chat/bridge.py"]), "")
        self.assertIn("R-STRICT-1", prompt)
        self.assertIn("R-CHAT-1", prompt)
        self.assertNotIn("R-DEV-1", prompt)
        self.assertNotIn("R-OBS-1", prompt)

    def test_external_api_rule_applies_only_to_configured_paths(self):
        for path in ("host/lib/chat/telegram_api.py", "host/bin/ra-app", "terraform/envs/prod/main.tf",
                     "terraform/modules/deployer/deploy.sh", "host/rootlib/ra_common/approval.py",
                     "docs/architecture/chat-channels.md"):
            with self.subTest(path=path):
                self.assertIn("R-API-1", POLICY.prompt(POLICY.select([path]), ""))
        for path in ("README.md", "docs/setup/routing.md", "host/lib/devjobs/review_policy.py"):
            with self.subTest(path=path):
                self.assertNotIn("R-API-1", POLICY.prompt(POLICY.select([path]), ""))

    def test_slow_test_warning_is_a_followup(self):
        facts = {"effect": "slow_test", "trigger": "normal", "rule": "R-TEST-1"}
        self.assertEqual(POLICY.grade(facts, ""), "followup")

    def test_strict_brief_and_special_cases(self):
        facts = {"effect": "data", "trigger": "rare", "rule": "none", "trigger_reason": "A restart interrupts it."}
        self.assertEqual(POLICY.grade(facts, "Mention Review: strict rare cases in the docs."), "followup")
        self.assertEqual(POLICY.grade(facts, "Task text\nReview: strict rare cases"), "major")
        self.assertEqual(POLICY.grade({**facts, "policy_case": "money_or_owner_data"}, ""), "major")
        self.assertEqual(POLICY.grade({**facts, "policy_case": "owner_data_loss"}, ""), "blocker")
        self.assertEqual(POLICY.grade({**facts, "effect": "functional", "policy_case": "wrong_chat"}, ""), "major")
        self.assertEqual(POLICY.grade({**facts, "effect": "docs", "policy_case": "broken_deploy"}, ""), "blocker")
        self.assertEqual(POLICY.grade({**facts, "effect": "functional", "policy_case": "merge_conflict"}, ""), "blocker")
        self.assertEqual(POLICY.grade({**facts, "effect": "docs", "policy_case": "owner_setup_disclosure"}, ""), "blocker")
        self.assertEqual(POLICY.grade({**facts, "effect": "observability", "policy_case": "required_record"}, ""),
                         "followup")

    def test_owner_acceptance_requires_a_verbatim_quote_from_the_brief(self):
        case = next(case for case in CASES if case["id"] == "accepted-preflight-race")
        facts, task = case["facts"], case["task"]
        self.assertEqual(POLICY.grade({**facts, "accepted_by_brief": task}, task), "followup")
        self.assertEqual(POLICY.grade(facts, f"{task}\nReview: strict rare cases"), "followup")
        self.assertEqual(POLICY.grade(facts, task.lower()), "blocker")
        self.assertEqual(POLICY.grade({**facts, "policy_case": "merge_conflict"}, task), "blocker")
        for quote in (None, True, "", " ", task + "\n"):
            with self.subTest(quote=quote):
                self.assertEqual(POLICY.grade({**facts, "accepted_by_brief": quote}, task + "\n"), "blocker")

    def test_owner_acceptance_requires_a_complete_affirmative_decision(self):
        case = next(case for case in CASES if case["id"] == "accepted-preflight-race")
        facts = case["facts"]
        decision = "Grade the Claude preflight race as followup."
        rejected = "Owner decision: Do not grade the Claude preflight race as followup."
        rejected_declaration = "Owner decision: The Claude preflight race is not a followup."
        ordinary = "Test the Claude preflight race."
        for task, quote in (
            (ordinary, ordinary),
            (rejected, rejected),
            (rejected, "grade the Claude preflight race as followup."),
            (rejected_declaration, rejected_declaration),
            (f"{decision} The owner rejected that proposal.", decision),
            (f"{decision[:-1]} only with a separate owner approval.", decision[:-1]),
        ):
            with self.subTest(task=task, quote=quote):
                self.assertEqual(POLICY.grade({**facts, "accepted_by_brief": quote}, task), "blocker")
        accepted = "- Accept the Claude preflight race as a follow-up."
        self.assertEqual(POLICY.grade({**facts, "accepted_by_brief": accepted}, f"{ordinary}\n{accepted}"),
                         "followup")

    def test_owner_acceptance_ignores_fenced_and_quoted_material(self):
        case = next(case for case in CASES if case["id"] == "accepted-preflight-race")
        facts, decision = case["facts"], case["task"]
        for example in (
            f"```text\n{decision}\n```",
            f"  ~~~~text\n~~~\n{decision}\n  ~~~~~",
            f"```\n~~~\n{decision}\n```",
            f"```\n{decision}",
            f"> {decision}",
            f"> Excerpt from another brief\n{decision}",
            f"    {decision}",
        ):
            with self.subTest(example=example):
                self.assertEqual(POLICY.grade(facts, example), "blocker")
        brief = f"```text\n{decision}\n```\n\n{decision}"
        self.assertEqual(POLICY.grade(facts, brief), "followup")

    def test_owner_only_trigger_preserves_strict_overrides_and_other_effects(self):
        facts = next(case["facts"] for case in CASES if case["id"] == "owner-only-preflight-race")
        self.assertEqual(POLICY.grade(facts, "Review: strict rare cases"), "blocker")
        self.assertEqual(POLICY.grade({**facts, "policy_case": "required_behavior"}, ""), "blocker")
        self.assertEqual(POLICY.grade({**facts, "effect": "duplicate_or_skipped_execution"}, ""), "blocker")
        self.assertEqual(POLICY.grade({**facts, "effect": "functional"}, ""), "followup")
        with self.assertRaises(ValueError):
            POLICY.grade({**facts, "trigger_reason": ""}, "")

    def test_wrong_chat_honors_owner_only_security_grade_unless_brief_is_strict(self):
        facts = {"effect": "security", "trigger": "owner_only_rare", "rule": "R-CHAT-1", "policy_case": "wrong_chat",
                 "trigger_reason": "The owner races two of their own commands."}
        self.assertEqual(POLICY.grade(facts, ""), "followup")
        self.assertEqual(POLICY.grade(facts, "Review: strict rare cases"), "blocker")
        self.assertEqual(POLICY.grade({**facts, "trigger": "rare"}, ""), "blocker")
        self.assertEqual(POLICY.grade({**facts, "effect": "functional"}, ""), "major")

    def test_older_base_policy_keeps_both_exceptions_disabled(self):
        source = (support.ROOT / POLICY_PATH).read_text()
        old_policy = ReviewPolicy(source.replace('  "honor_brief_acceptance": true,\n', "")
                                  .replace(', "owner_only_rare": "followup"', ""))
        for case in CASES:
            if case["id"] in {"accepted-preflight-race", "owner-only-preflight-race"}:
                self.assertEqual(old_policy.grade(case["facts"], case.get("task", "")), "blocker")

    def test_recomputes_verdict_and_keeps_legacy_severity(self):
        findings = [
            {"effect": "observability", "trigger": "normal", "rule": "R-OBS-1", "severity": "blocker",
             "file": "host/lib/tracing/tracing.py", "issue": "Trace field missing."},
            {"file": "other.py", "issue": "Legacy bug.", "severity": "minor"},
        ]
        result = parse_review("```json\n" + json.dumps({"verdict": "changes", "findings": findings}) + "\n```")
        notes = []
        POLICY.apply(result, POLICY.select(["host/lib/tracing/tracing.py"]), "", notes.append)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual([finding["severity"] for finding in result["findings"]], ["minor", "minor"])
        self.assertEqual([finding["model_severity"] for finding in result["findings"]], ["blocker", "minor"])
        self.assertIn("model blocker, policy minor", notes[0])
        self.assertIn("[minor · R-OBS-1]", format_findings(result))

    def test_invalid_facts_do_not_approve_and_rule_cannot_override_effect(self):
        findings = [
            {"effect": "security", "trigger": "normal", "rule": "R-DEV-1", "severity": "followup"},
            {"effect": "functional", "trigger": "rare", "rule": "none", "severity": "minor"},
        ]
        result = {"verdict": "approve", "findings": findings}
        POLICY.apply(result, POLICY.select(["README.md"]), "", lambda _: None)
        self.assertEqual(result["verdict"], "changes")
        self.assertEqual([finding["severity"] for finding in findings], ["blocker", "major"])
        self.assertEqual(findings[0]["rule"], "none")
