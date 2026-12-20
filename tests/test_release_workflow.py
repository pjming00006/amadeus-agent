""".github/workflows/release.yml: pushing an annotated version tag creates its GitHub Release (export/README.md
"Release"). Checks the triggers, the public-only guard, the token's permissions, no secrets and pinned actions,
then runs the step's script against a fake `gh` (no GitHub): title and notes from the tag message, only vX.Y(.Z)
tags, a lightweight or missing tag fails, an existing release (draft too) is left alone.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

import yaml

from support import ROOT

WORKFLOW = ROOT / ".github/workflows/release.yml"
REPO = "example-owner/example-repo"

# Answers `gh api repos/<REPO>/<path> --jq <expr>` from FAKE_GH_STATE ({"api": {path: body or null for 404}}),
# records `gh release create` (args + notes file) in FAKE_GH_LOG. Knows only the --jq expressions the script uses.
FAKE_GH = textwrap.dedent("""\
    import json, os, re, sys
    args = sys.argv[1:]
    state = json.load(open(os.environ["FAKE_GH_STATE"]))
    log = os.environ["FAKE_GH_LOG"]

    def tag_with_message(b):  # the script's git/tags/<sha> expression
        m, s = b["message"], (b.get("verification") or {}).get("signature") or ""
        if s and m.endswith(s):
            m = m[: len(m) - len(s)]
        return b["object"]["type"] + " " + b["object"]["sha"] + "\\n" + m

    if args[:1] == ["api"]:
        path, expr = args[1], args[args.index("--jq") + 1]
        prefix = "repos/" + os.environ["GITHUB_REPOSITORY"] + "/"
        assert path.startswith(prefix), path
        path = path[len(prefix):]
        if path == "releases?per_page=100":
            assert "--paginate" in args
            tag = re.fullmatch(r'\\.\\[\\] \\| select\\(\\.tag_name == "([^"]+)"\\) \\| \\.html_url', expr).group(1)
            print("\\n".join(r["html_url"] for r in state["releases"] if r["tag_name"] == tag))
            sys.exit(0)
        body = state["api"].get(path)
        if body is None:
            print('{"message": "Not Found"}')
            print("gh: Not Found (HTTP 404)", file=sys.stderr)
            sys.exit(1)
        if expr == '.object.type + " " + .object.sha':
            print(body["object"]["type"] + " " + body["object"]["sha"])
        elif expr.startswith('.object.type + " " + .object.sha + "\\\\n" + (.message as $m'):
            print(tag_with_message(body))
        else:
            sys.exit("fake gh: unexpected --jq " + expr)
    elif args[:2] == ["release", "create"]:
        notes = open(args[args.index("--notes-file") + 1]).read()
        with open(log, "a") as f:
            f.write(json.dumps({"args": args, "notes": notes}) + "\\n")
    else:
        sys.exit("fake gh: unexpected call " + repr(args))
""")

TAG_EXPR = "${{ github.event_name == 'workflow_dispatch' && inputs.tag || github.ref_name }}"
NO_GENERATED_NOTES = ("--generate-notes", "--notes-start-tag", "--notes-from-tag")


def load():
    return yaml.safe_load(WORKFLOW.read_text())


def step():
    (job,) = load()["jobs"].values()
    (run_step,) = [s for s in job["steps"] if "run" in s]
    return run_step


class WorkflowShapeTest(unittest.TestCase):
    def test_triggers_are_version_tags_and_a_manual_backfill(self):
        on = load()[True]  # YAML 1.1 reads the `on:` key as True
        self.assertEqual(set(on), {"push", "workflow_dispatch"})
        self.assertEqual(on["push"], {"tags": ["v*"]})
        tag = on["workflow_dispatch"]["inputs"]["tag"]
        self.assertIs(tag["required"], True)
        self.assertEqual(tag["type"], "string")

    def test_the_tag_comes_from_the_input_on_a_manual_run_and_the_ref_on_a_push(self):
        self.assertEqual(step()["env"]["TAG"], TAG_EXPR)
        self.assertEqual(load()["concurrency"]["group"], "release-" + TAG_EXPR)

    def test_runs_only_in_a_public_repo(self):
        jobs = load()["jobs"]
        self.assertTrue(jobs)
        for name, job in jobs.items():
            with self.subTest(job=name):
                self.assertEqual(job["if"], "github.event.repository.private == false")
                self.assertTrue(job.get("timeout-minutes"))

    def test_token_may_only_write_contents(self):
        wf = load()
        self.assertEqual(wf["permissions"], {"contents": "write"})
        for name, job in wf["jobs"].items():
            with self.subTest(job=name):
                self.assertNotIn("permissions", job)

    def test_no_secrets_and_no_hardcoded_repo(self):
        text = WORKFLOW.read_text()
        self.assertNotIn("secrets.", text)
        self.assertNotIn("id-token", text)
        self.assertEqual(step()["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertNotRegex(text, r"--repo\s+(?!\"\$GITHUB_REPOSITORY\")")
        self.assertNotRegex(text, r"repos/(?!\$GITHUB_REPOSITORY)")

    def test_actions_are_pinned_without_persisted_credentials(self):
        text = WORKFLOW.read_text()
        for line in re.findall(r"^\s*-?\s*uses:.*$", text, re.M):
            with self.subTest(uses=line):
                self.assertRegex(line, r"uses:\s*[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d")
        for job in load()["jobs"].values():
            for s in job["steps"]:
                if s.get("uses", "").startswith("actions/checkout@"):
                    self.assertIs(s["with"]["persist-credentials"], False)

    def test_creates_from_the_existing_tag_with_the_tag_message_only(self):
        script = step()["run"]
        self.assertIn("--verify-tag", script)
        self.assertIn("--notes-file", script)
        for flag in NO_GENERATED_NOTES:
            self.assertNotIn(flag, script)


class ReleaseScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(f"#!{sys.executable}\n" + FAKE_GH)
        gh.chmod(0o755)
        (self.tmp / "runner").mkdir()
        self.script = self.tmp / "release.sh"
        self.script.write_text(step()["run"])
        self.log = self.tmp / "gh.log"
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", GITHUB_REPOSITORY=REPO,
                        RUNNER_TEMP=str(self.tmp / "runner"), GH_TOKEN="fake",
                        FAKE_GH_STATE=str(self.tmp / "state.json"), FAKE_GH_LOG=str(self.log))

    def run_script(self, tag, api, releases=()):
        (self.tmp / "state.json").write_text(json.dumps({"api": api, "releases": list(releases)}))
        proc = subprocess.run(["bash", str(self.script)], env=dict(self.env, TAG=tag),
                              capture_output=True, text=True, timeout=30)
        created = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return proc, created

    @staticmethod
    def annotated(tag, message, sha="a" * 40, commit="c" * 40, signature=None):
        body = {"message": message, "object": {"type": "commit", "sha": commit}}
        if signature:
            body["verification"] = {"verified": False, "signature": signature}
        return {f"git/ref/tags/{tag}": {"object": {"type": "tag", "sha": sha}}, f"git/tags/{sha}": body}

    def assert_created(self, proc, created):
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        (call,) = created
        args = call["args"]
        for flag in NO_GENERATED_NOTES:
            self.assertFalse([a for a in args if a == flag or a.startswith(flag + "=")], args)
        return call, args

    def assert_nothing_created(self, proc, created, error):
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(error, proc.stdout)
        self.assertEqual(created, [])

    def test_title_is_the_first_line_and_notes_the_rest(self):
        proc, created = self.run_script("v0.2", self.annotated("v0.2", "v0.2: public mirror\n\n- one\n- two\n"))
        call, args = self.assert_created(proc, created)
        self.assertEqual(args[2], "v0.2")
        self.assertEqual(args[args.index("--title") + 1], "v0.2: public mirror")
        self.assertEqual(args[args.index("--repo") + 1], REPO)
        self.assertIn("--verify-tag", args)
        self.assertEqual(args[args.index("--target") + 1], "c" * 40)  # the tagged commit, not the tag object
        self.assertEqual(call["notes"], "- one\n- two\n")

    def test_a_three_part_version_is_a_version_tag(self):
        proc, created = self.run_script("v1.2.3", self.annotated("v1.2.3", "Patch\n"))
        self.assert_created(proc, created)

    def test_a_one_line_message_is_also_the_notes(self):
        proc, created = self.run_script("v0.1", self.annotated("v0.1", "First public version\n"))
        call, args = self.assert_created(proc, created)
        self.assertEqual(args[args.index("--title") + 1], "First public version")
        self.assertEqual(call["notes"], "First public version\n")

    def test_the_reported_signature_stays_out_of_the_notes(self):
        for kind in ("PGP SIGNATURE", "SIGNED MESSAGE", "SSH SIGNATURE"):
            with self.subTest(kind=kind):
                if self.log.exists():
                    self.log.unlink()
                signature = f"-----BEGIN {kind}-----\nabc\n-----END {kind}-----\n"
                tag = self.annotated("v1.0", "v1.0\n\nNotes\n" + signature, signature=signature)
                call, _ = self.assert_created(*self.run_script("v1.0", tag))
                self.assertEqual(call["notes"], "Notes\n")

    def test_a_signature_example_in_unsigned_notes_is_kept(self):
        notes = "How to verify:\n-----BEGIN PGP SIGNATURE-----\nexample\n-----END PGP SIGNATURE-----\nMore notes\n"
        call, _ = self.assert_created(*self.run_script("v1.1", self.annotated("v1.1", "v1.1\n\n" + notes)))
        self.assertEqual(call["notes"], notes)

    def test_an_existing_release_is_left_alone(self):
        released = [{"tag_name": "v0.10", "html_url": "https://example.com/other"},
                    {"tag_name": "v0.1", "html_url": "https://example.com/r"}]
        proc, created = self.run_script("v0.1", self.annotated("v0.1", "v0.1\n"), released)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("already exists", proc.stdout)
        self.assertIn("https://example.com/r", proc.stdout)
        self.assertNotIn("https://example.com/other", proc.stdout)
        self.assertEqual(created, [])

    def test_an_existing_draft_is_left_alone(self):
        # releases/tags/<tag> (404 here) doesn't see drafts; the release list does
        draft = [{"tag_name": "v0.2", "html_url": "https://example.com/draft", "draft": True}]
        proc, created = self.run_script("v0.2", self.annotated("v0.2", "v0.2\n"), draft)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("https://example.com/draft", proc.stdout)
        self.assertEqual(created, [])

    def test_a_lightweight_tag_fails_clearly(self):
        api = {"git/ref/tags/v0.3": {"object": {"type": "commit", "sha": "b" * 40}}}
        self.assert_nothing_created(*self.run_script("v0.3", api), "::error::Tag v0.3 is a lightweight tag")

    def test_a_missing_tag_fails_clearly(self):
        self.assert_nothing_created(*self.run_script("v9.9", {}), "::error::Tag v9.9 not found")

    def test_an_empty_message_fails(self):
        self.assert_nothing_created(*self.run_script("v0.4", self.annotated("v0.4", "")), "empty message")

    def test_a_tag_of_a_tag_fails(self):
        api = self.annotated("v0.5", "v0.5\n")
        api["git/tags/" + "a" * 40]["object"]["type"] = "tag"
        self.assert_nothing_created(*self.run_script("v0.5", api), "does not point at a commit")

    def test_annotated_tags_that_are_not_versions_get_no_release(self):
        for tag in ("v1.2-rc1", "vpreview", "snapshot", "v1", "v1.2.3.4", "V1.2", "v1/../x"):
            with self.subTest(tag=tag):
                # the tag exists and is annotated: only the name refuses it
                proc, created = self.run_script(tag, self.annotated(tag, "Not a version\n"))
                self.assert_nothing_created(proc, created, "is not a version tag")

    def test_the_script_passes_shellcheck(self):
        shellcheck = ROOT / ".venv/bin/shellcheck"
        if not shellcheck.exists():
            self.skipTest("no .venv shellcheck (make dev-code)")
        proc = subprocess.run([str(shellcheck), "-s", "bash", str(self.script)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout)


if __name__ == "__main__":
    unittest.main()
