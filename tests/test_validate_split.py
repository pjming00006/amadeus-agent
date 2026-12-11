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

TERRAFORM_STEPS = ["Terraform format", "Terraform root modules", "Terraform plan tests"]
CODE_STEPS = ["ShellCheck", "Python syntax", "Ruff", "unittest"]
STEP = re.compile(r'validate-step\.sh "([^"]+)"')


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
        return out.stdout.splitlines()

    def test_validate_runs_both_halves_terraform_first(self):
        terraform, code = self.dry_run("validate-terraform"), self.dry_run("validate-code")
        self.assertEqual([m for line in terraform for m in STEP.findall(line)], TERRAFORM_STEPS)
        self.assertEqual([m for line in code for m in STEP.findall(line)], CODE_STEPS)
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
        self.assertEqual(list(wf["jobs"]), ["validate"])  # ra-github validate-result reads this job name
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
