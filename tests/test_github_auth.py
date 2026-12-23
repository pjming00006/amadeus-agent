"""host/lib/devjobs/github_auth.py: which GitHub identity a dev job gets (App, PR token, none). No network."""

import io
import unittest
import urllib.error
from unittest import mock

import support  # (sys.path, env scrub)

support.stub_boto3()
from devjobs import dev_jobs  # noqa: E402
from devjobs import github_auth  # noqa: E402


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

    def test_polling_honors_retry_after_and_exhausted_budget_during_auth(self):
        secrets = {github_auth.APP_ID_PARAM: "1", github_auth.APP_KEY_PARAM: "key", github_auth.TOKEN_PARAM: "pat"}
        for status, headers, delay in (
            (429, {"Retry-After": "75"}, 75),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1120"}, 120),
            (403, {}, 60),
        ):
            error = urllib.error.HTTPError("url", status, "", headers, io.BytesIO(b"secondary rate limit"))
            with mock.patch.object(github_auth, "ssm_secret", secrets.get), \
                    mock.patch.object(github_auth, "app_jwt", return_value="jwt"), \
                    mock.patch.object(github_auth, "time") as clock, \
                    mock.patch("urllib.request.urlopen", side_effect=error) as request:
                clock.monotonic.return_value = 10
                clock.time.return_value = 1000
                with self.assertRaises(github_auth.GitHubRateLimited) as caught:
                    github_auth.GitHubAuth("owner/repo", polling=True)
                self.assertEqual(caught.exception.retry_at, 10 + delay)
                self.assertEqual(request.call_count, 1)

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


class GitHubPrLookupTest(unittest.TestCase):
    """GitHub.open_pr_for / last_comment (continued dev jobs) against a fake github_request."""

    def gh(self, answers):
        self.paths = []

        def request(method, url, token, body=None):
            self.paths.append((method, url))
            return answers.get(url.split("?")[0].removeprefix("/repos/owner/repo"))
        auth = mock.Mock(token=lambda: "t")
        p = mock.patch.object(github_auth, "github_request", request)
        p.start()
        self.addCleanup(p.stop)
        return github_auth.GitHub(auth, "owner/repo")

    def test_open_pr_for_looks_up_the_head_branch_of_this_repo(self):
        gh = self.gh({"/pulls": [{"number": 49}]})
        self.assertEqual(gh.open_pr_for("agent/x-abc123"), {"number": 49})
        self.assertEqual(self.paths, [("GET", "/repos/owner/repo/pulls?head=owner%3Aagent%2Fx-abc123&state=open")])
        self.assertIsNone(self.gh({"/pulls": []}).open_pr_for("agent/x-abc123"))

    def test_last_comment_is_the_newest_review_or_comment(self):
        gh = self.gh({"/pulls/49/reviews": [{"body": "old review", "submitted_at": "2026-11-28T10:00:00Z"},
                                            {"body": "", "submitted_at": "2026-11-30T10:00:00Z"}],
                      "/issues/49/comments": [{"body": "newer note", "created_at": "2026-11-29T10:00:00Z"}]})
        self.assertEqual(gh.last_comment(49), "newer note")
        self.assertEqual(gh.last_comment(49, "newer"), "old review")
        self.assertIsNone(self.gh({}).last_comment(49))

    def test_unmerged_closure_history_pairs_close_and_reopen_across_pages(self):
        gh = self.gh({})
        closed = {"event": "closed", "created_at": "2026-12-05T01:00:00Z"}
        reopened = {"event": "reopened", "created_at": "2026-12-06T01:00:00Z"}
        pages = [[{"event": "labeled"}] * 99 + [closed],
                 [reopened, {"event": "merged"},
                  {"event": "closed", "created_at": "2026-12-07T01:00:00Z"}]]
        with mock.patch.object(gh, "call", side_effect=pages) as call:
            self.assertEqual(gh.unmerged_closure_windows(49), [(closed["created_at"], reopened["created_at"])])
        self.assertEqual(call.call_args_list, [
            mock.call("GET", "/issues/49/events?per_page=100&page=1"),
            mock.call("GET", "/issues/49/events?per_page=100&page=2"),
        ])

    def test_review_post_includes_the_reviewed_commit(self):
        gh = self.gh({})
        with mock.patch.object(github_auth, "github_request") as request:
            gh.comment(49, "Verdict", commit_id="reviewed-sha")
        request.assert_called_once_with("POST", "/repos/owner/repo/pulls/49/reviews", "t",
                                        {"event": "COMMENT", "body": "Verdict", "commit_id": "reviewed-sha"})


if __name__ == "__main__":
    unittest.main()
