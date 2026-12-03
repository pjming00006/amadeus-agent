"""sshd stays off (README "Admin access"): admin access is SSM only and the security group has no inbound
rules, but Ubuntu enables ssh.socket (listening on :22). agentctl install masks ssh.socket and ssh.service
(ensure_no_sshd), idempotently, and the SSM agent doesn't need either.

Run: make test   (or: python -m unittest discover -s tests)
"""

import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import support  # noqa: F401
from support import ROOT
from test_needrestart import agentctl_function

AGENTCTL = ROOT / "host/bin/agentctl"


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class NoSshdTest(unittest.TestCase):
    def run_it(self, states):
        """ensure_no_sshd with a fake systemctl: states maps unit -> is-enabled output (absent = no unit)."""
        with tempfile.TemporaryDirectory() as d:
            calls = pathlib.Path(d, "calls")
            fake = pathlib.Path(d, "systemctl")
            cases = "".join(f'    {u}) echo {s}; exit 0 ;;\n' for u, s in states.items())
            fake.write_text(f'#!/bin/bash\necho "$*" >> {calls}\nif [ "$1" = is-enabled ]; then\n  case "$2" in\n'
                            f'{cases}    *) exit 1 ;;\n  esac\nfi\n')
            fake.chmod(0o755)
            script = ('log() { echo "LOG $*"; }\nSSH_UNITS=(ssh.socket ssh.service)\n'
                      + agentctl_function("ensure_no_sshd") + "\nensure_no_sshd")
            out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True,
                                 env=dict(os.environ, PATH=f"{d}:{os.environ['PATH']}")).stdout
            masked = [ln for ln in calls.read_text().splitlines() if ln.startswith("mask")]
        return masked, out

    def test_masks_enabled_units(self):
        masked, out = self.run_it({"ssh.socket": "enabled", "ssh.service": "disabled"})
        self.assertEqual(masked, ["mask --now ssh.socket ssh.service"])
        self.assertIn("sshd off", out)

    def test_already_masked_is_quiet(self):
        masked, out = self.run_it({"ssh.socket": "masked", "ssh.service": "masked"})
        self.assertEqual((masked, out), ([], ""))

    def test_no_openssh_is_fine(self):
        self.assertEqual(self.run_it({}), ([], ""))

    def test_install_runs_it(self):
        install = agentctl_function("cmd_install")
        self.assertIn("\n  ensure_no_sshd\n", install)
        self.assertIn("SSH_UNITS=(ssh.socket ssh.service)", AGENTCTL.read_text())


if __name__ == "__main__":
    unittest.main()
