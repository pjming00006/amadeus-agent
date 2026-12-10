"""deploy.sh's send-command to the host: retried only while a just-started host isn't online in SSM yet
(InvalidInstanceId), up to a bound; any other error fails at once."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest

import support
from test_deploy_restarts import run as notice_text

DEPLOY_SH = support.ROOT / "terraform/modules/deployer/deploy.sh"
OFFLINE = ("An error occurred (InvalidInstanceId) when calling the SendCommand operation: "
           "Instances not in a valid state for account")
DENIED = "An error occurred (AccessDeniedException) when calling the SendCommand operation: no"
DETAIL = "The host didn't come online in SSM within 5 min."


class SendRetryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ra-deploy-send-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        src = DEPLOY_SH.read_text()
        err_trap = re.search(r"^trap '.*' ERR$", src, re.M)[0]
        send = re.search(r"^send_err=\$\(mktemp\)\n.*?^done\n", src, re.M | re.S)[0]
        self.script = "\n".join([
            "set -euo pipefail", 'stage="updating the host" detail="" id=i-1 short=abc1234 params="{}"',
            """trap 'printf "detail=[%s]" "$detail"' EXIT""", err_trap, send, 'printf "cid=[%s] " "$cid"'])

    def run_with(self, error, failures):
        """aws fails with error for the first failures calls, then prints the command ID."""
        fakes = {"aws": 'echo "$*" >>"$TMPDIR/calls"\n'
                        'if [ "$(wc -l <"$TMPDIR/calls")" -le "$FAILURES" ]; then echo "$ERROR" >&2; exit 254; fi\n'
                        "echo cmd-1\n",
                 "sleep": 'echo "$1" >>"$TMPDIR/sleeps"\n'}
        for name, body in fakes.items():
            path = os.path.join(self.tmp, name)
            with open(path, "w") as f:
                f.write("#!/bin/sh\n" + body)
            os.chmod(path, 0o755)
        env = {**os.environ, "PATH": f"{self.tmp}:{os.environ['PATH']}", "TMPDIR": self.tmp,
               "ERROR": error, "FAILURES": str(failures)}
        return subprocess.run(["bash", "-c", self.script], env=env, capture_output=True, text=True, timeout=60)

    def lines(self, name):
        path = os.path.join(self.tmp, name)
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().splitlines()

    def test_retries_until_the_host_is_online(self):
        p = self.run_with(OFFLINE, 2)
        self.assertEqual((p.returncode, p.stdout), (0, "cid=[cmd-1] detail=[]"), p.stderr)
        calls = self.lines("calls")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(c.startswith("ssm send-command --instance-ids i-1 ") for c in calls), calls)
        self.assertEqual(self.lines("sleeps"), ["10", "10"])
        # The AWS error stays in the build log, and the ERR trap doesn't fire for an expected failure.
        self.assertEqual(p.stderr.splitlines(), [OFFLINE, OFFLINE])

    def test_another_error_fails_at_once(self):
        p = self.run_with(DENIED, 99)
        self.assertEqual((p.returncode, p.stdout), (254, "detail=[]"))
        self.assertEqual((len(self.lines("calls")), self.lines("sleeps")), (1, []))
        self.assertIn(DENIED, p.stderr)

    def test_a_host_that_stays_offline_stops_at_the_bound(self):
        p = self.run_with(OFFLINE, 99)
        self.assertEqual((p.returncode, p.stdout), (254, f"detail=[{DETAIL}]"))
        self.assertEqual((len(self.lines("calls")), self.lines("sleeps")), (31, ["10"] * 30))
        self.assertIn(OFFLINE, p.stderr)
        # The owner's message gives that reason.
        text, _ = notice_text("failed", stage="updating the host", detail=DETAIL)
        self.assertIn("Where → host update\nWhy → The host didn't come online in SSM within 5 min\n", text)


if __name__ == "__main__":
    unittest.main()
