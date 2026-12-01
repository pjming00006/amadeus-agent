"""Offline tests for the root tools' shared library (host/rootlib/ra_common).

- every root tool has the same loader block; rootlib_problem() refuses a lib dir (or any directory above it,
  or anything in the package) that isn't root's, is a symlink or is group/other-writable; load_rootlib() fails
  closed with a clear message and only ever adds the fixed path
- agentctl's ensure_rootlib lays the package down root:root 0755/0644 and swaps a new copy in whole
- ra_common.files and ra_common.text keep the rules the tools had
"""

import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import support
from support import ROOT

from ra_common import Failed, Refused, files, text  # noqa: E402  (host/rootlib, put on sys.path by support)

import test_repo_create as trc  # noqa: E402  (module, not names: its tests aren't collected twice)

TOOLS = ("ra-email", "ra-mail", "ra-drive", "ra-calendar", "ra-app", "ra-repo")
rr = trc.rr  # any tool: the block is the same in all of them


def loader_block(tool):
    src = (ROOT / "host/bin" / tool).read_text()
    start = src.index("# ---- shared root library")
    return src[start:src.index("\nload_rootlib()\n", start)]


class LoaderBlockTest(unittest.TestCase):
    def test_same_block_in_every_root_tool(self):
        first = loader_block(TOOLS[0])
        self.assertIn('RA_LIB = "/usr/local/lib/remote-agent"', first)
        self.assertNotRegex(first, r"\benviron\b|getenv")  # nothing in the environment can move it
        for tool in TOOLS:
            src = (ROOT / "host/bin" / tool).read_text()
            self.assertTrue(src.startswith("#!/usr/bin/python3 -I\n"), tool)
            self.assertEqual(loader_block(tool), first, f"{tool}'s loader block differs from {TOOLS[0]}'s")
            # the loader runs before anything from ra_common is imported
            self.assertLess(src.index("\nload_rootlib()\n"), src.index("\nfrom ra_common"), tool)
            self.assertNotRegex(src, r"(?m)^(class (Refused|Failed)\b|def (trace_write|trace_reason)\()", tool)


class RootlibProblemTest(unittest.TestCase):
    """rootlib_problem() on a temp tree. Its ancestors (/tmp, /) are reported as uid-owned 0755 dirs, so the
    tree itself decides; the real ancestors are checked in test_real_ancestors_are_checked."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.lib = self.tmp / "lib"
        (self.lib / "ra_common").mkdir(parents=True)
        for name in ("__init__.py", "trace.py"):
            (self.lib / "ra_common" / name).write_text("")
        for p in (self.lib, self.lib / "ra_common"):
            p.chmod(0o755)
        for p in (self.lib / "ra_common").iterdir():
            p.chmod(0o644)
        self.uid = os.getuid()
        real_lstat = os.lstat
        inside = str(self.tmp)

        def lstat(p, **kw):
            p = os.fspath(p)
            if kw or p == inside or p.startswith(inside + "/"):
                return real_lstat(p, **kw)
            return os.stat_result((stat.S_IFDIR | 0o755, 0, 0, 2, self.uid, 0, 0, 0, 0, 0))

        patch = mock.patch.object(rr.os, "lstat", lstat)
        patch.start()
        self.addCleanup(patch.stop)

    def problem(self):
        return rr.rootlib_problem(str(self.lib), self.uid)

    def test_a_clean_tree_passes(self):
        self.assertIsNone(self.problem())
        (self.lib / "ra_common/__pycache__").mkdir()
        (self.lib / "ra_common/__pycache__").chmod(0o755)
        self.assertIsNone(self.problem())

    def test_missing(self):
        shutil.rmtree(self.lib / "ra_common")
        self.assertIn("No such file", self.problem())

    def test_symlinks_anywhere(self):
        (self.lib / "ra_common/files.py").symlink_to(self.tmp / "elsewhere.py")
        self.assertRegex(self.problem(), r"files\.py is a symlink")
        (self.lib / "ra_common/files.py").unlink()
        real = self.tmp / "real"
        shutil.move(self.lib / "ra_common", real)
        (self.lib / "ra_common").symlink_to(real)
        self.assertRegex(self.problem(), r"ra_common is a symlink")
        os.unlink(self.lib / "ra_common")
        shutil.move(real, self.tmp / "real-lib")
        shutil.rmtree(self.lib)
        os.symlink(self.tmp / "real-lib", self.lib)  # the lib dir itself
        self.assertRegex(self.problem(), r"/lib is a symlink")

    def test_writable_by_group_or_others(self):
        for p, mode in ((self.lib / "ra_common/trace.py", 0o664), (self.lib / "ra_common", 0o757), (self.lib, 0o775)):
            p.chmod(mode)
            self.assertIn(f"{p} is writable by group or others", self.problem())
            p.chmod(0o755 if p.is_dir() else 0o644)
        self.assertIsNone(self.problem())

    def test_not_owned_by_root(self):
        self.uid = os.getuid() + 1  # the tree is the test user's, not "root's"
        self.assertIn(f"{self.tmp} isn't owned by root", self.problem())

    def test_only_files_and_dirs(self):
        os.mkfifo(self.lib / "ra_common/pipe")
        self.assertIn("pipe isn't a regular file or directory", self.problem())


class RealAncestorsTest(unittest.TestCase):
    def test_real_ancestors_are_checked(self):
        with tempfile.TemporaryDirectory() as tmp:  # under /tmp: sticky, world-writable
            problem = rr.rootlib_problem(os.path.join(tmp, "lib"), 0)
        self.assertRegex(problem, r"is writable by group or others|isn't owned by root")

    def test_installed_path_is_fixed(self):
        self.assertEqual(rr.RA_LIB, "/usr/local/lib/remote-agent")
        self.assertEqual(rr.rootlib_problem.__defaults__, (rr.RA_LIB, 0))


class LoadRootlibTest(unittest.TestCase):
    def setUp(self):
        path = mock.patch.object(sys, "path", list(sys.path))
        path.start()
        self.addCleanup(path.stop)

    def test_already_imported_is_used_as_is(self):
        with mock.patch.object(rr, "rootlib_problem", side_effect=AssertionError("checked")):
            rr.load_rootlib()
        self.assertNotIn(rr.RA_LIB, sys.path)

    def test_fails_closed(self):
        mods = dict(sys.modules)
        mods.pop("ra_common")
        with mock.patch.dict(sys.modules, mods, clear=True), \
                mock.patch.object(rr, "rootlib_problem", lambda: "/usr/local/lib/remote-agent is a symlink"), \
                mock.patch.object(sys, "argv", ["/usr/local/bin/ra-repo"]), \
                mock.patch("sys.stderr") as err, self.assertRaises(SystemExit) as cm:
            rr.load_rootlib()
        self.assertEqual(cm.exception.code, 1)
        msg = "".join(c.args[0] for c in err.write.call_args_list)
        self.assertIn("ra-repo: can't use the shared root library (/usr/local/lib/remote-agent is a symlink)", msg)
        self.assertNotIn(rr.RA_LIB, sys.path)

    def test_checked_lib_goes_first_on_the_path(self):
        mods = dict(sys.modules)
        mods.pop("ra_common")
        with mock.patch.dict(sys.modules, mods, clear=True), mock.patch.object(rr, "rootlib_problem", lambda: None), \
                mock.patch.object(sys, "dont_write_bytecode", False):
            rr.load_rootlib()
            self.assertTrue(sys.dont_write_bytecode)
        self.assertEqual(sys.path[0], "/usr/local/lib/remote-agent")

    @unittest.skipIf(os.path.exists("/usr/local/lib/remote-agent"), "the host's installed copy is there")
    def test_real_run_without_the_lib(self):
        r = subprocess.run([sys.executable, "-I", str(ROOT / "host/bin/ra-repo"), "--help"], capture_output=True,
                           text=True, stdin=subprocess.DEVNULL, env={**os.environ, "PYTHONPATH": str(support.ROOTLIB)})
        self.assertEqual(r.returncode, 1)
        self.assertIn("can't use the shared root library (/usr/local/lib/remote-agent: No such file", r.stderr)


class EnsureRootlibTest(unittest.TestCase):
    """agentctl's ensure_rootlib, with install's -o/-g and chown dropped (not root)."""

    def run_ensure(self, lib):
        agentctl = (ROOT / "host/bin/agentctl").read_text()
        body = agentctl[agentctl.index("ensure_rootlib() {"):]
        fn = body[:body.index("\n}\n") + 3]
        script = ("set -euo pipefail\nchown() { :; }\n"
                  "install() { local a=(); while [ $# -gt 0 ]; do case $1 in -o|-g) shift 2 ;; *) a+=(\"$1\"); shift ;;"
                  " esac; done; command install \"${a[@]}\"; }\n"
                  f"RA_ROOT='{ROOT / 'host'}' ROOT_LIB='{lib}'\n{fn}\nensure_rootlib\n")
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)

    def test_installs_then_swaps_in_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = pathlib.Path(tmp) / "remote-agent"
            p = self.run_ensure(lib)
            self.assertEqual(p.returncode, 0, p.stderr)
            pkg = lib / "ra_common"
            want = sorted(f.name for f in (ROOT / "host/rootlib/ra_common").glob("*.py"))
            self.assertEqual(sorted(os.listdir(pkg)), want)
            self.assertEqual([oct(d.stat().st_mode & 0o777) for d in (lib, pkg)], ["0o755", "0o755"])
            self.assertEqual({oct((pkg / f).stat().st_mode & 0o777) for f in want}, {"0o644"})
            (pkg / "stale.py").write_text("")
            (lib / ".ra_common.leftover").mkdir()
            inode = pkg.stat().st_ino
            p = self.run_ensure(lib)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(sorted(os.listdir(pkg)), want)  # the old copy went as a whole
            self.assertNotEqual(pkg.stat().st_ino, inode)
            self.assertEqual(os.listdir(lib), ["ra_common"])  # no staging dirs left
            self.assertEqual((pkg / "files.py").read_bytes(), (ROOT / "host/rootlib/ra_common/files.py").read_bytes())

    def test_runs_before_the_tools_are_installed(self):
        agentctl = (ROOT / "host/bin/agentctl").read_text()
        body = agentctl[agentctl.index("ensure_sudoers() {"):]
        body = body[:body.index("\n}\n")]
        self.assertLess(body.index("ensure_rootlib"), body.index('install -m 755 -o root -g root "$RA_ROOT/bin/$t"'))


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_check_private(self):
        f = self.tmp / "f"
        f.write_text("x")
        f.chmod(0o640)
        files.check_private(str(f), "file")  # root tools' rule: not group/other-writable
        with self.assertRaisesRegex(Failed, "must be a private file"):
            files.check_private(str(f), "file", private=True)  # ra-app's: not accessible at all
        f.chmod(0o622)
        with self.assertRaisesRegex(Failed, "not writable by others"):
            files.check_private(str(f), "file")
        with self.assertRaises(Failed):
            files.check_private(str(self.tmp), "file")
        (self.tmp / "link").symlink_to(f)
        f.chmod(0o600)
        with self.assertRaises(Failed):
            files.check_private(str(self.tmp / "link"), "file")

    def test_ensure_dir_makes_missing_parents_private(self):
        d = self.tmp / "a/b"
        self.assertEqual(files.ensure_dir(str(d)), str(d))
        self.assertEqual([oct(p.stat().st_mode & 0o777) for p in (d.parent, d)], ["0o700", "0o700"])

    def test_write_and_read_private(self):
        p = str(self.tmp / "f")
        files.write_private(p, "héllo\n")
        self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")
        self.assertEqual(files.read_private(p, str(self.tmp.parent / self.tmp.name), text=True), "héllo\n")
        files.write_private(p, b"\x00\x01", 0o640)
        self.assertEqual(files.read_private(p), b"\x00\x01")
        with self.assertRaisesRegex(Failed, "larger than 1 bytes"):
            files.read_private(p, limit=1)
        self.assertEqual(os.listdir(self.tmp), ["f"])  # no temp file left

    def test_sudo_caller(self):
        self.assertIsNone(files.caller_identity({}))
        with self.assertRaises(files.NotSudo):
            files.caller_identity({"SUDO_USER": "agent"})
        with self.assertRaisesRegex(Refused, "can't tell whose file to read"):
            files.sudo_ids({"SUDO_UID": "x", "SUDO_GID": "1"}, "whose file to read")
        with self.assertRaisesRegex(Refused, "^from root$"):
            files.caller_identity({"SUDO_UID": "0", "SUDO_GID": "0"}, from_root="from root")
        uid, gid = os.getuid(), os.getgid()
        if uid:
            got = files.caller_identity({"SUDO_UID": str(uid), "SUDO_GID": str(gid)})
            self.assertEqual(got[:2], (uid, gid))
            self.assertIn(gid, got[2])

    def test_drop_privileges_checks_it_took(self):
        if os.geteuid() == 0:
            self.skipTest("needs a non-root user")
        files.drop_privileges(os.getuid(), os.getgid(), [os.getgid()])  # already that user: nothing to do
        with self.assertRaisesRegex(OSError, "couldn't switch"):
            files.drop_privileges(os.getuid() + 1, os.getgid(), [])

    def test_need_owner(self):
        with mock.patch.dict(os.environ, {"SUDO_USER": "agent"}):
            with self.assertRaisesRegex(Refused, r"^--setup is only for the owner, from an SSM shell$"):
                files.need_owner("--setup", "agent", "an SSM shell")
        with mock.patch.dict(os.environ, {"SUDO_USER": "ssm-user"}):
            files.need_owner("--setup", "agent", "an SSM shell")

    def test_log(self):
        line = files.log_line("sent", {"to": ["a@b.c"], "event": "kept-first?"})
        self.assertRegex(line, r'^\{"time": "[^"]+", "event": "kept-first\?", "to": \["a@b.c"\]\}$')
        p = str(self.tmp / "x.log")
        files.append_log(p, line)
        files.append_log(p, "second")
        self.assertEqual(pathlib.Path(p).read_text(), line + "\nsecond\n")
        self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")


class TextTest(unittest.TestCase):
    def test_hidden_char(self):
        for c in ("​", "‮", "﻿", "\U000e0041", " ", "\x07", "️", ""):
            self.assertTrue(text.hidden_char(c), repr(c))
            self.assertTrue(text.hidden_char(c, lines=True), repr(c))
        for c in "\n\t":
            self.assertTrue(text.hidden_char(c))  # one-line names
            self.assertFalse(text.hidden_char(c, lines=True))  # bodies
        for c in "aé中 -😀":
            self.assertFalse(text.hidden_char(c), repr(c))

    def test_size_text(self):
        self.assertEqual([text.size_text(n) for n in (None, 0, 1023, 1024, 5 * 1024 * 1024 + 1)],
                         ["-", "0 B", "1023 B", "1 KB", "5.0 MB"])


if __name__ == "__main__":
    unittest.main()
