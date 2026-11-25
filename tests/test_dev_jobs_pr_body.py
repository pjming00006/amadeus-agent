"""Offline tests for the PR description handling in host/lib/dev_jobs.py. No network, no GitHub."""

import pathlib
import sys
import unittest

# No __pycache__ inside host/: Terraform zips that directory for the host.
sys.dont_write_bytecode = True
LIB = pathlib.Path(__file__).resolve().parent.parent / "host/lib"
sys.path.insert(0, str(LIB))
import dev_jobs as dj  # noqa: E402

JOB = {"id": "abc123", "task": "Make the thing do X."}
GOOD = ("## Why\nX was missing.\n\n## What\n- host/lib/x.py: does X\n\n"
        "## Validation\n- `make validate`: passed\n- not run against real AWS\n\n"
        "## Deployment\n`/deploy <merge sha>` after merge; restarts the chat bridge only.")


class FakeGitHub:
    def __init__(self, fail=False):
        self.patched, self.fail = [], fail

    def update_pr_body(self, number, body):
        if self.fail:
            raise dj.JobError("GitHub PATCH /pulls/7: 500")
        self.patched.append((number, body))


class FakeRunner:
    """Just what Runner.refresh_pr_body touches."""
    refresh_pr_body = dj.Runner.refresh_pr_body

    def __init__(self):
        self.job, self.notes = JOB, []

    def note(self, msg):
        self.notes.append(msg)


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

    def test_refresh_patches_pr(self):
        r, gh = FakeRunner(), FakeGitHub()
        r.refresh_pr_body(gh, 7, "Fixed it.\n\n" + GOOD)
        self.assertEqual(len(gh.patched), 1)
        self.assertEqual(gh.patched[0][0], 7)
        self.assertTrue(gh.patched[0][1].startswith("## Why"))

    def test_refresh_keeps_body_without_format_or_on_error(self):
        r, gh = FakeRunner(), FakeGitHub()
        r.refresh_pr_body(gh, 7, "Fixed it.")
        self.assertEqual(gh.patched, [])
        r.refresh_pr_body(FakeGitHub(fail=True), 7, GOOD)  # must not raise
        self.assertIn("couldn't update the PR description", r.notes[-1])
        r.refresh_pr_body(None, None, GOOD)  # no GitHub access: nothing to do


if __name__ == "__main__":
    unittest.main()
