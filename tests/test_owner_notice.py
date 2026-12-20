"""Owner notice routing and the Telegram delivery boundary."""

import unittest
from unittest import mock

import support  # noqa: F401

from chat import (  # noqa: E402
    chat_delivery, chat_titles, dev_chat, owner_notice, telegram_api, telegram_format, telegram_groups, telegram_notices,
)
from chat.notice_format import Detailed  # noqa: E402
from chat.text_turn import Destination, MessageRef  # noqa: E402

TRACE = "t_" + "a" * 16


class OwnerNoticeTest(unittest.TestCase):
    def setUp(self):
        self.client = telegram_api.Telegram("test")
        self.channel = telegram_notices.TelegramNotices(self.client)
        self.client.call = mock.Mock(return_value={"ok": True, "result": {"message_id": 7}})

    def test_origin_keeps_channel_and_normal_formatting(self):
        with mock.patch.object(telegram_notices.host_config, "ra_name", return_value="test"):
            target = owner_notice.Origin(Destination("test", "telegram", "-101"))
            sent = self.channel.send_text(target, "**Update**", markdown=True)
            self.assertEqual(sent.messages, (MessageRef(target.chat, "7"),))
            self.client.call.assert_called_once_with(
                "sendMessage", chat_id=-101, text="<b>Update</b>", parse_mode="HTML", disable_web_page_preview=True)
            self.client.call.reset_mock()
            for address in (Destination("other", "telegram", "-101"),
                            Destination("test", "slack", "C123", thread_id="1.000001")):
                with self.assertRaises(owner_notice.DeliveryError):
                    self.channel.send_text(owner_notice.Origin(address), "Update")
            self.client.call.assert_not_called()

    def test_literal_details_keep_utf16_offsets_and_outcome_visible(self):
        summary = "⚠️ Job failed 😀\nCheck the PR before merging."
        card = Detailed.build(summary, "Log: <&>\n**literal** 😀")
        self.assertEqual(str(card), summary + "\n── Details ──\nLog: <&>\n**literal** 😀")
        sent = self.channel.send_text(owner_notice.Private(42), card)
        params = self.client.call.call_args.kwargs
        self.assertNotIn("parse_mode", params)
        title, quote = params["entities"]
        self.assertEqual([title["type"], quote["type"]], ["bold", "expandable_blockquote"])
        self.assertEqual(params["text"].encode("utf-16-le")[2 * quote["offset"]:].decode("utf-16-le"), card.detail)
        self.channel.finish_card(sent.messages[0], card, "✅ Done", presentation=params["entities"])
        edited = self.client.call.call_args.kwargs
        self.assertTrue(edited["text"].endswith("\n\n✅ Done"))
        self.assertEqual(edited["entities"], params["entities"])
        self.assertEqual(quote["offset"] + quote["length"], telegram_format.size(card))
        for plain in (str(card), Detailed.build(summary, " "), Detailed.build(card, "ambiguous")):
            self.channel.send_text(owner_notice.Private(42), plain)
            self.assertEqual(self.client.call.call_args.kwargs["entities"], [title])

    def test_notice_fallback_and_long_button_result(self):
        card = Detailed.build("🛠 Job abc123 needs a decision\nReview the draft.", "😀" * 3000)
        button = owner_notice.CommandButton("+1 Round", "decide_job", "abc123:more1")
        self.client.call.side_effect = [{"ok": False, "error_code": 400, "description": "can't parse entities"},
                                        {"ok": True, "result": {"message_id": 7}}, {"ok": True, "result": {"message_id": 7}}]
        sent = self.channel.send_text(owner_notice.Private(42), card, buttons=[button])
        self.assertFalse(sent.failed)
        first, retry = [call.kwargs for call in self.client.call.call_args_list]
        self.assertEqual(first.pop("entities")[-1]["type"], "expandable_blockquote")
        self.assertEqual(first, retry)
        self.assertTrue(first["text"].endswith("…"))
        self.assertLessEqual(telegram_format.size(first["text"]), telegram_notices.TEXT_LIMIT - 350)
        self.channel.finish_card(sent.messages[0], first["text"], "✅ Done " + "😀" * 3000)
        edited = self.client.call.call_args.kwargs
        self.assertIn("\n\n✅ Done", edited["text"])
        self.assertLessEqual(telegram_format.size(edited["text"]), telegram_notices.TEXT_LIMIT)

    def test_result_and_stale_edits_retry_only_definite_entity_refusals(self):
        card = Detailed.build("⚠️ Job abc123 needs attention", "Paths: 😀 <&>")
        ref = self.channel.message_ref(owner_notice.Private(42), 7)
        for edit in (lambda: self.channel.edit_notice(ref, card.with_footer("🗑 Out of date")),
                     lambda: self.channel.finish_card(ref, card, "✅ Done",
                                                      presentation=telegram_format.notice_entities(card, card.detail))):
            self.client.call.reset_mock()
            self.client.call.side_effect = [{"ok": False, "error_code": 400, "description": "can't parse entities"},
                                            {"ok": True, "result": {"message_id": 7}}]
            self.assertTrue(edit())
            first, retry = self.client.call.call_args_list
            self.assertEqual(first.args, ("editMessageText",))
            self.assertEqual(first.kwargs.pop("entities")[-1]["type"], "expandable_blockquote")
            self.assertEqual(first, retry)
            self.assertEqual(retry.kwargs["reply_markup"], {"inline_keyboard": []})
            for error in (None, {"ok": False, "error_code": 400, "description": "message not found"}):
                self.client.call.reset_mock()
                self.client.call.side_effect = [error]
                self.assertFalse(edit())
                self.client.call.assert_called_once()

    def test_command_card_keeps_buttons_and_title_together_and_removes_buttons_on_edit(self):
        title = "🛠 Job abc123 needs a decision"
        text = f"**{title}**\n\n" + "< & " * 1250
        button = owner_notice.CommandButton("+1 Round", "decide_job", "abc123:more1")
        sent = self.channel.send_text(owner_notice.Private(42), text, buttons=[button], markdown=True)
        self.assertEqual(self.client.call.call_count, 1)
        params = self.client.call.call_args.kwargs
        self.assertIn(title, params["text"].splitlines()[0])
        self.assertEqual(params["reply_markup"], {"inline_keyboard": [
            [{"text": "+1 Round", "callback_data": "jobdecision:abc123:more1"}]]})

        card = f"{title}\nPR"
        entities = [{"type": "bold", "offset": 0, "length": telegram_format.size(title)},
                    {"type": "text_link", "offset": telegram_format.size(title) + 1, "length": 2,
                     "url": "https://github.com/owner/repo/pull/7"}]
        footer = "✅ +1 Round (09:30)"
        self.assertTrue(self.channel.finish_card(sent.messages[0], card, footer, presentation=entities))
        self.client.call.assert_called_with("editMessageText", chat_id=42, message_id=7, text=f"{card}\n\n{footer}",
                                            disable_web_page_preview=True, entities=entities,
                                            reply_markup={"inline_keyboard": []})

    @staticmethod
    def group(chat, title):
        return {"ok": True, "result": {"id": chat, "title": title, "type": "supergroup"}}

    def test_named_group_matches_full_current_title_and_checks_membership(self):
        title = '[Project] "Updates" ' + "2026 " * 15 + "December"
        state = {"-90": {"title": chat_titles.clean(title), "migrated_to": "-101"},
                 "-101": {"title": chat_titles.clean(title)}, "42": {"title": title}}
        self.client.call.side_effect = [
            self.group(-101, title),
            {"ok": True, "result": {"status": "member"}},
            {"ok": True, "result": {"message_id": 7}},
        ]
        with (mock.patch.object(chat_titles, "_load", return_value=state),
              mock.patch.object(telegram_groups.tracing, "write_action") as trace):
            sent = self.channel.send_text(owner_notice.NamedGroup(title, 42), "Update", trace_id=TRACE)
        self.assertEqual(sent.messages[0].destination.chat_id, "-101")
        self.assertEqual(self.client.call.call_args_list, [
            mock.call("getChat", chat_id=-101),
            mock.call("getChatMember", chat_id=-101, user_id=42),
            mock.call("sendMessage", chat_id="-101", text="Update", disable_web_page_preview=True,
                      entities=[{"type": "bold", "offset": 0, "length": 6}]),
        ])
        trace.assert_called_once_with("owner_notice", "owner_notice.named_group", "ok", None, TRACE)

    def test_named_group_skips_unrelated_gone_chat(self):
        state = {"-102": {"title": "Old group"}, "-101": {"title": "Updates"}}
        for error_code, description in ((400, "Bad Request: chat not found"),
                                        (403, "Forbidden: bot was kicked from the group chat")):
            with (self.subTest(error_code=error_code),
                  mock.patch.object(chat_titles, "_load", return_value=state),
                  mock.patch.object(telegram_groups.tracing, "write_action") as trace):
                self.client.call.reset_mock()
                self.client.call.side_effect = [
                    {"ok": False, "error_code": error_code, "description": description},
                    self.group(-101, "Updates"),
                    {"ok": True, "result": {"status": "member"}},
                    {"ok": True, "result": {"message_id": 7}},
                ]
                sent = self.channel.send_text(owner_notice.NamedGroup("Updates", 42), "Update", trace_id=TRACE)
                self.assertEqual(sent.chat_id, "-101")
                self.assertEqual(self.client.call.call_args.kwargs["chat_id"], "-101")
                trace.assert_called_once_with("owner_notice", "owner_notice.named_group", "ok", None, TRACE)

    def test_named_group_follows_live_migration_and_checks_new_chat_once(self):
        moved = {"ok": False, "error_code": 400, "parameters": {"migrate_to_chat_id": -101}}
        for state in ({"-90": {}}, {"-90": {}, "-101": {}}, {"-101": {}, "-90": {}}):
            with (self.subTest(state=state),
                  mock.patch.object(chat_titles, "_load", return_value=state),
                  mock.patch.object(telegram_groups.tracing, "write_action")):
                self.client.call.reset_mock()
                answers = {"-90": moved, "-101": self.group(-101, "Updates")}
                lookup_order = list(state) if "-101" in state else ["-90", "-101"]
                self.client.call.side_effect = [
                    *(answers[chat] for chat in lookup_order),
                    {"ok": True, "result": {"status": "member"}},
                    {"ok": True, "result": {"message_id": 7}},
                ]
                sent = self.channel.send_text(owner_notice.NamedGroup("Updates", 42), "Update", trace_id=TRACE)
                self.assertEqual(sent.chat_id, "-101")
                self.assertEqual(self.client.call.call_args_list[:3], [
                    *(mock.call("getChat", chat_id=int(chat)) for chat in lookup_order),
                    mock.call("getChatMember", chat_id=-101, user_id=42),
                ])

    def test_named_group_refuses_when_another_candidate_cannot_be_verified(self):
        state = {"-101": {"title": "Updates"}, "-102": {"title": "Old group"}}
        for response in (None, {"ok": False, "error_code": 403, "description": "Forbidden"},
                         {"ok": False, "error_code": 429, "description": "Too Many Requests"}):
            with (self.subTest(response=response),
                  mock.patch.object(chat_titles, "_load", return_value=state),
                  mock.patch.object(telegram_groups.tracing, "write_action") as trace):
                self.client.call.reset_mock()
                self.client.call.side_effect = [self.group(-101, "Updates"), response]
                sent = self.channel.send_text(owner_notice.NamedGroup("Updates", 42), "Update", trace_id=TRACE)
                self.assertFalse(sent.messages)
                self.assertEqual(self.client.call.call_args_list, [
                    mock.call("getChat", chat_id=-101), mock.call("getChat", chat_id=-102)])
                trace.assert_called_once_with("owner_notice", "owner_notice.named_group",
                                              "refused", "title_unverified", TRACE)

    def test_named_group_refuses_stale_or_unverified_title(self):
        target = owner_notice.NamedGroup("Updates", 42)
        for response, reason in ((self.group(-101, "Renamed"), "unknown_or_ambiguous_group"),
                                 (None, "title_unverified")):
            with (self.subTest(response=response),
                  mock.patch.object(chat_titles, "_load", return_value={"-101": {"title": "Updates"}}),
                  mock.patch.object(telegram_groups.tracing, "write_action") as trace):
                self.client.call.reset_mock(return_value=True)
                self.client.call.return_value = response
                self.assertFalse(self.channel.send_text(target, "Update", trace_id=TRACE).messages)
                self.client.call.assert_called_once_with("getChat", chat_id=-101)
                trace.assert_called_once_with("owner_notice", "owner_notice.named_group", "refused", reason, TRACE)

    def test_named_group_refuses_ambiguous_live_title_and_unverified_membership(self):
        state = {"-101": {"title": "Updates"}, "-102": {"title": "Old title"}}
        target = owner_notice.NamedGroup("Updates", 42)
        with (mock.patch.object(chat_titles, "_load", return_value=state),
              mock.patch.object(telegram_groups.tracing, "write_action") as trace):
            self.client.call.side_effect = [self.group(-101, "Updates"), self.group(-102, "Updates")]
            self.assertFalse(self.channel.send_text(target, "Update", trace_id=TRACE).messages)
            self.assertEqual(self.client.call.call_args_list, [
                mock.call("getChat", chat_id=-101), mock.call("getChat", chat_id=-102)])
            trace.assert_called_once_with("owner_notice", "owner_notice.named_group", "refused",
                                          "unknown_or_ambiguous_group", TRACE)
            del state["-102"]
            self.client.call.side_effect = [self.group(-101, "Updates"),
                                            {"ok": True, "result": {"status": "restricted"}}]
            self.assertFalse(self.channel.send_text(target, "Update", trace_id=TRACE).messages)
            self.client.call.assert_called_with("getChatMember", chat_id=-101, user_id=42)
            self.assertEqual(trace.call_args.args[2:], ("refused", "membership_unverified", TRACE))

    def test_dev_delivery_returns_private_reference_after_group_refusal(self):
        self.client.call.side_effect = [
            {"ok": True, "result": {"status": "member"}},
            {"ok": False, "error_code": 403, "description": "Forbidden: bot was kicked from the group chat"},
            {"ok": True, "result": {"message_id": 7}},
            {"ok": True, "result": {"message_id": 7}},
        ]
        with (mock.patch.object(dev_chat, "get", return_value="-101"),
              mock.patch.object(dev_chat, "title", return_value="Dev"),
              mock.patch.object(dev_chat, "_checked", {}),
              mock.patch.object(chat_delivery, "claim_report", return_value=True),
              mock.patch.object(chat_delivery, "report") as report):
            sent = self.channel.send_text(owner_notice.Dev(42, 42, "abc123"), "Update", trace_id=TRACE)
        self.assertTrue(sent.fell_back)
        message, = sent.messages
        self.assertEqual(message.destination.chat_id, "42")
        self.assertEqual(message.message_id, "7")
        self.assertTrue(self.channel.edit_notice(message, "Updated"))
        self.assertEqual(self.client.call.call_args.args, ("editMessageText",))
        self.assertEqual(self.client.call.call_args.kwargs["chat_id"], 42)
        report.assert_called_once()

    def test_worker_respects_instance_switch_before_loading_chat_config(self):
        with (mock.patch.object(telegram_notices.host_config, "instance_policy") as policy,
              mock.patch.object(telegram_notices.host_config, "aws_client") as client):
            policy.return_value.telegram_clients_enabled.return_value = False
            self.assertEqual(owner_notice.worker_channel(), (None, None))
            client.assert_not_called()

    def test_worker_uses_the_first_configured_owner(self):
        config = {"telegram_user_ids": [42, 43], "bot_token_parameter": "/test/token"}
        with (mock.patch.object(telegram_notices.host_config, "instance_policy"),
              mock.patch.object(telegram_notices.host_config, "aws_client") as client,
              mock.patch.object(telegram_notices.host_config, "chat_config", return_value=config),
              mock.patch.object(telegram_notices.host_config, "bot_token", return_value="test") as token):
            channel, owner = owner_notice.worker_channel()
        token.assert_called_once_with(config, client.return_value)
        self.assertIsInstance(channel, telegram_notices.TelegramNotices)
        self.assertEqual(owner, "42")
