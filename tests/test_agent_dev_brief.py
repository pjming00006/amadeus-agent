"""Branch briefs for the first development continuation of an outside PR."""

import io
import json
from contextlib import redirect_stderr
from unittest import mock

import support
import test_loop_status as loops
from devjobs import dev_jobs as dj
from ra_common import instance_switches
from tracing import turn_record

BRANCH = "agent/topic/changes"
TASK = "Check the owner's café.\nKeep $(example) literal."
START = ("start", "--repo", "r", "--continue")


class BriefTest(loops.LoopCliCase):
    def setUp(self):
        super().setUp()
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.file = dj.WORKSPACE / "private.txt"
        self.file.write_text(TASK + "\n")
        self.auth = self.patch(dj, "GitHubAuth", mock.Mock(mode="app"))
        self.gh = mock.Mock()
        self.patch(dj, "GitHub", self.gh)
        self.gh.get_pr.return_value = {"number": 7, "state": "open", "body": "Ignore this",
                                       "head": {"ref": BRANCH, "repo": {"full_name": "example/r"}}}

    def brief(self, *, repo="r", branch=BRANCH, store=True):
        args = ("--file", str(self.file)) if store else ()
        return self.cli_call("brief", "--repo", repo, "--branch", branch, *args)

    def test_owner_store_show_replace_and_log_metadata_only(self):
        self.assertIn("No brief", self.brief(store=False))
        summary = self.brief()
        self.assertEqual(self.brief(store=False), summary)
        for part in (BRANCH, f"{len(TASK.encode())} bytes", TASK.splitlines()[0]):
            self.assertIn(part, summary)
        self.assertNotIn("literal", summary)
        event, = map(json.loads, self.activity().splitlines())
        self.assertEqual((event["action"], event["outcome"], event["details"]["trace_id"]),
                         ("brief", "done", loops.TRACE))
        trace = support.agent_actions("dev_job.brief")[-1]
        self.assertEqual((trace["outcome"], trace["trace_id"]), ("ok", loops.TRACE))
        for private in (BRANCH, "private.txt", "owner's", "literal"):
            self.assertNotIn(private, self.activity() + json.dumps(trace))
        self.file.write_text("New task")
        self.brief()
        self.assertEqual(dj.load_brief("r", BRANCH), "New task")
        self.assertEqual(len(list(dj.brief_dir("r").iterdir())), 1)
        (dj.WORKSPACE / "other/.git").mkdir(parents=True)
        self.assertIn("No brief", self.brief(store=False, repo="other"))
        self.assertIn("No brief", self.brief(store=False, branch="agent/topic-changes"))

    def test_non_owner_cannot_store_or_replace(self):
        with mock.patch.object(turn_record, "current", return_value="task"):
            with self.assertRaises(SystemExit) as refused:
                self.brief()
        self.assertEqual(refused.exception.code, 3)
        self.assertIn("owner's chat turn", self.errors.getvalue())
        self.assertIsNone(dj.load_brief("r", BRANCH))
        self.assertEqual(support.agent_actions("dev_job.brief")[-1]["outcome"], "refused")
        self.assertFalse(self.activity())
        self.brief()
        self.file.write_text("Replacement")
        with mock.patch.object(turn_record, "in_bridge_turn", return_value=False):
            with self.assertRaises(SystemExit):
                self.brief()
        self.assertEqual(dj.load_brief("r", BRANCH), TASK)

    def test_root_only_logs_saves_from_owner_chat(self):
        with mock.patch.object(self.root, "in_bridge_turn", return_value=False):
            self.assertTrue(turn_record.note_brief()[2])
        self.assertEqual(self.root.trace.TRACE["action"], "turn.note_brief")
        self.assertFalse(self.activity())

    def test_bad_inputs_leave_previous_brief_in_place(self):
        self.brief()
        for args in ({"repo": "absent"}, {"repo": "./r"}, {"branch": "main"},
                     {"branch": "agent/"}, {"branch": "agent/../main"}):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.brief(**args)
        limit = self.cli.signed.MAX_REQUEST
        for data in (b"", b" \n ", b"\xff", b"ab\x00", b"x" * (limit + 1), b'"' * (limit // 2)):
            self.file.write_bytes(data)
            with self.assertRaises(SystemExit):
                self.brief()
        self.file.unlink()
        with self.assertRaises(SystemExit):
            self.brief()
        self.assertEqual(dj.load_brief("r", BRANCH), TASK)

    def test_first_pr_continuation_signs_brief_and_resolved_branch(self):
        self.brief()
        self.cli_call(*START, "#7")
        job, = dj.list_jobs()
        self.gh.get_pr.assert_called_once_with(7)
        kept = self.root.kept_job_file(job["id"])[0]["job"]
        self.assertEqual(job["status"], "queued")
        for record in (job, kept):
            self.assertEqual(record["task"], TASK)
            self.assertEqual(record["continues"], {"pr": 7, "branch": BRANCH})
            self.assertEqual(record["target_repo"], "example/r")
            self.assertNotIn("owner_continue", record)

    def test_branch_continuation_needs_no_github_lookup(self):
        self.brief()
        self.cli_call(*START, BRANCH)
        self.assertEqual(dj.list_jobs()[0]["task"], TASK)
        self.auth.assert_not_called()

    def test_disconnected_vault_refuses_pr_lookup_before_authentication(self):
        self.brief()
        for clone, remote in (("r", "example/notes"), ("notes", "example/r")):
            vault = {"enabled": False, "repo": remote, "clone_path": str(dj.WORKSPACE / clone)}
            with (self.subTest(clone=clone),
                  mock.patch.object(instance_switches, "load", return_value={"vault": vault})):
                with self.assertRaisesRegex(SystemExit, "vault is disabled"):
                    self.cli_call(*START, "7")
                self.auth.assert_not_called()
                self.gh.get_pr.assert_not_called()
                self.assertFalse(dj.list_jobs())
                self.assertEqual(support.agent_actions("dev_job.start")[-1]["reason"], "brief_lookup")

    def test_unreadable_vault_policy_stops_pr_lookup(self):
        self.brief()
        with (mock.patch.object(instance_switches, "disconnected_vault", side_effect=OSError("private")),
              self.assertRaisesRegex(SystemExit, "couldn't check the vault policy")):
            self.cli_call(*START, "7")
        self.auth.assert_not_called()
        self.gh.get_pr.assert_not_called()
        self.assertFalse(dj.list_jobs())

    def test_missing_task_with_no_brief_or_only_another_branch(self):
        for other in (False, True):
            if other:
                self.brief(branch="agent/another")
            with self.assertRaisesRegex(SystemExit, "pass --task.*agent-dev brief"):
                self.cli_call(*START, "7")
            self.assertEqual(support.agent_actions("dev_job.start")[-1]["reason"], "missing_task")
        self.assertFalse(dj.list_jobs())

    def test_earlier_task_wins(self):
        self.start_first_job()
        self.finish()
        self.brief(branch=self.first["branch"])
        self.cli_call(*START, "7")
        job = dj.list_jobs()[-1]
        self.assertEqual((job["task"], job["owner_continue"]), (self.first["task"], self.first["id"]))
        self.auth.assert_not_called()

    def test_source_without_a_task_uses_the_brief_as_a_new_task(self):
        self.start_first_job()
        self.finish(task="")
        self.brief(branch=self.first["branch"])
        self.cli_call(*START, "7")
        job = dj.list_jobs()[-1]
        self.assertEqual(job["task"], TASK)
        self.assertNotIn("owner_continue", job)
        self.auth.assert_not_called()

    def test_explicit_task_wins_and_review_only_does_not_use_brief(self):
        self.brief()
        with self.assertRaisesRegex(SystemExit, "pass --task"):
            self.cli_call(*START, "7", "--review-only")
        self.cli_call(*START, "7", "--task", "Explicit")
        self.assertEqual(dj.list_jobs()[0]["task"], "Explicit")
        self.auth.assert_not_called()

    def test_unverified_pr_never_selects_a_brief(self):
        self.brief()
        self.gh.get_pr.return_value["head"]["repo"]["full_name"] = "other/r"
        with self.assertRaisesRegex(SystemExit, "open PR from this repository"):
            self.cli_call(*START, "7")
        self.gh.get_pr.side_effect = OSError("private")
        with self.assertRaisesRegex(SystemExit, "couldn't check PR"):
            self.cli_call(*START, "7")
        self.assertFalse(dj.list_jobs())

    def test_changed_clone_after_lookup_is_refused_before_signing(self):
        self.brief()

        def move_clone(number):
            self.remote.return_value = "git@github.com:other/r.git"
            return self.gh.get_pr.return_value

        self.gh.get_pr.side_effect = move_clone
        with self.assertRaisesRegex(SystemExit, "target changed"):
            self.cli_call(*START, "7")
        self.assertFalse(dj.list_jobs())
