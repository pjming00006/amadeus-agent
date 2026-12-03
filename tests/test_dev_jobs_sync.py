"""Dev jobs stay mergeable with the default branch (host/lib/devjobs/dev_job_sync.py, dev_jobs.Runner). Real git against
a local bare "origin"; fake GitHub, Telegram and agent turns (test_dev_jobs_salvage.GitJobTest).

- the base is fetched fresh before every review round: a stale base that now conflicts is detected and a
  sync turn (a fresh dev session, the only one allowed to merge) runs before the review
- --continue on a conflicting branch does the sync turn first
- reviewers: the rules say a conflict is a blocker; every review prompt carries the merge check; after a
  sync the prompt names the merge commit
- the final check: the base moved during the last review -> one more sync + a merge-only review; can't be
  made clean -> "needs attention" with the conflicting files, never "Merge, then /deploy"
- NEEDS DECISION from the sync turn -> needs attention with the questions
- sync jobs (job["sync"], lib/devjobs/pr_sync.py): sync turn + merge-only review, "PR #N synced"; clean already ->
  nothing runs
- a job's end no longer runs the PR conflicts check (lib/devjobs/pr_sync.py: GitHub webhook + bridge start; GitJobTest
  makes pr_sync.scan fail if anything calls it)
"""

import subprocess
import shutil
import unittest

import support  # noqa: F401  (sys.path, env scrub)
from support import FakeGitHub

support.stub_boto3()
from devjobs import dev_jobs  # noqa: E402
from test_dev_jobs_salvage import GitJobTest  # noqa: E402
from test_dev_jobs_sessions import PR_BODY, REVIEW_APPROVE, REVIEW_CHANGES  # noqa: E402


def run(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


def edit_f(text, message):
    """An agent step: f.txt := text, committed."""
    def step(cwd):
        (cwd / "f.txt").write_text(text)
        run(cwd, "commit", "--quiet", "-am", message)
    return step


def merge_main(resolution="branch + main\n"):
    """A sync turn that does its job: git merge origin/main, f.txt resolved, merge committed."""
    def step(cwd):
        run(cwd, "merge", "--no-edit", "origin/main", check=False)  # exit 1: conflicts
        (cwd / "f.txt").write_text(resolution)
        run(cwd, "add", "f.txt")
        run(cwd, "commit", "--quiet", "--no-edit")
    return step


def half_merge(cwd):
    """A sync turn that starts the merge and leaves it unresolved."""
    run(cwd, "merge", "--no-edit", "origin/main", check=False)


class MainMoves:
    def move_main(self, text="main version\n", name="f.txt"):
        """Someone merges into main on GitHub: a commit on origin/main editing `name`."""
        self.sh(self.clone, "switch", "--quiet", "main")
        self.sh(self.clone, "pull", "--quiet", "--ff-only", "origin", "main")
        (self.clone / name).write_text(text)
        self.sh(self.clone, "add", name)
        self.sh(self.clone, "commit", "--quiet", "-m", f"edit {name} on main")
        self.sh(self.clone, "push", "--quiet", "origin", "main")
        return self.sh(self.clone, "rev-parse", "HEAD")

    def moves_main(self, *args):
        return lambda cwd: self.move_main(*args)

    def roles(self):
        return ["review" if env["RA_READONLY"] else "dev" for _, env in self.calls]


@unittest.skipUnless(shutil.which("git"), "needs git")
class SyncInJobTest(MainMoves, GitJobTest):

    def test_stale_base_is_detected_before_review_and_synced(self):
        # main moves while the dev agent works: the job started from the old main.
        self.steps = [[edit_f("branch version\n", "the change"), self.moves_main(), PR_BODY.format(what="x")],
                      [merge_main(), "abc1234 merged: kept both lines. make validate: ok"],
                      REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "dev", "review"])
        sync_ask = self.calls[1][0]
        for text in ("Sync turn", "- f.txt", "git merge --no-edit origin/main", "NEEDS DECISION:",
                     "Make the loop count right."):
            self.assertIn(text, sync_ask)
        self.assertEqual(job["dev_sessions"], ["s1", "s2"])  # a fresh dev session for the sync turn
        self.assertEqual(job["base_sha"], self.sh(self.origin, "rev-parse", "main"))
        review = self.calls[2][0]
        self.assertIn("the runner merged origin/main into the branch (merge commit", review)
        self.assertIn("Merge check: the branch merges cleanly into origin/main", review)
        # The merge is on the PR branch (a merge commit, not a rebase), and the PR heard about it.
        self.assertEqual(self.sh(self.origin, "rev-list", "--merges", "--count", f"main..{job['branch']}"), "1")
        self.assertTrue(any("merged `main` into this branch" in c for c in self.gh.comments()))
        self.assertIn("Merge, then /deploy.", self.tg.texts()[-1])

    def test_no_sync_when_the_base_moved_without_conflicts(self):
        self.steps = [[edit_f("branch version\n", "the change"), self.moves_main("other\n", "g.txt"),
                       PR_BODY.format(what="x")], REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual(self.roles(), ["dev", "review"])
        self.assertEqual(job["base_sha"], self.sh(self.origin, "rev-parse", "main"))
        self.assertIn("Merge check: the branch merges cleanly", self.calls[1][0])

    def test_reviewer_rules_make_a_conflict_blocking(self):
        self.steps = [[edit_f("branch version\n", "the change"), PR_BODY.format(what="x")], REVIEW_APPROVE]
        self.run_job()
        rules = self.calls[1][1]["RA_INSTRUCTIONS"]
        self.assertIn("conflicts with `origin/main` is a blocker", rules)
        self.assertIn("never approve it", rules)
        self.assertIn("fetched fresh before every round", rules)
        self.assertNotIn("isn't a finding", rules + self.calls[1][0])

    def test_dev_rules_allow_the_merge_only_in_a_sync_turn(self):
        rules = dev_jobs.DEV_RULES_FILE.read_text()
        self.assertIn("Don't push, switch branches, merge, rebase", rules)
        self.assertIn("a sync turn", rules)
        self.assertIn("never a rebase, reset or force-push", rules)

    def test_final_check_syncs_when_main_moves_during_the_last_review(self):
        self.steps = [[edit_f("branch version\n", "the change"), PR_BODY.format(what="x")],
                      [self.moves_main(), REVIEW_APPROVE],
                      [merge_main(), "merged"],
                      REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual(self.roles(), ["dev", "review", "dev", "review"])
        merge_review = self.calls[3][0]
        for text in ("Review of a merge resolution only", "git show --cc", "^1", "^2", "make validate",
                     "Merge check now: the branch merges cleanly"):
            self.assertIn(text, merge_review)
        self.assertEqual(job["status"], "done")
        self.assertIn("Merge, then /deploy.", self.tg.texts()[-1])
        self.assertTrue(any("merge resolution: ✅ Approve" in c for c in self.gh.comments()))

    def test_final_check_that_cant_be_made_clean_needs_attention(self):
        self.steps = [[edit_f("branch version\n", "the change"), PR_BODY.format(what="x")],
                      [self.moves_main(), REVIEW_APPROVE],
                      [half_merge, "done"]]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "needs attention"))
        self.assertEqual(job["conflicts"], ["f.txt"])
        msg = self.tg.texts()[-1]
        self.assertTrue(msg.startswith("⚠️ Job abcdef needs attention"), msg)
        self.assertIn("Conflicts: 1 file: f.txt", msg)
        self.assertIn("Not ready to merge", msg)
        self.assertFalse([m for m in self.tg.texts() if "/deploy" in m])

    def test_merge_review_findings_need_attention(self):
        self.steps = [[edit_f("branch version\n", "the change"), PR_BODY.format(what="x")],
                      [self.moves_main(), REVIEW_APPROVE],
                      [merge_main("main version\n"), "merged"],
                      REVIEW_CHANGES]
        job = self.run_job()
        self.assertEqual(job["verdict"], "needs attention")
        self.assertIn("findings on the merge resolution", self.tg.texts()[-1])
        self.assertIn("off-by-one in loop", self.tg.texts()[-1])

    def test_needs_decision_stops_for_the_owner(self):
        self.steps = [[edit_f("branch version\n", "the change"), self.moves_main(), PR_BODY.format(what="x")],
                      [half_merge, "NEEDS DECISION: keep the branch's f.txt or main's?"]]
        job = self.run_job()
        self.assertEqual(job["verdict"], "needs attention")
        self.assertEqual(self.roles(), ["dev", "dev"])  # no review of a branch that still conflicts
        msg = self.tg.texts()[-1]
        self.assertIn("needs your decision", msg)
        self.assertIn("keep the branch's f.txt or main's?", msg)
        self.assertNotIn("/deploy", msg)
        self.assertEqual(self.sh(self.origin, "rev-list", "--merges", "--count", f"main..{job['branch']}"), "0")


@unittest.skipUnless(shutil.which("git"), "needs git")
class SyncContinueTest(MainMoves, GitJobTest):
    BRANCH = "agent/old-work-xyz123"

    def setUp(self):
        super().setUp()
        self.sh(self.clone, "switch", "--quiet", "-c", self.BRANCH)
        (self.clone / "f.txt").write_text("branch version\n")
        self.sh(self.clone, "commit", "--quiet", "-am", "earlier work")
        self.sh(self.clone, "push", "--quiet", "origin", self.BRANCH)
        self.sh(self.clone, "switch", "--quiet", "main")
        self.sh(self.clone, "branch", "--quiet", "-D", self.BRANCH)
        self.pr = {"number": 49, "state": "open", "html_url": "https://github.com/owner/repo/pull/49",
                   "head": {"ref": self.BRANCH, "repo": {"full_name": "owner/repo"}}, "body": "## Why\nx"}
        FakeGitHub.prs = {49: self.pr}

    def test_continue_on_a_conflicting_branch_syncs_first(self):
        self.move_main()
        self.steps = [[merge_main(), "merged"], REVIEW_APPROVE]
        job = self.run_job(continues={"pr": 49})
        self.assertEqual(self.roles(), ["dev", "review"])
        self.assertIn("Sync turn", self.calls[0][0])
        self.assertIn("The job merges `main` into it first", self.gh.comments()[0])
        self.assertIn("This is a continued PR", self.calls[1][0])
        self.assertIn("merge commit", self.calls[1][0])
        self.assertEqual(job["status"], "done")

    def test_sync_job_merges_and_reviews_only_the_resolution(self):
        self.move_main()
        self.steps = [[merge_main(), "merged"], REVIEW_APPROVE]
        job = self.run_job(continues={"pr": 49, "branch": self.BRANCH}, sync=True, title="Sync #49 with main")
        self.assertEqual(self.roles(), ["dev", "review"])
        self.assertIn("Review of a merge resolution only", self.calls[1][0])
        self.assertNotIn("This is a continued PR", self.calls[1][0])
        self.assertFalse([c for c in self.gh.calls if c[0] == "update_pr_body"])  # the PR keeps its description
        self.assertFalse([c for c in self.gh.comments() if "continues this PR" in c])
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        msg = self.tg.texts()[-1]
        self.assertTrue(msg.startswith("✅ PR #49 synced"), msg)
        self.assertIn("Ready to merge.", msg)

    def test_sync_job_on_a_clean_branch_runs_nothing(self):
        self.move_main("other\n", "g.txt")
        self.steps = []
        job = self.run_job(continues={"pr": 49, "branch": self.BRANCH}, sync=True)
        self.assertEqual(self.calls, [])
        self.assertEqual(job["status"], "done")
        self.assertTrue(self.tg.texts()[-1].startswith("✅ PR #49 merges cleanly"))


if __name__ == "__main__":
    unittest.main()
