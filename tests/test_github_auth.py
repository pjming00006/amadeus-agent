"""host/lib/github_auth.py: which GitHub identity a dev job gets (App, PR token, none). No network."""

import unittest
from unittest import mock

import support  # (sys.path, env scrub)

support.stub_boto3()
import dev_jobs  # noqa: E402
import github_auth  # noqa: E402


class GitHubAuthTest(unittest.TestCase):
    def auth(self, secrets, request=None):
        notes = []
        with mock.patch.object(github_auth, "ssm_secret", secrets.get), \
                mock.patch.object(github_auth, "github_request", request or mock.Mock(side_effect=AssertionError)):
            return github_auth.GitHubAuth("owner/repo", notes.append), notes

    def test_reexported_from_dev_jobs(self):
        self.assertIs(dev_jobs.GitHubAuth, github_auth.GitHubAuth)
        self.assertIs(dev_jobs.GitHub, github_auth.GitHub)

    def test_nothing_in_ssm_means_compare_links(self):
        auth, notes = self.auth({})
        self.assertIsNone(auth.mode)
        self.assertIsNone(auth.token())
        self.assertIsNone(auth.git_identity())
        self.assertIn("compare links", notes[-1])

    def test_pr_token(self):
        auth, notes = self.auth({github_auth.TOKEN_PARAM: "pat-value"})
        self.assertEqual((auth.mode, auth.token()), ("pat", "pat-value"))
        self.assertNotIn("pat-value", " ".join(notes))  # never logged

    def test_app_falls_back_to_the_pr_token(self):
        secrets = {github_auth.APP_ID_PARAM: "1", github_auth.APP_KEY_PARAM: "key", github_auth.TOKEN_PARAM: "pat"}
        failing = mock.Mock(side_effect=github_auth.GitHubError("GitHub GET /repos/owner/repo/installation: 404"))
        with mock.patch.object(github_auth, "app_jwt", return_value="jwt"):
            auth, notes = self.auth(secrets, failing)
        self.assertEqual(auth.mode, "pat")
        self.assertIn("GitHub App unavailable", notes[0])

    def test_app_token_is_scoped_and_reminted(self):
        secrets = {github_auth.APP_ID_PARAM: "1", github_auth.APP_KEY_PARAM: "key"}
        minted = iter(["t1", "t2"])

        def request(method, url, token, body=None):
            if url.endswith("/installation"):
                return {"id": 42}
            if url.endswith("/access_tokens"):
                self.assertEqual(body, {"repositories": ["repo"]})
                return {"token": next(minted)}
            return {"slug": "my-bot"}

        with mock.patch.object(github_auth, "app_jwt", return_value="jwt"):
            auth, _ = self.auth(secrets, request)
            self.assertEqual((auth.mode, auth.slug, auth.token()), ("app", "my-bot", "t1"))
            auth._minted -= github_auth.APP_TOKEN_MAX_AGE + 1
            with mock.patch.object(github_auth, "github_request", request):
                self.assertEqual(auth.token(), "t2")


if __name__ == "__main__":
    unittest.main()
