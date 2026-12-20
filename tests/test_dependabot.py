"""Dependency updates: .github/dependabot.yml covers every lock file in the repo, workflow actions stay
pinned by SHA, and scripts/chrome-pin-check.py (the weekly Chrome pin check) reads the pin and compares
versions right. Offline: no GitHub, no Google.
"""

import importlib.machinery
import importlib.util
import io
import json
import pathlib
import re
import tempfile
import unittest
from unittest import mock

import yaml

from support import ROOT

SKIP_DIRS = {".git", ".venv", ".build", ".terraform", "node_modules"}


def repo_files(pattern):
    return sorted(p for p in ROOT.rglob(pattern) if not SKIP_DIRS & set(p.relative_to(ROOT).parts))


def rel_dir(path):
    d = path.parent.relative_to(ROOT).as_posix()
    return "/" if d == "." else "/" + d


def load_check():
    path = ROOT / "scripts/chrome-pin-check.py"
    loader = importlib.machinery.SourceFileLoader("chrome_pin_check", str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


class DependabotConfigTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())
        cls.updates = cls.config["updates"]

    def dirs(self, ecosystem, version_updates=None):
        out = set()
        for u in self.updates:
            if u["package-ecosystem"] != ecosystem:
                continue
            on = u.get("open-pull-requests-limit", 5) != 0
            if version_updates is None or on == version_updates:
                out |= set(u.get("directories") or [u["directory"]])
        return out

    def test_every_entry_is_weekly_and_labeled(self):
        self.assertEqual(self.config["version"], 2)
        for u in self.updates:
            with self.subTest(ecosystem=u["package-ecosystem"], dirs=u.get("directories")):
                self.assertEqual(u["schedule"]["interval"], "weekly")
                self.assertIn("dependencies", u["labels"])
                self.assertTrue(u.get("groups"), "group updates to keep PR noise low")

    def test_pip_compile_pairs_get_version_updates(self):
        pairs = [p for p in repo_files("*.in") if p.with_suffix(".txt").is_file()]
        self.assertIn(ROOT / "requirements-dev.in", pairs)
        self.assertIn(ROOT / "host/analytics/requirements.in", pairs)
        covered = self.dirs("pip", version_updates=True)
        for p in pairs:
            with self.subTest(file=str(p.relative_to(ROOT))):
                self.assertIn(rel_dir(p), covered, "add this pip-compile pair to .github/dependabot.yml")

    def test_mcp_locks_get_security_updates(self):
        locks = repo_files("*requirements*.txt")
        mcp = [p for p in locks if p.is_relative_to(ROOT / "host/mcp")]
        self.assertGreaterEqual(len(mcp), 3)
        covered = self.dirs("pip")
        for p in locks:
            with self.subTest(file=str(p.relative_to(ROOT))):
                self.assertIn(rel_dir(p), covered, "add this lock file's directory to .github/dependabot.yml")

    def test_terraform_lock_files_are_covered(self):
        locks = repo_files(".terraform.lock.hcl")
        self.assertGreaterEqual(len(locks), 4)
        self.assertEqual({rel_dir(p) for p in locks}, self.dirs("terraform"))

    def test_github_actions_are_covered_and_pinned_by_sha(self):
        self.assertEqual(self.dirs("github-actions"), {"/"})
        workflows = sorted((ROOT / ".github/workflows").glob("*.yml"))
        self.assertTrue(workflows)
        for wf in workflows:
            for uses in re.findall(r"^\s*-?\s*uses:\s*(\S+)", wf.read_text(), re.M):
                with self.subTest(workflow=wf.name, uses=uses):
                    self.assertRegex(uses, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$", "pin actions by commit SHA")

    def test_workflows_never_get_secrets(self):
        for wf in sorted((ROOT / ".github/workflows").glob("*.yml")):
            with self.subTest(workflow=wf.name):
                text = wf.read_text()
                self.assertNotIn("secrets.", text)
                self.assertNotIn("id-token", text)
                perms = yaml.safe_load(text)["permissions"]
                if wf.name == "release.yml":  # creates the Release page; tests/test_release_workflow.py
                    self.assertEqual(perms, {"contents": "write"})
                    continue
                self.assertEqual(perms.get("contents"), "read")
                self.assertTrue(set(perms.values()) <= {"read", "write"})
                self.assertTrue({k for k, v in perms.items() if v == "write"} <= {"issues"})


class ChromePinCheckTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_check()

    def test_reads_the_real_pin(self):
        server = json.loads((ROOT / "host/mcp/servers/browser/server.json").read_text())
        chrome, playwright = self.mod.pinned(server)
        self.assertRegex(chrome, r"^\d+\.\d+\.\d+\.\d+$")
        self.assertEqual(playwright, server["version"])
        self.assertIn(f"Chrome Headless Shell {chrome}", (ROOT / "docs/MCP.md").read_text())

    def test_compares_versions_numerically(self):
        self.assertTrue(self.mod.is_behind("158.0.8127.9", "158.0.8127.107"))
        self.assertTrue(self.mod.is_behind("159.0.8154.6", "159.0.8154.60"))
        self.assertFalse(self.mod.is_behind("159.0.8154.6", "158.0.8127.107"))
        self.assertFalse(self.mod.is_behind("159.0.8154.6", "159.0.8154.6"))
        with self.assertRaises(ValueError):
            self.mod.version_tuple("159.0")

    def run_main(self, stable):
        payload = json.dumps({"channels": {"Stable": {"version": stable}}}).encode()
        with tempfile.TemporaryDirectory() as tmp:
            out, body = pathlib.Path(tmp) / "out", pathlib.Path(tmp) / "body.md"
            with mock.patch.object(self.mod.urllib.request, "urlopen", return_value=io.BytesIO(payload)), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                rc = self.mod.main(["--github-output", str(out), "--issue-body", str(body)])
            return rc, out.read_text(), body.read_text() if body.exists() else None

    def test_behind_writes_outputs_and_issue(self):
        rc, out, body = self.run_main("999.0.1.2")
        self.assertEqual(rc, 0)
        self.assertIn("behind=true\n", out)
        self.assertIn("stable=999.0.1.2\n", out)
        self.assertIn("**999.0.1.2**", body)
        self.assertIn('docs/MCP.md "Upgrade Playwright and Chromium"', body)
        self.assertIn("Upgrade Playwright and Chromium", (ROOT / "docs/MCP.md").read_text())

    def test_up_to_date_writes_no_issue(self):
        rc, out, body = self.run_main("1.0.0.0")
        self.assertEqual(rc, 0)
        self.assertIn("behind=false\n", out)
        self.assertIsNone(body)

    def test_bad_version_list_fails(self):
        with mock.patch.object(self.mod.urllib.request, "urlopen", return_value=io.BytesIO(b"{}")), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(self.mod.main([]), 1)


if __name__ == "__main__":
    unittest.main()
