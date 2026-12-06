"""The shared Terraform provider cache: the Makefile's default TF_PLUGIN_CACHE_DIR (same path as
host_config.TF_PLUGIN_CACHE, created if missing, an already-set value wins) and host_config.tf_plugin_cache().
Without it every `terraform init` copied the ~740 MB AWS provider into each root module's .terraform
(a job worktree held four copies; the 20 GB data disk filled up)."""

import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import support
from support import ROOT

import host_config

SHOW = "show-tf-cache:\n\t@echo \"[$$TF_PLUGIN_CACHE_DIR]\"\n"


@unittest.skipUnless(shutil.which("make"), "needs make")
class MakefileCacheTest(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        self.extra = self.home / "show.mk"
        self.extra.write_text(SHOW)

    def make(self, **env):
        e = {k: v for k, v in os.environ.items() if k != "TF_PLUGIN_CACHE_DIR"}
        e.update(HOME=str(self.home), **env)
        out = subprocess.run(["make", "--no-print-directory", "-f", "Makefile", "-f", str(self.extra),
                              "show-tf-cache"], cwd=ROOT, env=e, capture_output=True, text=True, check=True)
        return out.stdout.strip()

    def test_default_is_the_hosts_cache_and_is_created(self):
        want = self.home / ".cache/remote-agent/terraform-plugins"
        self.assertEqual(self.make(), f"[{want}]")
        self.assertTrue(want.is_dir())
        # host_config's path (support swaps the live value for a temp dir, so read the source)
        self.assertIn('pathlib.Path.home() / ".cache/remote-agent/terraform-plugins"',
                      (support.LIB / "host_config.py").read_text())

    def test_a_value_already_set_wins(self):
        mine = self.home / "my cache"
        self.assertEqual(self.make(TF_PLUGIN_CACHE_DIR=str(mine)), f"[{mine}]")
        self.assertTrue(mine.is_dir())
        self.assertFalse((self.home / ".cache").exists())

    def test_empty_turns_the_cache_off(self):
        self.assertEqual(self.make(TF_PLUGIN_CACHE_DIR=""), "[]")
        self.assertFalse((self.home / ".cache").exists())

    def test_every_terraform_init_runs_with_it_exported(self):
        text = (ROOT / "Makefile").read_text()
        self.assertIn("\nexport TF_PLUGIN_CACHE_DIR\n", text)
        self.assertNotIn("TF_PLUGIN_CACHE_DIR=", text.replace("TF_PLUGIN_CACHE_DIR ?=", ""))


class HelperTest(unittest.TestCase):
    def test_creates_and_returns_the_dir(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.object(host_config, "TF_PLUGIN_CACHE", tmp / "a/b"):
            self.assertEqual(host_config.tf_plugin_cache(), str(tmp / "a/b"))
        self.assertTrue((tmp / "a/b").is_dir())

    def test_tests_never_touch_the_real_cache(self):
        self.assertEqual(host_config.TF_PLUGIN_CACHE, support.TF_PLUGIN_CACHE)


if __name__ == "__main__":
    unittest.main()
