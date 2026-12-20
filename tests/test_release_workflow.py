""".github/workflows/release.yml: pushing an annotated version tag creates its GitHub Release (export/README.md
"Release"). Checks the triggers, the public-only guard, the token's permissions, no secrets and pinned actions,
then runs the step's script against a fake `gh` (no GitHub): title and notes from the tag message, a lightweight
or missing tag fails, an existing release is left alone.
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
    import json, os, sys
    args = sys.argv[1:]
    state = json.load(open(os.environ["FAKE_GH_STATE"]))
    log = os.environ["FAKE_GH_LOG"]
    if args[:1] == ["api"]:
        path, expr = args[1], args[args.index("--jq") + 1]
        prefix = "repos/" + os.environ["GITHUB_REPOSITORY"] + "/"
        assert path.startswith(prefix), path
        body = state["api"].get(path[len(prefix):])
        if body is None:
            print('{"message": "Not Found"}')
            print("gh: Not Found (HTTP 404)", file=sys.stderr)
            sys.exit(1)
        jq = {
            ".html_url": lambda b: b["html_url"],
            '.object.type + " " + .object.sha': lambda b: b["object"]["type"] + " " + b["object"]["sha"],
            ".message": lambda b: b["message"],
        }
        print(jq[expr](body))
    elif args[:2] == ["release", "create"]:
        notes = open(args[args.index("--notes-file") + 1]).read()
        with open(log, "a") as f:
            f.write(json.dumps({"args": args, "notes": notes}) + "\\n")
    else:
        sys.exit("fake gh: unexpected call " + repr(args))
""")


def load():
    return yaml.safe_load(WORKFLOW.read_text())


def step_script():
    (job,) = load()["jobs"].values()
    (step,) = [s for s in job["steps"] if "run" in s]
    return step["run"]


class WorkflowShapeTest(unittest.TestCase):
    def test_triggers_are_version_tags_and_a_manual_backfill(self):
        on = load()[True]  # YAML 1.1 reads the `on:` key as True
        self.assertEqual(set(on), {"push", "workflow_dispatch"})
        self.assertEqual(on["push"], {"tags": ["v*"]})
        tag = on["workflow_dispatch"]["inputs"]["tag"]
        self.assertIs(tag["required"], True)
        self.assertEqual(tag["type"], "string")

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
        self.assertIn("GH_TOKEN: ${{ github.token }}", text)
        self.assertNotRegex(text, r"--repo\s+(?!\"\$GITHUB_REPOSITORY\")")
        self.assertNotRegex(text, r"repos/(?!\$GITHUB_REPOSITORY)")

    def test_actions_are_pinned_without_persisted_credentials(self):
        text = WORKFLOW.read_text()
        for line in re.findall(r"^\s*-?\s*uses:.*$", text, re.M):
            with self.subTest(uses=line):
                self.assertRegex(line, r"uses:\s*[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d")
        for job in load()["jobs"].values():
            for step in job["steps"]:
                if step.get("uses", "").startswith("actions/checkout@"):
                    self.assertIs(step["with"]["persist-credentials"], False)

    def test_creates_from_the_existing_tag_only(self):
        script = step_script()
        self.assertIn("--verify-tag", script)  # never creates the tag
        self.assertIn("--notes-file", script)  # never generated notes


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
        self.script.write_text(step_script())
        self.log = self.tmp / "gh.log"
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", GITHUB_REPOSITORY=REPO,
                        RUNNER_TEMP=str(self.tmp / "runner"), GH_TOKEN="fake",
                        FAKE_GH_STATE=str(self.tmp / "state.json"), FAKE_GH_LOG=str(self.log))

    def run_script(self, tag, api):
        (self.tmp / "state.json").write_text(json.dumps({"api": api}))
        proc = subprocess.run(["bash", str(self.script)], env=dict(self.env, TAG=tag),
                              capture_output=True, text=True, timeout=30)
        created = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return proc, created

    @staticmethod
    def annotated(tag, message, sha="a" * 40):
        return {f"git/ref/tags/{tag}": {"object": {"type": "tag", "sha": sha}},
                f"git/tags/{sha}": {"message": message}}

    def test_title_is_the_first_line_and_notes_the_rest(self):
        proc, created = self.run_script("v0.2", self.annotated("v0.2", "v0.2: public mirror\n\n- one\n- two\n"))
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        (call,) = created
        args = call["args"]
        self.assertEqual(args[2], "v0.2")
        self.assertEqual(args[args.index("--title") + 1], "v0.2: public mirror")
        self.assertEqual(args[args.index("--repo") + 1], REPO)
        self.assertIn("--verify-tag", args)
        self.assertEqual(call["notes"], "- one\n- two\n")

    def test_a_one_line_message_is_also_the_notes(self):
        proc, created = self.run_script("v0.1", self.annotated("v0.1", "First public version\n"))
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        (call,) = created
        self.assertEqual(call["args"][call["args"].index("--title") + 1], "First public version")
        self.assertEqual(call["notes"], "First public version\n")

    def test_a_signature_block_stays_out_of_the_notes(self):
        message = "v1.0\n\nNotes\n-----BEGIN PGP SIGNATURE-----\nabc\n-----END PGP SIGNATURE-----\n"
        proc, created = self.run_script("v1.0", self.annotated("v1.0", message))
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(created[0]["notes"], "Notes\n")

    def test_an_existing_release_is_left_alone(self):
        api = dict(self.annotated("v0.1", "v0.1\n"), **{"releases/tags/v0.1": {"html_url": "https://example.com/r"}})
        proc, created = self.run_script("v0.1", api)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("already exists", proc.stdout)
        self.assertEqual(created, [])

    def test_a_lightweight_tag_fails_clearly(self):
        api = {"git/ref/tags/v0.3": {"object": {"type": "commit", "sha": "b" * 40}}}
        proc, created = self.run_script("v0.3", api)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("::error::Tag v0.3 is a lightweight tag", proc.stdout)
        self.assertEqual(created, [])

    def test_a_missing_tag_fails_clearly(self):
        proc, created = self.run_script("v9.9", {})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("::error::Tag v9.9 not found", proc.stdout)
        self.assertEqual(created, [])

    def test_an_empty_message_fails(self):
        proc, created = self.run_script("v0.4", self.annotated("v0.4", ""))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("empty message", proc.stdout)
        self.assertEqual(created, [])

    def test_a_tag_name_outside_the_safe_characters_is_refused(self):
        proc, created = self.run_script("v1/../x", {})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not a valid version tag name", proc.stdout)
        self.assertEqual(created, [])

    def test_the_script_passes_shellcheck(self):
        shellcheck = ROOT / ".venv/bin/shellcheck"
        if not shellcheck.exists():
            self.skipTest("no .venv shellcheck (make dev-code)")
        proc = subprocess.run([str(shellcheck), "-s", "bash", str(self.script)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout)


if __name__ == "__main__":
    unittest.main()
