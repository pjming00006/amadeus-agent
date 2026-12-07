"""Telegram /deploy ships only commits merged on GitHub (terraform/modules/deployer/check-commits.sh).

A temporary repo and a throwaway GPG key stand in for GitHub's web-flow key: "web merges" are commits by
GitHub <noreply@github.com> signed with it; "pushed" commits are the agent's own, unsigned. Needs git and
gpg (skipped without them); no network. Fails closed when main was rewritten (finding H2): last-sha missing
or no longer on main, a rollback off its first-parent line, and deploy.sh's SSM read (only ParameterNotFound
means "first deploy").
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest

import support

DEPLOYER = support.ROOT / "terraform/modules/deployer"
CHECK = DEPLOYER / "check-commits.sh"
WEB_FLOW = {
    "5DE3E0509C47EA3CF04A42D34AEE18F83AFDEB23",  # 2017, expired 2024-01-16
    "968479A1AFF927E37D1A566BB5690EEEBB952194",  # 2024, current
}
GITHUB = {"GIT_COMMITTER_NAME": "GitHub", "GIT_COMMITTER_EMAIL": "noreply@github.com"}
AGENT = {"GIT_COMMITTER_NAME": "remote-agent", "GIT_COMMITTER_EMAIL": "agent@example.com"}


def run(args, cwd=None, env=None, check=True):
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, check=check)


@unittest.skipUnless(shutil.which("git") and shutil.which("gpg"), "needs git and gpg")
class CommitCheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ra-deploy-check-")
        cls.keys = {}
        for name in ("github", "impostor"):
            home = os.path.join(cls.tmp, f"gnupg-{name}")
            os.mkdir(home, 0o700)
            env = {**os.environ, "GNUPGHOME": home}
            run(["gpg", "--batch", "--passphrase", "", "--quick-gen-key", "GitHub <noreply@github.com>",
                 "ed25519", "sign", "never"], env=env)
            fpr = [ln.split(":")[9] for ln in run(["gpg", "--with-colons", "--list-keys"], env=env).stdout.splitlines()
                   if ln.startswith("fpr:")][0]
            keyring = os.path.join(cls.tmp, f"{name}.asc")
            with open(keyring, "w") as f:
                f.write(run(["gpg", "--armor", "--export", fpr], env=env).stdout)
            cls.keys[name] = (home, fpr, keyring)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def setUp(self):
        self.repo = tempfile.mkdtemp(dir=self.tmp)
        self.git("init", "-q", "-b", "main")
        self.n = 0

    def git(self, *args, env=None, key=None):
        e = {**os.environ, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com", **AGENT, **(env or {})}
        opts = ["-c", "commit.gpgsign=false"]
        if key:
            home, fpr, _ = self.keys[key]
            e["GNUPGHOME"] = home
            opts = ["-c", "commit.gpgsign=true", "-c", f"user.signingkey={fpr}"]
        return run(["git", *opts, *args], cwd=self.repo, env=e).stdout.strip()

    def commit(self, subject, env=None, key=None):
        self.n += 1
        with open(os.path.join(self.repo, "f"), "w") as f:
            f.write(str(self.n))
        self.git("add", "f")
        self.git("commit", "-q", "-m", subject, env=env, key=key)
        return self.git("rev-parse", "HEAD")

    def web_commit(self, subject):
        return self.commit(subject, env=GITHUB, key="github")

    def pushed(self, subject):
        """A commit the agent pushed straight to main."""
        return self.commit(subject)

    def web_merge(self, branch_subject):
        """A PR merge on GitHub: a branch with an agent commit, merged with --no-ff, signed as web-flow."""
        branch = f"pr{self.n}"
        self.git("checkout", "-q", "-b", branch)
        self.pushed(branch_subject)
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", f"Merge {branch_subject}", branch, env=GITHUB, key="github")
        return self.git("rev-parse", "HEAD")

    def check(self, target, last="", allowed="", keyring="github", main="main", cwd=None):
        env = {**os.environ, "ALLOWED": allowed}
        env.pop("GNUPGHOME", None)
        p = run(["bash", str(CHECK), self.keys[keyring][2], target, last, main], cwd=cwd or self.repo, env=env,
                check=False)
        return p.returncode, p.stdout.strip().splitlines()

    # --- forward deploys ---

    def test_all_web_merged_passes(self):
        last = self.web_commit("base")
        self.web_merge("feature one")
        self.web_commit("squash merge")
        head = self.web_merge("feature two")
        rc, out = self.check(head, last)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out, [f"Merged on GitHub: every commit since {last[:7]}"])

    def test_pushed_commit_in_the_middle_is_refused(self):
        last = self.web_commit("base")
        self.web_merge("feature one")
        bad = self.pushed("sneak in a change")
        head = self.web_merge("feature two")
        rc, out = self.check(head, last)
        self.assertEqual(rc, 1)
        self.assertEqual(out, [f"{bad[:7]} sneak in a change"])

    def test_signed_tip_does_not_cover_unsigned_first_parent(self):
        last = self.web_commit("base")
        bad = self.pushed("pushed to main")
        head = self.web_commit("squash merge on top")  # first parent: the pushed commit
        rc, out = self.check(head, last)
        self.assertEqual(rc, 1)
        self.assertEqual(out, [f"{bad[:7]} pushed to main"])

    def test_refuses_every_bad_commit_newest_first(self):
        last = self.web_commit("base")
        one = self.pushed("one")
        two = self.pushed("two")
        rc, out = self.check(two, last)
        self.assertEqual((rc, out), (1, [f"{two[:7]} two", f"{one[:7]} one"]))

    def test_signed_by_another_key_or_committer_is_refused(self):
        last = self.web_commit("base")
        impostor = self.commit("signed, but not by web-flow", env=GITHUB, key="impostor")
        self.assertEqual(self.check(impostor, last)[0], 1)
        self.git("reset", "-q", "--hard", last)
        wrong_committer = self.commit("web-flow key, other committer", key="github")
        self.assertEqual(self.check(wrong_committer, last)[0], 1)

    def test_allowed_commits_pass(self):
        last = self.web_commit("base")
        bad = self.pushed("owner hotfix")
        head = self.web_commit("merge")
        self.assertEqual(self.check(head, last, allowed=f"{'f' * 40} {bad}")[0], 0)
        self.assertEqual(self.check(head, last, allowed=bad[:7])[0], 1)  # full SHAs only

    # --- rollback, redeploy, first deploy, rewritten main ---

    def test_rollback_checks_the_target_itself(self):
        # Put enough history after the matches in rev-list output to expose an early pipe close.
        commit = "commit refs/heads/main\ncommitter a <a@example.com> 0 +0000\ndata 0\n\n"
        subprocess.run(["git", "fast-import", "--quiet"], cwd=self.repo, input=commit * 32768,
                       text=True, capture_output=True, check=True)
        good = self.web_commit("good")
        bad = self.pushed("pushed")
        last = self.web_commit("merge")
        rc, out = self.check(good, last)
        self.assertEqual((rc, out), (0, ["Merged on GitHub: the commit itself (rollback)"]))
        self.assertEqual(self.check(bad, last), (1, [f"{bad[:7]} pushed"]))

    def test_rollback_off_the_first_parent_line_is_refused(self):
        self.web_commit("base")
        last = self.web_merge("feature")
        pr_side = self.git("rev-parse", f"{last}^2")  # a commit inside the merged PR
        rc, out = self.check(pr_side, last)
        self.assertEqual(rc, 3)
        self.assertEqual(out[0], f"{pr_side[:7]} isn't on main's first-parent line before the last deploy "
                                 f"({last[:7]}).")
        self.assertIn("make deploy", out[1])

    def test_pr_side_commit_merged_after_the_last_deploy_is_refused(self):
        base = self.web_commit("base")
        self.git("checkout", "-q", "-b", "pr")
        with open(os.path.join(self.repo, "g"), "w") as f:
            f.write("side")
        self.git("add", "g")
        self.git("commit", "-q", "-m", "written before the last deploy")
        side = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        last = self.web_commit("deployed")
        self.git("merge", "-q", "--no-ff", "-m", "Merge pr", "pr", env=GITHUB, key="github")
        self.assertNotEqual(base, side)
        self.assertEqual(self.check(side, last)[0], 3)

    def test_redeploy_checks_the_target_itself(self):
        last = self.web_commit("merge")
        self.assertEqual(self.check(last, last), (0, ["Merged on GitHub: the commit itself (redeploy)"]))

    def test_first_deploy_checks_the_target(self):
        self.pushed("old history")
        head = self.web_commit("merge")
        self.assertEqual(self.check(head), (0, ["Merged on GitHub: the commit itself (first deploy)"]))
        bad = self.pushed("pushed")
        self.assertEqual(self.check(bad), (1, [f"{bad[:7]} pushed"]))

    def test_missing_last_is_refused(self):
        """last-sha set but nowhere (not in the clone, not on origin): fail closed, not "first deploy"."""
        head = self.web_commit("merge")
        rc, out = self.check(head, "e" * 40)
        self.assertEqual(rc, 3)
        self.assertEqual(out, ["main was rewritten: the last deploy (eeeeeee) is gone from GitHub.",
                               "Review main, then deploy from the laptop (make deploy) and run make deploy-mark "
                               "SHA=<sha>."])
        self.assertEqual(self.check(head, "not-a-sha")[0], 3)
        self.assertEqual(self.check(head, "--upload-pack=touch x")[0], 3)

    def test_rewritten_main_is_refused(self):
        """The H2 attack: main force-pushed without last-sha, then a web merge on top of the pushed commit."""
        base = self.web_commit("base")
        last = self.web_commit("deployed, then dropped from main")
        self.git("reset", "-q", "--hard", base)
        self.pushed("force-pushed")
        head = self.web_merge("any PR")  # signed by GitHub; its first parent is the pushed commit
        rc, out = self.check(head, last)
        self.assertEqual(rc, 3)
        self.assertEqual(out[0], f"main was rewritten: it no longer contains the last deploy ({last[:7]}).")
        # Even when the target itself is on the old line: main is what counts.
        self.assertEqual(self.check(base, last)[0], 3)

    def test_main_reset_behind_the_last_deploy_is_refused(self):
        good = self.web_commit("good")
        last = self.web_commit("deployed")
        self.git("reset", "-q", "--hard", good)
        self.assertEqual(self.check(good, last)[0], 3)

    def clone(self, *args):
        """A clone of self.repo (as origin); the check runs in it like deploy.sh's /tmp/src."""
        dest = tempfile.mkdtemp(dir=self.tmp)
        run(["git", "clone", "-q", *args, f"file://{self.repo}", dest])
        return dest

    def test_last_only_on_origin_is_fetched(self):
        """A shallow clone lacks last-sha: the check fetches it (with history) instead of skipping it."""
        last = self.web_commit("deployed")
        self.web_merge("feature one")
        head = self.web_merge("feature two")
        src = self.clone("--depth", "1", "--no-single-branch")
        self.assertNotEqual(run(["git", "cat-file", "-e", f"{last}^{{commit}}"], cwd=src, check=False).returncode, 0)
        rc, out = self.check(head, last, main="origin/main", cwd=src)
        self.assertEqual((rc, out), (0, [f"Merged on GitHub: every commit since {last[:7]}"]))

    def test_last_fetched_from_another_ref_but_not_on_main_is_refused(self):
        """Branches holding last-sha deleted, but GitHub still serves it (e.g. refs/pull/*): still not on main."""
        base = self.web_commit("base")
        last = self.web_commit("deployed")
        self.git("update-ref", "refs/pull/1/head", last)
        self.git("reset", "-q", "--hard", base)
        head = self.web_commit("merge")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        src = self.clone()
        rc, out = self.check(head, last, main="origin/main", cwd=src)
        self.assertEqual(rc, 3)
        self.assertEqual(out[0], f"main was rewritten: it no longer contains the last deploy ({last[:7]}).")

    # --- the vendored keys ---

    def test_vendored_web_flow_keys_are_pinned(self):
        home = tempfile.mkdtemp(dir=self.tmp)
        os.chmod(home, 0o700)
        out = run(["gpg", "--show-keys", "--with-colons", str(DEPLOYER / "web-flow.gpg")],
                  env={**os.environ, "GNUPGHOME": home}).stdout
        fprs = {ln.split(":")[9] for ln in out.splitlines() if ln.startswith("fpr:")}
        self.assertEqual(fprs, WEB_FLOW)
        header = (DEPLOYER / "web-flow.gpg").read_text().split("-----BEGIN")[0]
        for fpr in WEB_FLOW:
            self.assertIn(fpr, header)

    def test_build_embeds_the_check_and_keys(self):
        main_tf = (DEPLOYER / "main.tf").read_text()
        self.assertIn('file("${path.module}/check-commits.sh")', main_tf)
        self.assertIn('file("${path.module}/web-flow.gpg")', main_tf)
        deploy = (DEPLOYER / "deploy.sh").read_text()
        self.assertIn("bash /tmp/check-commits.sh /tmp/web-flow.gpg", deploy)
        self.assertLess(deploy.index("check-commits.sh"), deploy.index('stage="installing terraform"'))
        self.assertIn('/tmp/web-flow.gpg "$full" "$last" origin/main)', deploy)
        # Exit 3 (main rewritten) stops the deploy with check-commits.sh's own reason.
        self.assertRegex(deploy, r'elif \[ "\$rc" -eq 3 \]; then\n  detail=\$check.*\n  exit 1')


class ReadLastTest(unittest.TestCase):
    """deploy.sh's read_last: empty last-sha only on ParameterNotFound; any other SSM error stops the deploy."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ra-deploy-last-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        src = (DEPLOYER / "deploy.sh").read_text()
        funcs = [re.search(r"^param\(\) \{.*?\}$", src, re.M | re.S)[0],
                 re.search(r"^read_last\(\) \{\n.*?\n\}$", src, re.M | re.S)[0]]
        self.script = "set -euo pipefail\n" + "\n".join(funcs) + '\nread_last; printf "last=[%s]" "$last"\n'
        # deploy.sh's call site exits on failure (with a reason for the result message).
        self.assertRegex(src, r"(?s)\nread_last \|\| \{ detail=\"Can't read the last deploy from SSM.*?exit 1; \}")

    def run_with(self, aws_body):
        aws = os.path.join(self.tmp, "aws")
        with open(aws, "w") as f:
            f.write("#!/bin/sh\n" + aws_body)
        os.chmod(aws, 0o755)
        env = {**os.environ, "PATH": f"{self.tmp}:{os.environ['PATH']}", "PARAM_PREFIX": "/d"}
        return subprocess.run(["bash", "-c", self.script], env=env, capture_output=True, text=True)

    def test_value(self):
        p = self.run_with('[ "$4" = /d/last-sha ] && echo ' + "a" * 40)
        self.assertEqual((p.returncode, p.stdout), (0, f"last=[{'a' * 40}]"))

    def test_missing_last_is_a_first_deploy(self):
        p = self.run_with("echo 'An error occurred (ParameterNotFound) when calling the GetParameter "
                          "operation: ' >&2; exit 254")
        self.assertEqual((p.returncode, p.stdout), (0, "last=[]"))

    def test_ssm_error_fails(self):
        for err in ("An error occurred (AccessDeniedException) when calling the GetParameter operation: no",
                    "An error occurred (ThrottlingException) when calling the GetParameter operation: Rate exceeded",
                    "Could not connect to the endpoint URL"):
            p = self.run_with(f"echo '{err}' >&2; exit 254")
            self.assertNotEqual(p.returncode, 0, err)
            self.assertEqual(p.stdout, "")
            self.assertIn(err, p.stderr)


if __name__ == "__main__":
    unittest.main()
