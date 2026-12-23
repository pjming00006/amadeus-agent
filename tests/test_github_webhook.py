"""The wake-bot Lambda's GitHub webhook (terraform/modules/wake-bot/src/github_webhook.py): POST /github ->
one delayed, coalesced {"command": "pr_rescan"} on the chat queue for lib/devjobs/pr_sync.py.

- signature: X-Hub-Signature-256 good / bad / missing; a rotated secret is read again once
- cheap refusals before any SSM read: method, rate limit, size, event name, signature format, allowlist
- event filtering: push to the default branch; pull_request opened / reopened / ready_for_review / closed /
  synchronize / converted_to_draft, or a submitted pull_request_review, on a same-repo agent/* branch;
  ping -> pong; the rest acknowledged, dropped
- coalescing: one message per repo per DELAY s (DelaySeconds=DELAY); never wakes the host
- activity log: every request one "github webhook" event (started / noop / refused / failed), metadata only,
  refusals capped; accepted ones carry the trace id the bridge's scan event uses
- Terraform: the secret is Lambda-only, the allowlist reaches the Lambda; make github-webhook exists
"""

import hashlib
import hmac
import json
import os
import re
import types
import unittest
from unittest import mock

from botocore.exceptions import ClientError

import support

support.stub_boto3()

SECRET = "s3cret-value"
REPO = "owner/remote-agent"


def sign(body, key=SECRET):
    return "sha256=" + hmac.new(key.encode(), body, hashlib.sha256).hexdigest()


def push(ref="refs/heads/main", repo=REPO):
    return {"ref": ref, "repository": {"full_name": repo, "default_branch": "main"}}


def pull(action, branch="agent/x-abc123", repo=REPO, head_repo=None):
    return {"action": action, "repository": {"full_name": repo, "default_branch": "main"},
            "pull_request": {"number": 7, "title": "Secret title",
                             "head": {"ref": branch, "repo": {"full_name": head_repo or repo}}}}


class WebhookTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.update(INSTANCE_ID="i-1", SECRETS_PREFIX="/ra/secrets", ALLOWED_USER_IDS="42",
                          CHAT_QUEUE_URL="https://sqs/q")
        support.add_wake_bot_src()
        import github_webhook
        import handler
        cls.h, cls.gw = handler, github_webhook

    def setUp(self):
        h, gw = self.h, self.gw
        self.sent, self.records, self.secret_reads, self.started = [], [], [], []
        self.secrets = {"github-webhook-secret": SECRET}
        saved = {k: getattr(h, k) for k in ("sqs", "ec2", "instance", "CHAT_QUEUE_URL", "secret")}
        self.addCleanup(lambda: [setattr(h, k, v) for k, v in saved.items()])
        h.CHAT_QUEUE_URL = "https://sqs/q"
        h.sqs = types.SimpleNamespace(send_message=lambda **kw: self.sent.append(kw))
        h.ec2 = types.SimpleNamespace(start_instances=lambda **kw: self.started.append(kw))
        h.instance = lambda: self.fail("the webhook must not look at or wake the host")

        def secret(name):
            self.secret_reads.append(name)
            return self.secrets.get(name)
        h.secret = secret
        for name in ("_hits", "_refused"):
            getattr(gw, name).clear()
        gw._last_rescan.clear()
        h._secret_rechecked.clear()
        p = mock.patch.object(gw.activity, "record", lambda *a, **k: self.records.append(a))
        p.start()
        self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"GITHUB_WEBHOOK_REPOS": f"{REPO},owner/Other"})
        env.start()
        self.addCleanup(env.stop)
        self.now = 1000.0

    def post(self, payload, event="push", signature=None, body=None, method="POST", delivery="1b2c3d4e-0000-1111"):
        raw = body if body is not None else json.dumps(payload).encode()
        headers = {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery, "Content-Type": "application/json",
                   "X-Hub-Signature-256": sign(raw) if signature is None else signature}
        self.now += 0.001
        event_ = {"rawPath": "/github", "body": raw.decode(), "headers": headers,
                  "requestContext": {"http": {"method": method}}}
        with mock.patch.object(self.gw.time, "time", lambda: self.now):
            return self.h.handler(event_, None)

    def outcome(self):
        return self.records[-1][2], self.records[-1][6].get("reason")

    # --- signature ---

    def test_good_signature_queues_one_delayed_rescan(self):
        r = self.post(push())
        self.assertEqual((r["statusCode"], r["body"]), (202, "queued"))
        (msg,) = self.sent
        self.assertEqual((msg["QueueUrl"], msg["DelaySeconds"]), ("https://sqs/q", self.gw.DELAY))
        body = json.loads(msg["MessageBody"])
        self.assertEqual({k: body[k] for k in ("command", "repo", "event")},
                         {"command": "pr_rescan", "repo": REPO, "event": "push"})
        self.assertRegex(body["trace_id"], r"^t_[0-9a-f]{16}$")
        source, action, outcome, rid, actor, subject, details = self.records[-1]
        self.assertEqual((source, action, outcome, rid, actor), ("github", "webhook", "started", "1b2c3d4e-0000-1111",
                                                                 "system"))
        self.assertEqual(details["trace_id"], body["trace_id"])
        self.assertEqual(self.started, [])  # never wakes the host

    def test_failed_nightly_validate_on_main_is_stored_and_queued(self):
        run = {"id": 333, "run_attempt": 1, "head_sha": "a" * 40, "head_branch": "main", "event": "schedule",
               "path": ".github/workflows/validate.yml", "conclusion": "failure", "pull_requests": []}
        payload = {"repository": {"full_name": REPO, "default_branch": "main"},
                   "action": "completed", "workflow_run": run}
        with mock.patch.object(self.gw, "store_completion", return_value=True) as store:
            self.assertEqual(self.post(payload, "workflow_run")["body"], "queued")
        message = json.loads(self.sent[0]["MessageBody"])
        store.assert_called_once_with(message)
        self.assertEqual(message["command"], "ci_run")
        self.assertEqual([message["run"][key] for key in ("event", "branch", "conclusion", "pr_numbers")],
                         ["schedule", "main", "failure", []])

    def test_workflow_completion_preserves_distinct_attempts(self):
        stored = {}

        def put_object(**obj):
            self.assertEqual(obj["IfNoneMatch"], "*")
            key = obj["Key"]
            if key in stored:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
            stored[key] = json.loads(obj["Body"])
            return {"ETag": "receipt"}

        s3 = types.SimpleNamespace(put_object=put_object)
        patch = mock.patch.object(self.gw.activity, "s3", return_value=s3)
        patch.start()
        self.addCleanup(patch.stop)
        run = {"id": 333, "run_attempt": 1, "head_sha": "a" * 40, "name": "validate", "head_branch": "agent/test",
               "path": ".github/workflows/validate.yml", "conclusion": "failure", "pull_requests": [{"number": 7}],
               "display_title": "No PR text in the queue"}
        payload = {"repository": {"full_name": REPO}, "action": "completed", "workflow_run": run}
        self.assertEqual(self.post(payload, "workflow_run", signature=sign(b"other"))["statusCode"], 401)
        self.assertEqual(self.post(dict(payload, action="requested"), "workflow_run")["body"], "ignored")
        self.assertEqual(self.post(payload, "workflow_run")["body"], "queued")
        self.assertEqual(self.post(payload, "workflow_run")["body"], "coalesced")
        run.update(run_attempt=2, conclusion="success")
        self.assertEqual(self.post(payload, "workflow_run")["body"], "queued")
        self.assertEqual(self.post(push())["body"], "queued")
        first, second = [json.loads(item["MessageBody"]) for item in self.sent[:2]]
        self.assertEqual((first["command"], first["run"]["pr_numbers"], first["run"]["attempt"]), ("ci_run", [7], 1))
        self.assertEqual((second["run"]["attempt"], second["run"]["conclusion"]), (2, "success"))
        self.assertNotIn("No PR text", json.dumps(first))
        self.assertNotEqual(first["trace_id"], second["trace_id"])
        self.assertEqual(stored, {f"ci-completions/{REPO}/333/1.json": first,
                                  f"ci-completions/{REPO}/333/2.json": second})
        run.update(run_attempt=3)
        self.h.sqs.send_message = mock.Mock(side_effect=OSError)
        self.assertEqual(self.post(payload, "workflow_run")["body"], "stored")
        self.assertIn(f"ci-completions/{REPO}/333/3.json", stored)
        with mock.patch.object(s3, "put_object", side_effect=OSError):
            run.update(run_attempt=4)
            self.assertEqual(self.post(payload, "workflow_run")["statusCode"], 502)
        self.h.sqs.send_message.assert_called_once()
        conflict = ClientError({"Error": {"Code": "ConditionalRequestConflict"}}, "PutObject")
        with mock.patch.object(s3, "put_object", side_effect=conflict):
            self.assertEqual(self.post(payload, "workflow_run")["statusCode"], 502)
            self.assertEqual(self.outcome(), ("failed", "inbox_write_failed"))
        self.assertEqual(self.post(payload, "workflow_run")["body"], "stored")
        self.assertIn(f"ci-completions/{REPO}/333/4.json", stored)
        self.assertFalse(self.started)

    def test_bad_and_missing_signatures_are_refused(self):
        r = self.post(push(), signature=sign(b"other body"))
        self.assertEqual(r["statusCode"], 401)
        self.assertEqual(self.outcome(), ("refused", "signature"))
        self.assertEqual(self.secret_reads, ["github-webhook-secret"] * 2)  # read again once: a rotation?
        self.secret_reads.clear()
        for bad in ("", "sha1=abc", "sha256=" + "z" * 64, sign(b"x")[:-1]):
            r = self.post(push(), signature=bad)
            self.assertEqual(r["statusCode"], 401, bad)
        self.assertEqual(self.secret_reads, [])  # malformed: refused before any SSM read
        self.assertEqual(self.sent, [])

    def test_a_rotated_secret_works_at_once(self):
        stale = iter(["old-secret"])
        self.h.secret = lambda name: next(stale, SECRET)
        self.assertEqual(self.post(push())["statusCode"], 202)

    def test_bad_signature_flood_rereads_the_secret_once(self):
        for _ in range(5):
            self.assertEqual(self.post(push(), signature=sign(b"other body"))["statusCode"], 401)
        self.assertEqual(self.secret_reads, ["github-webhook-secret"] * 6)  # 5 cached reads + 1 re-read
        self.assertEqual(len(self.h._secret_rechecked), 1)

    def test_no_secret_yet_is_not_setup(self):
        self.secrets = {}
        r = self.post(push())
        self.assertEqual(r["statusCode"], 503)
        self.assertEqual(self.outcome(), ("refused", "not_setup"))
        self.assertEqual(self.sent, [])

    def test_compare_digest(self):
        self.assertIn("hmac.compare_digest", (support.ROOT / "terraform/modules/wake-bot/src/github_webhook.py")
                      .read_text())
        self.assertTrue(self.gw.signature_ok(b"x", sign(b"x"), SECRET))
        self.assertFalse(self.gw.signature_ok(b"x", sign(b"x"), None))

    # --- cheap refusals ---

    def test_cheap_refusals_never_read_the_secret(self):
        cases = [({"method": "GET"}, 405, "method"), ({"event": "issues"}, 400, "event"),
                 ({"body": b"x" * (self.gw.MAX_BODY + 1)}, 413, "too_large"),
                 ({"body": b"not json"}, 400, "payload")]
        for kw, status, reason in cases:
            r = self.post(push(), **kw)
            self.assertEqual((r["statusCode"], self.outcome()), (status, ("refused", reason)), kw.keys())
        r = self.post(push(repo="someone/else"))
        self.assertEqual((r["statusCode"], self.outcome()), (403, ("refused", "repo")))
        self.assertIsNone(self.records[-1][6].get("repo"))  # an unverified, unlisted name isn't recorded
        self.assertEqual(self.secret_reads, [])

    def test_rate_limited_and_refusals_capped(self):
        with mock.patch.object(self.gw, "RATE_MAX", 3):
            for _ in range(3):
                self.post(push(), event="issues")
            r = self.post(push())
        self.assertEqual(r["statusCode"], 429)
        self.assertEqual(self.outcome(), ("refused", "rate_limit"))
        self.records.clear()
        with mock.patch.object(self.gw, "REFUSED_MAX", 2):
            self.gw._refused.clear()
            for _ in range(5):
                self.post(push(), event="issues")
        self.assertEqual(len(self.records), 2)  # the rest only printed

    # --- event filtering ---

    def test_push_only_to_the_default_branch(self):
        r = self.post(push("refs/heads/agent/x-abc123"))
        self.assertEqual((r["statusCode"], self.outcome()), (202, ("noop", "not_default")))
        self.post(push("refs/tags/v1"))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.post(push())["body"], "queued")

    def test_pull_request_actions(self):
        for action in self.gw.PR_ACTIONS:
            self.gw._last_rescan.clear()
            r = self.post(pull(action), event="pull_request")
            self.assertEqual(r["body"], "queued", action)
        self.assertEqual(len(self.sent), 6)
        for payload, reason in ((pull("labeled"), "action"), (pull("edited"), "action"),
                                (pull("opened", branch="feature/x"), "not_agent_branch"),
                                (pull("opened", head_repo="fork/remote-agent"), "fork")):
            self.gw._last_rescan.clear()
            r = self.post(payload, event="pull_request")
            self.assertEqual((r["statusCode"], self.outcome()), (202, ("noop", reason)))
        self.assertEqual(len(self.sent), 6)
        self.assertNotIn("Secret title", json.dumps(self.records))  # metadata only

    def test_ping(self):
        r = self.post({"zen": "Keep it simple.", "repository": {"full_name": REPO}}, event="ping")
        self.assertEqual((r["statusCode"], r["body"]), (200, "pong"))
        self.assertEqual(self.records[-1][2], "noop")
        self.assertEqual(self.sent, [])

    def test_allowlist_ignores_case(self):
        self.assertEqual(self.post(push(repo="OWNER/other"))["statusCode"], 202)
        self.assertEqual(self.gw.allowed_repos({"GITHUB_WEBHOOK_REPOS": "a/b, bad name ,C/D"}), {"a/b", "c/d"})

    # --- coalescing ---

    def test_a_burst_is_one_rescan(self):
        self.post(push())
        self.post(pull("closed"), event="pull_request")
        self.post(pull("synchronize"), event="pull_request")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([r[2] for r in self.records], ["started", "noop", "noop"])
        self.assertEqual(self.records[-1][6]["reason"], "coalesced")
        self.post(push(repo="owner/other"))  # another repo: its own rescan
        self.assertEqual(len(self.sent), 2)
        self.now += self.gw.DELAY  # the delayed message has been read by now
        self.post(push())
        self.assertEqual(len(self.sent), 3)

    def test_unmerged_close_is_delivered_during_coalesced_close_and_reopen(self):
        self.post(push())
        closure = pull("closed")
        closure["pull_request"].update(merged=False, closed_at="2026-12-07T01:00:00Z")
        self.assertEqual(self.post(closure, event="pull_request")["body"], "queued")
        self.assertEqual(self.post(pull("reopened"), event="pull_request")["body"], "coalesced")
        closure["pull_request"]["merged"] = True
        self.assertEqual(self.post(closure, event="pull_request")["body"], "coalesced")
        delayed, immediate = self.sent
        self.assertEqual((delayed["DelaySeconds"], immediate["DelaySeconds"]), (self.gw.DELAY, 0))
        self.assertEqual(json.loads(immediate["MessageBody"])["unmerged_close"], {"number": 7, "at": 1796605200})
        self.assertEqual(self.records[-3][2], "started")
        self.assertEqual(self.started, [])

    def test_a_submitted_review_goes_straight_to_the_host_with_its_pr_and_commit(self):
        def review(action="submitted", commit="a" * 40, **kw):
            return dict(pull(action, **kw), review={"id": 31, "commit_id": commit, "state": "commented",
                                                    "body": "Secret finding"})
        self.post(push())
        self.assertEqual(self.post(review(), event="pull_request_review")["body"], "queued")
        delayed, immediate = self.sent
        self.assertEqual((delayed["DelaySeconds"], immediate["DelaySeconds"]), (self.gw.DELAY, 0))
        message = json.loads(immediate["MessageBody"])
        self.assertEqual((message["command"], message["review"]),
                         ("pr_rescan", {"number": 7, "id": 31, "commit": "a" * 40}))
        self.assertNotIn("Secret", immediate["MessageBody"] + str(self.records))
        for payload, reason in ((review("edited"), "action"), (review(branch="feature"), "not_agent_branch"),
                                (review(head_repo="other/fork"), "fork"), (review(commit="main"), "review")):
            self.assertEqual(self.post(payload, event="pull_request_review")["body"], "ignored")
            self.assertEqual(self.outcome(), ("noop", reason))
        self.assertEqual((len(self.sent), self.started), (2, []))

    def test_a_refused_queue_is_failed_and_not_coalesced(self):
        def broken(**kw):
            raise OSError("SQS down")
        self.h.sqs = types.SimpleNamespace(send_message=broken)
        r = self.post(push())
        self.assertEqual((r["statusCode"], self.outcome()), (502, ("failed", "OSError")))
        self.h.sqs = types.SimpleNamespace(send_message=lambda **kw: self.sent.append(kw))
        self.assertEqual(self.post(push())["body"], "queued")

    def test_every_request_is_recorded(self):
        self.post(push())
        self.post(push(), signature="")
        self.post(push("refs/heads/x"))
        self.assertEqual([r[:3] for r in self.records], [("github", "webhook", o) for o in ("started", "refused",
                                                                                          "noop")])


class SetupTest(unittest.TestCase):
    def test_the_secret_is_lambda_only(self):
        chat = (support.ROOT / "terraform/modules/wake-bot/chat.tf").read_text()
        only = re.search(r"lambda_only_secrets\s*=\s*\[([^\]]*)\]", chat).group(1)
        self.assertIn('"github-webhook-secret"', only)

    def test_the_allowlist_reaches_the_lambda(self):
        main = (support.ROOT / "terraform/modules/wake-bot/main.tf").read_text()
        self.assertIn('GITHUB_WEBHOOK_REPOS = join(",", var.github_webhook_repos)', main)
        prod = (support.ROOT / "terraform/envs/prod/main.tf").read_text()
        self.assertIn("github_webhook_repos = var.github_webhook_repos != null", prod)

    def test_make_target(self):
        make = (support.ROOT / "Makefile").read_text()
        self.assertIn("github-webhook: host-ids", make)
        script = (support.ROOT / "scripts/wake-setup.sh").read_text()
        for needle in ("github-webhook) setup_github_webhook", "$url/github", "application/json", "Pushes",
                       "Pull requests", "Pull request reviews"):
            self.assertIn(needle, script)


if __name__ == "__main__":
    unittest.main()
