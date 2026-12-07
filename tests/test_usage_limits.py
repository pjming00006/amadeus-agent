"""Offline tests for Telegram /usage: host/lib/usage_limits.py and host/providers/*/usage.py,
with canned API responses (a fake fetch), fake credential files in a temp HOME and no network.
"""

import json
import os
import pathlib
import tempfile
import time
import unittest
from unittest import mock
from datetime import datetime, timezone

import support
from support import ROOT

support.stub_boto3()
from chat import telegram_bridge as tb  # noqa: E402
import usage_limits as ul  # noqa: E402

TZ = "America/Los_Angeles"
# Wed 2026-11-25 18:19 PST
NOW = datetime(2026, 11, 26, 2, 19, tzinfo=timezone.utc).timestamp()
SECRET = "sk-ant-oat01-SECRET-TOKEN"
CODEX_SECRET = "eyJhbGciOi.SECRET.codex"

CLAUDE_OK = {
    "five_hour": {"utilization": 65.0, "resets_at": "2026-11-26T04:29:00.412+00:00"},
    "seven_day": {"utilization": 6.0, "resets_at": "2026-12-01T20:59:59Z"},
    "seven_day_oauth_apps": None,
    "seven_day_opus": None,
    "seven_day_sonnet": {"utilization": 1.0, "resets_at": None},
    "extra_usage": {"is_enabled": False, "utilization": None},
}
CODEX_OK = {
    "user_id": "user-PRIVATE", "account_id": "acct-PRIVATE", "email": "someone@example.com",
    "plan_type": "free",
    "rate_limit": {"allowed": True, "limit_reached": False,
                   "primary_window": {"used_percent": 0, "limit_window_seconds": 2592000,
                                      "reset_after_seconds": 2400000,
                                      "reset_at": int(datetime(2026, 12, 24, 20, tzinfo=timezone.utc).timestamp())},
                   "secondary_window": None},
}


class FakeFetch:
    def __init__(self, responses):
        self.responses = responses  # url substring -> (status, json) or an exception
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append((url, headers))
        for key, r in self.responses.items():
            if key in url:
                if isinstance(r, Exception):
                    raise r
                return r
        raise AssertionError(f"unexpected url {url}")


class UsageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def claude_login(self, expires=NOW + 3600):
        p = self.home / ".claude/.credentials.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"claudeAiOauth": {"accessToken": SECRET, "refreshToken": "r-SECRET",
                                                   "expiresAt": int(expires * 1000), "subscriptionType": "max"}}))

    def codex_login(self):
        p = self.home / ".codex/auth.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"tokens": {"access_token": CODEX_SECRET, "account_id": "acct-PRIVATE",
                                            "refresh_token": "r-SECRET"}}))

    def codex_session(self, ts="2026-11-25T07:55:18.941Z", used=12.5):
        d = self.home / ".codex/sessions/2026/11/25"
        d.mkdir(parents=True, exist_ok=True)
        rl = {"primary": {"used_percent": used, "window_minutes": 43200, "resets_at": CODEX_OK["rate_limit"]
                          ["primary_window"]["reset_at"]}, "secondary": None, "plan_type": "free"}
        (d / "rollout-x.jsonl").write_text(
            json.dumps({"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": rl}})
            + "\n" + json.dumps({"timestamp": ts, "type": "event_msg", "payload": {"type": "agent_message"}}) + "\n")

    def report(self, fetch, current="claude", fallbacks=("codex",), providers=("claude", "codex")):
        text = ul.report(list(providers), current=current, fallbacks=list(fallbacks), tz_name=TZ,
                         home=self.home, now=NOW, fetcher=fetch)
        for secret in (SECRET, CODEX_SECRET, "r-SECRET", "PRIVATE", "someone@example.com"):
            self.assertNotIn(secret, text)
        return text

    def test_both_providers_render(self):
        self.claude_login()
        self.codex_login()
        fetch = FakeFetch({"anthropic.com": (200, CLAUDE_OK), "chatgpt.com": (200, CODEX_OK)})
        text = self.report(fetch)
        self.assertEqual(text, "\n".join([
            "📊 Usage",
            "claude (main) (current chat agent, max plan)",
            "5-hour: 65% used, resets 8:29 PM (in 2h 10m) · 7-day: 6% used, resets Tue Dec 1 12:59 PM (in 5d 18h)"
            " · 7-day Sonnet: 1% used",
            "codex (main) (usage-limit fallback, free plan)",
            "30-day: 0% used, resets Dec 24 (in 28d)",
            "Chat fallback: codex",
        ]))
        claude_headers = dict(fetch.calls[0][1]) if "anthropic" in fetch.calls[0][0] else dict(fetch.calls[1][1])
        self.assertEqual(claude_headers["Authorization"], f"Bearer {SECRET}")
        self.assertEqual(claude_headers["anthropic-beta"], "oauth-2025-04-20")

    def test_codex_headers_and_limit_reached(self):
        self.codex_login()
        data = json.loads(json.dumps(CODEX_OK))
        data["rate_limit"].update(allowed=False, limit_reached=True)
        data["rate_limit"]["primary_window"]["used_percent"] = 100
        data["rate_limit"]["secondary_window"] = {"used_percent": 40, "limit_window_seconds": 604800,
                                                  "reset_at": NOW + 3 * 86400}
        fetch = FakeFetch({"chatgpt.com": (200, data)})
        text = self.report(fetch, current="codex", fallbacks=(), providers=("codex",))
        self.assertIn("codex (main) (current chat agent, free plan)\nlimit reached · 30-day: 100% used", text)
        self.assertIn("7-day: 40% used, resets Sat Nov 28 6:19 PM (in 3d)", text)
        self.assertNotIn("chat_fallback", text)
        headers = fetch.calls[0][1]
        self.assertEqual((headers["ChatGPT-Account-Id"], headers["User-Agent"]), ("acct-PRIVATE", "codex-cli"))

    def test_codex_enterprise_spend_limit(self):
        self.codex_login()
        data = {"plan_type": "ent26", "rate_limit": None, "email": "someone@example.com",
                "credits": {"has_credits": True, "overage_limit_reached": False, "balance": "313.64"},
                "spend_control": {"reached": False, "individual_limit": {
                    "unit": "usd", "limit": "400.00", "used": "86.3577", "used_percent": 22,
                    "reset_at": NOW + 4 * 86400}}}
        text = self.report(FakeFetch({"chatgpt.com": (200, data)}), current="codex", fallbacks=(),
                           providers=("codex",))
        self.assertIn("codex (main) (current chat agent, ent26 plan)\n"
                      "spend limit ($86.36 of $400.00): 22% used, resets", text)
        self.assertNotIn("live check failed", text)
        self.assertNotIn("no usage windows", text)
        data["spend_control"]["reached"] = True
        text = self.report(FakeFetch({"chatgpt.com": (200, data)}), current="codex", fallbacks=(),
                           providers=("codex",))
        self.assertIn("limit reached", text)

    def test_claude_expired_token_is_not_sent(self):
        self.claude_login(expires=NOW - 60)
        fetch = FakeFetch({})
        text = self.report(fetch, providers=("claude",))
        self.assertIn("claude: login token expired; it refreshes on the next Claude run", text)
        self.assertEqual(fetch.calls, [])

    def test_unauthorized_and_failure_dont_hide_the_other(self):
        self.claude_login()
        self.codex_login()
        fetch = FakeFetch({"anthropic.com": (401, None), "chatgpt.com": OSError("timed out")})
        text = self.report(fetch)
        self.assertIn("claude: login token expired; it refreshes on the next Claude run", text)
        self.assertIn("codex: usage request failed (timed out)", text)

    def test_codex_falls_back_to_session_snapshot(self):
        self.codex_login()
        self.codex_session()
        text = self.report(FakeFetch({"chatgpt.com": (500, None)}), providers=("codex",))
        self.assertIn("30-day: 12% used, resets Dec 24 (in 28d)", text)
        self.assertIn("as of last Codex run Tue Nov 24 11:55 PM", text)
        self.assertIn("(live check failed: HTTP 500)", text)

    def test_codex_403_without_snapshot(self):
        self.codex_login()
        text = self.report(FakeFetch({"chatgpt.com": (403, None)}), providers=("codex",))
        self.assertIn("codex: login token expired; it refreshes on the next Codex run", text)

    def test_not_logged_in(self):
        text = self.report(FakeFetch({}))
        self.assertIn("claude: not logged in", text)
        self.assertIn("codex: not logged in", text)

    def test_provider_without_usage_and_buggy_provider(self):
        root = self.home / "ra"
        (root / "providers/plain").mkdir(parents=True)
        (root / "providers/buggy").mkdir(parents=True)
        (root / "providers/buggy/usage.py").write_text("def usage(fetch, home, now):\n    return 1 / 0\n")
        text = ul.report(["plain", "buggy"], current="plain", tz_name=TZ, home=self.home, now=NOW,
                         fetcher=FakeFetch({}), root=root)
        self.assertIn("plain (main) (current chat agent)\nusage: not available", text)
        self.assertIn("buggy (main)\nbuggy: usage check failed (ZeroDivisionError)", text)
        self.assertFalse(list(root.rglob("__pycache__")))

    def test_slow_provider_times_out(self):
        root = self.home / "ra"
        (root / "providers/slow").mkdir(parents=True)
        (root / "providers/slow/usage.py").write_text(
            "import time\ndef usage(fetch, home, now):\n    time.sleep(1)\n    return {}\n")
        old = ul.OVERALL_TIMEOUT
        ul.OVERALL_TIMEOUT = 0.2
        try:
            start = time.monotonic()
            text = ul.report(["slow"], tz_name=TZ, home=self.home, now=NOW, fetcher=FakeFetch({}), root=root)
        finally:
            ul.OVERALL_TIMEOUT = old
        self.assertLess(time.monotonic() - start, 0.9)
        self.assertIn("slow: usage check timed out", text)

    def test_dev_live_quota_ignores_cached_or_failed_snapshot(self):
        with mock.patch.object(ul, "query") as query:
            for snapshot, limited in (
                ({"limited": True, "as_of": NOW}, False),
                ({"limited": True, "error": "unavailable"}, False),
                ({"limited": True}, True),
                ({"windows": [{"used_percent": 100}]}, False),
            ):
                query.return_value = snapshot
                self.assertEqual(ul.live_limit("codex", "main"), limited)

    def test_formatting_helpers(self):
        self.assertEqual(ul.window_label(18000), "5-hour")
        self.assertEqual(ul.window_label(604800), "7-day")
        self.assertEqual(ul.window_label(2592000), "30-day")
        self.assertEqual(ul.percent(0.4), "0.4")
        self.assertEqual(ul.percent(65.4), "65")
        self.assertEqual(ul.when(NOW + 30, NOW, ul.zone(TZ)), "now")


class BridgeUsageTest(unittest.TestCase):
    def test_usage_is_a_fast_command(self):
        for cmd in ("/usage", "/usage@my_bot", "/usage please"):
            self.assertEqual(tb.COMMANDS.get(tb.command_name(cmd)), "slow", cmd)
        self.assertNotIn(tb.command_name("/usages"), tb.COMMANDS)

    def test_fast_reply_passes_chat_agent_and_fallback(self):
        seen = {}

        def fake_report(providers, current=None, current_account=None, fallbacks=(), tz_name="UTC", current_model=None):
            seen.update(providers=providers, current=current, account=current_account, fallbacks=fallbacks,
                        tz=tz_name)
            return "usage report"

        with mock.patch.object(ul, "report", side_effect=fake_report), \
                mock.patch.object(tb, "chat_agents", return_value=["claude", "codex"]), \
                mock.patch.object(tb, "fallback_agents", return_value=["codex"]):
            self.assertEqual(tb.fast_reply("/usage", chat={"agent": "codex", "account": "alt"}), "usage report")
        self.assertEqual(seen["providers"], ["claude", "codex"])
        self.assertEqual((seen["current"], seen["account"], seen["fallbacks"]), ("codex", "alt", ["codex"]))


class LambdaUsageTest(unittest.TestCase):
    def test_help_lists_usage(self):
        src = ROOT / "terraform/modules/wake-bot/src"
        self.assertIn('"/usage  ', (src / "commands.py").read_text())
        self.assertIn('("host", "usage"), (BRIDGE_IF_UP', (src / "handler.py").read_text())
        self.assertIn('("usage", ', (src / "commands.py").read_text())  # in the menu


if __name__ == "__main__":
    os.environ.setdefault("TZ", "UTC")
    unittest.main()
