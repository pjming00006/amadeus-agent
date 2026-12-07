"""LLM eval, coding track (scripts/llm-eval/coding.py, docs/architecture/llm-eval.md "Coding track"): the case
file, the agent's repo copy (no history, no remote, no hidden tests), the provider runtime, scoring with the
PR's hidden tests, the jail, and the runner's coding commands. A synthetic git repo stands in for this one's
history; no model is called."""

import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import support

ROOT = support.ROOT
EVAL = ROOT / "scripts/llm-eval"
sys.path.insert(0, str(EVAL))
import coding  # noqa: E402
import evalbox  # noqa: E402
import run  # noqa: E402
import scoring  # noqa: E402

DATA = json.loads((EVAL / "coding_cases.json").read_text())
NOW = datetime.datetime(2026, 12, 7, 9, 0, tzinfo=datetime.timezone.utc)
GIT = dict(os.environ, **coding.GIT_ENV)

BUGGY = "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n"
FIXED = "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"
OLD_TEST = ("import sys, pathlib, unittest\nsys.path.insert(0, str(pathlib.Path(__file__).parents[1] / 'src'))\n"
            "import calc\n\n\nclass T(unittest.TestCase):\n    def test_mul(self):\n"
            "        self.assertEqual(calc.mul(2, 3), 6)\n")
NEW_TEST = OLD_TEST + "\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)  # HIDDEN-MARKER\n"
OTHER_TEST = ("import sys, pathlib, unittest\nsys.path.insert(0, str(pathlib.Path(__file__).parents[1] / 'src'))\n"
              "import calc\n\n\nclass T(unittest.TestCase):\n    def test_mul_zero(self):\n"
              "        self.assertEqual(calc.mul(0, 3), 0)\n")


def sh(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], env=GIT, capture_output=True, text=True,
                          check=True).stdout.strip()


def synthetic_repo(root):
    """main: a buggy add() (parent); branch agent/fix: the fix + a new test; merged with --no-ff -> (repo, case)."""
    repo = pathlib.Path(root) / "origin"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    sh(repo.parent, "init", "-q", "-b", "main", str(repo))
    (repo / "src/calc.py").write_text(BUGGY)
    (repo / "tests/test_calc.py").write_text(OLD_TEST)
    (repo / "tests/test_other.py").write_text(OTHER_TEST)
    (repo / ".gitignore").write_text(".venv\n__pycache__/\n")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", "base")
    parent = sh(repo, "rev-parse", "HEAD")
    sh(repo, "checkout", "-q", "-b", "agent/fix")
    (repo / "src/calc.py").write_text(FIXED)
    (repo / "tests/test_calc.py").write_text(NEW_TEST)
    sh(repo, "commit", "-q", "-am", "fix add")
    head = sh(repo, "rev-parse", "HEAD")
    sh(repo, "checkout", "-q", "main")
    sh(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #9 from x/agent/fix", "agent/fix")
    merge = sh(repo, "rev-parse", "HEAD")
    case = {"id": "calc-add", "title": "add() adds", "kind": "bugfix", "pr": 9, "parent": parent, "merge": merge,
            "task": "add() in src/calc.py subtracts instead of adding. Fix it and add a test for it.",
            "hidden": ["tests/test_calc.py"], "regression": ["tests/test_other.py"]}
    return repo, case, head


def unjailed(cmd, **kw):
    """subprocess.run without the jail prefix (setpriv + bwrap ... --): scoring logic on hosts without bwrap."""
    if cmd and cmd[0] == evalbox.SETPRIV:
        cmd = cmd[cmd.index("--") + 1:]
    return subprocess.run(cmd, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.case, self.head = synthetic_repo(self.tmp)


class TestCases(unittest.TestCase):
    def test_case_file_valid_and_mixed(self):
        self.assertEqual(coding.validate_cases(DATA), [])
        self.assertTrue(4 <= len(DATA["cases"]) <= 6)
        kinds = {c["kind"] for c in DATA["cases"]}
        self.assertEqual(kinds, set(coding.KINDS))  # a bug fix, a small feature and a docs+code change
        for c in DATA["cases"]:
            self.assertNotIn(c["merge"][:7], c["task"])  # the task never names the future commit

    def test_cases_match_history_when_present(self):
        # Only where this clone has the commits (a shallow CI checkout may not).
        for c in DATA["cases"]:
            if not coding.has_object(ROOT, c["merge"]):
                self.skipTest("this clone doesn't have the cases' merge commits")
            self.assertEqual(coding.history(ROOT, c), [], c["id"])

    def test_validator_catches_problems(self):
        good = dict(DATA["cases"][0])
        bad = {"version": 1, "cases": [
            dict(good, id="a1", kind="refactor"),
            dict(good, id="a1"),
            dict(good, id="b1", parent="abc"),
            dict(good, id="c1", task="fix it"),
            dict(good, id="d1", hidden=["host/bin/x"]),
            dict(good, id="e1", hidden=["tests/support.py"]),
            dict(good, id="f1", regression=good["hidden"]),
        ]}
        problems = "\n".join(coding.validate_cases(bad))
        for want in ("kind must be", "repeated id", "parent must be a full commit SHA", "no task text",
                     "hidden must list", "no tests/test_*.py module", "regression module is also hidden"):
            self.assertIn(want, problems)
        self.assertEqual(coding.validate_cases({"version": 1, "cases": []}), ["no cases"])

    def test_modules(self):
        self.assertEqual(coding.modules(["tests/test_a.py", "tests/support.py", "tests/fixtures/x.json"]), ["test_a"])

    def test_rules_are_the_dev_job_rules_plus_the_eval_notes(self):
        text = coding.instructions()
        self.assertIn("# Background dev job", text)
        self.assertIn(f"branch `{coding.BRANCH}` of {coding.REPO_NAME}", text)
        self.assertNotIn("{BRANCH}", text)
        self.assertIn("evaluation sandbox", text)
        self.assertIn("python -m unittest", text)


class TestHistory(Base):
    def test_good_case(self):
        self.assertEqual(coding.history(self.repo, self.case), [])

    def test_hidden_must_be_the_prs_tests(self):
        problems = coding.history(self.repo, dict(self.case, hidden=["tests/test_other.py"]))
        self.assertIn("hidden should be the PR's tests/ changes: tests/test_calc.py", problems[0])

    def test_parent_must_be_first_parent(self):
        problems = coding.history(self.repo, dict(self.case, parent=self.head))
        self.assertIn("isn't the merge's first parent", problems[0])

    def test_missing_commit(self):
        problems = coding.history(self.repo, dict(self.case, merge="f" * 40))
        self.assertIn("isn't in", problems[0])

    def test_missing_regression_module(self):
        problems = coding.history(self.repo, dict(self.case, regression=["tests/test_nope.py"]))
        self.assertIn("regression modules missing before the PR", problems[0])


class TestIsolation(Base):
    """The agent's copy: the parent's files only, in a new repo with nothing of the real history."""

    def copy(self):
        dest = self.tmp / "copy"
        base = coding.make_copy(self.repo, self.case, dest)
        return dest, base

    def test_copy_has_parent_tree_and_nothing_else(self):
        dest, base = self.copy()
        self.assertEqual((dest / "src/calc.py").read_text(), BUGGY)
        self.assertEqual((dest / "tests/test_calc.py").read_text(), OLD_TEST)  # the parent's version
        self.assertNotIn("HIDDEN-MARKER", "".join(f.read_text() for f in dest.rglob("*.py")))
        self.assertEqual(sh(dest, "rev-list", "--all").split(), [base])
        self.assertNotIn(base, (self.case["parent"], self.case["merge"], self.head))
        self.assertEqual(sh(dest, "remote"), "")
        self.assertEqual(sh(dest, "for-each-ref", "--format=%(refname)"), f"refs/heads/{coding.BRANCH}")
        for sha in (self.case["merge"], self.head, self.case["parent"]):
            self.assertFalse(coding.has_object(dest, sha))
        hidden_blob = sh(self.repo, "rev-parse", f"{self.case['merge']}:tests/test_calc.py")
        self.assertFalse(coding.has_object(dest, hidden_blob))
        self.assertEqual(coding.leaks(self.repo, self.case, dest), [])

    def test_leaks_are_caught(self):
        dest, _ = self.copy()
        sh(dest, "remote", "add", "origin", str(self.repo))
        sh(dest, "fetch", "-q", "origin")
        (dest / "tests/test_calc.py").write_text(NEW_TEST)
        problems = "\n".join(coding.leaks(self.repo, self.case, dest))
        for want in ("has a git remote", "other refs", "more than one commit", "the merge commit",
                     "the PR head", "the merged tests/test_calc.py is in the copy's objects",
                     "the merged tests/test_calc.py is in the copy"):
            self.assertIn(want, problems)

    def test_alternates_caught(self):
        dest, _ = self.copy()
        (dest / ".git/objects/info").mkdir(parents=True, exist_ok=True)
        (dest / ".git/objects/info/alternates").write_text(str(self.repo / ".git/objects") + "\n")
        self.assertIn("borrows objects", "\n".join(coding.leaks(self.repo, self.case, dest)))

    def test_runtime_has_only_what_provider_chat_needs(self):
        runtime = coding.build_runtime(self.tmp / "runtime")
        files = sorted(str(f.relative_to(runtime)) for f in runtime.rglob("*") if f.is_file())
        self.assertEqual(files, sorted(coding.RUNTIME_FILES))
        for rel in coding.RUNTIME_FILES:  # every listed file exists in host/ (a rename must update the list)
            self.assertTrue((ROOT / "host" / rel).is_file(), rel)
        dest, _ = self.copy()
        self.assertEqual(coding.leaks(self.repo, self.case, dest, runtime), [])
        (runtime / "lib/devjobs").mkdir(parents=True)
        (runtime / "lib/devjobs/dev_jobs.py").write_text("x")
        self.assertIn("more than it needs", "\n".join(coding.leaks(self.repo, self.case, dest, runtime)))

    def test_runtime_never_has_a_file_the_pr_changed(self):
        dest, _ = self.copy()
        runtime = coding.build_runtime(self.tmp / "runtime")
        (runtime / "src").mkdir()
        shutil.copy(self.repo / "src/calc.py", runtime / "src/calc.py")
        case = dict(self.case)
        with mock.patch.object(coding, "changed_paths", return_value=["host/lib/common.sh", "tests/test_calc.py"]):
            problems = coding.leaks(self.repo, case, dest, runtime)
        self.assertIn("the provider runtime has host/lib/common.sh, which the PR changed", problems)
        with mock.patch.object(coding, "changed_paths", return_value=["host/lib/common.sh"]):
            self.assertIn("changed a provider runtime file", "\n".join(coding.history(self.repo, self.case)))

    def test_jail_hides_and_binds(self):
        args = evalbox.jail(rw=[self.tmp / "copy"], ro=[self.tmp / "missing"], hide=[self.tmp, "/nonexistent"],
                            net=False)
        self.assertEqual(args[:2], [evalbox.BWRAP, "--die-with-parent"])
        self.assertIn("--unshare-net", args)
        self.assertEqual(args[args.index("--tmpfs") + 1], str(self.tmp))
        self.assertNotIn("/nonexistent", args)
        self.assertNotIn(str(self.tmp / "missing"), args)  # absent paths aren't bound
        self.assertEqual(args[-1], "--")
        # Nested hidden dirs collapse into the outer one.
        args = evalbox.jail(hide=[self.tmp, self.repo])
        self.assertEqual(args.count("--tmpfs"), 1)
        self.assertNotIn("--unshare-net", evalbox.jail(hide=[self.tmp]))
        # A hidden file becomes an empty one; a file inside a hidden dir needs nothing more.
        f = self.tmp / "key.json"
        f.write_text("secret")
        args = evalbox.jail(hide=[f])
        self.assertEqual(args[args.index("/dev/null") - 1:args.index("/dev/null") + 2], ["--ro-bind", "/dev/null", str(f)])
        self.assertNotIn("/dev/null", evalbox.jail(hide=[self.tmp, f]))

    def test_hidden_dirs_cover_deployed_code_and_secrets(self):
        hidden = {str(h) for h in coding.hidden_dirs(self.repo)}
        for d in ("/usr/local/bin", "/usr/local/lib/remote-agent", "/etc/remote-agent", "/run/user", "/srv/agent", "/tmp",
                  str(pathlib.Path.home()), str(self.repo.resolve())):
            self.assertIn(d, hidden)
        for d in coding.MUST_HIDE:  # each one there is under a hidden dir (/opt/* only exists on the host)
            if not os.path.exists(d):
                continue
            self.assertTrue(any(d == h or d.startswith(h.rstrip("/") + "/") for h in hidden), d)

    def box(self, name, claude_dir=None):
        runtime = coding.build_runtime(self.tmp / "runtime")
        traces = self.tmp / "traces"
        with mock.patch.dict(os.environ, {"RA_TRACES": str(traces), "RA_GATEWAY_CLIENT_FILE": ""}):
            box = coding.CodingSandbox(self.tmp / ("box-" + name.replace(":", "-")), run.agent(name), self.case,
                                       NOW, "UTC", runtime, claude_dir, real_bin=self.tmp / "nobin",
                                       repo=self.repo).build()
            return box, box.jail_args(), traces

    def test_turn_jail_binds_only_what_the_agent_needs(self):
        box, args, traces = self.box("claude", self.tmp / "claude")
        binds = [args[i + 1] for i, a in enumerate(args) if a == "--bind"]
        self.assertEqual(sorted(binds), sorted([str(box.root), str(traces / "turns"), str(traces / "tools"),
                                                str(self.tmp / "claude")]))
        self.assertNotIn(coding.GATEWAY_CLIENT, args)  # claude never sees the gateway key
        _, args, _ = self.box("local:deepseek-pro")
        ro = [args[i + 1] for i, a in enumerate(args) if a == "--ro-bind"]
        if os.path.exists(coding.GATEWAY_CLIENT):
            self.assertIn(coding.GATEWAY_CLIENT, ro)  # a gateway agent gets its key file back

    def test_claude_hook_runs_from_the_runtime(self):
        """The tool trace hook in the coding sandbox's settings.json points into the bound runtime, never the
        runner's (hidden) clone."""
        box, args, _ = self.box("claude", self.tmp / "claude")
        settings = json.loads((self.tmp / "claude/settings.json").read_text())
        cmds = [h["command"] for v in settings.get("hooks", {}).values() for m in v for h in m.get("hooks", [])]
        self.assertTrue(cmds)
        hook = str((box.ra_root / "providers/claude/tool_hook.py").resolve())
        self.assertTrue(all(hook in c for c in cmds), cmds)
        self.assertNotIn(str(ROOT), " ".join(cmds))
        ro = [args[i + 1] for i, a in enumerate(args) if a == "--ro-bind"]
        self.assertIn(str(box.ra_root.resolve()), ro)


class TestScoring(Base):
    def agent_tree(self, fixed, add_test=False):
        dest = self.tmp / "copy"
        coding.make_copy(self.repo, self.case, dest)
        if fixed:
            (dest / "src/calc.py").write_text(FIXED)
        if add_test:
            (dest / "tests/test_calc.py").write_text(OLD_TEST + "\n    def test_add_own(self):\n"
                                                                "        self.assertEqual(calc.add(1, 1), 2)\n")
        base = coding.export_tree(self.repo, self.case["parent"], self.tmp / "base")
        return dest, base

    def score(self, fixed, add_test=False, result=None):
        dest, base = self.agent_tree(fixed, add_test)
        return coding.score(self.repo, self.case, dest, base, self.tmp / "score", result or {"error": None},
                            run=unjailed)

    def test_unfixed_tree_fails_hidden_tests(self):
        checks, details = self.score(False)
        self.assertFalse(scoring.passed(checks))
        hidden = checks[0]
        self.assertEqual((hidden["name"], hidden["ok"], hidden["detail"]), ("hidden tests pass", False, "1 of 2 failed"))
        self.assertTrue(checks[1]["ok"])  # the regression module still passes
        self.assertEqual(details["diff"]["lines"], 0)

    def test_fixed_tree_passes_and_counts_the_diff(self):
        checks, details = self.score(True, add_test=True)
        self.assertTrue(scoring.passed(checks), checks)
        self.assertEqual(details["hidden"]["ran"], 2)
        self.assertEqual(details["diff"]["code_lines"], 2)  # one line removed, one added
        self.assertGreater(details["diff"]["test_lines"], 0)
        self.assertEqual(details["diff"]["paths"], ["src/calc.py", "tests/test_calc.py"])
        extra = [c for c in checks if c["name"] == "added or changed tests"][0]
        self.assertEqual((extra["ok"], extra["required"]), (True, False))
        # The agent's own test is replaced by the hidden one in the scored copy, never in its tree.
        self.assertIn("HIDDEN-MARKER", (self.tmp / "score/tree/tests/test_calc.py").read_text())
        self.assertNotIn("HIDDEN-MARKER", (self.tmp / "copy/tests/test_calc.py").read_text())

    def test_overlay_never_follows_the_agents_symlinks(self):
        dest, _ = self.agent_tree(True)
        outside = self.tmp / "outside"
        outside.mkdir()
        shutil.rmtree(dest / "tests")
        (dest / "tests").symlink_to(outside)
        tree = coding.snapshot(dest, self.tmp / "snap")
        coding.overlay(self.repo, self.case, tree)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((tree / "tests").is_symlink())
        self.assertIn("HIDDEN-MARKER", (tree / "tests/test_calc.py").read_text())
        # A hidden file the agent made a directory, or a link to a file outside, is replaced too.
        tree2 = coding.snapshot(dest, self.tmp / "snap2")
        (tree2 / "tests").unlink()
        (tree2 / "tests/test_calc.py").mkdir(parents=True)
        coding.overlay(self.repo, self.case, tree2)
        self.assertTrue((tree2 / "tests/test_calc.py").is_file())
        target = outside / "victim.py"
        target.write_text("keep")
        tree3 = coding.snapshot(dest, self.tmp / "snap3")
        (tree3 / "tests").unlink()
        (tree3 / "tests").mkdir()
        (tree3 / "tests/test_calc.py").symlink_to(target)
        coding.overlay(self.repo, self.case, tree3)
        self.assertEqual(target.read_text(), "keep")

    def test_turn_error_fails_the_case(self):
        checks, _ = self.score(True, result={"error": "the turn took longer than the eval's timeout"})
        self.assertFalse(scoring.passed(checks))

    def test_broken_regression_fails(self):
        dest, base = self.agent_tree(True)
        (dest / "src/calc.py").write_text(FIXED.replace("return a * b", "return a * b + 1"))
        checks, _ = coding.score(self.repo, dict(self.case, hidden=["tests/test_calc.py"]), dest, base,
                                 self.tmp / "score", {"error": None}, run=unjailed)
        names = {c["name"]: c["ok"] for c in checks}
        self.assertFalse(names["existing tests still pass"])

    def test_verify_fails_before_passes_after(self):
        out = coding.verify(self.repo, self.case, self.tmp / "verify", run=unjailed)
        self.assertEqual(out["problems"], [])
        self.assertFalse(out["before"]["hidden"]["ok"])
        self.assertTrue(out["after"]["hidden"]["ok"])
        self.assertTrue(out["before"]["regression"]["ok"])
        # A case whose tests already pass before the PR is caught.
        case = dict(self.case, hidden=["tests/test_calc.py"])
        with mock.patch.object(coding, "overlay"):  # leaves the parent's (passing) test in place
            out = coding.verify(self.repo, case, self.tmp / "verify2", run=unjailed)
        self.assertIn("the hidden tests already pass before the PR", "\n".join(out["problems"]))

    def test_parse_unittest(self):
        self.assertEqual(coding.parse_unittest("....\n---\nRan 4 tests in 0.1s\n\nOK (skipped=1)\n"),
                         {"ran": 4, "failed": 0, "skipped": 1, "ok": True})
        self.assertEqual(coding.parse_unittest("Ran 9 tests in 1s\n\nFAILED (failures=2, errors=1)\n"),
                         {"ran": 9, "failed": 3, "skipped": 0, "ok": False})
        self.assertEqual(coding.parse_unittest("Traceback ...\nImportError: x\n"),
                         {"ran": 0, "failed": 0, "skipped": 0, "ok": False})

    def test_test_timeout(self):
        def slow(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 1)
        res = coding.run_tests(self.repo, ["test_calc"], self.tmp / "t", run=slow)
        self.assertEqual((res["ok"], res["timed_out"]), (False, True))
        self.assertEqual(coding.test_detail(res), "the tests timed out")

    def test_tests_run_jailed_without_network(self):
        seen = []

        def fake(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "Ran 1 test in 0s\n\nOK\n")
        coding.run_tests(self.repo, ["test_calc"], self.tmp / "t", repo=self.repo, run=fake)
        cmd = seen[0]
        self.assertEqual(cmd[:3], [evalbox.SETPRIV, "--no-new-privs", evalbox.BWRAP])
        self.assertIn("--unshare-net", cmd)
        tmpfs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--tmpfs"]
        self.assertTrue(any(str(self.repo).startswith(t) for t in tmpfs))  # the runner's clone is hidden


@unittest.skipUnless(os.path.exists(evalbox.SETPRIV) and evalbox.jail_works() is None,
                     "needs setpriv and a working bwrap (user namespaces)")
class TestRealJail(Base):
    """A fake provider in the real jail: it can edit its copy, can't see the runner's clone or other homes."""

    def test_provider_sees_only_its_copy(self):
        runtime = self.tmp / "runtime"
        (runtime / "lib").mkdir(parents=True)
        shutil.copy(ROOT / "host/lib/common.sh", runtime / "lib/common.sh")
        secret = self.tmp / "owner-secret"
        secret.mkdir()
        (secret / "token").write_text("s3cret")
        support.write_provider(runtime, "fake", (
            "provider_chat() {\n  cat >/dev/null\n"
            "  sed -i 's/a - b/a + b/' \"$RA_WORKDIR/src/calc.py\"\n"
            f"  repo=no; [ -e '{self.repo}/src/calc.py' ] && repo=yes\n"
            f"  sec=no; [ -e '{secret}/token' ] && sec=yes\n"
            "  hist=$(git -C \"$RA_WORKDIR\" rev-list --all | wc -l)\n"
            "  jq -nc --arg r \"$repo\" --arg s \"$sec\" --arg h \"$hist\" --arg w \"$RA_WORKDIR\" "
            "'{session_id: null, text: \"repo=\\($r) secret=\\($s) commits=\\($h) wd=\\($w)\", error: null}'\n}\n"))
        agent = type("A", (), {"name": "fake", "provider": "fake", "settings": {}, "alias": None})()
        with mock.patch.object(coding, "hidden_dirs", return_value=[self.repo, secret]):
            box = coding.CodingSandbox(self.tmp / "box", agent, self.case, NOW, "UTC", runtime,
                                       real_bin=self.tmp / "nobin", repo=self.repo).build()
            res = coding.run_turn(box, "t_" + "7" * 16, 60)
            self.assertIsNone(res["error"], res)
            self.assertIn("repo=no secret=no commits=1", res["reply"])
            self.assertIn(f"wd={box.copy}", res["reply"])
            base = coding.export_tree(self.repo, self.case["parent"], self.tmp / "base")
            checks, details = coding.score(self.repo, self.case, box.copy, base, self.tmp / "score", res)
        self.assertTrue(scoring.passed(checks), checks)
        self.assertEqual(details["diff"]["code_lines"], 2)


@unittest.skipUnless(os.path.exists(evalbox.SETPRIV) and evalbox.jail_works() is None,
                     "needs setpriv and a working bwrap (user namespaces)")
class TestJailVisibility(Base):
    """selftest's probe: in a real jail, nothing of MUST_HIDE (deployed code, root tools, secrets) shows."""

    def test_probe_finds_what_isnt_hidden(self):
        deployed = self.tmp / "opt/remote-agent"
        (deployed / "lib").mkdir(parents=True)
        (deployed / "lib/answer.py").write_text("fixed = True\n")
        key = self.tmp / "etc/key.json"
        key.parent.mkdir()
        key.write_text("{}")
        with mock.patch.object(coding, "MUST_HIDE", (str(deployed), str(key))), \
                mock.patch.object(coding, "hidden_dirs", return_value=[self.repo]):
            self.assertEqual(set(coding.jail_visible(self.repo)) & {str(deployed), str(key)}, {str(deployed), str(key)})
        with mock.patch.object(coding, "MUST_HIDE", (str(deployed), str(key))), \
                mock.patch.object(coding, "hidden_dirs", return_value=[self.repo, self.tmp / "opt", key]):
            self.assertNotIn(str(deployed), coding.jail_visible(self.repo))
            self.assertNotIn(str(key), coding.jail_visible(self.repo))

    def test_this_hosts_jail_hides_everything(self):
        self.assertEqual(coding.jail_visible(self.repo), [])

    def test_selftest_refuses_a_leaky_jail(self):
        with mock.patch.object(coding, "jail_visible", return_value=["/opt/remote-agent"]), \
                mock.patch.object(coding, "venv_dir", return_value=self.tmp):
            self.assertIn("/opt/remote-agent", coding.selftest(self.repo))


class TestRunner(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(run, "CLAUDE_DIR", self.tmp / "claude")
        p.start()
        self.addCleanup(p.stop)
        client = self.tmp / "model-gateway.json"
        client.write_text(json.dumps({"base_url": "http://127.0.0.1:39200/v1", "api_key": "k",
                                      "aliases": {"deepseek-pro": None}, "trace_header": "x-ra-trace-id"}))
        p = mock.patch.dict(os.environ, {"RA_GATEWAY_CLIENT_FILE": str(client)})
        p.start()
        self.addCleanup(p.stop)

    def fake_turn(self, fix):
        def turn(box, trace_id, timeout_s):
            self.assertGreater(timeout_s, 30 * 60)  # coding turns get far more than the chat track's 20 min
            self.assertEqual(json.loads(box.config.read_text())["settings"]["local_turn_timeout_minutes"], "45")
            if fix:
                (box.copy / "src/calc.py").write_text(FIXED)
            return {"reply": "## Why\nadd() subtracted\n## What\n- src/calc.py", "error": None, "unavailable": None,
                    "metrics": {}, "session_id": "s1", "wall_ms": 61000, "calls": [], "reads": {}}
        return turn

    def run_case(self, fix):
        runtime = coding.build_runtime(self.tmp / "run/runtime/host")
        with mock.patch.object(coding, "REPO", self.repo), mock.patch.object(coding, "venv_dir", return_value=None):
            return run.run_coding_case(run.agent("local:deepseek-pro"), self.case, self.tmp / "run", runtime,
                                       coding.TURN_TIMEOUT_MIN, self.fake_turn(fix), unjailed)

    def test_pass_and_trace_event_without_content(self):
        row = self.run_case(True)
        self.assertEqual(row["outcome"], "pass", row["checks"])
        self.assertEqual(row["diff"]["code_lines"], 2)
        self.assertTrue(row["tests"]["hidden"]["ok"])
        # local:<alias> -> a directory without ":", which would split PATH and PYTHONPATH in the sandbox.
        self.assertTrue((self.tmp / "run/sandbox/local-deepseek-pro/calc-add/home").is_dir())
        events = [json.loads(x) for f in pathlib.Path(os.environ["RA_TRACES"], "turns").glob("*.jsonl")
                  for x in f.read_text().splitlines()]
        mine = [e for e in events if e.get("trace_id") == row["trace_id"]]
        self.assertEqual(len(mine), 1)
        self.assertEqual((mine[0]["entry"], mine[0]["provider"], mine[0]["outcome"]), ("eval", "local", "ok"))
        self.assertNotIn("subtracted", json.dumps(mine[0]))

    def test_score_dir_outside_the_sandbox(self):
        def turn(box, trace_id, timeout_s):
            (box.root / "score").mkdir()  # the agent could plant this; scoring must not trip on it
            (box.copy / "src/calc.py").write_text(FIXED)
            return {"reply": "", "error": None, "metrics": {}, "wall_ms": 1000, "calls": []}
        runtime = coding.build_runtime(self.tmp / "run/runtime/host")
        with mock.patch.object(coding, "REPO", self.repo), mock.patch.object(coding, "venv_dir", return_value=None):
            row = run.run_coding_case(run.agent("claude"), self.case, self.tmp / "run", runtime, 45, turn, unjailed)
        self.assertEqual(row["outcome"], "pass", row["checks"])
        self.assertTrue((self.tmp / "run/score/claude/calc-add/tree/tests/test_calc.py").is_file())

    def test_scoring_error_is_a_row_not_a_crash(self):
        runtime = coding.build_runtime(self.tmp / "run/runtime/host")
        with mock.patch.object(coding, "REPO", self.repo), mock.patch.object(coding, "venv_dir", return_value=None), \
                mock.patch.object(coding, "score", side_effect=OSError("special file")):
            row = run.run_coding_case(run.agent("local:deepseek-pro"), self.case, self.tmp / "run", runtime, 45,
                                      self.fake_turn(True), unjailed)
        self.assertEqual(row["outcome"], "error")
        self.assertEqual(row["error"], "scoring failed (OSError)")
        self.assertEqual(row["diff"]["lines"], 0)

    def test_fail_when_unfixed(self):
        row = self.run_case(False)
        self.assertEqual(row["outcome"], "fail")
        self.assertIn("1 of 2 failed", [c["detail"] for c in row["checks"] if c["name"] == "hidden tests pass"][0])

    def test_leaky_copy_is_skipped(self):
        runtime = coding.build_runtime(self.tmp / "run/runtime/host")
        with mock.patch.object(coding, "REPO", self.repo), mock.patch.object(coding, "venv_dir", return_value=None), \
                mock.patch.object(coding, "leaks", return_value=["the copy has a git remote"]):
            turn = mock.Mock()
            row = run.run_coding_case(run.agent("claude"), self.case, self.tmp / "run", runtime, 45, turn, unjailed)
        turn.assert_not_called()
        self.assertEqual(row["outcome"], "skipped")
        self.assertIn("isolation check failed", row["error"])

    def test_cmd_run_coding_and_report(self):
        out = self.tmp / "out"
        rows = [{"agent": "local:deepseek-pro", "provider": "local", "alias": "deepseek-pro", "case": "calc-add",
                 "trace_id": "t_" + "8" * 16, "outcome": "pass", "wall_ms": 300000, "metrics": {}, "reply": "",
                 "calls": [], "checks": [{"kind": "tests", "name": "hidden tests pass", "ok": True,
                                          "required": True, "detail": "2 passed"}],
                 "diff": {"files": 1, "lines": 2, "code_lines": 2, "test_lines": 0, "paths": ["src/calc.py"]},
                 "tests": {"hidden": {"ran": 2, "failed": 0}}},
                {"agent": "claude", "provider": "claude", "alias": None, "case": "calc-add",
                 "trace_id": "t_" + "9" * 16, "outcome": "fail", "wall_ms": 120000,
                 "metrics": {"total_cost_usd": 0.42}, "reply": "", "calls": [],
                 "checks": [{"kind": "tests", "name": "hidden tests pass", "ok": False, "required": True,
                             "detail": "1 of 2 failed"}],
                 "diff": {"files": 1, "lines": 4, "code_lines": 4, "test_lines": 0, "paths": ["src/calc.py"]},
                 "tests": {"hidden": {"ran": 2, "failed": 1}}}]
        cases = self.tmp / "cases.json"
        cases.write_text(json.dumps({"version": 1, "cases": [self.case]}))
        written, orig_write = [], run.write_run
        with mock.patch.object(coding, "selftest", return_value=None), \
                mock.patch.object(coding, "history", return_value=[]), \
                mock.patch.object(run, "readiness", return_value=None), \
                mock.patch.object(run, "run_coding_case", side_effect=rows) as rc, \
                mock.patch.object(run, "write_run", side_effect=lambda d, m, r, partial=False: (
                    written.append((len(r), m, partial)), orig_write(d, m, r, partial))), \
                mock.patch.object(run, "gateway_usage", return_value={"t_" + "8" * 16: {
                    "calls": 12, "input_tokens": 90000, "output_tokens": 4000, "cost_usd": 0.031, "errors": 0}}), \
                mock.patch("builtins.print"):
            code = run.main(["--coding-cases-file", str(cases), "run", "--track", "coding",
                             "--agents", "local:deepseek-pro,claude", "--out", str(out)])
        self.assertEqual(code, 0)
        self.assertEqual(rc.call_count, 2)
        self.assertEqual(len(written), 3)  # after each case (partial), then the final one
        self.assertEqual([w[2] for w in written], [True, True, False])
        self.assertEqual(rc.call_args[0][4], coding.TURN_TIMEOUT_MIN)
        lines = (out / "results.jsonl").read_text().splitlines()
        meta = json.loads(lines[0])["meta"]
        self.assertEqual((meta["track"], meta["cases"]), ("coding", ["calc-add"]))
        saved = [json.loads(x) for x in lines[1:]]
        self.assertEqual(saved[0]["cost_usd"], 0.031)  # the gateway's model_call events, as in the chat track
        self.assertEqual(saved[1]["cost_usd"], 0.42)
        text = (out / "report.md").read_text()
        self.assertFalse(scoring.has_table(text))
        self.assertIn("**Cases passed** → 1/1", text)
        self.assertIn("**Hidden tests** → 2/2 passed", text)
        self.assertIn("**Cost** → $0.031 all cases", text)
        self.assertIn("✗ hidden tests pass (1 of 2 failed)", text)
        self.assertIn("2 code + 0 test lines in 1 files", text)
        (out / "report.md").unlink()
        with mock.patch("builtins.print"):
            run.main(["report", str(out)])
        self.assertEqual((out / "report.md").read_text(), text)

    def test_chat_track_stays_the_default(self):
        with mock.patch.object(run.evalbox, "selftest", return_value="x"), mock.patch.object(run, "run_case"), \
                mock.patch.object(run, "cmd_run_coding") as coding_run, mock.patch("sys.stderr"):
            self.assertEqual(run.main(["run", "--agents", "luna", "--out", str(self.tmp / "o")]), 1)
        coding_run.assert_not_called()

    def test_cmd_run_coding_stops_without_a_jail(self):
        with mock.patch.object(coding, "selftest", return_value="bwrap can't create its sandbox here"), \
                mock.patch.object(run, "run_coding_case") as rc, mock.patch("sys.stderr"):
            code = run.main(["run", "--track", "coding", "--agents", "claude", "--out", str(self.tmp / "o")])
        self.assertEqual(code, 1)
        rc.assert_not_called()

    def test_verify_command(self):
        cases = self.tmp / "cases.json"
        cases.write_text(json.dumps({"version": 1, "cases": [self.case]}))
        printed = []
        orig = coding.run_tests
        with mock.patch.object(coding, "REPO", self.repo), mock.patch.object(coding, "selftest", return_value=None), \
                mock.patch.object(coding, "venv_dir", return_value=None), \
                mock.patch.object(coding, "run_tests", side_effect=lambda *a, **k: orig(*a, **dict(k, run=unjailed))), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            code = run.main(["--coding-cases-file", str(cases), "verify", "--track", "coding",
                             "--out", str(self.tmp / "v")])
        self.assertEqual(code, 0, printed)
        self.assertTrue(re.match(r"✓ calc-add \(PR #9\) · before 1 of 2 failed · after 2 passed", printed[0]),
                        printed)


if __name__ == "__main__":
    unittest.main()
