"""Offline tests for host/bin/ra-sleep (the agent's "power off this host" command).
Only argument handling: the power-off itself needs root and systemd.
"""

import os
import pathlib
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


class RaSleepTest(unittest.TestCase):
    """Usage, bad arguments and the root check."""

    SCRIPT = ROOT / "host/bin/ra-sleep"

    def run_it(self, *args):
        return subprocess.run(["bash", str(self.SCRIPT), *args], capture_output=True, text=True)

    def test_help(self):
        r = self.run_it("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("sudo ra-sleep --cancel", r.stdout)

    def test_rejects_unknown_and_extra_args(self):
        self.assertEqual(self.run_it("--now").returncode, 2)
        self.assertEqual(self.run_it("--force", "--cancel").returncode, 2)

    @unittest.skipIf(os.geteuid() == 0, "needs a non-root user")
    def test_needs_root(self):
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        self.assertIn("sudo ra-sleep", r.stderr)


if __name__ == "__main__":
    unittest.main()
