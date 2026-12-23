"""Offline agentctl bundle installs. Only the shipped table can supply package names."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from support import ROOT, agentctl_function

TABLE = ROOT / "host/lib/host-tools.json"
LATEX = ["texlive-latex-extra", "texlive-fonts-recommended", "python3-pikepdf"]
PDF = ["poppler-utils"]


class BundleTableTest(unittest.TestCase):
    def test_packages(self):
        table = json.loads(TABLE.read_text())
        self.assertEqual(table["latex"], LATEX)
        self.assertEqual(table["pdf"], PDF)
        for name, packages in table.items():
            self.assertRegex(name, r"^[a-z][a-z0-9-]*$")
            self.assertTrue(packages)
            for package in packages:
                self.assertRegex(package, r"^[a-z0-9][a-z0-9+.-]+$")


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs bash and jq")
class HostToolsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "lib").mkdir()
        self.table = self.root / "lib/host-tools.json"
        shutil.copyfile(TABLE, self.table)
        # Exercise the real root action writer with a private destination.
        rootlib = self.root / "rootlib"
        shutil.copytree(ROOT / "host/rootlib", rootlib)
        with (rootlib / "ra_common/trace.py").open("a") as trace:
            trace.write(f"\nTRACE_DIR = {str(self.root / 'actions')!r}\n")
        self.config = self.root / "config.json"
        self.calls = self.root / "calls"
        self.script = r"""
RA_ROOT=$1 CONFIG=$1/config.json
dpkg() {
  echo "dpkg $*" >>"$RA_ROOT/calls"
  if [ "$1" = --purge ]; then return "$PURGE_RC"; fi
  [ "$1" = -s ] || exit 2
  case " $PRESENT " in
    *" $2 "*) echo 'Status: install ok installed' ;;
    *" $2:residual "*) echo 'Status: deinstall ok config-files' ;;
    *) return 1 ;;
  esac
}
apt-get() {
  echo "apt-get $*" >>"$RA_ROOT/calls"
  return "$APT_RC"
}
""" + "\n".join(agentctl_function(fn) for fn in ("log", "apt_get", "ensure_host_tools", "trace_agentctl_action"))
        self.script += "\nensure_host_tools make python3-venv || exit 1"

    def deploy(self, settings, present=(), apt_rc=0, purge_rc=0, fail=False):
        self.config.write_text(json.dumps({"settings": settings}))
        self.calls.write_text("")
        env = dict(os.environ, RA_TRACE_ID="t_0123456789abcdef", PRESENT=" ".join(present),
                   APT_RC=str(apt_rc), PURGE_RC=str(purge_rc))
        result = subprocess.run(["bash", "-euo", "pipefail", "-c", self.script, "_", str(self.root)],
                                env=env, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, int(fail), result.stderr)
        if fail:
            self.assertIn("error:", result.stderr)
        return self.calls.read_text().splitlines()

    def events(self):
        events = []
        for path in sorted((self.root / "actions").glob("*.jsonl")):
            for line in path.read_text().splitlines():
                event = json.loads(line)
                self.assertEqual(event["trace_id"], "t_0123456789abcdef")
                self.assertEqual(event["tool"], "agentctl")
                events.append((event["action"], event["outcome"], event["meta"]))
        return events

    def test_default_and_invalid_settings_do_not_touch_packages(self):
        self.assertEqual(self.deploy({}), [])
        self.assertEqual(self.deploy({"host_tools": []}), [])
        self.assertEqual(self.events(), [])
        for value in ("latex", False, None, ["pdf", "arbitrary-package"], [["pdf"]]):
            with self.subTest(value=value):
                self.assertEqual(self.deploy({"host_tools": value}, fail=True), [])
                self.assertEqual(self.events()[-1], ("host_tools.validate", "error", {}))

    def test_install_skip_and_drop(self):
        both = {"host_tools": ["pdf", "latex", "pdf"]}
        install = "apt-get install -y -q --no-install-recommends --no-remove "
        self.assertEqual(self.deploy(both, present=[LATEX[0], LATEX[1] + ":residual"]), [
            *["dpkg -s " + p for p in LATEX], install + " ".join(LATEX[1:]),
            "dpkg -s poppler-utils", install + "poppler-utils",
        ])
        self.assertEqual(self.deploy(both, present=LATEX + PDF), ["dpkg -s " + p for p in LATEX + PDF])
        self.assertEqual(self.deploy({"host_tools": ["pdf"]}, present=PDF),
                         ["dpkg -s poppler-utils", "dpkg --purge " + " ".join(LATEX)])
        self.assertEqual(self.deploy({}), ["dpkg --purge poppler-utils"])
        self.assertEqual(self.deploy({}), [])
        self.assertEqual(self.events(), [
            ("host_tools.install", "ok", {"bundle": "latex"}),
            ("host_tools.install", "ok", {"bundle": "pdf"}),
            ("host_tools.purge", "ok", {"bundle": "latex"}),
            ("host_tools.purge", "ok", {"bundle": "pdf"}),
        ])

    def test_keep_shared_and_core_packages(self):
        self.table.write_text(json.dumps({"one": ["make", "jq", "shared", "extra"], "two": ["shared"]}))
        self.deploy({"host_tools": ["one"]}, present=["make", "jq", "shared", "extra"])
        self.assertEqual(self.deploy({"host_tools": ["two"]}, present=["shared"]),
                         ["dpkg -s shared", "dpkg --purge extra"])

    def test_drop_after_partial_install(self):
        self.deploy({"host_tools": ["latex"]}, apt_rc=100, fail=True)
        self.assertEqual(self.deploy({}), ["dpkg --purge " + " ".join(LATEX)])

    def test_failed_install_and_purge_are_traced_and_retried(self):
        pdf = {"host_tools": ["pdf"]}
        self.deploy(pdf, apt_rc=100, fail=True)
        self.deploy(pdf)
        self.deploy({}, purge_rc=1, fail=True)
        self.assertEqual(self.deploy({}), ["dpkg --purge poppler-utils"])
        self.assertEqual(self.events(), [
            ("host_tools.install", "error", {"bundle": "pdf"}),
            ("host_tools.install", "ok", {"bundle": "pdf"}),
            ("host_tools.purge", "error", {"bundle": "pdf"}),
            ("host_tools.purge", "ok", {"bundle": "pdf"}),
        ])
