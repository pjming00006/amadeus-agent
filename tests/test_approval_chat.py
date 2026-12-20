"""Offline tests for which Telegram chat an approval goes to: the chat the owner asked from (RA_CHAT_ID, kept by
sudo, stored with the request by the root ra-* tools: host/rootlib/ra_common/approval.py) when the wake bot's
email_approval.approval_chat allows it, else the owner's private chat. Wired end to end through ra-calendar (the
2026-12-01 case: an add asked for in the owner's group whose Approve and outcome went to the private chat).
"""

import json
import os
import unittest
from urllib.error import HTTPError
from unittest import mock

import support
from test_ra_calendar import D, OWNER_TG, RequestBase, rc

ea = h = tg_cards = None


def lambda_modules():
    global ea, h, tg_cards, telegram_bot
    import email_approval
    import handler
    import telegram_bot
    import telegram_cards
    ea, h, tg_cards = email_approval, handler, telegram_cards


OWNER = int(OWNER_TG)
GROUP = -1001                 # the owner and the bot only
SHARED = -1002                # the owner, a guest and the bot
STRANGERS = -1003             # the bot with people who aren't the owner
GROUPS = {GROUP: [OWNER], SHARED: [OWNER, 7], STRANGERS: [7, 8]}


class RequestChatTest(unittest.TestCase):
    def test_only_a_chat_id_is_taken_from_the_environment(self):
        from ra_common import approval
        self.assertEqual(approval.request_chat({"RA_CHAT_ID": "-1001"}), -1001)
        self.assertEqual(approval.request_chat({"RA_CHAT_ID": "42"}), 42)
        for bad in ("", "0", "abc", "-", "42; rm", "1" * 21, " "):
            self.assertIsNone(approval.request_chat({"RA_CHAT_ID": bad}), bad)
        self.assertIsNone(approval.request_chat({}))
        self.assertEqual(approval.with_chat({"text": "x"}, None), {"text": "x"})
        self.assertEqual(approval.with_chat({"text": "x"}, -5), {"text": "x", "chat": -5})


class RoutingTest(unittest.TestCase):
    """approval_chat alone, against FakeBotAPI's groups."""

    def setUp(self):
        lambda_modules()
        self.api = support.FakeBotAPI(dict(GROUPS))
        for mod, k, v in ((telegram_bot, "telegram_api", self.api), (h, "ALLOWED_USER_IDS", {OWNER_TG})):
            p = mock.patch.object(mod, k, v)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": OWNER_TG})
        env.start()
        self.addCleanup(env.stop)

    def test_owners_private_chat_or_missing_needs_no_check(self):
        for asked in (OWNER, None, "42", "-1001", True, 4.2):
            self.assertEqual(ea.approval_chat(asked), (OWNER, None), asked)
        self.assertEqual(self.api.calls, [])

    def test_group_with_only_the_owner_and_the_bot(self):
        self.assertEqual(ea.approval_chat(GROUP), (GROUP, None))
        self.assertEqual([m for m, _ in self.api.calls], ["getChatMember", "getChatMemberCount"])

    def test_group_with_others_moves_to_the_private_chat(self):
        self.assertEqual(ea.approval_chat(SHARED), (OWNER, SHARED))

    def test_migrated_stored_approval_outcomes_each_get_a_line(self):
        original = self.api

        def migrated(method, **params):
            if method == "getChatMember":
                return {"ok": False, "error_code": 400, "parameters": {"migrate_to_chat_id": -1009}}
            return original(method, **params)

        with mock.patch.object(telegram_bot, "telegram_api", migrated), mock.patch.object(ea.activity, "record") as record:
            for kind in ("email", "drive", "calendar", "app"):
                self.assertTrue(ea.handle_notice({"chat": GROUP, "text": "Outcome\nDetail"}, kind)["ok"])
                chat, text = original.sent()[-1]
                self.assertEqual(chat, OWNER)
                self.assertEqual(text.count("↪️ Sent here:"), 1)
                self.assertEqual(text.splitlines()[1], f"↪️ Sent here: {kind} approval chat is not usable "
                                 "(group moved to a new id); Make your next request in the new group with just "
                                 "you and the bot.")
                self.assertEqual(record.call_args.kwargs["details"]["reason"], "migrated")
                self.assertTrue(record.call_args.kwargs["details"]["daily_fallback"])

    def test_ordinary_stored_approval_outcome_has_no_fallback_line(self):
        for asked in (GROUP, None):
            self.assertTrue(ea.handle_notice({"chat": asked, "text": "Outcome"})["ok"])
        self.assertEqual(self.api.sent(), [(GROUP, "Outcome"), (OWNER, "Outcome")])

    def test_each_approval_preview_explains_private_fallback(self):
        for kind in ("email", "drive", "calendar", "app", "routes"):
            with self.subTest(kind=kind):
                self.assertTrue(ea.handle_proposal({"id": "a" * 12, "hash": "b" * 32, "text": "Preview",
                                                    "chat": STRANGERS}, kind)["ok"])
                chat, text = self.api.sent()[-1]
                self.assertEqual(chat, OWNER)
                self.assertEqual(text.splitlines(), [
                    "Preview", f"↪️ Sent here: {kind} approval chat is not usable (owner not in it); "
                    "Make your next request in the group with just you and the bot.",
                ])

    def test_full_size_preview_keeps_its_text_and_buttons(self):
        text = "📝" * (ea.TG_MAX // 2)
        self.assertTrue(ea.handle_proposal({"id": "a" * 12, "hash": "b" * 32, "text": text, "chat": STRANGERS})["ok"])
        self.assertEqual(self.api.sent()[-1], (OWNER, text))
        self.assertTrue(self.api.sent()[-2][1].startswith("↪️ Sent here: email approval chat"))
        messages = [p for method, p in self.api.calls if method == "sendMessage"]
        self.assertNotIn("reply_markup", messages[-2])
        self.assertIn("reply_markup", messages[-1])

    def test_refused_private_outcome_keeps_the_existing_trace(self):
        trace_id = "t_0123456789abcdef"
        req = {"chat": STRANGERS, "text": "Private approval result", "trace_id": trace_id}
        for result in ({"ok": False}, HTTPError("https://example.invalid", 403, "Forbidden", {}, None)):
            with self.subTest(result=result), mock.patch.object(ea.activity, "record") as record, \
                    mock.patch("builtins.print") as output, mock.patch.object(tg_cards, "telegram_send") as send:
                if isinstance(result, HTTPError):
                    send.side_effect = result
                    with self.assertRaises(HTTPError):
                        ea.handle_notice(req)
                else:
                    send.return_value = result
                    self.assertEqual(ea.handle_notice(req), {"ok": False})
                self.assertEqual(json.loads(output.call_args.args[0]), {
                    "type": "action", "action": "approval.fallback", "trace_id": trace_id, "kind": "email",
                    "outcome": "error", "reason": "owner_absent",
                })
                self.assertEqual(record.call_args.kwargs["details"]["trace_id"], trace_id)
                self.assertIsNone(record.call_args.kwargs["details"]["sent_to"])

    def test_unknown_chat_or_owner_not_a_member_falls_back_quietly(self):
        for asked in (-999, STRANGERS):
            self.assertEqual(ea.approval_chat(asked), (OWNER, None), asked)
        self.assertNotIn("getChatMemberCount", [m for m, _ in self.api.calls])  # stops at the membership check

    def test_someone_elses_private_chat(self):
        self.assertEqual(ea.approval_chat(7), (OWNER, None))
        self.assertEqual(self.api.calls, [])

    def test_failed_checks_fall_back(self):
        def broken(method, **params):
            raise OSError("HTTP Error 400")
        with mock.patch.object(telegram_bot, "telegram_api", broken):
            self.assertEqual(ea.approval_chat(GROUP), (OWNER, None))
        with mock.patch.object(self.api, "groups", {GROUP: [OWNER, 7, 8]}):
            self.assertEqual(ea.approval_chat(GROUP), (OWNER, GROUP))


class SecondAllowlistedUserTest(RoutingTest):
    """Another allowlisted user (the owner's spouse, 7) may chat with the bot, but approvals are the owner's
    alone: never shown in their private chat or a group the owner isn't in (owner decision, 2026-12-02)."""

    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(h, "ALLOWED_USER_IDS", {OWNER_TG, "7"}),
                  mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": f"{OWNER_TG},7"})):
            p.start()
            self.addCleanup(p.stop)

    def test_their_private_chat_goes_to_the_owner(self):
        self.assertEqual(ea.approval_chat(7), (OWNER, None))
        self.assertEqual(self.api.calls, [])

    def test_their_group_without_the_owner_goes_to_the_owner(self):
        with mock.patch.object(self.api, "groups", {-1004: [7]}):
            self.assertEqual(ea.approval_chat(-1004), (OWNER, None))

    def test_only_the_owner_counts(self):
        self.assertTrue(ea.is_owner(OWNER_TG))
        self.assertTrue(ea.is_owner(OWNER))
        for other in ("7", 7, "", None, "42 "):
            self.assertFalse(ea.is_owner(other), other)
        with mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": ""}):
            self.assertFalse(ea.is_owner(""))


class CalendarRoutingTest(RequestBase):
    """ra-calendar -> Lambda -> tap -> ra-calendar --approval -> notice, with RA_CHAT_ID set by the bridge."""

    def setUp(self):
        super().setUp()
        lambda_modules()
        self.api.groups = dict(GROUPS)
        self.wire_lambda()

    def propose_from(self, chat):
        env = {"RA_CHAT_ID": str(chat)} if chat is not None else {}
        with mock.patch.dict(os.environ, env):
            if chat is None:
                os.environ.pop("RA_CHAT_ID", None)
            return self.propose("add", "--title", "Haircut", "--start", f"{D} 11:00", "--end", f"{D} 11:30")

    def tap_in(self, chat, rid, rh):
        params = next(p for m, p in reversed(self.tg) if m == "sendMessage" and "reply_markup" in p)
        data = f"calendar:a:{rid}:{rh}"
        cq = {"id": "q1", "from": {"id": OWNER}, "data": data,
              "message": {"message_id": 5, "chat": {"id": chat}, "text": params["text"],
                          "reply_markup": support.approval_markup(data)}}
        h._secrets["telegram-webhook-secret"] = "s"
        telegram_bot.handle_telegram({"body": json.dumps({"callback_query": cq})}, {"x-telegram-bot-api-secret-token": "s"})
        body = self.queued[-1]
        self.assertEqual(body["chat_id"], chat)
        code, result, err = self.approve(body["calendar_approval"])
        self.assertEqual(code, 0, err)
        self.assertTrue(result["notified"])

    def test_owners_group_gets_the_request_and_the_outcome(self):
        rid, rh, _ = self.propose_from(GROUP)
        meta = json.loads(rc.read_private(rc.request_file(rid)))
        self.assertEqual(meta["chat"], GROUP)
        self.assertEqual(self.bot.calls[-1]["calendar_proposal"]["chat"], GROUP)
        (chat, text), = self.api.sent()
        self.assertEqual(chat, GROUP)
        self.tap_in(GROUP, rid, rh)
        self.assertEqual(self.bot.calls[-1]["calendar_notice"]["chat"], GROUP)
        chat, text = self.api.sent()[-1]
        self.assertEqual(chat, GROUP)
        self.assertTrue(text.startswith("✅ Event added"), text)
        self.assertEqual(len(self.cal.writes()), 1)

    def test_group_with_others_gets_only_a_notice(self):
        rid, rh, preview = self.propose_from(SHARED)
        (c1, shown), (c2, note) = self.api.sent()
        self.assertEqual(c1, OWNER)
        self.assertEqual(shown, preview + "\n↪️ Sent here: calendar approval chat is not usable (cannot post); "
                         "Make your next request in the group with just you and the bot.")
        self.assertEqual(c2, SHARED)
        self.assertEqual(note, tg_cards.MOVED_NOTICE)
        for secret in ("Haircut", rid, rh, "calendar"):
            self.assertNotIn(secret, note)
        self.tap_in(OWNER, rid, rh)
        chat, text = self.api.sent()[-1]
        self.assertEqual(chat, OWNER)
        self.assertTrue(text.startswith("✅ Event added"), text)
        self.assertEqual([c for c, _ in self.api.sent()].count(SHARED), 1)  # the outcome adds no second notice

    def test_missing_unknown_or_foreign_chat_goes_to_the_private_chat(self):
        for asked in (None, -999, STRANGERS, 7):
            rid, rh, _ = self.propose_from(asked)
            self.assertEqual(self.api.sent()[-1][0], OWNER, asked)
            self.tap_in(OWNER, rid, rh)
            self.assertEqual(self.api.sent()[-1][0], OWNER, asked)
        self.assertEqual({c for c, _ in self.api.sent()}, {OWNER})  # no group heard anything

    def test_old_request_without_a_chat_still_notifies_the_owner(self):
        rid, rh, _ = self.propose_from(None)
        self.assertNotIn("chat", json.loads(rc.read_private(rc.request_file(rid))))
        self.assertNotIn("chat", self.bot.calls[-1]["calendar_proposal"])
        self.tap_in(OWNER, rid, rh)
        self.assertNotIn("chat", self.bot.calls[-1]["calendar_notice"])


if __name__ == "__main__":
    unittest.main()
