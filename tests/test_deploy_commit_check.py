"""Telegram /deploy ships only commits merged on GitHub (terraform/modules/deployer/check-commits.sh).

A temporary repo and a throwaway GPG key stand in for GitHub's web-flow key: "web merges" are commits by
GitHub <noreply@github.com> signed with it; "pushed" commits are the agent's own, unsigned. Needs git and
gpg (skipped without them); no network.
"""

import os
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

    def check(self, target, last="", allowed="", keyring="github"):
        env = {**os.environ, "ALLOWED": allowed}
        env.pop("GNUPGHOME", None)
        p = run(["bash", str(CHECK), self.keys[keyring][2], target, last], cwd=self.repo, env=env, check=False)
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
        good = self.web_commit("good")
        bad = self.pushed("pushed")
        last = self.web_commit("merge")
        rc, out = self.check(good, last)
        self.assertEqual((rc, out), (0, ["Merged on GitHub: the commit itself (rollback)"]))
        self.assertEqual(self.check(bad, last), (1, [f"{bad[:7]} pushed"]))

    def test_redeploy_checks_the_target_itself(self):
        last = self.web_commit("merge")
        self.assertEqual(self.check(last, last), (0, ["Merged on GitHub: the commit itself (redeploy)"]))

    def test_first_deploy_or_unknown_last_checks_the_target(self):
        self.pushed("old history")
        head = self.web_commit("merge")
        self.assertEqual(self.check(head)[0], 0)
        self.assertEqual(self.check(head, "e" * 40)[0], 0)
        bad = self.pushed("pushed")
        self.assertEqual(self.check(bad), (1, [f"{bad[:7]} pushed"]))

    def test_rewritten_main_checks_from_the_merge_base(self):
        base = self.web_commit("base")
        last = self.web_commit("deployed, then dropped from main")
        self.git("reset", "-q", "--hard", base)
        bad = self.pushed("force-pushed")
        head = self.web_commit("merge")
        rc, out = self.check(head, last)
        self.assertEqual((rc, out), (1, [f"{bad[:7]} force-pushed"]))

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


if __name__ == "__main__":
    unittest.main()
