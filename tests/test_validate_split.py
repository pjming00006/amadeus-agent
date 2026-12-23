"""Check the two halves of validation and their nightly Actions filters.
Offline with make -n, workflow YAML, a temporary Git repo and a fake gh.
"""

import json
import os
import pathlib
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

from support import ROOT

STEP = re.compile(r'validate-step\.sh "([^"]+)" (.*)')
TF = ".venv/bin/terraform"
TERRAFORM_STEPS = [
    ("Terraform format", f"{TF} fmt -check -recursive terraform"),
    ("Terraform root modules", "bash -ec 'for dir in terraform/bootstrap terraform/envs/*/; do "
     f'{TF} -chdir="$dir" init -backend=false -input=false; {TF} -chdir="$dir" validate; done\''),
    ("Terraform plan tests", f"{TF} -chdir=terraform/envs/prod test -no-color"),
]
# Each code step's command up to its file list.
CODE_STEPS = [
    ("ShellCheck", ".venv/bin/shellcheck -x "),
    ("Python syntax", "env PYTHONPYCACHEPREFIX=.build/pycache .venv/bin/python -m py_compile "),
    ("Ruff", "env RUFF_CACHE_DIR=.build/ruff-cache .venv/bin/ruff check --quiet --select F,E9 . "),
    ("unittest", "env PYTHONPYCACHEPREFIX=.build/pycache .venv/bin/python -m scripts.test_runner"),
]


@unittest.skipUnless(shutil.which("make"), "needs make")
class ValidateTargetsTest(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)

    def dry_run(self, target):
        env = {k: v for k, v in os.environ.items() if k not in ("V", "MAKEFLAGS", "MAKELEVEL")}
        env["HOME"] = str(self.home)  # the Makefile creates its Terraform provider cache under HOME
        out = subprocess.run(["make", "-n", "--no-print-directory", target], cwd=ROOT, env=env,
                             capture_output=True, text=True, check=True, timeout=120)
        return out.stdout.replace(os.path.realpath(ROOT) + "/", "").splitlines()

    @staticmethod
    def steps(lines):
        return [m.groups() for line in lines if (m := STEP.search(line))]

    def test_validate_runs_both_halves_terraform_first(self):
        terraform, code = self.dry_run("validate-terraform"), self.dry_run("validate-code")
        self.assertEqual(self.steps(terraform), TERRAFORM_STEPS)
        got = self.steps(code)
        self.assertEqual([name for name, _ in got], [name for name, _ in CODE_STEPS])
        for (name, command), (_, want) in zip(got, CODE_STEPS):
            with self.subTest(step=name):
                self.assertTrue(command.startswith(want), command[:200])
        self.assertIn("scripts/dev-setup.sh", got[0][1].split())  # ShellCheck gets the lint files
        self.assertEqual(self.dry_run("validate"), terraform + code)

    def test_the_code_half_runs_no_terraform(self):
        code = "\n".join(self.dry_run("validate-code"))
        self.assertNotIn(".venv/bin/terraform", code)
        self.assertIn("not a shell or python script", code)  # the unlinted-file check stays in this half

    def test_the_job_runner_still_finds_a_literal_validate_rule(self):
        self.assertRegex((ROOT / "Makefile").read_text(), re.compile(r"^validate:", re.M))


class WorkflowsTest(unittest.TestCase):
    @staticmethod
    def load(name):
        return yaml.safe_load((ROOT / ".github/workflows" / name).read_text())

    @staticmethod
    def runs(workflow):
        return [s["run"] for job in workflow["jobs"].values() for s in job["steps"] if "run" in s]

    def test_nightly_only_checks_for_changes_before_setup_and_manual_always_runs(self):
        for name, minute in (("validate", 7), ("terraform", 14)):
            with self.subTest(name=name):
                wf = self.load(name + ".yml")
                # YAML 1.1 reads the `on:` key as True.
                self.assertEqual(wf[True], {"schedule": [{"cron": f"{minute} 10 * * *"}], "workflow_dispatch": None})
                self.assertEqual(wf["permissions"], {"actions": "read", "contents": "read"})
                self.assertEqual(list(wf["jobs"]), [name])
                job = wf["jobs"][name]
                self.assertNotIn("if", job)
                self.assertTrue(job["timeout-minutes"])
                checkout, changes, *checks = job["steps"]
                self.assertNotIn("if", checkout)
                self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
                self.assertEqual(checkout["with"], {"persist-credentials": False, "fetch-depth": 0})
                self.assertEqual(changes["id"], "changes")
                self.assertEqual(changes["if"], "github.event_name == 'schedule'")
                self.assertEqual(changes["env"], {"GH_TOKEN": "${{ github.token }}"})
                self.assertEqual(changes["run"], f"python3 -I scripts/ci-changes.py {name}")
                run_checks = "steps.changes.outputs.skip != 'true'"
                for step in checks:
                    expected = run_checks
                    if step.get("run") == "make dev-code":
                        expected += " && steps.dev-tools.outputs.cache-hit != 'true'"
                    elif step.get("uses", "").startswith("actions/upload-artifact@"):
                        expected = "${{ !cancelled() && steps.changes.outputs.skip != 'true' }}"
                    self.assertEqual(step.get("if"), expected, step["name"])

    def test_validate_yml_runs_the_code_half_without_terraform(self):
        wf = self.load("validate.yml")
        runs = self.runs(wf)
        self.assertIn("make dev-code", runs)
        self.assertIn("make validate-code", runs)
        for run in runs:
            with self.subTest(run=run):
                self.assertNotIn("terraform", run.lower())
                self.assertNotRegex(run, r"\bmake (dev|validate)\s*$")
        # ra-github validate-result reads the job by its name and the attempt's test artifact
        self.assertEqual(list(wf["jobs"]), ["validate"])
        self.assertEqual(wf["jobs"]["validate"].get("name", "validate"), "validate")
        upload = next(s for s in wf["jobs"]["validate"]["steps"]
                      if s.get("uses", "").startswith("actions/upload-artifact@"))
        self.assertEqual(upload["with"]["name"], "ra-test-results-${{ github.run_attempt }}")
        self.assertEqual(upload["with"]["path"], ".build/test-results.json")
        self.assertIs(upload["with"]["include-hidden-files"], True)  # .build/ is a hidden directory
        cache = next(s for s in wf["jobs"]["validate"]["steps"] if s.get("uses", "").startswith("actions/cache@"))
        self.assertEqual(cache["id"], "dev-tools")
        self.assertTrue(cache["with"]["key"].startswith("dev-code-"), cache["with"]["key"])

    def test_terraform_yml_runs_the_terraform_half_read_only(self):
        wf = self.load("terraform.yml")
        self.assertEqual(self.runs(wf)[1:], ["make dev", "make validate-terraform"])

    def test_path_filters(self):
        relevant = runpy.run_path(str(ROOT / "scripts/ci-changes.py"))["relevant"]
        for path in ("docs/image.png", "README.md", "a/b/file.markdown", "file.rst"):
            self.assertFalse(relevant("validate", path))
        for path in ("host/main.py", "other/docs/image.png", "sub/Makefile", "terraform.txt"):
            self.assertTrue(relevant("validate", path))
            self.assertFalse(relevant("terraform", path))
        for path in ("terraform/a/b.tf", "terraform/README.md", ".terraform-version", "Makefile",
                     "scripts/dev-setup.sh", "scripts/validate-step.sh", ".github/workflows/terraform.yml"):
            self.assertTrue(relevant("terraform", path))


@unittest.skipUnless(shutil.which("git"), "needs git")
class NightlyChangesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.env = dict(os.environ, HOME=tmp.name, PATH=tmp.name + os.pathsep + os.environ["PATH"],
                        GITHUB_REPOSITORY="owner/repo", GITHUB_OUTPUT=str(self.root / "output"))
        gh = self.root / "gh"
        gh.write_text("""#!/bin/sh
case "$*" in
    "api $ENDPOINT?branch=main&status=success&event=schedule&per_page=1") echo "$NIGHTLY" ;;
    "api $ENDPOINT?branch=main&status=success&event=workflow_dispatch&per_page=1") echo "$MANUAL" ;;
    *) exit 1 ;;
esac
""")
        gh.chmod(0o755)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.org")
        self.base = self.commit("README.md")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, env=self.env, text=True).strip()

    def commit(self, path):
        (self.root / path).write_text("test")
        self.git("add", "-A", "--", path)
        self.git("commit", "-qm", "test")
        return self.git("rev-parse", "HEAD")

    def skips(self, workflow, nightly=None, manual=None):
        def response(run):
            return json.dumps({"workflow_runs": [{"run_number": run[0], "head_sha": run[1]}] if run else []})

        output = self.root / "output"
        output.write_text("")
        env = dict(self.env, NIGHTLY=response(nightly), MANUAL=response(manual), GITHUB_SHA=self.git("rev-parse", "HEAD"),
                   ENDPOINT=f"repos/owner/repo/actions/workflows/{workflow}.yml/runs")
        subprocess.run([sys.executable, "-I", ROOT / "scripts/ci-changes.py", workflow], cwd=self.root,
                       env=env, check=True, capture_output=True, timeout=10)
        return output.read_text() == "skip=true\n"

    def test_first_run_same_head_and_latest_success_across_both_events(self):
        self.assertFalse(self.skips("validate"))
        self.assertTrue(self.skips("validate", nightly=(1, self.base)))
        code = self.commit("code.py")
        self.commit("guide.rst")
        self.assertFalse(self.skips("validate", nightly=(1, self.base)))
        self.assertTrue(self.skips("validate", nightly=(1, self.base), manual=(2, code)))
        self.assertTrue(self.skips("validate", nightly=(2, code), manual=(1, self.base)))
        self.assertTrue(self.skips("terraform", manual=(1, self.base)))
        self.assertFalse(self.skips("terraform", nightly=(1, "f" * 40)))  # missing base

    def test_move_out_of_a_watched_path_counts_as_a_deletion(self):
        base = self.commit("Makefile")
        self.git("mv", "Makefile", "guide.md")
        self.git("commit", "-qm", "move")
        for workflow in ("validate", "terraform"):
            self.assertFalse(self.skips(workflow, nightly=(1, base)))

    def test_unavailable_api_runs_checks(self):
        (self.root / "gh").write_text("#!/bin/sh\nexit 1\n")
        self.assertFalse(self.skips("validate"))


if __name__ == "__main__":
    unittest.main()
