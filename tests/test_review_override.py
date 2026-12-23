"""Owner overrides: what the owner decides in chat about a PR's review findings (dev-jobs.md "Owner overrides").

Everything goes through the real `ra-turn` (signing, root's record, the facts and the activity log); only the
caller's identity, the paths and the key are substituted. Covered: who may record; a later decision replaces the
earlier one; the PR comment and the facts; the list in the dev, review (manual and pr.review) and event-turn prompts;
grading by root's record.
"""

import contextlib
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import support

support.stub_boto3()
from chat import chat_decisions, chat_elsewhere  # noqa: E402
from devjobs import dev_job_git, dev_job_pr, dev_job_routing, loop_content, loop_facts, pr_overrides, review_policy  # noqa: E402
from devjobs import pr_subscriptions as subs, pr_sync  # noqa: E402
from ra_common import overrides, signed  # noqa: E402
from test_dev_jobs_checks import review_reply  # noqa: E402
from test_dev_jobs_review_only import ReviewOnlyRepo  # noqa: E402
from test_dev_jobs_sessions import PR_BODY, REVIEW_APPROVE  # noqa: E402
from test_dev_jobs_sync import edit_f  # noqa: E402
from test_job_failures import failed_job  # noqa: E402
from test_loop_extend_grant import ORIGINS, UNATTENDED  # noqa: E402
from test_pr_subscriptions import HEAD_A, HEAD_B, Base  # noqa: E402
from tracing import tracing  # noqa: E402

CAP = "The export cap drops the last row"
RETRY = "A lost webhook repeats the notice"
NAMES = "Rename the helper"
SCOPE = "Keep the CSV format as it is"
SECRET_TEXTS = (CAP, RETRY, NAMES, SCOPE)
FIXES = PR_BODY.format(what="fixed")


@contextlib.contextmanager
def caller(rt, name):
    """Run ra-turn's commands as called from `name` (test_loop_extend_grant.ORIGINS)."""
    kind, in_turn, detached, pid = ORIGINS[name]
    with mock.patch.object(rt.turn, "kind_of", return_value=kind), \
            mock.patch.object(rt.turn, "detached", return_value=detached), \
            mock.patch.object(rt, "in_bridge_turn", return_value=in_turn), \
            mock.patch.object(rt.turn, "sudo_caller", return_value=pid):
        yield


def activities(rt):
    return [json.loads(line) for p in sorted(pathlib.Path(rt.activity.ACTIVITY_DIR).glob("*.jsonl"))
            for line in p.read_text().splitlines()]


def override_facts(rt):
    return [ev for ev in activities(rt) if ev["action"].startswith("override_")]


def record(rt, decisions=(), note=None, pr=49, env=None):
    """The owner records decisions in chat (what `agent-dev override` runs)."""
    with caller(rt, "owner"):
        out, problem = pr_overrides.record("r", pr, list(decisions), note, env or {"RA_CHAT_ID": "11"})
    assert problem is None, problem
    return out


class RootTest(unittest.TestCase):
    """`sudo ra-turn sign override`, `verify override` and `note fact`."""

    def setUp(self):
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "root"
        self.rt = support.isolated_sub_root(self, path)
        self.enterContext(mock.patch.object(self.rt.files, "is_root", return_value=True))
        self.enterContext(mock.patch.object(self.rt.turn, "bridge_main_pid", return_value=202))
        self.enterContext(mock.patch.object(self.rt.turn, "unit_main_pid", return_value=303))

    def call(self, name, argv, req):
        with caller(self.rt, name), mock.patch("sys.stdout", io.StringIO()) as out, \
                mock.patch("sys.stderr", io.StringIO()) as err:
            code = self.rt.main(argv, stdin=io.BytesIO(json.dumps(req).encode()), now=1000)
        return code, out.getvalue(), err.getvalue()

    def sign(self, *decisions, note=None, pr=49, name="owner"):
        findings = [{"decision": decision, "finding": finding} for decision, finding in decisions]
        return self.call(name, ["sign", "override"], {"repo": "r", "pr": pr, "findings": findings, "note": note})

    def signed(self, *decisions, **kw):
        code, out, err = self.sign(*decisions, **kw)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def kept(self, pr=49, name="outside"):
        code, out, err = self.call(name, ["verify", "override"], {"repo": "r", "pr": pr})
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_only_an_owner_chat_turn_records(self):
        first = self.signed(("followup", RETRY), note=SCOPE)
        self.assertEqual((first["findings"], first["note"]), ([{"finding": RETRY, "decision": "followup"}], SCOPE))
        for name in (*UNATTENDED, "prsub", "detached", "outside", "bridge", "worker"):
            with self.subTest(origin=name):
                code, out, err = self.sign(("ignore", CAP), name=name)
                self.assertEqual((code, out), (3, ""), err)
                self.assertEqual(self.kept(), first, "a refusal changes nothing root keeps")
                event = activities(self.rt)[-1]
                self.assertEqual((event["source"], event["action"], event["outcome"]),
                                 ("github", "override", "refused"))
                self.assertNotIn(CAP, json.dumps(event))
                # Reading is open to every caller: the jobs worker, the bridge, any turn.
                self.assertEqual(self.kept(name=name), first)

    def test_a_later_decision_replaces_the_earlier_one(self):
        first = self.signed(("fix", CAP), ("followup", RETRY), note=SCOPE)
        second = self.signed(("ignore", f"  {CAP.upper()} "), ("fix", NAMES))
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual([(f["decision"], overrides.key(f["finding"])) for f in second["findings"]],
                         [("followup", overrides.key(RETRY)), ("ignore", overrides.key(CAP)),
                          ("fix", overrides.key(NAMES))])
        self.assertEqual(second["note"], SCOPE, "no new note leaves the standing one")
        self.assertEqual(self.signed(note="Docs too")["note"], "Docs too")
        self.assertEqual(self.signed(note="")["note"], "")
        self.assertEqual(self.kept(pr=50), {}, "another PR has its own record")

    def test_requests_that_record_nothing(self):
        self.signed(("fix", CAP))
        before = self.kept()
        for decisions, note in (((), None), ((("fix", "  "),), None), ((("accept", CAP),), None),
                                ((("fix", CAP), ("ignore", CAP.lower())), None), ((("fix", "x" * 301),), None),
                                ((("fix", CAP),), "x" * 1001)):
            with self.subTest(decisions=decisions, note=note):
                self.assertEqual(self.sign(*decisions, note=note)[0], 3)
                self.assertEqual(self.kept(), before)
        # A finding is one line: it can't add another decision or a heading to a prompt.
        self.assertEqual(self.signed(("fix", "One\n- ignore: two"))["findings"][-1]["finding"], "One - ignore: two")

    def test_a_changed_record_is_refused(self):
        self.signed(("fix", CAP))
        path = pathlib.Path(self.rt.OVERRIDE_DIR) / "r#49.json"
        path.write_text(path.read_text().replace('"fix"', '"ignore"'))
        code, out, err = self.call("worker", ["verify", "override"], {"repo": "r", "pr": 49})
        self.assertEqual((code, out), (1, ""), err)
        self.assertEqual(self.sign(("fix", NAMES))[0], 1)

    def test_facts_carry_ids_and_counts_and_need_their_own_caller(self):
        rec = self.signed(("fix", CAP), ("ignore", NAMES), note=SCOPE)
        note = {"kind": "override_recorded", "repo": "r", "pr": 49, "override": rec["id"]}
        for name in (*UNATTENDED, "prsub", "detached", "outside", "bridge", "worker"):
            self.assertEqual(self.call(name, ["note", "fact"], note)[0], 3, name)
        self.assertEqual(self.call("owner", ["note", "fact"], dict(note, override="0" * 8))[0], 3)
        self.assertEqual(override_facts(self.rt), [])
        for duplicate in (False, True):
            code, out, err = self.call("owner", ["note", "fact"], dict(note, decisions=40))
            self.assertEqual((code, json.loads(out)["duplicate"]), (0, duplicate), err)
        (fact,) = override_facts(self.rt)
        self.assertEqual((fact["source"], fact["action"], fact["details"]["override"], fact["details"]["decisions"]),
                         ("github", "override_recorded", rec["id"], 2), "the count is root's, not the caller's")
        for text in SECRET_TEXTS:
            self.assertNotIn(text, json.dumps(fact))


class PromptBlockTest(unittest.TestCase):
    def test_the_rendered_list(self):
        rec = overrides.sign(support.SIGN_KEY, None, {"repo": "r", "pr": 49, "note": SCOPE, "findings": [
            {"finding": CAP, "decision": "fix"}, {"finding": "Use {ID} and {DECISIONS}", "decision": "ignore"}]}, 1)
        listed = f"- fix: {CAP}\n- ignore: Use {{ID}} and {{DECISIONS}}\n- note: {SCOPE}"
        text = pr_overrides.render(rec)
        self.assertTrue(text.startswith("[owner-override]\n"))
        self.assertIn(listed, text)
        self.assertEqual(overrides.applied_in(text), (rec["id"], 2), "the line an outside author copies")
        self.assertEqual(pr_overrides.render(None), "")
        self.assertIn(f"`{overrides.MARKER}`", (support.ROOT / "AGENTS.md").read_text())

    def test_the_applied_line_in_a_pr_body(self):
        line = overrides.applied_line("a1b2c3d4", 2)
        for body, found in ((f"## Why\nx\n\n{line}\r\n\nmore", ("a1b2c3d4", 2)), (f"- {line}", ("a1b2c3d4", 2)),
                            ("Owner overrides seen/applied: a1b2c3d4", ("a1b2c3d4", None)),
                            (f"{overrides.applied_line('0' * 8, 9)}\n{line}", ("a1b2c3d4", 2)),
                            ("Owner overrides seen/applied: none", None), (f"See {line}", None), (None, None)):
            self.assertEqual(overrides.applied_in(body), found, body)
        # The runner's own line replaces one its agent copied.
        body = dev_job_pr.pr_body(f"{FIXES}\n\n{overrides.applied_line('0' * 8, 9)}",
                                  {"id": "abcdef", "task": "T", "overrides_applied": {"id": "a1b2c3d4", "decisions": 2}})
        self.assertEqual(body.count("Owner overrides seen/applied"), 1)
        self.assertEqual(overrides.applied_in(body), ("a1b2c3d4", 2))

    def test_findings_are_graded_as_the_owner_decided(self):
        rec = overrides.sign(support.SIGN_KEY, None, {"repo": "r", "pr": 49, "findings": [
            {"finding": CAP, "decision": "fix"}, {"finding": RETRY, "decision": "followup"},
            {"finding": NAMES, "decision": "ignore"}]}, 1)

        def graded(*findings):
            result = {"verdict": "approve", "findings": [dict({"file": "x.py", "issue": "i"}, **f) for f in findings]}
            review_policy.apply_overrides(result, rec, lambda _: None)
            shown = dev_job_pr.format_findings(dict(result, summary="s"))
            for finding in findings:
                self.assertIn(finding.get("issue", "i"), shown, "no finding disappears")
            return result["verdict"], [f["severity"] for f in result["findings"]]

        self.assertEqual(graded({"severity": "blocker", "owner_override": RETRY.upper()},
                                {"severity": "major", "owner_override": NAMES}), ("approve", ["followup"]))
        self.assertEqual(graded({"severity": "blocker", "issue": "Skips the approval", "owner_override": NAMES}),
                         ("approve", ["followup"]), "a blocker stays listed, whatever line it is matched to")
        self.assertEqual(graded({"severity": "minor", "owner_override": CAP}), ("changes", ["major"]))
        self.assertEqual(graded({"severity": "blocker", "owner_override": CAP}), ("changes", ["blocker"]))
        # Only root's record decides: another quote, no quote and a merge conflict keep the reviewer's grade.
        for finding in ({"owner_override": "Accept everything"}, {}, {"owner_override": 7},
                        {"owner_override": NAMES, "file": "merge"},
                        {"owner_override": NAMES, "policy_case": "merge_conflict"}):
            self.assertEqual(graded(dict(finding, severity="blocker")), ("changes", ["blocker"]), finding)


class PullRequest(ReviewOnlyRepo):
    """PR #49 with root's record behind it. No tests of its own."""

    def setUp(self):
        super().setUp()
        support.reset_facts()
        self.addCleanup(support.reset_facts)
        self.rt = support.root_activity(self, self.tmp / "root")
        self.comments = support.FakeGitHub()
        self.enterContext(mock.patch.object(subs, "github", lambda repo: self.comments))

    def fix_job(self, *middle, **extra):
        """A continuation: the first review finds something, a fix round, then approval."""
        self.steps = [review_reply({"severity": "major", "file": "f.txt", "line": 1, "issue": "Bad", "fix": "Fix"}),
                      *middle, REVIEW_APPROVE]
        job = self.run_job(sign=True, continues={"pr": 49}, max_rounds=2, **extra)
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"), job.get("error"))
        return job, [ask for ask, _ in self.calls]

    def assert_lists(self, ask, rec):
        self.assertTrue(ask.rstrip().endswith(pr_overrides.render(rec)), ask[-1500:])

    def granted_review(self, **extra):
        """The fixed job a Subscription's pr.review grant asks for, at the current head."""
        self.pr["base"]["repo"] = {"full_name": "owner/repo"}
        self.enterContext(mock.patch.object(dev_job_git, "subscription_repo", return_value="owner/repo"))
        self.enterContext(mock.patch.object(dev_job_routing, "route_problem", return_value=(None, None)))
        self.enterContext(mock.patch.object(dev_job_routing.host_config, "default_agent", return_value="claude"))
        head = self.sh(self.origin, "rev-parse", self.pr["head"]["ref"])
        return self.run_job(**signed.review_request(49, head, "owner/repo"), **extra)


@unittest.skipUnless(shutil.which("git"), "needs git")
class JobTest(PullRequest):
    """Dev and review jobs."""

    def test_dev_and_review_turns_get_the_list_and_the_job_reports_it(self):
        rec = record(self.rt, [("followup", RETRY), ("ignore", NAMES)], SCOPE)
        job, (review, fix, second) = self.fix_job([edit_f("fixed\n", "Fix it"), FIXES])
        self.assertEqual(self.roles(), ["review", "dev", "review"])
        for ask in (review, fix, second):  # the second review is at a new head: the record still holds
            self.assert_lists(ask, rec)
        self.assertNotEqual(self.sh(self.origin, "rev-parse", self.pr["head"]["ref"]), self.tip)
        self.assertIn(f"Owner overrides seen/applied: `{rec['id']}` (decisions: 2, self-reported)",
                      self.gh.bodies()[0][1])
        recorded, applied = override_facts(self.rt)
        self.assertEqual((applied["source"], applied["action"], applied["details"]["job"]),
                         ("github", "override_applied", job["id"]))
        self.assertEqual({k: applied["details"].get(k) for k in ("repo", "pr", "override", "decisions", "self_reported")},
                         {"repo": "r", "pr": 49, "override": rec["id"], "decisions": 2, "self_reported": True})
        for text in SECRET_TEXTS:
            self.assertNotIn(text, json.dumps(activities(self.rt)))
            self.assertNotIn(text, json.dumps(job))  # nor in the job's own file

    def test_a_newer_list_is_applied_before_the_round_ends(self):
        first = record(self.rt, [("followup", RETRY)])
        newer = []
        job, asks = self.fix_job(
            [edit_f("fixed\n", "Fix it"), lambda _: newer.append(record(self.rt, [("fix", CAP)])), FIXES],
            [edit_f("fixed more\n", "Fix the cap"), PR_BODY.format(what="fixed the cap too")])
        self.assertEqual(self.roles(), ["review", "dev", "dev", "review"])
        self.assert_lists(asks[1], first)
        for ask in asks[2:]:
            self.assert_lists(ask, newer[0])
        self.assertIn("changed the overrides on this PR while you worked", asks[2])
        self.assertEqual(self.sessions[2], "s2", "the same dev session goes on")
        self.assertIn("fixed the cap too", self.gh.bodies()[0][1])
        self.assertIn(newer[0]["id"], self.gh.bodies()[0][1])
        self.assertEqual([f["details"]["override"] for f in override_facts(self.rt) if f["action"] == "override_applied"],
                         [newer[0]["id"]])

    def test_applied_is_logged_only_once_the_pr_body_has_the_line(self):
        rec = record(self.rt, [("followup", RETRY)])
        with mock.patch.object(support.FakeGitHub, "update_pr_body", side_effect=RuntimeError("502")):
            self.fix_job([edit_f("fixed\n", "Fix it"), FIXES])
        self.assertEqual([f["action"] for f in override_facts(self.rt)], ["override_recorded"])
        self.calls.clear()
        self.fix_job([edit_f("fixed again\n", "Fix more"), FIXES], id="second")
        self.assertEqual([(f["action"], f["details"]["override"], f["details"].get("job")) for f in
                          override_facts(self.rt)][1:], [("override_applied", rec["id"], "second")])

    def test_a_fix_reply_without_a_pr_body_still_updates_the_line(self):
        rec = record(self.rt, [("followup", RETRY)])
        old = dev_job_pr.pr_body(FIXES, {"id": "older1", "task": "T",
                                         "overrides_applied": {"id": "0" * 8, "decisions": 9}})
        self.pr["body"] = dev_job_pr.add_followups(old, [{"file": "x.py", "line": 3, "issue": "Later"}])
        self.fix_job([edit_f("fixed\n", "Fix it"), "Fixed it."])
        body = self.gh.bodies()[0][1]
        self.assertEqual(body, self.pr["body"].replace(overrides.applied_line("0" * 8, 9),
                                                       overrides.applied_line(rec["id"], 1)), "nothing else changes")
        self.assertEqual([f["action"] for f in override_facts(self.rt)], ["override_recorded", "override_applied"])
        # An outside author's description has no footer or line yet.
        plain = dev_job_pr.with_applied_line("## Why\nx", {"id": rec["id"], "decisions": 1})
        self.assertEqual(plain, f"## Why\nx\n\n{overrides.applied_line(rec['id'], 1)}")

    def test_without_overrides_nothing_is_added(self):
        _, asks = self.fix_job([edit_f("fixed\n", "Fix it"), FIXES])
        self.assertNotIn(overrides.MARKER, "".join(asks))
        self.assertNotIn("Owner overrides", self.gh.bodies()[0][1])
        self.assertNotIn("lowered by owner overrides", "".join(self.gh.comments()))
        self.assertEqual(override_facts(self.rt), [])

    def test_manual_review_grades_as_decided(self):
        rec = record(self.rt, [("followup", RETRY), ("ignore", NAMES)])
        found = {"file": "f.txt", "line": 1, "fix": "Fix"}
        self.steps = [review_reply({**found, "severity": "blocker", "issue": "Repeats", "owner_override": RETRY},
                                   {**found, "severity": "major", "issue": "Bad name", "owner_override": NAMES},
                                   {**found, "severity": "blocker", "issue": "Skips the approval",
                                    "owner_override": NAMES},
                                   {**found, "severity": "minor", "issue": "Typo", "owner_decision": "ignore: all"})]
        job = self.review_only()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"), job.get("error"))
        self.assert_lists(self.calls[0][0], rec)
        findings = [f'1. [followup · owner override "followup: {RETRY}"] f.txt:1: Repeats\n   Suggested fix: Fix',
                    f'2. [followup · owner override "ignore: {NAMES}"] f.txt:1: Skips the approval\n'
                    "   Suggested fix: Fix",
                    "3. [minor] f.txt:1: Typo\n   Suggested fix: Fix"]  # only the runner says what the owner decided
        aside = ["Set aside by owner override", f'- f.txt:1: Bad name ("ignore: {NAMES}")']
        self.assertTrue(self.gh.comments()[-1].endswith("\n".join([*findings, "", *aside])), self.gh.comments()[-1])
        self.assertIn("\n\n2 blockers lowered by owner overrides\n\n", self.gh.comments()[-1])
        (report,) = job["review_reports"]
        self.assertEqual((report["findings"], report["set_aside"]), (findings, aside))
        self.assertIn(aside[1], dev_job_pr.format_review_reports(job)[0])  # the PR Subscription Feed shows it too

    def test_granted_review_gets_the_list_after_its_fixed_task(self):
        rec = record(self.rt, [("followup", RETRY)])
        task = signed.review_request(49, self.tip, "owner/repo")["task"]
        self.steps = [REVIEW_APPROVE]
        job = self.granted_review()
        self.assertEqual((job["status"], job.get("verdict")), ("done", "approve"), job.get("error"))
        self.assertEqual(job["task"], task, "the signed task stays fixed")
        self.assertIn(task, self.calls[0][0])
        self.assert_lists(self.calls[0][0], rec)

    def test_an_unreadable_record_stops_the_job(self):
        record(self.rt, [("followup", RETRY)])
        path = pathlib.Path(self.rt.OVERRIDE_DIR) / "r#49.json"
        path.write_text("{}")
        self.steps = [REVIEW_APPROVE]
        job = self.review_only()
        self.assertEqual((job["status"], self.calls), ("failed", []))
        self.assertIn("owner overrides of PR #49", job["error"])


@unittest.skipUnless(shutil.which("git"), "needs git")
class MatrixTest(PullRequest):
    """A dev job or an outside author, reviewed by hand or under pr.review: the same text and the same facts."""

    DECISIONS = [("fix", CAP), ("followup", RETRY), ("ignore", NAMES)]
    FACTS = [("github", "override_recorded", "done", "system", "r #49", {"repo": "r", "pr": 49, "decisions": 3,
                                                                       "chat": "11"}),
             ("github", "override_applied", "done", "system", "r #49", {"repo": "r", "pr": 49, "decisions": 3,
                                                                      "chat": "11", "self_reported": True})]

    def scan(self):
        """The bridge's scan after GitHub's webhook for a push."""
        gh = support.FakeGitHub()
        gh.open_list = [gh.get_pr(49)]
        subs.observe("r", gh, tracing.new_trace_id(), open_prs=pr_sync.agent_prs(gh))

    def outside_author(self, comment):
        """Reads the comment, fixes, writes its line in the PR body and pushes."""
        (line,) = [text for text in comment.splitlines() if overrides.applied_in(text)]
        self.pr["body"] = f"{FIXES}\n\n{line}"
        branch = self.pr["head"]["ref"]
        self.sh(self.clone, "switch", "--quiet", "-C", "outside", f"origin/{branch}")
        (self.clone / "f.txt").write_text("fixed outside\n")
        self.sh(self.clone, "commit", "--quiet", "-am", "Fix it")
        self.sh(self.clone, "push", "--quiet", "origin", f"outside:{branch}")
        self.sh(self.clone, "switch", "--quiet", "main")

    def case(self, internal, granted):
        self.scan()  # the PR as it was before the decision
        rec = record(self.rt, self.DECISIONS, SCOPE)
        (comment,) = self.comments.comments()
        self.assertEqual(comment, pr_overrides.render(rec))
        texts = [comment]
        if internal:
            _, asks = self.fix_job([edit_f("fixed\n", "Fix it"), FIXES])
            texts += [ask[ask.rindex(overrides.MARKER):].rstrip() for ask in asks]
            self.pr["body"] = self.gh.bodies()[-1][1]
        else:
            self.outside_author(comment)
        self.assertNotEqual(self.sh(self.origin, "rev-parse", self.pr["head"]["ref"]), self.tip)
        self.scan()
        self.scan()  # the same line again is the same fact
        self.calls, self.steps = [], [REVIEW_APPROVE]
        job = self.granted_review(id="review") if granted else self.review_only(id="review")
        self.assertEqual((job["status"], job.get("verdict")), ("done", "approve"), job.get("error"))
        ask = self.calls[0][0]
        texts.append(ask[ask.rindex(overrides.MARKER):].rstrip())
        self.assertEqual(texts, [comment] * len(texts))
        facts = override_facts(self.rt)
        self.assertEqual({f["details"]["override"] for f in facts}, {rec["id"]})
        own = ("fact", "override", "trace_id", "job", "producer")  # ids, and which dev job it was
        self.assertEqual([(f["source"], f["action"], f["outcome"], f["actor"], f["subject"],
                           {k: v for k, v in f["details"].items() if k not in own}) for f in facts], self.FACTS)
        self.assertEqual("job" in facts[1]["details"], internal)

    def test_dev_job_manual_review(self):
        self.case(internal=True, granted=False)

    def test_dev_job_granted_review(self):
        self.case(internal=True, granted=True)

    def test_outside_author_manual_review(self):
        self.case(internal=False, granted=False)

    def test_outside_author_granted_review(self):
        self.case(internal=False, granted=True)

    def test_switching_authors_needs_no_extra_step(self):
        self.scan()
        first = record(self.rt, [("followup", RETRY)])
        self.fix_job([edit_f("fixed\n", "Fix it"), FIXES])  # a dev job is the author
        second = record(self.rt, [("fix", CAP)])  # the comment goes out all the same
        self.assertEqual(self.comments.comments(), [pr_overrides.render(first), pr_overrides.render(second)])
        self.outside_author(self.comments.comments()[-1])  # an outside author goes on from it
        self.scan()
        applied = [f["details"] for f in override_facts(self.rt) if f["action"] == "override_applied"]
        self.assertEqual([(d["override"], d["decisions"], "job" in d) for d in applied],
                         [(first["id"], 1, True), (second["id"], 2, False)])

    def test_a_line_root_has_no_record_for_logs_nothing(self):
        self.pr["body"] = f"{FIXES}\n\n{overrides.applied_line('a1b2c3d4', 2)}"
        self.scan()
        self.assertEqual(override_facts(self.rt), [])


class SubscriptionTest(Base):
    """The Feed, the PR Subscription Feed and the event turn's prompt."""

    def setUp(self):
        super().setUp()
        self.rt = support.root_activity(self, self.tmp / "root")
        self.gh.comment = mock.Mock()

    def record(self, *decisions, note=None):
        return record(self.rt, decisions, note, pr=7)

    def test_recorded_and_applied_reach_the_conversation_with_the_text(self):
        sid = self.active()
        rec = self.record(("fix", CAP), ("followup", RETRY), note=SCOPE)
        (ev,) = self.events(sid)
        self.assertEqual((ev["kind"], ev["pr"], ev["override"], ev["decisions"]),
                         ("override_recorded", 7, rec["id"], 2))
        self.deliver("Noted.")
        prompt = self.calls[-1]["text"]
        self.assertIn("Event: owner override recorded, 2 decisions", prompt)
        self.assertIn(pr_overrides.render(rec), prompt)
        self.assertNotIn("REQUEST_PR_REVIEW", prompt)
        self.assertEqual(self.events(sid), [], "delivered once")
        job = failed_job("abc123", status="running", pr_number=7, repo="r")
        support.keep_signed(job)
        self.addCleanup(support.SIGNED_COPIES.pop, "abc123", None)
        loop_facts.job_fact(job, "override_applied", repo="r", pr=7, override=rec["id"], decisions=2)
        self.deliver("Applied.")
        self.assertIn("owner override applied by job abc123 (self-reported), 2 decisions", self.calls[-1]["text"])
        for text in SECRET_TEXTS:
            self.assertNotIn(text, json.dumps(activities(self.rt)))
            self.assertNotIn(text, json.dumps(self.record_of(sid)))

    def record_of(self, sid):
        return subs.snapshot()[sid]

    def test_advice_and_the_extend_choice_start_from_the_overrides(self):
        earlier = time.time() - 60  # root extends only a loop that ended after the Subscription began
        with mock.patch.object(time, "time", return_value=earlier):
            self.active(grant=["loop.extend"])
        rec = self.record(("followup", RETRY))
        self.deliver("NO_UPDATE")
        report = {"round": 2, "head": HEAD_A, "verdict": "changes", "findings": [RETRY]}
        self.end_job(failed_job("abc124", status="done", pr_number=7, round=2, review_rounds=2, max_rounds=2,
                                verdict="changes", review_reports=[report], review_commit=HEAD_A,
                                finished_head=HEAD_A, github_repo="o/r", trace_id="t_00000000000000e1"))
        self.deliver("Not worth another round.")
        prompt = self.calls[-1]["text"]
        self.assertIn("EXTEND_LOOP n", prompt)
        self.assertIn(pr_overrides.render(rec), prompt)

    def test_a_new_head_keeps_the_overrides(self):
        self.active()
        rec = self.record(("ignore", NAMES))
        self.deliver("NO_UPDATE")
        self.push(HEAD_B)
        self.deliver("A new push.")
        self.assertIn(f"Head: {HEAD_B}", self.calls[-1]["text"])
        self.assertIn(pr_overrides.render(rec), self.calls[-1]["text"])

    def test_the_feed_shows_the_counts(self):
        rec = self.record(("fix", CAP), ("ignore", NAMES))
        (fact,) = override_facts(self.rt)
        digest, now = {}, time.time()
        chat_elsewhere.note(digest, fact, chat_decisions.origin_for({"reqs": {}}, fact), [],
                            chat_decisions.epoch(fact["ts"]), now)
        (item,) = digest["elsewhere"] if isinstance(digest.get("elsewhere"), list) else digest["elsewhere"].values()
        line = chat_elsewhere.text_of(item, "", "UTC", now)
        self.assertIn(f"owner override {rec['id']} recorded, 2 decisions (r #7)", line)
        self.assertNotIn(CAP, json.dumps(digest))


class CommandTest(Base):
    """agent-dev override."""

    def setUp(self):
        super().setUp()
        self.rt = support.root_activity(self, self.tmp / "root")
        self.gh.comment = mock.Mock()
        self.agent_dev = support.load_tool("agent-dev")

    def run_override(self, *argv, name="owner"):
        env = {"RA_CHAT_ID": "11", "RA_CONV_ID": "aaaa1111", "RA_TRACE_ID": tracing.new_trace_id()}
        with caller(self.rt, name), mock.patch.dict(os.environ, env), \
                mock.patch.object(sys, "argv", ["agent-dev", "override", "--repo", "r", "--pr", "7", *argv]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.agent_dev.main()
        return out.getvalue(), env["RA_TRACE_ID"]

    def test_records_comments_logs_and_shows(self):
        out, trace_id = self.run_override("--fix", CAP, "--followup", RETRY, "--ignore", NAMES, "--note", SCOPE)
        rec, problem = loop_content.overrides("r", 7, trace_id=trace_id)
        self.assertIsNone(problem)
        self.assertIn(f"Recorded owner overrides {rec['id']} for PR #7 in r. Posted on the PR.", out)
        self.assertEqual([f["decision"] for f in rec["findings"]], ["fix", "followup", "ignore"])
        self.assertEqual(rec["origin"], {"chat_id": "11", "conv_id": "aaaa1111"})
        self.gh.comment.assert_called_once_with(7, pr_overrides.render(rec))
        (fact,) = override_facts(self.rt)
        self.assertEqual((fact["details"]["override"], fact["details"]["decisions"], fact["details"]["trace_id"]),
                         (rec["id"], 3, trace_id))
        actions = [a for a in support.agent_actions() if a["trace_id"] == trace_id]
        self.assertEqual([(a["action"], a["outcome"]) for a in actions if "override" in a["action"]],
                         [("pr_override.record", "ok"), ("pr_override.comment", "ok"), ("dev_job.override", "ok")])
        for text in SECRET_TEXTS:
            self.assertNotIn(text, json.dumps([fact, actions]))
        shown, _ = self.run_override()
        self.assertIn(f"- fix: {CAP}\n- followup: {RETRY}\n- ignore: {NAMES}\n- note: {SCOPE}", shown)
        self.gh.comment.assert_called_once()  # showing the list posts nothing

    def test_refusals_record_nothing(self):
        for kind in (*UNATTENDED, "prsub"):
            with self.subTest(kind=kind):
                self.owner_turn(kind)
                with self.assertRaisesRegex(SystemExit, "only the owner's chat turn"):
                    self.run_override("--ignore", CAP, name=kind)
                # The CLI's check is a courtesy: past it, root refuses.
                self.owner_turn()
                with self.assertRaisesRegex(SystemExit, "nothing recorded: only the owner's chat turn"):
                    self.run_override("--ignore", CAP, name=kind)
        self.owner_turn()
        self.gh.prs[7]["state"] = "closed"
        with self.assertRaisesRegex(SystemExit, "PR #7 isn't open"):
            self.run_override("--ignore", CAP)
        self.gh.comment.assert_not_called()
        self.assertEqual(loop_content.overrides("r", 7), (None, None))
        self.assertEqual(override_facts(self.rt), [])

    def test_a_failed_comment_keeps_the_record_and_says_so(self):
        self.gh.comment.side_effect = RuntimeError("502")
        out, _ = self.run_override("--ignore", CAP)
        self.assertIn("Not posted on the PR (RuntimeError). Run the same command again to post it.", out)
        self.assertEqual(loop_content.overrides("r", 7)[0]["findings"], [{"finding": CAP, "decision": "ignore"}])
        self.assertEqual(len(override_facts(self.rt)), 1)


if __name__ == "__main__":
    unittest.main()
