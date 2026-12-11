"""Offline tests for the codex provider's interactive serving (host/providers/codex/provider.sh).

agentctl's as_account runs provider functions in a child `bash -c` with only its literal paths: RA_ROOT
isn't exported there, so the provider must find the repo itself. No real codex runs here.
"""

import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

from support import ROOT

HAVE_SHELL = bool(shutil.which("bash") and shutil.which("jq"))
HOST = ROOT / "host"


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class InteractiveWithoutRaRoot(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "bin").mkdir()
        fake = self.tmp / "bin/codex"
        fake.write_text('#!/bin/bash\nprintf "%s\\n" "$@" >"$HOME/codex-args"\n')
        fake.chmod(0o755)
        # The provider runs `python3 -I`, which ignores PYTHONDONTWRITEBYTECODE: add -B so the helper's
        # imports leave no __pycache__ in host/lib (test_accounts greps every file there).
        python = self.tmp / "bin/python3"
        python.write_text(f'#!/bin/sh\nexec {shutil.which("python3")} -B "$@"\n')
        python.chmod(0o755)

    def serve(self, provider):
        """codex_interactive as as_account runs it: absolute sources, strict mode, `cd ~`, no RA_ROOT."""
        env = {k: v for k, v in os.environ.items() if k != "RA_ROOT"}
        env.update(HOME=str(self.tmp), PATH=f"{self.tmp / 'bin'}:{env.get('PATH', '/usr/bin:/bin')}")
        script = (f"set -euo pipefail; . '{HOST}/lib/common.sh'; . '{HOST}/providers/{provider}/provider.sh'; "
                  "cd ~; codex_interactive codex --flag")
        return subprocess.run(["bash", "-c", script], env=env, cwd=self.tmp, capture_output=True, text=True,
                              timeout=60)

    def test_codex_provider_runs_the_memory_step(self):
        p = self.serve("codex")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("unbound variable", p.stderr)
        self.assertIn("--flag", (self.tmp / "codex-args").read_text().splitlines())

    def test_local_provider_finds_it_through_the_codex_script(self):
        p = self.serve("local")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--flag", (self.tmp / "codex-args").read_text().splitlines())


if __name__ == "__main__":
    unittest.main()
