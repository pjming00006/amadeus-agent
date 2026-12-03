"""Agent CLIs are installed at a pinned version with a checked sha256 (README "Agent CLI versions"):
host/providers/<name>/cli-pin.json, lib/common.sh cli_pin + pinned_download, scripts/cli-pin.py (pin + the
weekly check of .github/workflows/cli-pin.yml). Offline: a fake curl, no downloads.

Run: make test   (or: python -m unittest discover -s tests)
"""

import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

from support import ROOT

COMMON = ROOT / "host/lib/common.sh"
PROVIDERS = ROOT / "host/providers"


def load_pin_script():
    path = ROOT / "scripts/cli-pin.py"
    loader = importlib.machinery.SourceFileLoader("cli_pin", str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


class PinFilesTest(unittest.TestCase):
    def test_pins_are_valid(self):
        cp = load_pin_script()
        claude, codex = cp.read_pin("claude"), cp.read_pin("codex")
        self.assertEqual(set(claude["sha256"]), set(cp.CLAUDE_PLATFORMS))
        self.assertEqual(set(codex["sha256"]), set(cp.CODEX_ASSETS))

    def test_codex_target_matches_provider(self):
        cp = load_pin_script()
        text = (PROVIDERS / "codex/provider.sh").read_text()
        self.assertIn(f"CODEX_TARGET={cp.CODEX_TARGET} ", text)

    def test_no_unpinned_installs(self):
        for path in PROVIDERS.glob("*/provider.sh"):
            text = "\n".join(ln for ln in path.read_text().splitlines() if not ln.lstrip().startswith("#"))
            with self.subTest(path=path.name):
                self.assertNotRegex(text, r"curl[^\n|]*\|\s*(ba)?sh")
                self.assertNotIn("/latest", text)
                self.assertNotRegex(text, r"\bcurl\b")  # downloads go through pinned_download


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq") and shutil.which("sha256sum"),
                     "needs bash, jq, coreutils")
class ShellHelpersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = pathlib.Path(self.tmp.name)
        self.payload = b"pretend binary"
        self.sha = hashlib.sha256(self.payload).hexdigest()
        bin_dir = self.d / "bin"
        bin_dir.mkdir()
        (self.d / "payload").write_bytes(self.payload)
        # Fake curl: writes the payload to the -o target, logs its arguments.
        curl = bin_dir / "curl"
        curl.write_text(f'#!/bin/bash\necho "$*" >> {self.d}/curl.log\nwhile [ $# -gt 0 ]; do\n'
                        f'  [ "$1" = -o ] && {{ cp {self.d}/payload "$2"; shift; }}\n  shift\ndone\n')
        curl.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", HOME=str(self.d))

    def bash(self, script):
        return subprocess.run(["bash", "-c", f"set -euo pipefail; . '{COMMON}'; {script}"], capture_output=True,
                              text=True, env=self.env)

    def test_pinned_download_keeps_a_match(self):
        r = self.bash(f"pinned_download https://x/a {self.sha} '{self.d}/out' && cat '{self.d}/out'")
        self.assertEqual((r.returncode, r.stdout), (0, "pretend binary"), r.stderr)
        self.assertIn("--proto =https", (self.d / "curl.log").read_text())

    def test_pinned_download_drops_a_mismatch(self):
        r = self.bash(f"pinned_download https://x/a {'0' * 64} '{self.d}/out'")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("checksum mismatch", r.stderr)
        self.assertFalse((self.d / "out").exists())

    def test_pinned_download_needs_a_sha(self):
        r = self.bash(f"pinned_download https://x/a '' '{self.d}/out'")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.d / "curl.log").exists())  # never downloaded

    def test_cli_pin(self):
        pin = self.d / "cli-pin.json"
        pin.write_text(json.dumps({"version": "1.2.3", "sha256": {"linux-arm64": self.sha}}))
        r = self.bash(f"cli_pin '{pin}' version; cli_pin '{pin}' linux-arm64")
        self.assertEqual(r.stdout.split(), ["1.2.3", self.sha])
        self.assertNotEqual(self.bash(f"cli_pin '{pin}' linux-x64").returncode, 0)

    def test_codex_install_uses_the_pin(self):
        """No codex yet: provider_install downloads the pinned release asset; a bad sha256 stops it."""
        pin = json.loads((PROVIDERS / "codex/cli-pin.json").read_text())
        r = self.bash(f". '{PROVIDERS}/codex/provider.sh'; codex_download {pin['version']} codex")
        self.assertNotEqual(r.returncode, 0)  # the fake payload doesn't match the real sha256
        self.assertIn("checksum mismatch", r.stderr)
        url = (self.d / "curl.log").read_text()
        self.assertIn(f"/download/rust-v{pin['version']}/codex-aarch64-unknown-linux-musl.tar.gz", url)
        self.assertFalse((self.d / ".local/bin/codex").exists())

    def test_claude_install_uses_the_pin(self):
        pin = json.loads((PROVIDERS / "claude/cli-pin.json").read_text())
        r = self.bash(f". '{PROVIDERS}/claude/provider.sh'; claude_install_pinned")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("checksum mismatch", r.stderr)
        self.assertRegex((self.d / "curl.log").read_text(),
                         rf"/claude-code-releases/{re.escape(pin['version'])}/linux-(arm64|x64)/claude")


class PinCheckTest(unittest.TestCase):
    def setUp(self):
        self.cp = load_pin_script()

    def run_check(self, claude, codex):
        def fetch(url, timeout=60):
            if url.endswith("/stable"):
                return claude.encode()
            return json.dumps({"tag_name": f"rust-v{codex}"}).encode()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(self.cp, "fetch", fetch), \
                mock.patch("sys.stdout", io.StringIO()):
            out, body = pathlib.Path(d, "out"), pathlib.Path(d, "issue.md")
            rc = self.cp.main(["check", "--github-output", str(out), "--issue-body", str(body)])
            return rc, out.read_text(), body.read_text() if body.exists() else None

    def test_up_to_date(self):
        pins = {n: self.cp.read_pin(n)["version"] for n in ("claude", "codex")}
        rc, out, body = self.run_check(pins["claude"], pins["codex"])
        self.assertEqual(rc, 0)
        self.assertIn("behind=false", out)
        self.assertIsNone(body)

    def test_behind_writes_an_issue(self):
        rc, out, body = self.run_check("999.0.0", self.cp.read_pin("codex")["version"])
        self.assertIn("behind=true", out)
        self.assertIn("summary=claude ", out)
        self.assertIn("make cli-pin CLI=<name>", body)
        self.assertIn("**claude**", body)
        self.assertNotIn("**codex**", body)

    def test_versions_compare_numerically(self):
        self.assertTrue(self.cp.is_behind("2.1.9", "2.1.10"))
        self.assertFalse(self.cp.is_behind("0.173.0", "0.173.0"))
        with self.assertRaises(ValueError):
            self.cp.version_tuple("latest")

    def test_workflow_has_no_secrets_and_pins_actions(self):
        wf = yaml.safe_load((ROOT / ".github/workflows/cli-pin.yml").read_text())
        self.assertEqual(wf["permissions"], {"contents": "read", "issues": "write"})
        text = (ROOT / ".github/workflows/cli-pin.yml").read_text()
        self.assertNotIn("secrets.", text)
        for uses in re.findall(r"uses:\s*(\S+)", text):
            self.assertRegex(uses, r"@[0-9a-f]{40}$")
        self.assertIn("scripts/cli-pin.py check", text)

    def test_make_target(self):
        self.assertIn("scripts/cli-pin.py pin", (ROOT / "Makefile").read_text())


if __name__ == "__main__":
    unittest.main()
