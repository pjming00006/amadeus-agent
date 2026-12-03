"""needrestart must never restart our services (docs/ARCHITECTURE.md §6, "needrestart"): every host apt-get
runs with NEEDRESTART_MODE=l (agentctl apt_get, lib/mcp_host/mcp_runtime.py apt_get) and agentctl install puts
lib/needrestart.conf in /etc/needrestart/conf.d. An apt install in a deploy once restarted remote-agent-jobs
mid-job and lost the job (2026-12-01).

Run: make test   (or: python -m unittest discover -s tests)
"""

import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

import support  # noqa: F401  (host/lib on sys.path)
from support import ROOT
from mcp_host import mcp_runtime as rt  # noqa: E402

HOST = ROOT / "host"
AGENTCTL = HOST / "bin/agentctl"
CONF = HOST / "lib/needrestart.conf"


def agentctl_function(name):
    """One function of agentctl, as bash source (one-liner or `name() {` ... `}`)."""
    text = AGENTCTL.read_text()
    m = re.search(rf"^{name}\(\) \{{.*?\}}$", text, re.M) or re.search(rf"^{name}\(\) \{{\n.*?\n\}}\n", text, re.M | re.S)
    if not m:
        raise AssertionError(f"{name} not found in agentctl")
    return m.group(0)


def apt_lines(text, comment="#"):
    """Code lines that mention apt-get (comments and docstrings aside)."""
    return [ln.strip() for ln in text.splitlines()
            if not ln.strip().startswith((comment, '"""'))
            and re.search(r"""(^|[\s"'(\[])apt-get(\s|"|')""", ln.split(f" {comment} ", 1)[0])]


class AgentctlAptTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_apt_get_lists_only(self):
        with tempfile.TemporaryDirectory() as d:
            fake = pathlib.Path(d, "apt-get")
            fake.write_text('#!/bin/sh\necho "$NEEDRESTART_MODE $DEBIAN_FRONTEND $*"\n')
            fake.chmod(0o755)
            script = agentctl_function("apt_get") + "\napt_get install -y -q bubblewrap"
            env = {k: v for k, v in os.environ.items() if k not in ("NEEDRESTART_MODE", "DEBIAN_FRONTEND")}
            out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True,
                                 env=dict(env, PATH=f"{d}:{os.environ['PATH']}")).stdout
        self.assertEqual(out.strip(), "l noninteractive install -y -q bubblewrap")

    def test_every_apt_get_goes_through_the_helper(self):
        lines = apt_lines(AGENTCTL.read_text())
        self.assertEqual(lines, ['apt_get() { NEEDRESTART_MODE=l DEBIAN_FRONTEND=noninteractive apt-get "$@"; }'])
        self.assertGreaterEqual(AGENTCTL.read_text().count("apt_get install"), 4)

    def test_no_other_host_code_runs_apt_get(self):
        """Any other host file that calls apt-get must use one of the two helpers instead."""
        allowed = {AGENTCTL, HOST / "lib/mcp_host/mcp_runtime.py"}
        for path in HOST.rglob("*"):
            if not path.is_file() or path in allowed or path.suffix in (".md", ".json", ".txt", ".conf"):
                continue
            try:
                text = path.read_text()
            except UnicodeDecodeError:
                continue
            self.assertEqual(apt_lines(text), [], path)

    @unittest.skipUnless(shutil.which("bash") and shutil.which("install"), "needs bash + coreutils")
    def test_install_writes_the_drop_in(self):
        with tempfile.TemporaryDirectory() as d:
            target = pathlib.Path(d, "conf.d/remote-agent.conf")
            script = (f"RA_ROOT='{HOST}'; NEEDRESTART_CONF='{target}'\n"
                      + agentctl_function("ensure_needrestart_conf") + "\nensure_needrestart_conf")
            subprocess.run(["bash", "-c", script], check=True)
            self.assertEqual(target.read_text(), CONF.read_text())
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
        self.assertIn("NEEDRESTART_CONF=/etc/needrestart/conf.d/remote-agent.conf\n", AGENTCTL.read_text())

    def test_install_writes_it_before_any_apt_run(self):
        body = AGENTCTL.read_text().split("cmd_install() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("ensure_needrestart_conf", body)
        self.assertLess(body.index("ensure_needrestart_conf"), body.index("apt_get"))


@unittest.skipUnless(shutil.which("perl"), "needs perl (needrestart's config language)")
class DropInTest(unittest.TestCase):
    """Loads lib/needrestart.conf like needrestart does and matches unit names the way it does
    (each override_rc key as a regex; value 0 = never restart)."""

    PERL = r'''
our %nrconf;
my $f = shift @ARGV;
my $r = do $f; die "load: $@ $!" unless $r;
for my $u (@ARGV) {
  my $restart = 1;
  for my $re (keys %{$nrconf{override_rc}}) { $restart = $nrconf{override_rc}{$re} if $u =~ /$re/; }
  print "$u $restart\n";
}
'''

    def restarts(self, *units):
        out = subprocess.run(["perl", "-e", self.PERL, str(CONF), *units], capture_output=True, text=True, check=True)
        return {u: r == "1" for u, r in (ln.split() for ln in out.stdout.splitlines())}

    def test_every_unit_of_ours_is_excluded(self):
        units = [p.name.replace("@.service", "@browser.service") for p in (HOST / "systemd").iterdir()
                 if p.suffix == ".service"]
        self.assertIn("remote-agent-jobs.service", units)
        self.assertIn("remote-agent-chat.service", units)
        units.append("ra-app-personalAccounting.run-0a1b2c3d.service")
        self.assertEqual(self.restarts(*units), dict.fromkeys(units, False))

    def test_other_services_still_restart(self):
        self.assertEqual(self.restarts("ssh.service", "cron.service", "amazon-ssm-agent.service"),
                         {"ssh.service": True, "cron.service": True, "amazon-ssm-agent.service": True})


class McpRuntimeAptTest(unittest.TestCase):
    def fake_run(self, dpkg_rc=1, apt_rcs=(0,)):
        calls, rcs = [], list(apt_rcs)

        def run(argv, **kw):
            calls.append((argv, kw))
            rc = dpkg_rc if argv[0] == "dpkg" else rcs.pop(0)
            if kw.get("check") and rc:
                raise subprocess.CalledProcessError(rc, argv)
            return subprocess.CompletedProcess(argv, rc)
        return calls, run

    def apt_calls(self, calls):
        return [(argv, kw) for argv, kw in calls if argv[0] == "apt-get"]

    def assert_list_only(self, calls):
        self.assertTrue(calls)
        for _, kw in calls:
            self.assertEqual(kw["env"]["NEEDRESTART_MODE"], "l")
            self.assertEqual(kw["env"]["DEBIAN_FRONTEND"], "noninteractive")

    def test_ensure_apt(self):
        calls, run = self.fake_run()
        with mock.patch.object(rt.subprocess, "run", run), mock.patch.object(rt, "log"):
            rt.ensure_apt(["libnss3"])
        apt = self.apt_calls(calls)
        self.assertEqual([a for a, _ in apt], [["apt-get", "install", "-y", "-q", "--no-install-recommends", "libnss3"]])
        self.assert_list_only(apt)

    def test_ensure_apt_retry_after_update(self):
        calls, run = self.fake_run(apt_rcs=(100, 0, 0))
        with mock.patch.object(rt.subprocess, "run", run), mock.patch.object(rt, "log"):
            rt.ensure_apt(["libnss3"])
        apt = self.apt_calls(calls)
        self.assertEqual([a[1] for a, _ in apt], ["install", "update", "install"])
        self.assert_list_only(apt)

    def test_ensure_packages(self):
        calls, run = self.fake_run()
        with mock.patch.object(rt.subprocess, "run", run):
            rt.ensure_packages()
        apt = self.apt_calls(calls)
        self.assertEqual([a for a, _ in apt], [["apt-get", "install", "-y", "-q", "libatomic1"]])
        self.assert_list_only(apt)


if __name__ == "__main__":
    unittest.main()
