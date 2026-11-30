"""Dev jobs that outlive their deadline, and jobs that continue an existing PR (host/lib/dev_jobs.py,
host/bin/agent-dev). Real git against a local bare "origin"; fake GitHub, Telegram and agent turns.

- salvage after a timeout / usage limit: commits since the last push are pushed, uncommitted files are
  never committed (only counted), the PR gets a comment (+ a refreshed description after a fix), the
  Telegram failure says what was saved; a review timeout only comments; a failing salvage never
  replaces the job's own error
- --continue: the existing agent/* branch is checked out (no new branch, no first dev round), its open
  PR is reused (by number or by head branch; never a new PR), review round 1 says it's a continued PR
  with the PR's last comment and any conflict with the default branch; non-agent/* branches, the
  default branch, forks and closed PRs are refused; agent-dev defaults --task to the earlier job's
"""

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import support  # (sys.path, env scrub)

support.stub_boto3()
import dev_jobs  # noqa: E402
from test_accounts import load_script  # noqa: E402
from test_dev_jobs_sessions import PR_BODY, REVIEW_APPROVE, REVIEW_CHANGES  # noqa: E402

TIMEOUT, LIMITED = "timeout", "limited"


class PatAuth:
    def __init__(self, repo, note):
        self.mode = "pat"

    def git_identity(self):
        return None


class FakeGitHub:
    """Records every call; get_pr / open_pr_for / last_comment answer from class attributes."""
    prs = {}  # number -> PR json
    by_head = {}  # branch -> PR json
    comment_text = None
    fail_comments = False

    def __init__(self, auth, repo):
        self.repo, self.calls = repo, []
        FakeGitHub.last = self

    def open_pr(self, head, base, title, body):
        self.calls.append(("open_pr", head))
        return {"number": 7, "html_url": f"https://github.com/{self.repo}/pull/7"}

    def update_pr_body(self, number, body):
        self.calls.append(("update_pr_body", number, body))

    def comment(self, number, body):
        if self.fail_comments and body.startswith("**Dev job"):  # the salvage comment, not the reviews
            raise RuntimeError("GitHub POST /pulls/7/reviews: 502")
        self.calls.append(("comment", number, body))

    def get_pr(self, number):
        return self.prs[number]

    def open_pr_for(self, branch):
        self.calls.append(("open_pr_for", branch))
        return self.by_head.get(branch)

    def last_comment(self, number):
        return self.comment_text

    def comments(self):
        return [c[2] for c in self.calls if c[0] == "comment"]


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def send(self, chat_id, text, **k):
        self.sent.append(text)


class GitJobTest(unittest.TestCase):
    """A clone (~/workspace/r) of a local bare origin with `main`; jobs run through dev_jobs.run_job."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                                           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                                           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
        env.start()
        self.addCleanup(env.stop)
        test = self

        class Runner(dev_jobs.Runner):
            def __init__(self, *a):
                super().__init__(*a)
                test.runner = self

        for name, value in (("WORKSPACE", self.tmp / "workspace"), ("WORKTREES", self.tmp / "worktrees"),
                            ("JOBS_DIR", self.tmp / "jobs"), ("ACTIVE_FILE", self.tmp / "jobs/ACTIVE"),
                            ("CLI_GUARD_DIR", self.tmp / "guard"), ("GitHubAuth", PatAuth),
                            ("GitHub", FakeGitHub), ("github_repo", lambda d: "owner/repo"), ("Runner", Runner)):
            p = mock.patch.object(dev_jobs, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (("prs", {}), ("by_head", {}), ("comment_text", None), ("fail_comments", False)):
            p = mock.patch.object(FakeGitHub, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(dev_jobs.os, "killpg", lambda pid, sig: None)
        p.start()
        self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        self.origin, self.clone = self.tmp / "origin.git", self.tmp / "workspace/r"
        self.sh(self.tmp, "init", "--quiet", "--bare", "-b", "main", str(self.origin))
        self.sh(self.tmp, "clone", "--quiet", str(self.origin), str(self.clone))
        (self.clone / "f.txt").write_text("base\n")
        self.sh(self.clone, "add", "f.txt")
        self.sh(self.clone, "commit", "--quiet", "-m", "base")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")
        self.steps, self.calls, self.tg = [], [], FakeTelegram()

    def sh(self, cwd, *args, check=True):
        return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True).stdout.strip()

    def origin_log(self, ref):
        return self.sh(self.origin, "log", "--format=%s", ref, check=False).splitlines()

    @staticmethod
    def commit(*messages, dirty=0):
        """An agent step: one commit per message (each changes its own file), then `dirty` uncommitted files."""
        def step(cwd):
            for i, msg in enumerate(messages):
                (cwd / f"c{len(list(cwd.glob('c*.txt')))}-{i}.txt").write_text(msg)
                subprocess.run(["git", "add", "-A"], cwd=cwd, check=True)
                subprocess.run(["git", "commit", "--quiet", "-m", msg], cwd=cwd, check=True)
            for i in range(dirty):
                (cwd / f"wip{i}.txt").write_text("half done")
            return cwd
        return step

    def popen(self):
        test = self

        class FakePopen:
            def __init__(self, argv, env=None, **k):
                self.env, self.pid, self.returncode, self.killed = env, 0, 0, False

            def communicate(self, input=None, timeout=None):
                if self.killed:
                    return "", ""
                actions = test.steps[len(test.calls)]
                test.calls.append((input, self.env))
                reply = None
                for action in actions if isinstance(actions, list) else [actions]:
                    if callable(action):
                        action(pathlib.Path(self.env["RA_WORKDIR"]))
                    else:
                        reply = action
                if reply == TIMEOUT:
                    self.killed, test.runner.deadline = True, 0
                    raise subprocess.TimeoutExpired("agent", timeout)
                if reply == LIMITED:
                    return json.dumps({"session_id": "s", "text": "", "error": "usage limit reached",
                                       "limited": True}) + "\n", ""
                return json.dumps({"session_id": f"s{len(test.calls)}", "text": reply, "error": None}) + "\n", ""
        return FakePopen

    def run_job(self, **extra):
        job = {"id": "abcdef", "agent": "claude", "repo": "r", "task": "Make the loop count right.",
               "status": "queued", "created": dev_jobs.now_iso(), "chat_id": 1, **extra}
        fake = self.popen()
        # Only the agent turn is faked (accounts.start_chat); git runs for real.
        with mock.patch.object(dev_jobs.accounts, "start_chat",
                               lambda agent, account, session, extra, root: fake([], env=extra)):
            dev_jobs.run_job(job, self.tg, None)
        self.gh = FakeGitHub.last
        return json.loads((self.tmp / "jobs/abcdef.json").read_text())

    def telegram_failure(self):
        (msg,) = [m for m in self.tg.sent if "failed" in m.splitlines()[0]]
        return msg


@unittest.skipUnless(shutil.which("git"), "needs git")
class SalvageTest(GitJobTest):
    def test_timeout_in_a_fix_round_pushes_its_commits_and_tells_the_pr(self):
        self.steps = [[self.commit("first try"), PR_BODY.format(what="first try")], REVIEW_CHANGES,
                      [self.commit("fix a", "fix b", dirty=2), TIMEOUT]]
        job = self.run_job()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "job took longer than 120 min")
        branch = job["branch"]
        self.assertEqual(self.origin_log(branch)[:3], ["fix b", "fix a", "first try"])
        # Uncommitted work is never committed for the agent: it's not on origin, only counted.
        files = self.sh(self.origin, "ls-tree", "--name-only", branch).split()
        self.assertFalse([f for f in files if f.startswith("wip")])
        (comment,) = [c for c in self.gh.comments() if "Dev job" in c]
        for text in ("Timed out during fix round 1 after review round 1", f"Pushed 2 commit(s) to {branch}.",
                     "2 uncommitted file(s) discarded.", "agent-dev start --repo r --continue 7",
                     "Last review findings (round 1)", "off-by-one in loop"):
            self.assertIn(text, comment)
        (_, number, body), = [c for c in self.gh.calls if c[0] == "update_pr_body"]
        self.assertEqual(number, 7)
        self.assertTrue(body.startswith("> ⚠️ Dev job abcdef timed out during fix round 1: 2 commit(s)"))
        self.assertIn("- first try", body)
        msg = self.telegram_failure()
        for text in ("Reason: job took longer than 120 min", "Salvaged: Pushed 2 commit(s)",
                     "Comment posted on the PR.", "Link: https://github.com/owner/repo/pull/7", "--continue 7"):
            self.assertIn(text, msg)
        # Everything is on origin, so cleanup drops the local branch.
        self.assertNotIn(branch, self.sh(self.clone, "branch", "--format=%(refname:short)").split())

    def test_timeout_with_nothing_new_says_so(self):
        self.steps = [[self.commit("first try"), PR_BODY.format(what="x")], REVIEW_CHANGES, [TIMEOUT]]
        self.run_job()
        (comment,) = [c for c in self.gh.comments() if "Dev job" in c]
        self.assertIn("Nothing new to push.", comment)
        self.assertNotIn("uncommitted", comment)
        self.assertFalse([c for c in self.gh.calls if c[0] == "update_pr_body"])

    def test_timeout_in_a_review_only_comments(self):
        self.steps = [[self.commit("first try"), PR_BODY.format(what="x")], REVIEW_CHANGES,
                      [self.commit("fix a"), PR_BODY.format(what="fixed")], TIMEOUT]
        job = self.run_job()
        comment = self.gh.comments()[-1]
        self.assertIn("Timed out during review round 2", comment)
        self.assertIn("Last review findings (round 1)", comment)
        self.assertNotIn("Pushed", comment)
        self.assertEqual(len([c for c in self.gh.calls if c[0] == "update_pr_body"]), 1)  # the fix round's own
        self.assertEqual(self.origin_log(job["branch"])[0], "fix a")

    def test_timeout_in_the_first_dev_round_pushes_the_branch_without_a_pr(self):
        self.steps = [[self.commit("half the task"), TIMEOUT]]
        job = self.run_job()
        self.assertEqual(self.origin_log(job["branch"]), ["half the task", "base"])
        self.assertFalse([c for c in self.gh.calls if c[0] in ("open_pr", "comment")])
        self.assertEqual(job["compare_url"], f"https://github.com/owner/repo/compare/main...{job['branch']}")
        msg = self.telegram_failure()
        self.assertIn("Salvaged: Pushed 1 commit(s)", msg)
        self.assertIn(f"--continue {job['branch']}", msg)

    def test_usage_limit_mid_fix_is_salvaged_too(self):
        self.steps = [[self.commit("first try"), PR_BODY.format(what="x")], REVIEW_CHANGES,
                      [self.commit("fix a"), LIMITED]]
        job = self.run_job()
        self.assertIn("usage limit", job["error"])
        self.assertEqual(self.origin_log(job["branch"])[0], "fix a")
        (comment,) = [c for c in self.gh.comments() if "Dev job" in c]
        self.assertIn("Stopped at the usage limit during fix round 1", comment)

    def test_salvage_failures_never_mask_the_error(self):
        FakeGitHub.fail_comments = True
        self.steps = [[self.commit("first try"), PR_BODY.format(what="x")], REVIEW_CHANGES,
                      [self.commit("fix a"), TIMEOUT]]
        with mock.patch.object(dev_jobs.Runner, "push_unpushed", side_effect=dev_jobs.JobError("push refused")):
            job = self.run_job()
        self.assertEqual((job["status"], job["error"]), ("failed", "job took longer than 120 min"))
        msg = self.telegram_failure()
        self.assertIn("Reason: job took longer than 120 min", msg)
        self.assertIn("Couldn't push", msg)
        # The unpushed fix stays in the clone's local branch.
        self.assertIn(job["branch"], self.sh(self.clone, "branch", "--format=%(refname:short)").split())
        log = (self.tmp / "jobs/abcdef.log").read_text()
        self.assertIn("salvage push failed: push refused", log)
        self.assertIn("couldn't comment on the PR", log)

    def test_a_crashing_salvage_never_masks_the_error(self):
        self.steps = [[self.commit("first try"), TIMEOUT]]
        with mock.patch.object(dev_jobs.Runner, "salvage", side_effect=RuntimeError("boom")):
            job = self.run_job()
        self.assertEqual(job["error"], "job took longer than 120 min")
        self.assertIn("Reason: job took longer than 120 min", self.telegram_failure())
        self.assertIn("salvage failed: boom", (self.tmp / "jobs/abcdef.log").read_text())

    def test_other_failures_are_not_salvaged(self):
        self.steps = [["I found nothing to change."]]
        job = self.run_job()
        self.assertIn("made no commits", job["error"])
        self.assertNotIn("Salvaged", self.telegram_failure())


@unittest.skipUnless(shutil.which("git"), "needs git")
class ContinueTest(GitJobTest):
    BRANCH = "agent/old-work-xyz123"

    def setUp(self):
        super().setUp()
        self.sh(self.clone, "switch", "--quiet", "-c", self.BRANCH)
        (self.clone / "g.txt").write_text("earlier job\n")
        self.sh(self.clone, "add", "g.txt")
        self.sh(self.clone, "commit", "--quiet", "-m", "earlier work")
        self.sh(self.clone, "push", "--quiet", "origin", self.BRANCH)
        self.sh(self.clone, "switch", "--quiet", "main")
        self.sh(self.clone, "branch", "--quiet", "-D", self.BRANCH)
        old = {"id": "xyz123", "task": "Old task."}
        self.pr = {"number": 49, "state": "open", "html_url": "https://github.com/owner/repo/pull/49",
                   "head": {"ref": self.BRANCH, "repo": {"full_name": "owner/repo"}},
                   "body": dev_jobs.pr_body(PR_BODY.format(what="earlier work"), old)}
        FakeGitHub.prs = {49: self.pr}
        FakeGitHub.comment_text = "**Reviewer agent, round 2/3: 🔁 Changes requested**\n\n1. [major] g.txt: wrong"

    def test_continue_a_pr_reuses_it_and_starts_with_a_review(self):
        self.steps = [REVIEW_APPROVE]
        job = self.run_job(continues={"pr": 49})
        self.assertEqual(job["status"], "done")
        self.assertEqual((job["branch"], job["pr_number"], job["pr_url"]), (self.BRANCH, 49, self.pr["html_url"]))
        self.assertEqual(job["continues"], {"pr": 49, "branch": self.BRANCH})
        self.assertFalse([c for c in self.gh.calls if c[0] == "open_pr"])
        (ask, env), = self.calls  # no dev round: the first turn is the reviewer's
        self.assertEqual(env["RA_READONLY"], "1")
        for text in ("This is a continued PR: branch `agent/old-work-xyz123` (PR #49)",
                     "Last comment on the PR:\n**Reviewer agent, round 2/3", "g.txt: wrong",
                     "Current PR description:\n## Why", "- earlier work", "Make the loop count right."):
            self.assertIn(text, ask)
        self.assertNotIn("Opened by the remote-agent", ask)  # the old footer isn't part of the description
        self.assertNotIn("conflicts", ask)
        comments = self.gh.comments()
        self.assertIn("Dev job abcdef continues this PR", comments[0])
        self.assertIn("round 1/3: ✅ Approve", comments[1])
        self.assertIn("Continues: #49", self.tg.sent[0])
        self.assertIn("· continues #49", dev_jobs.describe(job))
        self.assertIn("continues #49", dev_jobs.jobs_summary())

    def test_fix_rounds_push_to_the_continued_branch(self):
        self.steps = [REVIEW_CHANGES, [self.commit("fix it"), "Fixed.\n\n" + PR_BODY.format(what="fixed")],
                      REVIEW_APPROVE]
        job = self.run_job(continues={"pr": 49})
        self.assertEqual(job["status"], "done")
        self.assertEqual(self.origin_log(self.BRANCH)[:2], ["fix it", "earlier work"])
        (_, number, body), = [c for c in self.gh.calls if c[0] == "update_pr_body"]
        self.assertEqual(number, 49)
        self.assertEqual(body.count("Opened by the remote-agent"), 1)
        self.assertEqual(self.sh(self.origin, "branch", "--format=%(refname:short)").split(), [self.BRANCH, "main"])

    def test_continue_a_branch_finds_its_open_pr(self):
        FakeGitHub.by_head = {self.BRANCH: self.pr}
        self.steps = [REVIEW_APPROVE]
        job = self.run_job(continues={"branch": self.BRANCH})
        self.assertEqual(job["continues"], {"branch": self.BRANCH, "pr": 49})
        self.assertIn(("open_pr_for", self.BRANCH), self.gh.calls)
        self.assertFalse([c for c in self.gh.calls if c[0] == "open_pr"])

    def test_continue_a_branch_without_a_pr_sends_a_compare_link(self):
        self.steps = [REVIEW_APPROVE]
        job = self.run_job(continues={"branch": self.BRANCH})
        self.assertNotIn("pr_url", job)
        self.assertEqual(job["compare_url"], f"https://github.com/owner/repo/compare/main...{self.BRANCH}")
        self.assertEqual(self.gh.calls, [("open_pr_for", self.BRANCH)])  # no PR opened, no comments
        self.assertIn("There's no PR description yet.", self.calls[0][0])

    def test_conflicts_with_the_default_branch_are_reported_not_fatal(self):
        self.sh(self.clone, "switch", "--quiet", "-c", "tmp", f"origin/{self.BRANCH}")
        (self.clone / "f.txt").write_text("branch version\n")
        self.sh(self.clone, "commit", "--quiet", "-am", "edit f on the branch")
        self.sh(self.clone, "push", "--quiet", "origin", f"tmp:{self.BRANCH}")
        self.sh(self.clone, "switch", "--quiet", "main")
        (self.clone / "f.txt").write_text("main version\n")
        self.sh(self.clone, "commit", "--quiet", "-am", "edit f on main")
        self.sh(self.clone, "push", "--quiet", "origin", "main")
        self.steps = [REVIEW_APPROVE]
        job = self.run_job(continues={"pr": 49})
        self.assertEqual(job["status"], "done")
        self.assertIn("The branch conflicts with origin/main in: f.txt", self.calls[0][0])
        self.assertIn("conflicts with `main` in: `f.txt`", self.gh.comments()[0])

    def test_a_local_branch_ahead_of_origin_is_kept_and_pushed(self):
        self.sh(self.clone, "branch", self.BRANCH, f"origin/{self.BRANCH}")
        wt = self.tmp / "side"
        self.sh(self.clone, "worktree", "add", "--quiet", str(wt), self.BRANCH)
        self.sh(wt, "commit", "--quiet", "--allow-empty", "-m", "never pushed")
        self.sh(self.clone, "worktree", "remove", str(wt))
        self.steps = [REVIEW_APPROVE]
        self.run_job(continues={"pr": 49})
        self.assertEqual(self.origin_log(self.BRANCH)[0], "never pushed")

    def refused(self, cont, error):
        self.steps = []
        job = self.run_job(continues=cont)
        self.assertEqual(job["status"], "failed")
        self.assertIn(error, job["error"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.origin_log("main")[0], "base")

    def test_refuses_the_default_branch_and_other_prefixes(self):
        self.pr["head"]["ref"] = "main"
        self.refused({"pr": 49}, "'main' isn't a job branch")
        self.pr["head"]["ref"] = "feature/x"
        self.refused({"pr": 49}, "'feature/x' isn't a job branch")

    def test_refuses_forks_and_closed_prs(self):
        self.pr["head"]["repo"] = {"full_name": "someone/repo"}
        self.refused({"pr": 49}, "comes from another repo")
        self.pr["head"]["repo"] = {"full_name": "owner/repo"}
        self.pr["state"] = "closed"
        self.refused({"pr": 49}, "PR #49 is closed")

    def test_refuses_a_branch_that_is_not_on_origin(self):
        self.refused({"branch": "agent/nope-abc123"}, "isn't on origin")


class ContinueCliTest(unittest.TestCase):
    """agent-dev start --continue: ref parsing, refusal, --task / --title defaults from the earlier job."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        for name, value in (("JOBS_DIR", self.tmp / "jobs"), ("WORKSPACE", self.tmp / "workspace")):
            p = mock.patch.object(dev_jobs, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        (self.tmp / "workspace/r/.git").mkdir(parents=True)
        self.agent_dev = load_script("agent-dev")
        p = mock.patch.object(self.agent_dev.accounts, "logged_in", lambda agent, account, root=None: True)
        p.start()
        self.addCleanup(p.stop)
        dev_jobs.save_job({"id": "old123", "repo": "r", "task": "The original task.", "title": "Original title",
                           "branch": "agent/original-old123", "pr_number": 49, "status": "failed",
                           "created": "2026-11-29T10:00:00Z"})

    def start(self, *extra):
        argv = ["agent-dev", "start", "--repo", "r", "--agent", "claude", *extra]
        before = {j["id"] for j in dev_jobs.list_jobs()}
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print") as out:
            self.agent_dev.main()
        (job,) = [j for j in dev_jobs.list_jobs() if j["id"] not in before]
        return job, out.call_args[0][0]

    def fails(self, *extra):
        with self.assertRaises(SystemExit) as cm:
            self.start(*extra)
        return str(cm.exception.code)

    def test_pr_number_takes_the_earlier_jobs_task_and_branch(self):
        job, out = self.start("--continue", "#49")
        self.assertEqual(job["continues"], {"pr": 49, "branch": "agent/original-old123"})
        self.assertEqual((job["task"], job["title"]), ("The original task.", "Original title"))
        self.assertIn("continuing #49", out)
        self.assertIn("continues #49", dev_jobs.describe(job))

    def test_branch_and_explicit_task(self):
        job, _ = self.start("--continue", "agent/original-old123", "--task", "Finish the fix round.")
        self.assertEqual(job["continues"], {"branch": "agent/original-old123"})
        self.assertEqual(job["task"], "Finish the fix round.")

    def test_task_required_without_an_earlier_job(self):
        self.assertIn("pass --task", self.fails("--continue", "50"))
        self.assertIn("pass --task", self.fails("--continue", "agent/other-abc123"))
        job, _ = self.start("--continue", "50", "--task", "Do it.")
        self.assertEqual(job["continues"], {"pr": 50})

    def test_refuses_non_agent_branches(self):
        for ref in ("main", "feature/x", "agent/../main", "agent/x y"):
            self.assertIn("isn't a job branch", self.fails("--continue", ref))
        self.assertEqual(len(dev_jobs.list_jobs()), 1)

    def test_new_jobs_still_need_a_task(self):
        self.assertIn("--task is required", self.fails())
        job, _ = self.start("--task", "New thing.")
        self.assertNotIn("continues", job)


if __name__ == "__main__":
    unittest.main()
