"""`make validate` is validate-terraform then validate-code, and everyday CI runs only the code half.
Offline: `make -n` prints the recipes without running them, and the workflows are read as YAML.
"""

import os
import pathlib
import re
import shutil
import subprocess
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
        self.assertEqual(upload["if"], "${{ !cancelled() }}")
        cache = next(s for s in wf["jobs"]["validate"]["steps"] if s.get("uses", "").startswith("actions/cache@"))
        self.assertTrue(cache["with"]["key"].startswith("dev-code-"), cache["with"]["key"])

    def test_terraform_yml_runs_the_terraform_half_read_only(self):
        wf = self.load("terraform.yml")
        self.assertEqual(self.runs(wf), ["make dev", "make validate-terraform"])
        self.assertEqual(wf["permissions"], {"contents": "read"})
        on = wf[True]  # YAML 1.1 reads the `on:` key as True
        self.assertNotIn("pull_request", on)
        self.assertIn("workflow_dispatch", on)
        self.assertEqual(on["push"]["branches"], ["main"])
        self.assertNotIn("secrets.", (ROOT / ".github/workflows/terraform.yml").read_text())
        self.assertTrue(all(job.get("timeout-minutes") for job in wf["jobs"].values()))


if __name__ == "__main__":
    unittest.main()
