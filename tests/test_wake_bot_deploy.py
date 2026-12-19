"""Offline tests for the wake bot's /deploy (terraform/modules/wake-bot/src/deploy.py):
fake SSM, GitHub, CodeBuild and Telegram. No network, no AWS.
"""

import json
import os
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

import support
from support import FakeSSM

support.add_wake_bot_src()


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


support.stub_boto3()
with mock.patch.dict(os.environ, {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}):
    import handler
    import deploy
    import telegram_bot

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
        self.known = ["abcdef1" + "0" * 33]

    def get(self, path, token):
        self.calls.append((path, token))
        if self.fail:
            raise OSError("boom")
        if path == "commits/main":
            return self.head
        if path == f"compare/{LAST}...{HEAD}":
            return self.compare
        if path.startswith("commits/"):  # a typed short SHA: GitHub answers with the full one
            short = path.split("/", 1)[1]
            full = next((s for s in self.known if s.startswith(short)), None)
            if not full:
                raise urllib.error.HTTPError(path, 422, "No commit found", None, None)
            return commit(full, "typed")
        raise AssertionError(path)


class DeployTest(unittest.TestCase):
    def setUp(self):
        SSM.params = {"/agent-deploy/last-sha": LAST, "/agent/secrets/github-pr-token": "tok"}
        CODEBUILD.builds, CODEBUILD.error = [], None
        # The Lambda's secret cache re-reads SSM after SECRET_TTL (300 s) of the real monotonic clock, and
        # earlier test files already filled it. On a slow suite run that TTL ran out before this file, so the
        # webhook secret was re-read from this file's SSM (where it isn't) and /deploy lost its buttons.
        # A frozen clock and this test's own cache keep the secret fixed whatever the wall time.
        # Other test modules can import the Lambda before this one. Stub the modules' live bindings.
        self.enterContext(mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": "42"}))
        for target, name, value in ((handler, "ssm", SSM),
                                    (handler, "ALLOWED_USER_IDS", {"42"}),
                                    (deploy, "boto3", types.SimpleNamespace(client=fake_client)),
                                    (deploy, "DEPLOY_PROJECT", "agent-deploy"),
                                    (deploy, "DEPLOY_PARAMETERS", "/agent-deploy"),
                                    (deploy, "DEPLOY_REPO", "o/r"),
                                    (deploy, "GITHUB_TOKEN_PARAMETER", "/agent/secrets/github-pr-token"),
                                    (deploy, "_token", {}),
                                    (handler, "_clock", lambda: 1000.0),
                                    (handler, "_secrets", {"telegram-webhook-secret": "s"}),
                                    (handler, "_secret_read_at", {"telegram-webhook-secret": 1000.0}),
                                    (handler, "_secret_rechecked", {}),
                                    (urllib.request, "urlopen", self.no_network)):
            self.enterContext(mock.patch.object(target, name, value))
        self.gh = FakeGitHub()
        self.tg = []
        self._orig = (deploy.github_get, telegram_bot.telegram_api)
        deploy.github_get = self.gh.get
        telegram_bot.telegram_api = lambda method, **p: self.tg.append((method, p)) or {"ok": True}

    def tearDown(self):
        deploy.github_get, telegram_bot.telegram_api = self._orig

    @staticmethod
    def no_network(*a, **k):
        raise AssertionError("test_wake_bot_deploy must not open a network connection")

    def reply(self, text="/deploy"):
        return json.loads(deploy.do_deploy(text, 7)["body"])

    # --- /deploy reply ---

    def test_overview_shows_head_commits_and_buttons(self):
        r = self.reply()
        self.assertNotIn("parse_mode", r)
        text = r["text"]
        self.assertTrue(text.startswith("🚀 Deploy main\nMain: aaaaaaa"),
                        text)
        self.assertIn("Last deploy: bbbbbbb", text)
        self.assertIn(f"Commit: {HEAD}", text)
        self.assertIn("Subject (unverified): Add <deploy> buttons & docs", text)
        self.assertEqual([e["type"] for e in r["entities"]], ["bold", "expandable_blockquote"])
        self.assertLess(text.index("• second"), text.index("• first"))  # newest first
        self.assertIn(f"compare/{LAST}...{HEAD}", text)
        row = r["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["callback_data"][:-13] for b in row], [f"deploy:d:{HEAD}", f"deploy:n:{HEAD}"])
        self.assertNotEqual(row[0]["callback_data"][-12:], row[1]["callback_data"][-12:])
        self.assertEqual([b["text"] for b in row], ["Deploy aaaaaaa", "Deploy aaaaaaa Now"])
        for b in row:
            self.assertLessEqual(len(b["callback_data"].encode()), 64)
        self.assertEqual(self.gh.calls[0][1], "tok")

    def test_overview_forecasts_restarts(self):
        text = self.reply()["text"]
        self.assertIn("\nRestarts: chat bridge, job worker (or after its running job)\n", text)
        self.assertIn("\nAgent: keeps running (open sessions stay)\n", text)
        self.assertIn("\nAdvice: plain Deploy is fine; Now changes nothing here\n", text)
        self.gh.compare["files"] = [{"filename": "host/systemd/remote-agent.service"}]
        text = self.reply()["text"]
        self.assertIn("Agent: restarts: its unit changed. Plain Deploy waits until it's quiet for 10 min", text)
        self.assertIn("Advice: plain Deploy is fine unless you need this in the agent right away", text)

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

    def test_overview_warns_about_commits_not_merged_on_github(self):
        def c(sha, parent, web):
            info = {"message": sha[:1], "committer": {"email": "noreply@github.com" if web else "a@example.com"},
                    "verification": {"verified": web}}
            return {"sha": sha, "commit": info, "parents": [{"sha": parent}]}
        pushed = "2" * 40
        merges = [c("1" * 40, LAST, True), c(pushed, "1" * 40, False), c(HEAD, pushed, True)]
        self.gh.compare = {"status": "ahead", "ahead_by": 3, "commits": merges}
        self.assertIn("\n⚠️ Not merged on GitHub: 2222222. The deploy will refuse it.\n", self.reply()["text"])
        merges[1] = c(pushed, "1" * 40, True)
        self.assertNotIn("Not merged on GitHub", self.reply()["text"])
        # Only the first-parent line counts: a PR's own commits (second parents) are what you merged.
        self.assertEqual(deploy.not_merged_on_github([c(HEAD, LAST, True), c("3" * 40, LAST, False)], HEAD), [])

    def test_overview_on_a_rewritten_main_has_no_buttons(self):
        """check-commits.sh refuses while main lacks last-sha: no tap may offer it (finding H2)."""
        import urllib.error
        for status in ("behind", "diverged", 404):
            if status == 404:
                def gone(path, token, orig=self.gh.get):
                    if path.startswith("compare/"):
                        raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
                    return orig(path, token)
                deploy.github_get = gone
            else:
                self.gh.compare = {"status": status, "ahead_by": 1, "commits": [commit(HEAD, "x")]}
            r = self.reply()
            self.assertNotIn("reply_markup", r, status)
            self.assertIn("⚠️ Main was rewritten: it no longer contains the last deploy (bbbbbbb).", r["text"])
            self.assertIn("/deploy will refuse it.", r["text"])
            self.assertIn("make deploy-mark SHA=<sha>", r["text"])
            self.assertNotIn("Not merged on GitHub", r["text"])

    def test_overview_raises_other_compare_errors_to_the_fallback(self):
        import urllib.error

        def broken(path, token, orig=self.gh.get):
            if path.startswith("compare/"):
                raise urllib.error.HTTPError(path, 500, "Server Error", {}, None)
            return orig(path, token)
        deploy.github_get = broken
        r = self.reply()
        self.assertNotIn("reply_markup", r)
        self.assertIn("GitHub lookup failed (HTTPError)", r["text"])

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

    def test_no_buttons_without_the_webhook_secret(self):
        handler._secrets["telegram-webhook-secret"] = None
        r = self.reply()
        self.assertNotIn("reply_markup", r)
        self.assertIn("no webhook secret", r["text"])

    def test_falls_back_when_github_fails(self):
        self.gh.fail = True
        r = self.reply()
        self.assertNotIn("reply_markup", r)
        self.assertIn("GitHub lookup failed (OSError)", r["text"])

    def test_typed_sha_still_works(self):
        r = self.reply("/deploy ABCDEF1 now")
        self.assertIn("Deploying abcdef1", r["text"])
        env = {e["name"]: e["value"] for e in CODEBUILD.builds[0]["environmentVariablesOverride"]}
        self.assertEqual(env, {"SHA": "abcdef1" + "0" * 33, "NOW": "1", "CHAT_ID": "7"})  # resolved on GitHub
        self.assertEqual(self.reply("/deploy xyz")["text"], f"ℹ️ /deploy\n{deploy.USAGE}")
        self.assertEqual(self.reply("/deploy abcdef1 later")["text"], f"ℹ️ /deploy\n{deploy.USAGE}")

    def test_typed_sha_unknown_or_unresolvable(self):
        r = self.reply("/deploy 1234567")
        self.assertTrue(r["text"].startswith("❌ Not deployed\nCommit: 1234567\n"), r["text"])
        self.assertEqual(CODEBUILD.builds, [])
        self.gh.fail = True  # GitHub down: the short SHA goes through as typed (the build resolves it)
        self.reply("/deploy abcdef1")
        env = {e["name"]: e["value"] for e in CODEBUILD.builds[0]["environmentVariablesOverride"]}
        self.assertEqual(env["SHA"], "abcdef1")

    # --- button taps ---

    def overview(self, sha=HEAD):
        """The /deploy overview for sha (as main's head) as Telegram reports it: (message, {label: data})."""
        if sha != HEAD:
            SSM.params["/agent-deploy/last-sha"] = sha  # nothing new: no compare call
            self.gh.head = commit(sha, "older")
        r = self.reply()
        self.gh.head = commit(HEAD, "head")
        msg = {"message_id": 5, "chat": {"id": 7}, "text": r["text"], "entities": r["entities"],
               "reply_markup": r["reply_markup"]}
        return msg, {b["text"]: b["callback_data"] for b in r["reply_markup"]["inline_keyboard"][0]}

    def tap(self, data, user=42, msg=None):
        if msg is None:
            msg, _ = self.overview()
        cq = {"id": "q1", "from": {"id": user}, "data": data, "message": msg}
        return telegram_bot.handle_telegram(
            {"body": json.dumps({"callback_query": cq})},
            {"x-telegram-bot-api-secret-token": "s"})

    def route(self):
        handler._secrets["telegram-webhook-secret"] = "s"

    def test_tap_deploys_exact_sha_and_removes_buttons(self):
        self.route()
        msg, data = self.overview()
        r = json.loads(self.tap(data["Deploy aaaaaaa Now"], msg=msg)["body"])
        env = {e["name"]: e["value"] for e in CODEBUILD.builds[0]["environmentVariablesOverride"]}
        self.assertEqual(env, {"SHA": HEAD, "NOW": "1", "CHAT_ID": "7"})
        self.assertEqual(r["method"], "editMessageText")
        self.assertNotIn("reply_markup", r)  # buttons gone
        self.assertIn("Deploying aaaaaaa", r["text"])
        self.assertNotIn("older than main", r["text"])
        self.assertEqual(self.tg[0][0], "answerCallbackQuery")

    def test_signed_overview_binds_text_and_exact_detail_range(self):
        self.route()
        msg, data = self.overview()
        title, fold = msg["entities"]
        button = data["Deploy aaaaaaa"]
        self.refused(button, dict(msg, text=msg["text"].replace("Restarts:", "Unchanged:")))
        for entities in ([title, dict(fold, offset=0)], [title, fold, fold],
                         [title, fold, {"type": "spoiler", "offset": 2, "length": 8}]):
            self.refused(button, dict(msg, entities=entities))
        self.assertFalse(CODEBUILD.builds)
        done = json.loads(self.tap(button, msg=msg)["body"])
        self.assertEqual(done["entities"], msg["entities"])
        units = done["text"].encode("utf-16-le")
        after = units[2 * (fold["offset"] + fold["length"]):].decode("utf-16-le")
        self.assertTrue(after.startswith("\n\n🚀 Deploying aaaaaaa"))

    def test_tap_on_older_message_says_so(self):
        self.route()
        msg, data = self.overview(OLD)
        r = json.loads(self.tap(data["Deploy ccccccc"], msg=msg)["body"])
        env = {e["name"]: e["value"] for e in CODEBUILD.builds[0]["environmentVariablesOverride"]}
        self.assertEqual(env["NOW"], "0")
        self.assertIn("older than main", r["text"])

    def test_tap_rejects_strangers_and_bad_data(self):
        self.route()
        _, good = self.overview()
        good = good["Deploy aaaaaaa"]
        for data, user in [(good, 99), ("deploy:abc", 42), (f"deploy:{HEAD}:later", 42), (f"deploy:{HEAD}", 42),
                           (good.upper(), 42), (f"{good}\n", 42)]:
            r = self.tap(data, user)
            self.assertEqual(r["body"], "ok")
        self.assertEqual(CODEBUILD.builds, [])
        self.assertTrue(all(p["text"] == "Not allowed." for _, p in self.tg))

    def test_tap_while_build_running_keeps_buttons(self):
        self.route()
        err = Exception("limit")
        err.response = {"Error": {"Code": "AccountLimitExceededException"}}
        CODEBUILD.error = err
        msg, buttons = self.overview()
        r = self.tap(buttons["Deploy aaaaaaa"], msg=msg)
        self.assertEqual(r["body"], "ok")  # no edit: buttons stay for a retry
        self.assertIn("already running", self.tg[0][1]["text"])

    def refused(self, data, msg):
        self.tg.clear()
        r = self.tap(data, msg=msg)
        self.assertEqual(r["body"], "ok")
        self.assertEqual(self.tg[-1][1]["text"], "This message can't deploy. Send /deploy.")

    def test_tap_only_on_the_lambdas_own_buttons(self):
        """The agent has the bot token: it can relabel buttons, copy them under other messages or make its own."""
        self.route()
        msg, data = self.overview()
        now, plain = data["Deploy aaaaaaa Now"], data["Deploy aaaaaaa"]
        swapped = dict(msg, reply_markup={"inline_keyboard": [[{"text": "Deploy aaaaaaa", "callback_data": now}]]})
        self.refused(now, swapped)  # "now" behind the plain label
        relabelled = dict(msg, reply_markup={"inline_keyboard": [[{"text": "Cancel", "callback_data": plain}]]})
        self.refused(plain, relabelled)
        self.refused(plain, {k: v for k, v in msg.items() if k != "reply_markup"})  # no keyboard
        foreign = {"message_id": 6, "chat": {"id": 7}, "text": "🔔 Reminder: stretch",
                   "reply_markup": {"inline_keyboard": [[{"text": "Deploy aaaaaaa", "callback_data": plain}]]}}
        self.refused(plain, foreign)  # a genuine button under another message
        forged = f"deploy:d:{OLD}:{'A' * 12}"  # an SHA the Lambda never offered, with a guessed MAC
        fake = {"message_id": 6, "chat": {"id": 7},
                "text": msg["text"].replace(HEAD, OLD).replace("aaaaaaa", "ccccccc"),
                "reply_markup": {"inline_keyboard": [[{"text": "Deploy ccccccc", "callback_data": forged}]]}}
        self.refused(forged, fake)
        self.assertEqual(CODEBUILD.builds, [])
        handler._secrets["telegram-webhook-secret"] = "s"
        self.tap(plain, msg=msg)
        self.assertEqual(len(CODEBUILD.builds), 1)

    def test_task_callbacks_still_route_to_tasks(self):
        self.route()
        import tasks
        seen = []
        orig = tasks.handle_callback
        tasks.handle_callback = lambda tap: seen.append(f"{tap.kind}:{tap.action}:{tap.request_id}") or handler.http(200, "ok")
        try:
            self.tap("task:on:t1a2b")
        finally:
            tasks.handle_callback = orig
        self.assertEqual(seen, ["task:on:t1a2b"])


if __name__ == "__main__":
    unittest.main()
