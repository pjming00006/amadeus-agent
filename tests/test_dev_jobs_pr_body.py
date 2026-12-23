"""Offline tests for the PR description handling in host/lib/devjobs/dev_jobs.py. No network, no GitHub."""

import unittest

import support  # noqa: F401  (sys.path, no __pycache__ in host/)
from support import FakeGitHub
from devjobs import dev_jobs as dj  # noqa: E402
from devjobs.dev_job_pr import add_followups  # noqa: E402

JOB = {"id": "abc123", "task": "Make the thing do X."}
GOOD = ("## Why\nX was missing.\n\n## What\n- host/lib/x.py: does X\n\n"
        "## Validation\n- `make validate`: passed\n- not run against real AWS\n\n"
        "## Deployment\n`/deploy <merge sha>` after merge; restarts the chat bridge only.")


class FakeRunner:
    """Just what Runner.publish_fix / refresh_pr_body touch."""

    _git = dj.Runner._git
    push_branch = dj.Runner.push_branch
    patch_pr_body = dj.Runner.patch_pr_body
    refresh_pr_body = dj.Runner.refresh_pr_body
    publish_fix = dj.Runner.publish_fix
    report_overrides = dj.Runner.report_overrides

    def __init__(self):
        self.job, self.notes = JOB, []

    def note(self, msg):
        self.notes.append(msg)

    def check_cancel(self):
        pass

    def lease_check(self, stage):  # lib/devjobs/dev_job_leases.py (tests/test_dev_job_leases.py)
        return False


class PrBodyTest(unittest.TestCase):
    def test_sections_detected(self):
        self.assertTrue(dj.has_pr_sections(GOOD))
        self.assertTrue(dj.has_pr_sections(GOOD.replace("## Why", "## why:")))
        self.assertFalse(dj.has_pr_sections(GOOD.replace("## Deployment", "Deployment")))
        self.assertFalse(dj.has_pr_sections("Changed some files."))
        self.assertFalse(dj.has_pr_sections(""))
        # Out of order doesn't count.
        self.assertFalse(dj.has_pr_sections("## What\na\n## Why\nb\n## Validation\nc\n## Deployment\nd"))

    def test_good_reply_used_as_is(self):
        body = dj.pr_body(GOOD, JOB)
        self.assertTrue(body.startswith(GOOD))
        self.assertNotIn("didn't use the PR body format", body)
        self.assertIn("<details><summary>Task (dev job abc123)</summary>\n\nMake the thing do X.\n\n</details>", body)
        self.assertTrue(body.endswith(dj.PR_FOOTER))

    def test_followups_append_and_replace_without_changing_the_pr_body(self):
        body = dj.pr_body(GOOD, JOB)
        finding = {"file": "some/path.py", "line": 7, "issue": "Part one.\nPart two."}
        updated = add_followups(body, [finding])
        self.assertTrue(updated.startswith(body + "\n\n## Follow-ups\n"))
        self.assertTrue(updated.endswith("\n- some/path.py:7: Part one. Part two."))
        self.assertEqual(dj.extract_pr_body(updated), GOOD)
        self.assertEqual(add_followups(updated, [finding]), updated)
        self.assertEqual(add_followups(updated, [finding], keep_existing=True), updated)
        self.assertEqual(add_followups(updated, []), body)

    def test_preamble_dropped(self):
        body = dj.pr_body("Done! Here's the PR body:\n\n" + GOOD, JOB)
        self.assertTrue(body.startswith("## Why"))

    def test_unformatted_reply_wrapped(self):
        body = dj.pr_body("Added X to host/lib/x.py.", JOB)
        self.assertTrue(dj.has_pr_sections(body))
        what = body.index("## What")
        self.assertLess(what, body.index("Added X to host/lib/x.py."))
        self.assertLess(body.index("Added X"), body.index("## Validation"))
        self.assertIn("didn't use the PR body format", body)
        self.assertIn("Task (dev job abc123)", body)
        self.assertTrue(body.endswith(dj.PR_FOOTER))

    def test_extract_from_fix_reply(self):
        reply = ("Fixed finding 1; disagree with 2 because it's intended.\n\n"
                 + GOOD.replace("X was missing.", "X was missing (updated)."))
        body = dj.extract_pr_body(reply)
        self.assertTrue(body.startswith("## Why\nX was missing (updated)."))
        self.assertIsNone(dj.extract_pr_body("Fixed finding 1."))

    def test_fenced_body(self):
        for fence in ("```", "```markdown"):
            body = dj.pr_body(f"Here it is:\n\n{fence}\n{GOOD}\n```\n", JOB)
            self.assertTrue(body.startswith("## Why"))
            self.assertNotIn("```", body)
            self.assertTrue(body.endswith(dj.PR_FOOTER))
        # Balanced fences inside the body (a code sample) are kept.
        sample = GOOD.replace("- host/lib/x.py: does X", "- host/lib/x.py:\n```\nx()\n```")
        self.assertEqual(dj.extract_pr_body(sample), sample)

    def test_refresh_patches_pr(self):
        r, gh = FakeRunner(), FakeGitHub()
        r.refresh_pr_body(gh, 7, "Fixed it.\n\n" + GOOD)
        self.assertEqual(len(gh.bodies()), 1)
        self.assertEqual(gh.bodies()[0][0], 7)
        self.assertTrue(gh.bodies()[0][1].startswith("## Why"))

    def test_refresh_keeps_body_without_format_or_on_error(self):
        r, gh = FakeRunner(), FakeGitHub()
        r.refresh_pr_body(gh, 7, "Fixed it.")
        self.assertEqual(gh.bodies(), [])
        r.refresh_pr_body(FakeGitHub(fail_body=dj.JobError("GitHub PATCH /pulls/7: 500")), 7, GOOD)  # must not raise
        self.assertIn("couldn't update the PR description", r.notes[-1])
        r.refresh_pr_body(None, None, GOOD)  # no GitHub access: nothing to do


    def test_note_on_top_and_body_read_back_from_github(self):
        full = dj.pr_body(GOOD, JOB, note="⚠️ Timed out.")
        self.assertTrue(full.startswith("> ⚠️ Timed out.\n\n## Why"))
        # A body read back from the PR (a continued job) loses the note, task block and footer again.
        self.assertEqual(dj.extract_pr_body(full), GOOD)
        self.assertEqual(dj.pr_body(full, JOB).count(dj.PR_FOOTER), 1)

class FixRoundTest(unittest.TestCase):
    """Runner.publish_fix: push only new commits, update the PR description either way."""

    def run_fix(self, new_head, reply):
        calls, r, gh = [], FakeRunner(), FakeGitHub()

        def fake_git(cwd, *args, check=True):
            calls.append(args)
            return new_head if args[0] == "rev-parse" else ""

        orig, dj.git = dj.git, fake_git
        try:
            r.publish_fix("/wt", "agent/b", "old", gh, 7, reply)
        finally:
            dj.git = orig
        return [c for c in calls if c[0] == "push"], gh.bodies()

    def test_description_only_fix(self):
        pushes, patched = self.run_fix("old", "Fixed the Deployment section.\n\n" + GOOD)
        self.assertEqual(pushes, [])
        self.assertEqual(len(patched), 1)

    def test_code_fix(self):
        pushes, patched = self.run_fix("new", "Fixed it.\n\n" + GOOD)
        self.assertEqual(len(pushes), 1)
        self.assertEqual(len(patched), 1)


if __name__ == "__main__":
    unittest.main()
