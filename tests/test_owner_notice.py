"""Owner notice routing and the Telegram delivery boundary."""

import unittest
from unittest import mock

import support  # noqa: F401

from chat import chat_titles, owner_notice, telegram_api  # noqa: E402
from chat.text_turn import Destination  # noqa: E402

TRACE = "t_" + "a" * 16


class OwnerNoticeTest(unittest.TestCase):
    def setUp(self):
        self.channel = telegram_api.Telegram("test")
        self.channel.call = mock.Mock(return_value={"ok": True, "result": {"message_id": 7}})

    def test_origin_keeps_channel_and_normal_formatting(self):
        with mock.patch.object(owner_notice.host_config, "ra_name", return_value="test"):
            target = owner_notice.Origin(Destination("test", "telegram", "-101"))
            self.assertEqual(owner_notice.send_text(self.channel, target, "**Update**", markdown=True), [7])
            self.channel.call.assert_called_once_with(
                "sendMessage", chat_id=-101, text="<b>Update</b>", parse_mode="HTML", disable_web_page_preview=True)
            self.channel.call.reset_mock()
            for address in (Destination("other", "telegram", "-101"),
                            Destination("test", "slack", "C123", thread_id="1.000001")):
                with self.assertRaises(owner_notice.DeliveryError):
                    owner_notice.send_text(self.channel, owner_notice.Origin(address), "Update")
            self.channel.call.assert_not_called()

    def test_named_group_matches_current_title_and_checks_membership(self):
        state = {"-90": {"title": "Project Updates", "migrated_to": "-101"},
                 "-101": {"title": "Project Updates"}, "42": {"title": "Project Updates"}}
        self.channel.call.side_effect = [
            {"ok": True, "result": {"status": "member"}},
            {"ok": True, "result": {"message_id": 7}},
        ]
        with (mock.patch.object(chat_titles, "_load", return_value=state),
              mock.patch.object(owner_notice.tracing, "write_action") as trace):
            ids = owner_notice.send_text(self.channel, owner_notice.NamedGroup("Project  updates", 42),
                                         "Update", trace_id=TRACE)
        self.assertEqual(ids, [7])
        self.assertEqual(self.channel.call.call_args_list, [
            mock.call("getChatMember", chat_id=-101, user_id=42),
            mock.call("sendMessage", chat_id="-101", text="Update", disable_web_page_preview=True,
                      entities=[{"type": "bold", "offset": 0, "length": 6}]),
        ])
        trace.assert_called_once_with("owner_notice", "owner_notice.named_group", "ok", None, TRACE)

    def test_named_group_refuses_ambiguous_or_unverified_route(self):
        state = {"-101": {"title": "Updates"}, "-102": {"title": "Updates"}}
        target = owner_notice.NamedGroup("Updates", 42)
        with (mock.patch.object(chat_titles, "_load", return_value=state),
              mock.patch.object(owner_notice.tracing, "write_action") as trace):
            self.assertEqual(owner_notice.send_text(self.channel, target, "Update", trace_id=TRACE), [])
            self.channel.call.assert_not_called()
            trace.assert_called_once_with("owner_notice", "owner_notice.named_group", "refused",
                                          "unknown_or_ambiguous_group", TRACE)
            del state["-102"]
            self.channel.call.return_value = {"ok": True, "result": {"status": "left"}}
            self.assertEqual(owner_notice.send_text(self.channel, target, "Update", trace_id=TRACE), [])
            self.channel.call.assert_called_once_with("getChatMember", chat_id=-101, user_id=42)
            self.assertEqual(trace.call_args.args[2:], ("refused", "membership_unverified", TRACE))

    def test_worker_respects_instance_switch_before_loading_chat_config(self):
        with (mock.patch.object(owner_notice.host_config, "instance_policy") as policy,
              mock.patch.object(owner_notice.host_config, "aws_client") as client):
            policy.return_value.telegram_clients_enabled.return_value = False
            self.assertEqual(owner_notice.worker_channel(), (None, None))
            client.assert_not_called()

    def test_worker_uses_the_first_configured_owner(self):
        config = {"telegram_user_ids": [42, 43], "bot_token_parameter": "/test/token"}
        with (mock.patch.object(owner_notice.host_config, "instance_policy"),
              mock.patch.object(owner_notice.host_config, "aws_client") as client,
              mock.patch.object(owner_notice.host_config, "chat_config", return_value=config),
              mock.patch.object(owner_notice.host_config, "bot_token", return_value="test") as token):
            channel, owner = owner_notice.worker_channel()
        token.assert_called_once_with(config, client.return_value)
        self.assertIsInstance(channel, telegram_api.Telegram)
        self.assertEqual(owner, "42")
