"""Offline tests for the wake bot's /deploy (terraform/modules/wake-bot/src/deploy.py):
fake SSM, GitHub, CodeBuild and Telegram. No network, no AWS.
"""

import json
import os
import sys
import types
import unittest

import support

support.add_wake_bot_src()


class ParameterNotFound(Exception):
    pass


class FakeSSM:
    exceptions = types.SimpleNamespace(ParameterNotFound=ParameterNotFound)

    def __init__(self):
        self.params = {}

    def get_parameter(self, Name, WithDecryption=False):
        if Name not in self.params:
            raise ParameterNotFound(Name)
        return {"Parameter": {"Value": self.params[Name]}}


class FakeCodeBuild:
    def __init__(self):
        self.builds = []
        self.error = None

    def start_build(self, **kw):
        if self.error:
            raise self.error
        self.builds.append(kw)


SSM = FakeSSM()
CODEBUILD = FakeCodeBuild()


def fake_client(name, *a, **k):
    return {"ssm": SSM, "codebuild": CODEBUILD}.get(name)


os.environ.update({
    "INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42",
    "DEPLOY_PROJECT": "agent-deploy", "DEPLOY_PARAMETERS": "/agent-deploy", "DEPLOY_REPO": "o/r",
    "GITHUB_TOKEN_PARAMETER": "/agent/secrets/github-pr-token",
})
sys.modules["boto3"] = types.SimpleNamespace(client=fake_client)
import handler  # noqa: E402
import deploy  # noqa: E402

HEAD = "a" * 40
LAST = "b" * 40
OLD = "c" * 40


def commit(sha, msg):
    return {"sha": sha, "commit": {"message": msg}}


class FakeGitHub:
    def __init__(self):
        self.head = commit(HEAD, "Add <deploy> buttons & docs\n\nbody")
        self.compare = {"status": "ahead", "ahead_by": 2,
                        "commits": [commit("1" * 40, "first"), commit(HEAD, "second")]}
        self.fail = False
        self.calls = []

    def get(self, path, token):
        self.calls.append((path, token))
        if self.fail:
            raise OSError("boom")
        if path == "commits/main":
            return self.head
        if path == f"compare/{LAST}...{HEAD}":
            return self.compare
        raise AssertionError(path)


class DeployTest(unittest.TestCase):
    def setUp(self):
        SSM.params = {"/agent-deploy/last-sha": LAST, "/agent/secrets/github-pr-token": "tok"}
        CODEBUILD.builds, CODEBUILD.error = [], None
        deploy._token.clear()
        self.gh = FakeGitHub()
        self.tg = []
        self._orig = (deploy.github_get, handler.telegram_api)
        deploy.github_get = self.gh.get
        handler.telegram_api = lambda method, **p: self.tg.append((method, p)) or {"ok": True}

    def tearDown(self):
        deploy.github_get, handler.telegram_api = self._orig

    def reply(self, text="/deploy"):
        return json.loads(deploy.do_deploy(text, 7)["body"])

    # --- /deploy reply ---

    def test_overview_shows_head_commits_and_buttons(self):
        r = self.reply()
        self.assertEqual(r["parse_mode"], "HTML")
        text = r["text"]
        self.assertTrue(text.startswith("🚀 <b>Deploy main</b>\nMain: <b>aaaaaaa</b> Add &lt;deploy&gt; buttons &amp; docs"),
                        text)
        self.assertIn("Last deploy: bbbbbbb", text)
        self.assertIn(f"<code>{HEAD}</code>", text)
        self.assertLess(text.index("• second"), text.index("• first"))  # newest first
        self.assertIn(f"compare/{LAST}...{HEAD}", text)
        row = r["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["callback_data"] for b in row], [f"deploy:{HEAD}", f"deploy:{HEAD}:now"])
        self.assertEqual([b["text"] for b in row], ["Deploy aaaaaaa", "Deploy aaaaaaa Now"])
        for b in row:
            self.assertLessEqual(len(b["callback_data"].encode()), 64)
        self.assertEqual(self.gh.calls[0][1], "tok")

    def test_overview_nothing_new(self):
        SSM.params["/agent-deploy/last-sha"] = HEAD
        text = self.reply()["text"]
        self.assertIn("Nothing new since the last deploy.", text)
        self.assertEqual(len(self.gh.calls), 1)  # no compare call

    def test_overview_caps_subjects(self):
        self.gh.compare = {"status": "ahead", "ahead_by": 25,
                           "commits": [commit(f"{i:040x}", f"c{i}") for i in range(25)]}
        text = self.reply()["text"]
        self.assertEqual(text.count("• "), 10)
        self.assertIn("• c24", text)
        self.assertNotIn("• c14", text)
        self.assertIn("…and 15 more", text)

    def test_overview_without_previous_deploy(self):
        del SSM.params["/agent-deploy/last-sha"]
        r = self.reply()
        self.assertIn("No Telegram deploy yet", r["text"])
        self.assertIn("reply_markup", r)

    def test_falls_back_without_token(self):
        del SSM.params["/agent/secrets/github-pr-token"]
        r = self.reply()
        self.assertNotIn("reply_markup", r)
        self.assertNotIn("parse_mode", r)
        self.assertTrue(r["text"].startswith("🚀 Deploy\nLast deploy: bbbbbbb\n"), r["text"])
        self.assertEqual(r["entities"], [{"type": "bold", "offset": 0, "length": 9}])
        self.assertIn("no GitHub token", r["text"])

    def test_falls_back_when_github_fails(self):
        self.gh.fail = True
        r = self.reply()
        self.assertNotIn("reply_markup", r)
        self.assertIn("GitHub lookup failed (OSError)", r["text"])

    def test_typed_sha_still_works(self):
        r = self.reply("/deploy ABCDEF1 now")
        self.assertIn("Deploying abcdef1", r["text"])
        env = {e["name"]: e["value"] for e in CODEBUILD.builds[0]["environmentVariablesOverride"]}
        self.assertEqual(env, {"SHA": "abcdef1", "NOW": "1", "CHAT_ID": "7"})
        self.assertEqual(self.reply("/deploy xyz")["text"], f"ℹ️ /deploy\n{deploy.USAGE}")
        self.assertEqual(self.reply("/deploy abcdef1 later")["text"], f"ℹ️ /deploy\n{deploy.USAGE}")

    # --- button taps ---

    def tap(self, data, user=42):
        cq = {"id": "q1", "from": {"id": user}, "data": data,
              "message": {"message_id": 5, "chat": {"id": 7}, "text": "main is at aaaaaaa"}}
        return handler.handle_telegram(
            {"body": json.dumps({"callback_query": cq})},
            {"x-telegram-bot-api-secret-token": "s"})

    def route(self):
        handler._secrets["telegram-webhook-secret"] = "s"

    def test_tap_deploys_exact_sha_and_removes_buttons(self):
        self.route()
        r = json.loads(self.tap(f"deploy:{HEAD}:now")["body"])
        env = {e["name"]: e["value"] for e in CODEBUILD.builds[0]["environmentVariablesOverride"]}
        self.assertEqual(env, {"SHA": HEAD, "NOW": "1", "CHAT_ID": "7"})
        self.assertEqual(r["method"], "editMessageText")
        self.assertNotIn("reply_markup", r)  # buttons gone
        self.assertIn("Deploying aaaaaaa", r["text"])
        self.assertNotIn("older than main", r["text"])
        self.assertEqual(self.tg[0][0], "answerCallbackQuery")

    def test_tap_on_older_message_says_so(self):
        self.route()
        r = json.loads(self.tap(f"deploy:{OLD}")["body"])
        env = {e["name"]: e["value"] for e in CODEBUILD.builds[0]["environmentVariablesOverride"]}
        self.assertEqual(env["NOW"], "0")
        self.assertIn("older than main", r["text"])

    def test_tap_rejects_strangers_and_bad_data(self):
        self.route()
        for data, user in [(f"deploy:{HEAD}", 99), ("deploy:abc", 42), (f"deploy:{HEAD}:later", 42),
                           (f"deploy:{HEAD.upper()}", 42), (f"deploy:{HEAD}\n", 42)]:
            r = self.tap(data, user)
            self.assertEqual(r["body"], "ok")
        self.assertEqual(CODEBUILD.builds, [])
        self.assertTrue(all(p["text"] == "Not allowed." for _, p in self.tg))

    def test_tap_while_build_running_keeps_buttons(self):
        self.route()
        err = Exception("limit")
        err.response = {"Error": {"Code": "AccountLimitExceededException"}}
        CODEBUILD.error = err
        r = self.tap(f"deploy:{HEAD}")
        self.assertEqual(r["body"], "ok")  # no edit: buttons stay for a retry
        self.assertIn("already running", self.tg[0][1]["text"])

    def test_task_callbacks_still_route_to_tasks(self):
        self.route()
        import tasks
        seen = []
        orig = tasks.handle_callback
        tasks.handle_callback = lambda cq: seen.append(cq["data"]) or handler.http(200, "ok")
        try:
            self.tap("task:on:t1a2b")
        finally:
            tasks.handle_callback = orig
        self.assertEqual(seen, ["task:on:t1a2b"])


if __name__ == "__main__":
    unittest.main()
