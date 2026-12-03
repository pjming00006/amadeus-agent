"""Dev jobs: the runner's repo check after a sync turn, and the reviewer's verdict read from the whole review turn
(host/lib/dev_job_sync.py check_merge/run_check, dev_jobs.Runner.review_turn, dev_job_pr.find_review, the
providers' "texts" with RA_REPLY_TEXTS=1). Real git and make against a local bare "origin"; fake GitHub,
Telegram and agent turns (test_dev_jobs_salvage.GitJobTest).

- after a sync turn the runner runs `make validate` itself: passes -> review as before (the prompt says so);
  fails -> one fresh fix turn with the failing output, then a second run; fails again -> needs attention, the
  merge never reaches origin; each run's duration in the job log and a dev_job.check trace event
- the sync prompt no longer tells the agent to run the check; the rules forbid self-matching pgrep waits
- the verdict: final message; only in an earlier message of the turn (no re-ask); none -> one re-ask in the
  same review session; none after the re-ask -> the job fails; the same for the merge-only review
- claude_chat_json / codex_parse add "texts" (every top-level assistant message) only with RA_REPLY_TEXTS=1
"""

import json
import pathlib
import shutil
import subprocess
import unittest

import support
from support import ROOT

support.stub_boto3()
import dev_job_pr  # noqa: E402
import dev_job_sync  # noqa: E402
import dev_jobs  # noqa: E402
from test_chat_fallback import HAVE_SHELL, jsonl, provider_call  # noqa: E402
from test_dev_jobs_salvage import GitJobTest  # noqa: E402
from test_dev_jobs_sessions import PR_BODY, REVIEW_APPROVE, REVIEW_CHANGES  # noqa: E402
from test_dev_jobs_sync import MainMoves, edit_f, merge_main, run  # noqa: E402

MAKEFILE = "validate:\n\t@grep -qx ok check.txt || { echo 'check: check.txt is not ok'; exit 1; }\n"


def set_check(text):
    """An agent step: check.txt := text, committed (the fake repo's `make validate` wants "ok")."""
    def step(cwd):
        (cwd / "check.txt").write_text(text + "\n")
        run(cwd, "add", "check.txt")
        run(cwd, "commit", "--quiet", "-m", f"check.txt: {text}")
    return step


def trace_actions(action):
    out = []
    for p in sorted((pathlib.Path(support.TRACES) / "turns").glob("*.jsonl")):
        out += [e for e in map(json.loads, p.read_text().splitlines())
                if e.get("type") == "action" and e.get("action") == action]
    return out


class JobTest(MainMoves, GitJobTest):
    def setUp(self):
        super().setUp()
        shutil.rmtree(pathlib.Path(support.TRACES) / "turns", ignore_errors=True)
        (self.clone / "Makefile").write_text(MAKEFILE)
        (self.clone / "check.txt").write_text("ok\n")
        self.sh(self.clone, "add", "Makefile", "check.txt")
        self.sh(self.clone, "commit", "--quiet", "-m", "repo check")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")

    def job_log(self):
        return (self.tmp / "jobs/abcdef.log").read_text()


@unittest.skipUnless(shutil.which("git") and shutil.which("make"), "needs git and make")
class RepoCheckAfterSyncTest(JobTest):
    def synced(self, *sync_steps):
        """Steps: dev turn (main moves meanwhile, so round 1 needs a sync turn), then `sync_steps`."""
        return [[edit_f("branch version\n", "the change"), self.moves_main(), PR_BODY.format(what="x")],
                *sync_steps]

    def test_check_passes_and_the_review_hears_about_it(self):
        self.steps = self.synced([merge_main(), "abc1234 merged f.txt"], REVIEW_APPROVE)
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "dev", "review"])
        sync_ask = self.calls[1][0]
        self.assertIn("Don't run the repo's full check", sync_ask)
        self.assertIn("Never write wait or poll loops", sync_ask)
        self.assertNotIn("Run the repo's check", sync_ask)
        self.assertIn("The runner's repo check after the merge: `make validate` passed.", self.calls[2][0])
        self.assertRegex(self.job_log(), r"repo check \(`make validate`, run 1\): passed in \d+ min \d+ s")
        (e,) = trace_actions("dev_job.check")
        self.assertEqual((e["tool"], e["outcome"], e["reason"], e["trace_id"]), ("dev_job", "ok", None, job["trace_id"]))
        self.assertEqual((e["meta"]["job_id"], e["meta"]["attempt"], e["meta"]["exit_code"]), ("abcdef", 1, 0))
        self.assertIsInstance(e["meta"]["duration_ms"], int)
        self.assertEqual(self.sh(self.origin, "rev-list", "--merges", "--count", f"main..{job['branch']}"), "1")

    def test_failed_check_gets_one_fix_turn_then_passes(self):
        self.steps = self.synced([merge_main(), set_check("bad"), "merged"],
                                 [set_check("ok"), "Fixed check.txt in 1234567."],
                                 REVIEW_APPROVE)
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "dev", "dev", "review"])
        fix_ask, fix_env = self.calls[2]
        for text in ("Check fix turn", "Command: `make validate`", "check: check.txt is not ok",
                     "Don't run the full check yourself"):
            self.assertIn(text, fix_ask)
        self.assertIn("Background dev job", fix_env["RA_INSTRUCTIONS"])  # the dev rules
        self.assertEqual(job["dev_sessions"], ["s1", "s2", "s3"])  # a fresh session for the fix turn
        self.assertIn("`make validate` passed after a fix turn", self.calls[3][0])
        log = self.job_log()
        self.assertRegex(log, r"run 1\): failed in \d+ min \d+ s\ncheck: check.txt is not ok")
        self.assertRegex(log, r"run 2\): passed in")
        events = trace_actions("dev_job.check")
        self.assertEqual([(e["outcome"], e["reason"], e["meta"]["attempt"]) for e in events],
                         [("error", "failed", 1), ("ok", None, 2)])
        self.assertNotIn("check.txt", json.dumps(events))  # metadata only
        self.assertEqual(self.sh(self.origin, "show", f"{job['branch']}:check.txt"), "ok")

    def test_check_failing_twice_needs_attention_and_nothing_is_pushed(self):
        self.steps = self.synced([merge_main(), set_check("bad"), "merged"], ["Couldn't find it."])
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "needs attention"))
        self.assertEqual(self.roles(), ["dev", "dev", "dev"])  # no review of a branch that fails its check
        self.assertIn("`make validate` still fails after the sync turn and one fix turn", job["attention"])
        msg = self.tg.texts()[-1]
        self.assertTrue(msg.startswith("⚠️ Job abcdef needs attention"), msg)
        self.assertIn("check: check.txt is not ok", msg)
        self.assertNotIn("/deploy", msg)
        self.assertEqual(self.sh(self.origin, "rev-list", "--merges", "--count", f"main..{job['branch']}"), "0")
        self.assertEqual([e["outcome"] for e in trace_actions("dev_job.check")], ["error", "error"])

    def test_a_repo_without_the_check_is_noted(self):
        self.sh(self.clone, "rm", "--quiet", "Makefile")
        self.sh(self.clone, "commit", "--quiet", "-m", "no Makefile")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")
        self.steps = self.synced([merge_main(), "merged"], REVIEW_APPROVE)
        job = self.run_job()
        self.assertEqual(job["verdict"], "approve")
        self.assertIn("no repo check found", self.job_log())
        (e,) = trace_actions("dev_job.check")
        self.assertEqual((e["outcome"], e["reason"]), ("refused", "no_check"))

    def test_repo_check_finds_the_validate_target_only(self):
        d = self.tmp / "mk"
        d.mkdir()
        self.assertIsNone(dev_job_sync.repo_check(d))
        (d / "Makefile").write_text("validate := 1\nall:\n\ttrue\n")
        self.assertIsNone(dev_job_sync.repo_check(d))
        (d / "Makefile").write_text(".PHONY: validate\nvalidate: lint\n\ttrue\n")
        self.assertEqual(dev_job_sync.repo_check(d), ["make", "validate"])


class RulesTest(unittest.TestCase):
    def test_rules_say_foreground_and_no_self_matching_waits(self):
        dev = dev_jobs.DEV_RULES_FILE.read_text()
        self.assertIn("in the foreground", dev)
        self.assertIn("`pgrep -f` / `pkill -f`", dev)
        review = dev_jobs.REVIEW_RULES_FILE.read_text()
        self.assertIn("in the foreground", review)
        self.assertIn("pgrep -f", review)
        sync = dev_jobs.PROMPT_FILES["sync"].read_text()
        self.assertIn("the runner runs it right after this", sync)


EARLIER_APPROVE = "Done reading.\n" + REVIEW_APPROVE


@unittest.skipUnless(shutil.which("git"), "needs git")
class VerdictTest(JobTest):
    def dev(self):
        return [edit_f("branch version\n", "the change"), PR_BODY.format(what="x")]

    def test_verdict_in_the_final_message(self):
        self.steps = [self.dev(), REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual(job["verdict"], "approve")
        self.assertEqual(self.calls[1][1]["RA_REPLY_TEXTS"], "1")  # reviews ask for every message
        self.assertEqual(self.calls[0][1]["RA_REPLY_TEXTS"], "")  # dev turns don't
        self.assertIn("verdict approve (round 1), found in: final message", self.job_log())
        (e,) = trace_actions("dev_job.verdict")
        self.assertEqual((e["outcome"], e["meta"]["source"], e["meta"]["verdict"]), ("ok", "final", "approve"))

    def test_verdict_only_in_an_earlier_message(self):
        # Job 13h31h: the block, then a wait on a backgrounded make validate, then a final message without one.
        final = "`make validate` finished with exit code 0."
        self.steps = [self.dev(), {"text": final, "texts": ["Checking the merge.", EARLIER_APPROVE, final]}]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "review"])  # no re-ask
        self.assertIn("found in: earlier message", self.job_log())
        self.assertTrue(any("round 1/3: ✅ Approve" in c for c in self.gh.comments()))
        self.assertEqual(trace_actions("dev_job.verdict")[0]["meta"]["source"], "earlier")

    def test_no_verdict_asks_the_same_session_once(self):
        self.steps = [self.dev(), {"text": "Still waiting on make validate.", "texts": ["Reading.", "Still waiting."]},
                      REVIEW_CHANGES, [edit_f("fixed\n", "fix"), "Fixed.\n" + PR_BODY.format(what="fixed")], REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["review" if i in (1, 2, 4) else "dev" for i in range(5)])
        reask = self.calls[2][0]
        self.assertIn("ended without the verdict block", reask)
        self.assertIn("only one fenced ```json block", reask)
        self.assertEqual(self.calls[2][1]["RA_READONLY"], "1")
        self.assertIn("found in: re-ask", self.job_log())
        self.assertIn("off-by-one in loop", self.calls[3][0])  # the re-asked findings reach the fix round
        self.assertEqual([e["meta"]["source"] for e in trace_actions("dev_job.verdict")], ["reask", "final"])

    def test_no_verdict_after_the_reask_fails_the_job(self):
        self.steps = [self.dev(), "No block.", "Sorry, still thinking."]
        job = self.run_job()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "couldn't read the reviewer's verdict in round 1")
        self.assertEqual(self.roles(), ["dev", "review", "review"])
        (e,) = trace_actions("dev_job.verdict")
        self.assertEqual((e["outcome"], e["reason"], e["meta"]["source"]), ("error", "no_verdict", None))

    def test_merge_review_reasks_too(self):
        self.steps = [self.dev(), [self.moves_main(), REVIEW_APPROVE], [merge_main(), "merged"],
                      "Merge looks fine, checking validate.", REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "review", "dev", "review", "review"])
        self.assertIn("Review of a merge resolution only", self.calls[3][0])
        self.assertIn("ran it after the sync turn: `make validate` passed", self.calls[3][0])
        self.assertIn("ended without the verdict block", self.calls[4][0])
        self.assertIn("verdict approve (the merge review), found in: re-ask", self.job_log())

    def test_merge_review_without_any_verdict_fails(self):
        self.steps = [self.dev(), [self.moves_main(), REVIEW_APPROVE], [merge_main(), "merged"], "Hmm.", "Hmm."]
        job = self.run_job()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "couldn't read the reviewer's verdict in the merge review")


class FindReviewTest(unittest.TestCase):
    def test_sources(self):
        approve = dev_job_pr.verdict_block(REVIEW_APPROVE)
        self.assertEqual(dev_job_pr.find_review(REVIEW_APPROVE, ["x"]), (approve, dev_job_pr.FINAL))
        self.assertEqual(dev_job_pr.find_review("no block", [REVIEW_CHANGES, EARLIER_APPROVE, "no block"]),
                         (approve, dev_job_pr.EARLIER))  # the last valid one
        result, found = dev_job_pr.find_review("nothing", ["nor here"])
        self.assertIsNone(found)
        self.assertEqual(result["verdict"], "unknown")

    def test_only_real_verdicts_count(self):
        bad = '```json\n{"verdict": "lgtm"}\n```'
        self.assertIsNone(dev_job_pr.verdict_block(bad))
        self.assertIsNone(dev_job_pr.verdict_block('```json\n{"verdict": \n```'))
        self.assertEqual(dev_job_pr.find_review(bad, [REVIEW_CHANGES])[0]["verdict"], "changes")
        self.assertEqual(dev_job_pr.parse_review(bad)["verdict"], "unknown")


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class ReplyTextsTest(unittest.TestCase):
    CLAUDE_STREAM = jsonl(
        {"type": "system", "subtype": "init", "session_id": "s1"},
        {"type": "assistant", "parent_tool_use_id": None,
         "message": {"content": [{"type": "text", "text": "verdict first"}, {"type": "tool_use", "name": "Bash"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
        {"type": "assistant", "parent_tool_use_id": "toolu_1", "message": {"content": [{"type": "text", "text": "sub"}]}},
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [{"type": "text", "text": "last"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "last", "session_id": "s1",
         "num_turns": 2})

    def test_claude_stream_with_texts(self):
        r = provider_call("claude", "claude_chat_json", self.CLAUDE_STREAM, env={"RA_REPLY_TEXTS": "1"})
        self.assertEqual((r["session_id"], r["text"], r["error"]), ("s1", "last", None))
        self.assertEqual(r["texts"], ["verdict first", "last"])  # no subagent message
        self.assertEqual(r["metrics"]["num_turns"], 2)

    def test_claude_without_the_flag_is_unchanged(self):
        r = provider_call("claude", "claude_chat_json", self.CLAUDE_STREAM, env={"RA_REPLY_TEXTS": ""})
        self.assertNotIn("texts", r)
        self.assertEqual(r["text"], "last")

    def test_claude_without_a_result_prints_nothing(self):
        script = f". '{ROOT}/host/lib/common.sh'; . '{ROOT}/host/providers/claude/provider.sh'; claude_chat_json"
        p = subprocess.run(["bash", "-c", script], input="not json\n", capture_output=True, text=True, timeout=30)
        self.assertEqual(p.stdout.strip(), "")

    def test_codex_texts(self):
        stream = jsonl({"type": "thread.started", "thread_id": "t-1"},
                       {"type": "item.completed", "item": {"type": "agent_message", "text": "block here"}},
                       {"type": "item.completed", "item": {"type": "command_execution", "command": "make"}},
                       {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
                       {"type": "turn.completed"})
        r = provider_call("codex", "codex_parse '' 0 ''", stream, env={"RA_REPLY_TEXTS": "1"})
        self.assertEqual((r["text"], r["texts"]), ("done", ["block here", "done"]))
        r = provider_call("codex", "codex_parse '' 0 ''", stream, env={"RA_REPLY_TEXTS": ""})
        self.assertNotIn("texts", r)


if __name__ == "__main__":
    unittest.main()
