"""Verified Telegram ingress and persistent, per-group conversation cards. No network."""

import json
import os
import pathlib
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import support

support.add_wake_bot_src()
for key, val in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(key, val)
support.stub_boto3()
import usage_limits  # noqa: E402
from chat import group_cards, overview, settings_barrier, chat_bridge, turn_core as tb  # noqa: E402

OWNER = "42"
FIRST, SECOND = -401, -402
HOOK = {"x-telegram-bot-api-secret-token": "test-secret"}


def group(cid=FIRST):
    return {"id": cid, "type": "supergroup"}


def snapshot(*_):
    return {"plan": "test", "windows": [{"label": "5-hour", "used_percent": 24, "resets_at": 1796583600}]}


def conv(cid, title, agent="codex"):
    return {"conv_id": cid, "title": title, "agent": agent, "account": "main",
            "created": 1796570000, "last_active": 1796570000, "session": f"session-{cid}"}


class CardTelegram(support.FakeTelegram):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.admin = {}
        self.pins = {}
        self.sent_cards = {}
        self.pin_error = None
        self.send_unknown = False

    def call(self, method, **params):
        self.calls.append((method, params))
        cid, mid = params.get("chat_id"), params.get("message_id")
        if method == "getMe":
            return {"ok": True, "result": {"id": 123}}
        if method == "getChatMember":
            return {"ok": True, "result": {"status": "administrator" if self.admin.get(cid) else "member",
                                            "can_pin_messages": bool(self.admin.get(cid))}}
        if method == "getChat":
            pins = self.pins.get(cid, set())
            return {"ok": True, "result": {"pinned_message": {"message_id": max(pins)} if pins else None}}
        if method == "sendMessage":
            self.next_id += 1
            self.sent_cards[(cid, self.next_id)] = params
            return None if self.send_unknown else {"ok": True, "result": {"message_id": self.next_id}}
        if method == "pinChatMessage":
            if self.pin_error:
                return self.pin_error
            self.pins.setdefault(cid, set()).add(mid)
        if method == "unpinChatMessage":
            self.pins.setdefault(cid, set()).discard(mid)
        if method == "editMessageText":
            if (cid, mid) not in self.sent_cards:
                return {"ok": False, "error_code": 400, "description": "message to edit not found"}
            self.sent_cards[(cid, mid)] = params
        return {"ok": True, "result": True}


class GroupCardTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = pathlib.Path(folder.name) / "group-cards.json"
        self.tg = CardTelegram()
        self.sqs = mock.Mock()
        self.bridge = chat_bridge.Bridge(support.notice_sender(self.tg), self.sqs, "q", {OWNER, "99"}, {}, owner=OWNER)
        self.query = mock.Mock(side_effect=snapshot)
        self.patch(usage_limits, "query", self.query)
        self.patch(tb, "STATE_FILE", self.path.with_name("chats.json"))
        self.patch(settings_barrier.Change, "threaded", settings_barrier.Change.run)
        self.patch(tb, "default_agent", lambda: "codex")
        self.patch(tb, "chat_agents", lambda: ["claude", "codex"])
        self.patch(tb, "TIMEZONE", "America/Los_Angeles")
        self.reload()
        self.serial = 0

    def patch(self, target, key, value):
        patch = mock.patch.object(target, key, value)
        patch.start()
        self.addCleanup(patch.stop)

    def reload(self):
        self.cards = self.bridge.group_cards = group_cards.GroupCards(self.bridge, self.path)

    def dispatch(self, body):
        self.serial += 1
        self.bridge.dispatch({"MessageId": str(self.serial), "ReceiptHandle": str(self.serial),
                              "Body": json.dumps(body), "Attributes": {"SentTimestamp": str(self.serial)}})
        self.flush()

    def flush(self):
        self.cards.due.clear()  # run the bridge's debounced work immediately
        self.cards.work()

    def event(self, kind, chat=FIRST, user=OWNER, date=None, **kw):
        self.dispatch({"group_card_event": kind, "chat_id": chat, "user_id": user,
                       "date": self.serial + 1 if date is None else date, **kw})

    def invite(self, chat=FIRST, user=OWNER, **kw):
        self.event("membership", chat, user, present=True, **kw)

    def promote(self, chat=FIRST, **kw):
        self.tg.admin[chat] = True
        self.invite(chat, **kw)

    def card(self, chat=FIRST):
        return self.cards.cards[str(chat)]

    def message(self, chat=FIRST):
        return self.tg.sent_cards[(chat, self.card(chat)["mid"])]

    def test_invite_then_promote_redelivery_restart_and_removal(self):
        marker = dict(self.bridge.marker)
        self.invite(date=11)
        self.assertEqual(self.tg.sent_cards, {})
        self.tg.pins[FIRST] = {7}
        self.promote(date=12)
        mid = self.card()["mid"]
        self.assertEqual(self.tg.pins[FIRST], {7, mid})
        self.invite(date=12)
        self.invite(date=11)
        self.reload()
        self.flush()
        self.assertEqual(list(self.tg.sent_cards), [(FIRST, mid)])
        self.assertEqual(len([m for m, _ in self.tg.calls if m == "pinChatMessage"]), 1)
        for method, params in self.tg.calls:
            if method in ("sendMessage", "pinChatMessage"):
                self.assertTrue(params["disable_notification"])
        self.tg.admin[FIRST] = False
        self.event("membership", user="99", present=True, date=13)
        self.assertEqual(self.tg.pins[FIRST], {7})
        self.assertIn("paused", self.message()["text"])
        self.event("membership", user="99", present=False, date=14)
        self.event("membership", present=True, date=12)
        self.assertFalse(self.cards.authorized(self.card()))
        self.assertEqual(self.bridge.pending, {})
        self.assertEqual(self.bridge.marker, marker)
        self.promote(date=15)
        self.assertEqual(self.card()["mid"], mid)
        self.assertEqual(self.tg.pins[FIRST], {7, mid})

    def test_unknown_group_and_non_owner_dont_authorize(self):
        self.tg.admin[FIRST] = True
        self.invite(user="99")
        self.event("observe", user="99")
        self.assertEqual(self.cards.cards, {})
        self.assertEqual(self.tg.calls, [])

    def test_live_pin_failure_and_ambiguous_send_do_not_duplicate(self):
        from chat import telegram_api

        client = telegram_api.Telegram("offline")
        client._request = lambda method, params: self.tg.call(method, **params)
        self.bridge.notices = support.notice_sender(client)
        self.bridge.groups = self.bridge.notices.groups
        self.tg.pin_error = {"ok": False, "error_code": 429, "parameters": {"retry_after": 17}}
        self.promote()
        mid = self.card()["mid"]
        self.reload()
        self.flush()
        self.assertFalse(self.card()["pinned"])
        self.tg.pin_error = None
        self.flush()
        self.assertFalse(self.card()["pinned"])
        with mock.patch("chat.telegram_api.time.monotonic", return_value=time.monotonic() + 20):
            self.flush()
        self.assertTrue(self.card()["pinned"])
        self.assertEqual(list(self.tg.sent_cards), [(FIRST, mid)])
        self.tg.send_unknown = True
        self.promote(SECOND)
        self.reload()
        self.flush()
        self.assertTrue(self.card(SECOND)["sending"])
        self.assertEqual(len(self.tg.sent_cards), 2)
        self.assertFalse(self.tg.pins.get(SECOND))

    def test_deleted_card_requires_fresh_pin_permission_before_replacing_it(self):
        self.promote()
        del self.tg.sent_cards[(FIRST, self.card()["mid"])]
        self.cards.edited_check.clear()
        self.flush()
        self.assertIsNone(self.card()["mid"])
        self.tg.admin[FIRST] = False
        self.flush()
        self.assertEqual(self.tg.sent_cards, {})
        self.assertEqual(sum(method == "sendMessage" for method, _ in self.tg.calls), 1)

    def test_overview_on_restores_same_card_alongside_newer_pin(self):
        self.promote()
        mid = self.card()["mid"]
        self.tg.pins[FIRST] = {mid + 10}
        self.reload()
        self.flush()
        self.dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "/overview on", "date": 20})
        self.assertEqual(self.tg.pins[FIRST], {mid, mid + 10})
        self.assertEqual(list(self.tg.sent_cards), [(FIRST, mid)])
        pin_calls = [p for method, p in self.tg.calls if method == "pinChatMessage"]
        self.assertEqual(pin_calls[-1]["message_id"], mid)
        self.assertTrue(pin_calls[-1]["disable_notification"])

    def test_unpin_is_saved_even_if_edit_fails(self):
        self.promote()
        mid = self.card()["mid"]
        other = mid + 10
        self.tg.pins[FIRST].add(other)
        original = self.tg.call
        with mock.patch.object(self.tg, "call", side_effect=lambda m, **p:
                               None if m == "editMessageText" else original(m, **p)):
            self.dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "/overview off", "date": 20})
        self.assertEqual(self.tg.pins[FIRST], {other})
        self.reload()
        self.assertFalse(self.card()["pinned"])
        self.flush()
        self.assertEqual(sum(m == "unpinChatMessage" for m, _ in self.tg.calls), 1)
        self.dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "/overview on", "date": 21})
        self.assertEqual(self.tg.pins[FIRST], {mid, other})
        self.assertEqual(list(self.tg.sent_cards), [(FIRST, mid)])

    def test_overview_off_retries_unpin_after_pin_response_is_lost(self):
        original = self.tg.call

        def lose_pin_response(method, **params):
            answer = original(method, **params)
            return None if method == "pinChatMessage" else answer

        with mock.patch.object(self.tg, "call", side_effect=lose_pin_response):
            self.promote()
        mid = self.card()["mid"]
        other = mid + 10
        self.tg.pins[FIRST].add(other)
        self.assertEqual(self.tg.pins[FIRST], {mid, other})
        self.reload()
        self.assertFalse(self.card()["pinned"])

        def lose_unpin_request(method, **params):
            return None if method == "unpinChatMessage" else original(method, **params)

        with mock.patch.object(self.tg, "call", side_effect=lose_unpin_request) as api:
            self.dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "/overview off", "date": 20})
            api.assert_any_call("unpinChatMessage", chat_id=FIRST, message_id=mid)
        self.assertFalse(self.card()["settled"])
        self.reload()
        self.flush()
        self.assertTrue(self.card()["settled"])
        self.assertFalse(self.card()["pinned"])
        self.assertEqual(self.tg.pins[FIRST], {other})
        self.assertEqual(list(self.tg.sent_cards), [(FIRST, mid)])

    def test_existing_group_commands_and_normal_dispatch_leave_private_overview_alone(self):
        private = self.path.with_name("overview.json")
        self.patch(overview, "STATE", private)
        overview.save({"on": True, "message_id": 73, "body": "Private approvals and jobs"})
        saved = private.read_bytes()
        self.tg.admin[FIRST] = self.tg.admin[SECOND] = True
        self.dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "Hello", "group_interaction": True})
        self.assertEqual([i["body"]["text"] for i in self.bridge.pending.values()], ["Hello"])
        self.dispatch({"chat_id": SECOND, "user_id": OWNER, "text": "/overview on", "date": 2})
        self.assertTrue(self.card(SECOND)["pinned"])
        self.dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "/overview off", "date": 3})
        self.assertFalse(self.card()["on"])
        self.assertTrue(self.card(SECOND)["on"])
        self.assertEqual(private.read_bytes(), saved)
        self.assertNotIn("Private approvals", self.message(SECOND)["text"])

    def button(self, action, chat=FIRST):
        keyboard = self.message(chat)["reply_markup"]["inline_keyboard"]
        return next(b for row in keyboard for b in row if b["callback_data"].split(":", 2)[-1] == action)

    def tap(self, action, chat=FIRST, *, revision=None, mid=None, user=OWNER):
        action, _, target = action.partition(":")
        self.event("tap", chat, user, message_id=mid or self.card(chat)["mid"],
                   revision=revision or self.card(chat)["revision"], action=action, target=target or None)

    def test_conversation_menu_shares_the_display_preferences_and_checks_stale_numbers(self):
        from ra_common.user_settings import Store

        old = conv("bbbbbb", "Earlier conversation")
        self.bridge.state[str(FIRST)] = dict(conv("aaaaaa", "Current conversation"), convs={old["conv_id"]: old})
        prefs = {"chats_recent_count": 1, "chats_title_chars": 4}
        store = Store(None, None, {"timezone": "UTC"})
        with mock.patch.object(group_cards.host_config, "owner_settings_snapshot", return_value=(store, {"values": prefs})):
            self.promote()
            self.tap("conversations")
            self.assertIn("1. Curr…", self.message()["text"])
            self.assertNotIn("2.", self.message()["text"])
            self.assertEqual(self.card()["context"][1], ["aaaaaa"])
            prefs["chats_recent_count"] = 2
            self.flush()
            self.assertIn("2. Earl…", self.message()["text"])
            prefs["chats_recent_count"] = 1
            self.tap("go:bbbbbb")
            self.assertEqual(self.bridge.state[str(FIRST)]["conv_id"], "aaaaaa")

    def test_menu_back_scopes_targets_and_rejects_stale_taps(self):
        old = conv("bbbbbb", "Only in the first group", "claude")
        self.bridge.state[str(FIRST)] = dict(conv("aaaaaa", "First current"), convs={old["conv_id"]: old})
        self.bridge.state[str(SECOND)] = conv("cccccc", "Other group only", "claude")
        self.promote()
        self.promote(SECOND)
        main = self.card()["revision"]
        self.tap("conversations", user="99")
        self.tap("conversations", mid=self.card(SECOND)["mid"])
        self.assertEqual(self.card()["revision"], main)
        self.tap("conversations")
        self.assertIn("Recent conversations", self.message()["text"])
        self.assertNotIn("Other group", self.message()["text"])
        self.assertNotIn("claude", self.message()["text"])
        self.tap("back")
        self.assertIn("Current conversation", self.message()["text"])
        self.tap("conversations")
        menu = self.card()["revision"]
        self.flush()
        self.assertEqual(self.card()["revision"], menu)
        self.tap("go:bbbbbb", revision=main)
        self.assertEqual(self.bridge.state[str(FIRST)]["conv_id"], "aaaaaa")
        self.tap("go:bbbbbb")
        self.assertEqual(self.bridge.state[str(FIRST)]["conv_id"], "bbbbbb")
        self.assertEqual(self.bridge.state[str(SECOND)]["conv_id"], "cccccc")
        self.assertIn("Profile: claude-main", self.message()["text"])
        self.tap("usage")
        self.assertIn("Plan: test", self.message()["text"])
        self.assertNotIn("codex", self.message()["text"])
        self.assertEqual(self.button("back")["text"], "Back")
        self.flush()
        self.assertIn("📊 Usage", self.message()["text"])
        self.tap("back")
        self.assertIn("Current conversation", self.message()["text"])
        self.assertEqual(self.bridge.pending, {})

    def test_menu_then_back_are_scheduled_during_refresh_debounce(self):
        self.promote()
        self.cards.next_tick = time.monotonic() + 60
        for action, title in (("usage", "📊 Usage"), ("back", "Current conversation")):
            completed = threading.Event()
            original = self.cards.event

            def event(*args, **kwargs):
                try:
                    return original(*args, **kwargs)
                finally:
                    completed.set()

            self.cards.submit("tap", {"chat_id": FIRST, "user_id": OWNER, "message_id": self.card()["mid"],
                                      "revision": self.card()["revision"], "action": action})
            with mock.patch.object(self.cards, "event", side_effect=event):
                self.cards.tick()
                self.assertTrue(completed.wait(2))
            self.assertIn(title, self.message()["text"])

    def test_stale_list_is_checked_against_current_state_and_existing_go_still_works(self):
        current, old = conv("aaaaaa", "First"), conv("bbbbbb", "Second")
        self.bridge.state[str(FIRST)] = dict(current, convs={old["conv_id"]: old})
        self.promote()
        self.tap("conversations")
        revision = self.card()["revision"]
        self.bridge.state[str(FIRST)]["convs"].clear()
        self.tap("go:bbbbbb", revision=revision)
        self.assertEqual(self.bridge.state[str(FIRST)]["conv_id"], "aaaaaa")
        self.bridge.state[str(FIRST)]["convs"][old["conv_id"]] = old
        self.dispatch({"command": "go", "chat_id": FIRST, "user_id": OWNER, "token": "bbbbbb"})
        self.assertEqual(self.bridge.state[str(FIRST)]["conv_id"], "bbbbbb")
        self.assertIn("Recent conversations", self.message()["text"])

    def test_group_usage_button_and_command_share_rank_and_scope(self):
        self.patch(tb, "chat_agents", lambda: ["claude", "codex", "deepseek"])
        self.query.return_value = None
        self.query.side_effect = lambda *a: {"lines": ["Spend this month: $2.10"]}
        support.write_routes({}, chain=["deepseek-pro", "codex-alt", "deepseek-flash"])
        self.addCleanup(support.write_routes, {})
        self.bridge.state[str(FIRST)] = dict(conv("aaaaaa", "First current", "deepseek"), model="deepseek-flash")
        self.promote()
        self.dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "/usage", "date": 3})
        report = self.tg.sent[-1]["text"]
        self.tap("usage")
        self.assertEqual(self.message()["text"], report)
        self.assertLess(report.index("1. DeepSeek Pro"), report.index("2. codex (alt)"))
        self.assertIn("▶ 3. DeepSeek Flash", report)
        self.assertIn("Unranked · claude (main)", report)
        self.assertEqual(report.count("$2.10"), 1)
        self.assertTrue(all(call.args[0] == "deepseek" for call in self.query.call_args_list))

    def test_ordered_group_usage_keeps_a_failed_refresh_stale_in_command_and_button(self):
        support.write_routes({}, chain=["codex-main", "claude-main"])
        self.addCleanup(support.write_routes, {})
        self.bridge.state[str(FIRST)] = conv("aaaaaa", "First current", "codex")
        now = 1796570000
        resets = now + 120
        self.query.side_effect = None
        self.query.return_value = {"limited": True, "windows": [{"label": "5-hour", "resets_at": resets,
                                                                "used_percent": 100}]}
        with mock.patch.object(group_cards.time, "time", side_effect=lambda: now):
            self.promote()
            now += usage_limits.AccountCache.FRESH + 1
            self.query.return_value = {"error": "usage check failed"}
            self.dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "/usage", "date": 3})
            report = self.tg.sent[-1]["text"]
            self.tap("usage")
        self.assertEqual(self.message()["text"], report)
        self.assertIn("▶ 1. codex (main)\nUsage: stale", report)
        self.assertIn("Limit reached at last check", report)
        self.assertIn("5-hour: 100% used, resets ", report)
        self.assertNotIn("resets now", report)
        self.assertNotIn("(in ", report)

    def test_scope_usage_command_and_retry_a_menu_edit(self):
        self.bridge.state[str(FIRST)] = conv("aaaaaa", "First current", "codex")
        self.bridge.state[str(SECOND)] = conv("bbbbbb", "Other current", "claude")
        self.promote()
        self.promote(SECOND)
        self.dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "/usage", "date": 3})
        report = self.tg.sent[-1]["text"]
        self.assertIn("Profile: codex-main", report)
        self.assertNotIn("claude", report)
        original = self.tg.call
        with mock.patch.object(self.tg, "call", side_effect=lambda m, **p:
                               None if m == "editMessageText" else original(m, **p)):
            self.tap("usage")
        self.reload()
        self.flush()
        self.assertIn("📊 Usage", self.message()["text"])
        self.assertEqual(self.button("back")["text"], "Back")

    def test_migration_carries_conversation_once_and_preserves_other_pin(self):
        self.bridge.state[str(FIRST)] = dict(conv("aaaaaa", "Before migration"), msgs={"9": ["aaaaaa", 1]})
        self.promote()
        self.tg.admin[SECOND] = True
        self.tg.pins[SECOND] = {7}
        self.event("migration", old=FIRST, new=SECOND)
        new_mid = self.card(SECOND)["mid"]
        self.event("migration", old=FIRST, new=SECOND)
        self.assertEqual(self.card()["moved"], str(SECOND))
        self.assertTrue(self.card()["inherited"])
        self.assertEqual(self.tg.pins[SECOND], {7, new_mid})
        self.assertEqual(len(self.tg.sent_cards), 2)
        self.assertIn("Before migration", self.message(SECOND)["text"])
        self.assertNotIn("msgs", self.bridge.state[str(SECOND)])

    def test_migration_before_authorization_and_toggle_preserves_event_order(self):
        self.tg.admin[SECOND] = True
        self.tg.pins[SECOND] = {7}
        self.event("migration", old=FIRST, new=SECOND, date=20, update_id=200)
        self.assertEqual(self.card()["moved"], str(SECOND))
        self.assertFalse(self.tg.sent_cards)
        self.reload()
        self.invite(date=20, update_id=195)
        mid = self.card(SECOND)["mid"]
        self.assertEqual(self.tg.pins[SECOND], {7, mid})
        off = {"chat_id": FIRST, "user_id": OWNER, "text": "/overview off", "date": 20, "update_id": 199}
        for _ in range(2):
            self.dispatch(off)
            self.invite(date=20, update_id=195)
            self.event("migration", old=FIRST, new=SECOND, date=20, update_id=200)
        self.assertTrue(self.cards.authorized(self.card(SECOND)))
        self.assertFalse(self.card(SECOND)["on"])
        self.assertEqual(self.tg.pins[SECOND], {7})
        self.dispatch(dict(off, chat_id=SECOND, text="/overview on", update_id=201))
        self.dispatch(off)
        self.assertTrue(self.card(SECOND)["on"])
        self.assertEqual(self.card(SECOND)["command_at"], [20, 201])
        self.assertEqual(self.tg.pins[SECOND], {7, mid})
        self.assertEqual(list(self.tg.sent_cards), [(SECOND, mid)])

    def test_late_old_group_invite_cannot_undo_a_newer_removal(self):
        self.tg.admin[SECOND] = True
        self.event("migration", old=FIRST, new=SECOND, date=20, update_id=200)
        self.event("membership", FIRST, user="99", date=18, present=False)
        self.invite(date=17)
        self.assertFalse(self.cards.authorized(self.card(SECOND)))
        self.assertFalse(self.tg.sent_cards)
        self.invite(date=19)
        self.assertTrue(self.card(SECOND)["pinned"])

    def test_shared_cache_and_metadata_trace(self):
        with mock.patch.object(group_cards.tracing, "write_action") as traced:
            self.event("observe", trace_id="t_1234567890abcdef")
            self.promote()
            self.promote(SECOND)
        self.assertEqual(self.query.call_count, 1)
        self.assertTrue(any(c.args == ("bridge", "group_card.observe", "ok", "authorized",
                                       "t_1234567890abcdef") for c in traced.call_args_list))
        for call in traced.call_args_list:
            self.assertFalse(call.kwargs)
        self.assertIn("PST", self.message()["text"])


class QuotaCacheTest(unittest.TestCase):
    def test_reset_countdown_changes_only_at_bucket_boundaries(self):
        resets = snapshot()["windows"][0]["resets_at"]
        tz = usage_limits.zone("America/Los_Angeles")
        observed = resets - 7200
        cached = snapshot(), observed, False
        start = usage_limits.account_lines(cached, observed, tz)[1]
        self.assertIn("PST (in about 2 h)", start)
        self.assertEqual(start, usage_limits.account_lines(cached, observed + 60, tz)[1])
        self.assertIn("PST (in about 1 h 45 min)", usage_limits.account_lines(cached, observed + 900, tz)[1])
        self.assertIn("PST (in under 15 min)", usage_limits.account_lines(cached, resets - 1, tz)[1])
        self.assertNotIn("(in ", usage_limits.account_lines(cached, resets, tz)[1])

    def test_account_keys_stale_fallback_cutoff_and_eviction(self):
        query = mock.Mock(side_effect=[snapshot(), snapshot(), {"error": "unreachable"}])
        cache = usage_limits.AccountCache()
        t = 1796580000
        with mock.patch.object(usage_limits, "query", query):
            main = cache.get("codex", "main", t)
            self.assertEqual(cache.get("codex", "main", t + 1), main)
            cache.get("codex", "alt", t + 1)
            self.assertEqual(query.call_count, 2)
            self.assertNotEqual(query.call_args_list[0].args[2], query.call_args_list[1].args[2])
            stale = cache.get("codex", "main", t + cache.FRESH)
            self.assertEqual(stale, (*main[:2], True))
            lines = usage_limits.account_lines(stale, t, usage_limits.zone("America/Los_Angeles"))
            self.assertIn("stale", lines[0])
            self.assertIn("PST", lines[1])
            query.side_effect = None
            query.return_value = {"error": "unreachable"}
            self.assertEqual(cache.get("codex", "main", t + cache.MAX_AGE + 1), (None, 0, True))
            for i in range(cache.MAX_ACCOUNTS + 1):
                cache.get(f"provider-{i}", "main", t)
            self.assertEqual(len(cache.entries), cache.MAX_ACCOUNTS)


class WebhookGroupCardTest(unittest.TestCase):
    def setUp(self):
        import handler
        import telegram_bot
        self.h, self.tb = handler, telegram_bot
        self.queue = []
        self.activity = []
        for target, field, value in (
            (handler, "secret", lambda name: "test-secret"),
            (handler, "CHAT_QUEUE_URL", "q"),
            (handler, "ALLOWED_USER_IDS", {OWNER, "99"}),
            (handler, "allowed_user_ids", lambda: [OWNER, "99"]),
            (handler, "send_to_bridge", self.queue.append),
            (telegram_bot, "answer_callback", mock.Mock()),
            (handler, "instance", lambda: {"State": {"Name": "running"}}),
            (handler, "ec2", types.SimpleNamespace(start_instances=mock.Mock())),
            (handler.activity, "write", self.activity.append),
        ):
            patch = mock.patch.object(target, field, value)
            patch.start()
            self.addCleanup(patch.stop)

    def webhook(self, update, headers=HOOK):
        return self.tb.handle_telegram({"body": json.dumps(update)}, headers)

    def member(self, old, new, actor=42, headers=HOOK):
        bot = {"id": 123, "is_bot": True}
        return self.webhook({"update_id": 123, "my_chat_member": {
            "chat": group(), "date": 50, "from": {"id": actor}, "old_chat_member": {"user": bot, "status": old},
            "new_chat_member": {"user": bot, "status": new, "can_pin_messages": new == "administrator"},
        }}, headers)

    def test_verified_membership_webhook_queues_without_wake(self):
        self.assertEqual(self.member("left", "member", headers={})["statusCode"], 401)
        self.member("left", "member", actor=99)
        self.assertFalse(self.queue)
        self.member("left", "member")
        self.member("member", "administrator")
        self.member("administrator", "left", actor=99)
        self.assertEqual([event["present"] for event in self.queue], [True, True, False])
        self.assertEqual([e["details"]["can_pin"] for e in self.activity], [False, True, False])
        self.assertEqual(self.queue[1]["trace_id"], self.activity[1]["details"]["trace_id"])
        self.h.ec2.start_instances.assert_not_called()

    def test_verified_migration_queues_telegram_order_without_wake(self):
        import tasks
        with mock.patch.object(tasks, "chat_migrated"):
            self.webhook({"update_id": 123, "message": {"chat": dict(group(), type="group"),
                                                       "migrate_to_chat_id": SECOND, "date": 50}})
        event = self.queue[-1]
        self.assertEqual((event["old"], event["new"], event["date"], event["update_id"]),
                         (FIRST, SECOND, 50, 123))
        self.h.ec2.start_instances.assert_not_called()

    def test_group_taps_and_existing_routes(self):
        msg = {"message_id": 5, "date": 49, "chat": group()}
        tap = {"id": "callback", "message": msg, "from": {"id": 99}, "data": "gcard:0123456789ab:usage"}
        self.webhook({"callback_query": tap})
        self.assertEqual(self.activity[-1]["outcome"], "refused")
        self.assertFalse(self.queue)
        tap["from"]["id"] = 42
        self.webhook({"callback_query": tap})
        self.assertEqual(self.queue[-1]["action"], "usage")
        self.assertEqual(self.queue[-1]["message_id"], 5)
        self.webhook({"message": dict(msg, text="Hi", **{"from": {"id": 42}}), "update_id": 125})
        self.assertEqual(self.queue[-1]["text"], "Hi")
        self.assertTrue(self.queue[-1]["group_interaction"])
        tap["data"] = "chat:go:abcdef"
        msg["text"] = "💬 Recent conversations\n1. Earlier dialogue"
        msg["reply_markup"] = {"inline_keyboard": [[{"text": "1", "callback_data": tap["data"]}]]}
        msg["from"] = {"id": 123, "is_bot": True}
        self.webhook({"callback_query": tap})
        self.assertTrue(any(body.get("command") == "go" for body in self.queue))

    def test_sleeping_host_does_not_queue_a_menu_change(self):
        with mock.patch.object(self.h, "instance", return_value={"State": {"Name": "stopped"}}):
            self.webhook({"callback_query": {"id": "cb", "from": {"id": 42}, "data": "gcard:0123456789ab:back",
                                             "message": {"chat": group(), "message_id": 10, "date": 12}}})
        self.assertEqual(self.queue, [])
        self.assertEqual(self.activity[-1]["details"]["reason"], "host_unavailable")
        self.h.ec2.start_instances.assert_not_called()
