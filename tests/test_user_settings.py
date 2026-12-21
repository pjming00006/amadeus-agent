"""Offline owner commands, root-signed proposals, and shared timezone readers."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
import os
import time
import io
import json
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from botocore.exceptions import ClientError

import support

from test_wake_bot_tasks import FakeScheduler

import activity  # noqa: E402
import eventbridge_schedules  # noqa: E402
import handler  # noqa: E402
import host_config  # noqa: E402
import telegram_bot  # noqa: E402
from chat import chat_handoff, turn_core  # noqa: E402
from ra_common import approval, owner_tz, turn, user_settings  # noqa: E402
import settings_runtime  # noqa: E402
import tasks  # noqa: E402
import telegram_cards  # noqa: E402
import telegram_settings  # noqa: E402


class SettingsObjects:
    def __init__(self):
        self.body, self.etag = None, None
        self.auxiliary = {}
        self.gets = 0
        self.before_put = None

    def get_object(self, Bucket, Key):
        assert Bucket == "test-settings"
        if Key != user_settings.STATE_KEY:
            if Key not in self.auxiliary:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            body, etag = self.auxiliary[Key]
            return {"Body": io.BytesIO(body), "ETag": etag}
        self.gets += 1
        if self.body is None:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        return {"Body": io.BytesIO(self.body), "ETag": self.etag}

    def list_objects_v2(self, Bucket, Prefix, MaxKeys):
        assert Bucket == "test-settings" and Prefix == user_settings.STATE_KEY and MaxKeys == 1
        return {"Contents": [{"Key": Prefix}] if self.body is not None else []}

    def put_object(self, Bucket, Key, Body, ContentType, **condition):
        assert Bucket == "test-settings"
        if Key != user_settings.STATE_KEY:
            _, previous = self.auxiliary.get(Key, (None, None))
            expected = {"IfMatch": previous} if previous else {"IfNoneMatch": "*"}
            if condition != expected:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
            etag = json.loads(Body)["revision"]
            self.auxiliary[Key] = (Body, etag)
            return {"ETag": etag}
        if self.before_put:
            hook, self.before_put = self.before_put, None
            hook()
        expected = {"IfMatch": self.etag} if self.body is not None else {"IfNoneMatch": "*"}
        if condition != expected:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.body, self.etag = Body, json.loads(Body)["revision"]
        return {"ETag": self.etag}


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.objects = SettingsObjects()
        self.sent = []
        self.requests = []
        self.date = int(time.time())
        self.update_id = 0
        self.patches = [
            mock.patch.object(activity, "BUCKET", "test-settings"),
            mock.patch.object(activity, "s3", return_value=self.objects),
            mock.patch.object(activity, "write", side_effect=support.LAMBDA_ACTIVITY.append),
            mock.patch.object(handler, "matches_secret", side_effect=lambda value, name: value == "test-secret"),
            mock.patch.object(telegram_bot, "check_webhook_once"),
            mock.patch.object(handler, "allowed_user_ids", return_value=["42", "99"]),
            mock.patch.object(handler, "ALLOWED_USER_IDS", {"42", "99"}),
            mock.patch.object(telegram_bot, "telegram_api", side_effect=self.telegram),
            mock.patch.object(telegram_settings.approval, "approval_key", return_value=support.SIGN_KEY),
            mock.patch.object(telegram_cards, "webhook_secret_now", return_value="test-secret"),
            mock.patch.dict("os.environ", {"TIMEZONE": "America/Los_Angeles"}),
            mock.patch.object(tasks, "TZ_NAME", "America/Los_Angeles"),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)
        support.LAMBDA_ACTIVITY.clear()

    def telegram(self, method, **kwargs):
        self.sent.append((method, kwargs))
        return {"ok": True, "result": {"message_id": len(self.sent)}}

    def webhook(self, secret="test-secret", **update):
        self.update_id += 1
        update.setdefault("update_id", self.update_id)
        return handler.handler({"rawPath": "/telegram", "body": json.dumps(update),
                                "headers": {"x-telegram-bot-api-secret-token": secret}}, None)

    def command(self, text, user=42, date=100, **fields):
        result = self.webhook(message={"from": {"id": user}, "chat": {"id": user}, "text": text, "date": date},
                              **fields)
        self.assertEqual(result["statusCode"], 200)
        return json.loads(result["body"])["text"]

    def store(self):
        return settings_runtime.store()

    def test_default_validation_owner_and_command_replay(self):
        self.assertIn("America/Los_Angeles (default)", self.command("/settings"))
        self.assertIn("Not authorized", self.command("/settings set timezone Asia/Tokyo", user=99))
        for invalid in ("Europe/Nowhere", "../etc/passwd", "UTC+10"):
            self.assertIn("IANA time zone", self.command(f"/settings set timezone {invalid}"))
        self.assertIsNone(self.objects.body)
        self.assertEqual(self.command("/settings set timezone Asia/Tokyo", update_id=100), "✅ Time zone set to Asia/Tokyo")
        self.assertIn("out of date", self.command("/settings set timezone Europe/Paris", update_id=99))
        self.assertIn("Asia/Tokyo (stored)", self.command("/settings"))
        ev = next(e for e in support.LAMBDA_ACTIVITY if (e["action"], e["outcome"]) == ("set", "done"))
        self.assertEqual(ev["actor"], "owner")
        self.assertEqual(ev["details"]["setting"], "timezone")
        self.assertRegex(ev["details"]["trace_id"], r"^t_[0-9a-f]+$")
        self.assertNotIn("Asia/Tokyo", json.dumps(ev))

    def test_streaming_is_one_approved_platform_preference(self):
        self.assertIn("Telegram streaming: on (default)", self.command("/settings"))
        self.assertIn("Use on or off.", self.command("/settings set telegram_streaming wrong"))
        self.assertEqual(self.tool("propose", "telegram_streaming", "off")[0], 0)
        card = self.sent[-1][1]
        self.tap(card, user=99)
        self.assertEqual(self.store().effective("telegram_streaming"), ("on", "default"))
        self.tap(card)
        self.assertIn("Telegram streaming: off (stored)", self.tool("show")[1])

    def test_host_reads_gpu_install_default_only_under_its_own_project(self):
        descriptor = {"bucket": "test-settings", "gpu_runtime_default_parameter": "/other/gpu-model/runtime-default"}
        ssm = support.FakeSSM({"/test/user-settings": json.dumps(descriptor),
                               "/test/gpu-model/runtime-default": "0.5"})
        aws = mock.Mock()
        aws.client.side_effect = lambda service, **kwargs: {"ssm": ssm, "s3": self.objects}[service]

        store = user_settings.host_store(aws, "us-west-2", "test")

        self.assertEqual(store.effective("gpu_runtime_hours"), (0.5, "default"))
        self.assertEqual(ssm.calls, [("/test/user-settings", {}), ("/test/gpu-model/runtime-default", {})])

    def tool(self, *argv, receive=None):
        root = support.load_tool("ra-settings")

        def invoke(FunctionName, Payload):
            event = json.loads(Payload)
            self.requests.append(event)
            result = (receive or handler.handler)(event, None)
            return {"Payload": io.BytesIO(json.dumps(result).encode())}

        aws = mock.Mock()
        aws.client.return_value.invoke.side_effect = invoke

        with (mock.patch.object(root.os, "geteuid", return_value=0),
              mock.patch.object(root.approval, "load_approval_key", return_value=support.SIGN_KEY),
              mock.patch.object(root.approval, "chat_config", return_value={"function_name": "test"}),
              mock.patch.object(root.approval, "aws", return_value=(aws, None, None)),
              mock.patch.object(user_settings, "host_store", side_effect=lambda *args: self.store()),
              mock.patch.object(root.trace, "TRACE", trace_data := {}),
              mock.patch.object(root.trace, "trace_write") as traced,
              mock.patch.object(root.trace, "current_trace_id", return_value="t_12345678"),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            code = root.main(list(argv))
        self.trace = trace_data
        traced.assert_called_once()
        self.assertEqual(traced.call_args.args, ("ra-settings", code))
        return code, out.getvalue(), err.getvalue()

    def owner_tool(self, text, *argv):
        grant = user_settings.owner_request(text, self.date, len(self.requests) + 1)
        self.assertIsNotNone(grant)
        record = {"kind": turn.OWNER_TEXT, "setting_request": grant, "pid": 20, "start": 2,
                  "parent": 10, "parent_start": 1}
        with (mock.patch.object(turn, "_matching", return_value=([record], [])),
              mock.patch.object(turn, "bridge_main_pid", return_value=10),
              mock.patch.object(turn, "bridge_turns", return_value=[(20, 2)]),
              mock.patch.object(turn, "ancestry", return_value=[(20, 2), (10, 1)])):
            return self.tool(*argv)

    def test_discover_change_read_back_and_follow_new_default(self):
        key = "chats_recent_count"
        code, listing, err = self.tool("list")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.trace["action"], "settings.list")
        self.assertIn(key, listing)
        self.assertIn("handoff_history_tokens", listing)
        self.assertNotIn("github_rate", listing)
        self.assertLess(len(listing.splitlines()), len(user_settings.REGISTRY))
        self.assertEqual(self.objects.gets, 0)
        code, detail, err = self.tool("get", key)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.trace["action"], "settings.get")
        for field in ("recent conversations", "5 (default)", "Default: 5", "whole number from 1 to 8",
                      "matching verified owner message", "next conversation list"):
            self.assertIn(field, detail)
        self.assertIn("Applied", self.owner_tool("Set /chats to show 6 recent chats.", "set", key, "6")[1])
        self.assertIn("6 (stored)\nDefault: 5", self.tool("get", key)[1])
        self.assertIn("Applied", self.owner_tool(f"Reset {key} to default.", "reset", key)[1])
        self.assertEqual(self.trace["action"], "settings.direct_reset")
        self.assertNotIn("value", self.trace["meta"])
        self.assertNotIn(key, self.store().read()[0]["values"])
        self.assertFalse(self.sent)
        event = support.LAMBDA_ACTIVITY[-1]
        self.assertEqual((event["action"], event["outcome"]), ("direct_reset", "done"))
        self.assertEqual(event["details"]["trace_id"], "t_12345678")
        self.assertNotIn("value", event["details"])
        with mock.patch.dict(user_settings.REGISTRY, {key: replace(user_settings.REGISTRY[key], default=4)}):
            self.assertIn("4 (default)", self.tool("get", key)[1])

    def test_new_direct_declaration_needs_no_handler_and_grants_only_the_requested_action(self):
        key = "sample_style"
        spec = user_settings.Setting("Sample style", str, "format", user_settings.DIRECT, "next list",
                                     "Use brief or full.", "brief", choices=("brief", "full"))
        with mock.patch.dict(user_settings.REGISTRY):
            user_settings.register({key: spec})
            self.assertIn("Applied", self.owner_tool(f"Set {key} to full", "set", key, "full")[1])
            self.assertIn("Waiting", self.owner_tool(f"Set {key} to brief", "reset", key)[1])
            self.assertIn("Waiting", self.owner_tool(f"Reset {key}", "set", key, "brief")[1])
            self.assertEqual(self.store().effective(key), ("full", "stored"))
            self.assertIn("Applied", self.owner_tool(f"Reset {key}", "reset", key)[1])
            self.assertEqual(self.store().effective(key), ("brief", "default"))
            self.assertFalse(self.store().read()[0]["pending"])

    def test_sensitive_reset_needs_signed_owner_tap_even_for_equal_override(self):
        for order, (key, saved) in enumerate((("handoff_history_tokens", 123456),
                                             ("model_gateway_max_inflight", 4)), 1):
            self.store().set(key, saved, (self.date + order, order))
            default = self.store().default(key)
            self.assertIn("Owner must tap Apply", self.tool("get", key)[1])
            self.assertIsNone(user_settings.owner_request(f"Reset {key}", self.date, order))
            with mock.patch.object(turn, "owner_text_order", return_value=[self.date, order]) as match:
                code, out, err = self.tool("reset", key)
                match.assert_not_called()
            self.assertEqual(code, 0, err)
            self.assertIn("Waiting", out)
            self.assertNotIn("Applied", out)
            self.assertEqual(self.trace["action"], "settings.reset")
            self.assertEqual(support.LAMBDA_ACTIVITY[-1]["action"], "propose_reset")
            card = self.sent[-1][1]
            self.assertIn("Restore default?", card["text"])
            self.assertIn(f"Current: {saved}\nDefault: {default}", card["text"])
            self.tap(card, user=99)
            self.tap(card, text=card["text"].replace("Restore default?", "Apply setting change?"))
            self.assertEqual(self.store().effective(key), (saved, "stored"))
            self.tap(card)
            self.assertEqual(self.store().effective(key), (default, "default"))
            self.assertNotIn(key, self.store().read()[0]["values"])
        events = [e for e in support.LAMBDA_ACTIVITY if e["action"] == "apply_reset"]
        self.assertEqual([e["outcome"] for e in events], ["approved", "approved"])
        self.assertEqual(events[0]["details"]["origin_trace_id"], "t_12345678")
        for event in support.LAMBDA_ACTIVITY:
            if event["source"] == "settings":
                self.assertNotIn("value", event["details"])
                self.assertNotIn("current", event["details"])

    def test_failed_approval_write_keeps_the_override_and_card(self):
        key = "chat_compact_at_tokens"
        self.store().set(key, 300000, (100, 1))
        self.assertIn("Waiting", self.tool("reset", key)[1])
        card = self.sent[-1][1]
        original = self.objects.body
        with mock.patch.object(self.objects, "put_object", side_effect=OSError):
            result = self.tap(card)
        method, toast = self.sent[-1]
        self.assertEqual(method, "answerCallbackQuery")
        self.assertEqual(toast["text"], "Settings storage is unavailable.")
        self.assertEqual(result["body"], "ok")  # Leave the card available for retry.
        self.assertEqual(self.objects.body, original)
        self.assertEqual(support.LAMBDA_ACTIVITY[-1]["outcome"], "failed")
        self.assertIn("300000 (stored)", self.tool("get", key)[1])
        self.assertIn("Default restored", self.tap(card)["body"])
        self.assertIn("200000 (default)", self.tool("get", key)[1])

    def test_reset_binds_current_install_default_and_rechecks_commitments(self):
        key = "tasks_max"
        self.store().set(key, 30, (100, 1))
        with (mock.patch.dict(os.environ, MAX_TASKS="12"),
              mock.patch.object(tasks, "limit_conflict", return_value=None) as check):
            self.assertIn("30 (stored)\nDefault: 12", self.tool("get", key)[1])
            self.assertIn("Waiting", self.tool("reset", key)[1])
            check.assert_called_once_with(key, 12)
            card = self.sent[-1][1]
            with mock.patch.dict(os.environ, MAX_TASKS="13"):
                self.tap(card)
                self.assertEqual(self.store().effective(key), (30, "stored"))
            check.return_value = "Too many schedules."
            self.tap(card)
            self.assertEqual(check.call_count, 2)
            self.assertEqual(self.store().effective(key), (30, "stored"))

    def test_reset_write_failure_and_refusals_never_report_success(self):
        key = "chats_title_chars"
        self.store().set(key, 22, (100, 1))
        with mock.patch.object(self.objects, "put_object", side_effect=OSError):
            code, out, err = self.owner_tool(f"Reset {key}", "reset", key)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("unavailable", err)
        self.assertEqual(support.LAMBDA_ACTIVITY[-1]["outcome"], "failed")
        self.assertEqual(self.store().effective(key), (22, "stored"))
        for args in (("get", "unknown"), ("reset", "github_rate"), ("set", "github_rate", "99"),
                     ("reset", key, "15"), ("reset",)):
            self.assertEqual(self.tool(*args)[:2], (3, ""))
        with support.live_turn("jobfail"):
            self.assertEqual(self.tool("reset", key)[:2], (3, ""))
        self.assertEqual(len(self.requests), 1)

    def test_registry_classifies_every_setting_and_rejects_missing_policy(self):
        direct = {"chats_recent_count", "chats_title_chars"}
        self.assertEqual(len(user_settings.REGISTRY.keys() - direct), 40)
        for key, spec in user_settings.REGISTRY.items():
            self.assertEqual(user_settings.policy(key), "owner_chat" if key in direct else "owner_approval", key)
            self.assertTrue(spec.category and spec.effective and spec.default_source, key)
            if spec.value_type is str:
                self.assertTrue(spec.choices or spec.validator, key)
            else:
                self.assertLess(spec.minimum, spec.maximum, key)
            user_settings.validate(key, self.store().default(key))
        with self.assertRaises(ValueError):
            user_settings.register(user_settings.CHAT_DISPLAY)
        key = "chats_recent_count"
        for risk in (None, "", "unclassified"):
            spec = replace(user_settings.REGISTRY[key], risk=risk)
            with mock.patch.dict(user_settings.REGISTRY, {key: spec}):
                self.assertEqual(self.tool("propose", key, "4")[0], 3)
                self.assertEqual(self.tool("reset", key)[0], 3)
                self.assertIsNone(user_settings.owner_request(f"Reset {key}", self.date, 1))
                self.assertIn("Unknown setting policy", self.command(f"/settings set {key} 4"))
                with self.assertRaises(ValueError):
                    self.store().apply_direct(key, 4, [100, 1], "a", 0, None, 100)
        self.assertIsNone(self.objects.body)

    def test_owner_chat_applies_bounded_preferences_without_a_card(self):
        with mock.patch.object(turn, "owner_text_order", side_effect=lambda *_: [self.date, len(self.requests) + 1]):
            for key, default, maximum in (("chats_recent_count", 5, 8), ("chats_title_chars", 15, 40)):
                self.assertEqual(self.store().effective(key), (default, "default"))
                for bad in ("0", str(maximum + 1), "1.5", "on"):
                    self.assertEqual(self.tool("propose", key, bad)[0], 3)
                for value in (1, maximum, default):
                    code, out, err = self.tool("propose", key, str(value))
                    self.assertEqual(code, 0, err)
                    self.assertIn("Applied", out)
                    self.assertNotIn("Waiting", out)
                    self.assertEqual(self.store().effective(key), (value, "stored"))
                    self.assertEqual(self.trace["action"], "settings.direct")
                    self.assertNotIn("value", self.trace["meta"])
        self.assertFalse(self.sent)
        self.assertFalse(self.store().read()[0].get("pending"))
        events = [e for e in support.LAMBDA_ACTIVITY if e["action"] == "direct"]
        self.assertEqual(len(events), 6)
        for ev in events:
            self.assertEqual((ev["actor"], ev["outcome"]), ("agent", "done"))
            self.assertEqual(ev["details"]["trace_id"], "t_12345678")
            self.assertNotIn("value", ev["details"])

    def test_off_turn_or_background_can_only_stage_even_with_spoofed_environment(self):
        key = "chats_recent_count"
        with mock.patch.dict(os.environ, RA_TASK_KIND="owner_text", RA_USER_ID="42", RA_CHAT_ID="42"):
            self.assertIn("Waiting", self.tool("propose", key, "2")[1])
            for kind in ("task", "mail", "peer_mail", "decision", "followup"):
                with support.live_turn(kind):
                    self.assertIn("Waiting", self.tool("propose", key, "3")[1])
            self.assertEqual(self.store().effective(key), (5, "default"))
            self.assertTrue(all("owner_order" not in event["settings_proposal"] for event in self.requests))
        old = self.sent[-1][1]
        with mock.patch.object(turn, "owner_text_order", side_effect=lambda *_: [self.date, len(self.requests) + 1]):
            self.assertIn("Applied", self.tool("propose", key, "4")[1])
        self.tap(old)
        self.assertEqual(self.store().effective(key), (4, "stored"))
        self.assertFalse(self.store().read()[0]["pending"])

    def test_owner_chat_token_changes_wait_in_both_directions_and_back_to_default(self):
        for key, values in (("chat_compact_at_tokens", (300000, 20000, 200000)),
                            ("handoff_history_tokens", (10000, 500000, 100000))):
            current = user_settings.REGISTRY[key].default
            with mock.patch.object(turn, "owner_text_order", side_effect=lambda *_: [self.date, len(self.requests) + 1]):
                for value in values:
                    code, out, err = self.tool("propose", key, str(value))
                    self.assertEqual(code, 0, err)
                    self.assertIn("Waiting", out)
                    self.assertEqual(self.store().effective(key)[0], current)
                    self.tap(self.sent[-1][1])
                    self.assertEqual(self.store().effective(key)[0], value)
                    current = value

    def test_receiver_enforces_policy_even_for_signed_direct_requests(self):
        import owner_decision

        def submit(key="chats_title_chars", value=25, issued=None, **extra):
            req = dict(setting=key, value=value, id="b" * 32, issued=issued or time.time_ns(),
                       trace_id="t_12345678", owner_order=[self.date, 1], base_etag=None, **extra)
            if value is user_settings.RESET:
                del req["value"]
                req["reset"] = True
            req["sig"] = owner_decision.sign("settings_request", support.SIGN_KEY, req)
            return handler.handler({"settings_proposal": req}, None)

        for key in user_settings.REGISTRY.keys() - user_settings.CHAT_DISPLAY.keys():
            self.assertFalse(submit(key, self.store().default(key))["ok"], key)
            self.assertFalse(submit(key, user_settings.RESET)["ok"], key)
        self.assertFalse(submit(reset=True)["ok"])
        for bad in (True, 0, 41, None, "5"):
            self.assertFalse(submit(value=bad)["ok"])
        self.assertFalse(submit("unknown")["ok"])
        self.assertFalse(submit(risk="owner_chat")["ok"])
        self.assertFalse(submit(issued=time.time_ns() - 301 * 10**9)["ok"])
        self.assertIsNone(self.objects.body)
        self.assertFalse(self.sent)
        self.assertEqual(submit()["status"], "applied")

    def test_receiver_rejects_tampering_before_accepting_the_original_direct_request(self):
        key = "chats_title_chars"
        self.store().set(key, 20, (self.date - 1, 1))
        original_etag = self.objects.etag

        def tamper(event, context):
            changed = dict(event["settings_proposal"], value=26)
            return handler.handler({"settings_proposal": changed}, context)

        with mock.patch.object(turn, "owner_text_order", return_value=[self.date, 2]):
            code, out, err = self.tool("propose", key, "25", receive=tamper)
        self.assertEqual(code, 3)
        self.assertFalse(out)
        self.assertIn("could not be verified", err)
        self.assertEqual(self.objects.etag, original_etag)
        self.assertFalse(self.sent)

        result = handler.handler(self.requests[-1], None)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.store().effective(key), (25, "stored"))
        self.assertFalse(self.sent)

    def test_direct_request_rejects_a_revision_changed_between_signing_and_receipt(self):
        key = "chats_title_chars"
        self.store().set(key, 20, (self.date - 2, 1))
        original_etag = self.objects.etag

        def competing_write(event, context):
            # The command predates the owner message and leaves proposal order untouched.
            self.store().set(key, 23, (self.date - 1, 2))
            return handler.handler(event, context)

        with mock.patch.object(turn, "owner_text_order", return_value=[self.date, 3]):
            code, out, err = self.tool("propose", key, "22", receive=competing_write)
        self.assertEqual(self.requests[-1]["settings_proposal"]["base_etag"], original_etag)
        self.assertNotEqual(self.objects.etag, original_etag)
        self.assertEqual(code, 3)
        self.assertFalse(out)
        self.assertIn("Settings changed", err)
        self.assertEqual(self.store().effective(key), (23, "stored"))
        self.assertFalse(self.sent)

    def test_direct_failures_stale_writes_and_replay_never_report_applied(self):
        key = "chats_title_chars"
        with mock.patch.object(turn, "owner_text_order", side_effect=lambda *_: [self.date, len(self.requests) + 1]):
            self.objects.before_put = lambda: self.store().set(key, 23, (100, 1))
            code, out, err = self.tool("propose", key, "22")
            self.assertNotEqual(code, 0)
            self.assertNotIn("Applied", out)
            self.assertIn("Settings changed", err)
            self.assertEqual(self.store().effective(key)[0], 23)
            with mock.patch.object(self.objects, "put_object", side_effect=OSError):
                code, out, err = self.tool("propose", key, "24")
            self.assertEqual(code, 1)
            self.assertFalse(out)
            self.assertIn("unavailable", err)
            self.assertEqual(support.LAMBDA_ACTIVITY[-1]["outcome"], "failed")
            failed_request = self.requests[-1]
            self.assertIn("Applied", self.tool("propose", key, "25")[1])
            request = self.requests[-1]
            for event in (failed_request, request):
                self.assertFalse(handler.handler(event, None)["ok"])
            self.assertEqual(self.store().effective(key)[0], 25)
        self.assertFalse(self.sent)

    def test_fresh_signature_cannot_revive_old_owner_text(self):
        with mock.patch.object(turn, "owner_text_order", return_value=[self.date - 301, 1]):
            code, out, err = self.tool("propose", "chats_recent_count", "7")
        self.assertEqual(code, 3)
        self.assertFalse(out)
        self.assertIn("out of date", err)
        self.assertIsNone(self.objects.body)

    def test_only_a_matching_persistence_receipt_reports_success(self):
        with (mock.patch.object(turn, "owner_text_order", return_value=[200, 1]),
              mock.patch.object(handler, "handler", return_value={"ok": True})):
            code, out, err = self.tool("propose", "chats_recent_count", "7")
            self.assertEqual(code, 1)
            self.assertFalse(out)
            self.assertIn("Could not confirm", err)

    def test_reissued_tool_call_cannot_override_a_later_owner_command(self):
        with mock.patch.object(turn, "owner_text_order", return_value=[self.date, 1]):
            self.assertIn("Applied", self.tool("propose", "chats_recent_count", "7")[1])
            self.assertIn("set to 3", self.command("/settings set chats_recent_count 3", date=self.date, update_id=2))
            self.assertEqual(self.tool("propose", "chats_recent_count", "7")[0], 3)
            self.assertEqual(self.store().effective("chats_recent_count")[0], 3)
        self.assertFalse(self.sent)

    def test_read_only_turn_can_show_but_cannot_propose(self):
        root = support.load_tool("ra-settings")
        with (mock.patch.object(root.turn, "kind_of", return_value="jobfail"),
              mock.patch.object(root.os, "geteuid", return_value=0),
              mock.patch.object(root.approval, "load_approval_key") as load_key,
              mock.patch.object(root.signed, "mac") as sign,
              mock.patch.object(root.approval, "invoke_bot") as invoke,
              mock.patch.object(root.trace, "TRACE", {}),
              mock.patch.object(root.trace, "trace_write") as traced,
              redirect_stderr(io.StringIO()) as err):
            self.assertEqual(root.main(["propose", "timezone", "Asia/Tokyo"]), 3)
            traced.assert_called_once_with("ra-settings", 3, reason="refused")
            load_key.assert_not_called()
            sign.assert_not_called()
            invoke.assert_not_called()
            self.assertIn("ra-settings propose is not allowed here", err.getvalue())
            code, out, err = self.tool("show")
            self.assertEqual(code, 0, err)
            self.assertIn("America/Los_Angeles (default)", out)

    def proposal(self, value):
        code, out, err = self.tool("propose", "timezone", value)
        self.assertEqual(code, 0, err)
        self.assertIn("Waiting", out)
        cmd, card = self.sent[-1]
        self.assertEqual(cmd, "sendMessage")
        return card

    def tap(self, card, button=0, user=42, secret="test-secret", **fields):
        buttons = card["reply_markup"]["inline_keyboard"][0]
        data = buttons[button]["callback_data"]
        msg = {"chat": {"id": 42}, "message_id": 9, **card, **fields}
        return self.webhook(callback_query={"from": {"id": user}, "data": data, "message": msg, "id": "tap"},
                            secret=secret)

    def test_signed_proposal_requires_the_owner_and_matching_card(self):
        unsigned = {"setting": "timezone", "value": "Asia/Tokyo", "id": "a" * 32,
                    "issued": time.time_ns(), "trace_id": "t_12345678"}
        result = handler.handler({"settings_proposal": unsigned}, None)
        self.assertEqual(result["status"], "refused")
        self.assertIn("could not be verified", result["error"])
        self.assertIsNone(self.objects.body)
        self.assertFalse(self.sent)
        self.assertEqual(self.tool("show")[1].splitlines()[0], "Time zone: America/Los_Angeles (default)")
        card = self.proposal("Asia/Tokyo")
        self.assertIn("Current: America/Los_Angeles\nProposed: Asia/Tokyo", card["text"])
        self.assertEqual(self.store().snapshot()["timezone"], ("America/Los_Angeles", "default"))
        self.assertEqual(self.tap(card, secret="forged")["statusCode"], 401)
        self.tap(card, user=99)
        with mock.patch.object(telegram_cards, "webhook_secret_now", return_value="rotated"):
            self.tap(card)
        self.tap(card, text=card["text"].replace("Asia/Tokyo", "Europe/Paris"))
        self.assertEqual(self.store().snapshot()["timezone"][1], "default")
        self.tap(card)
        self.assertEqual(self.tool("show")[1].splitlines()[0], "Time zone: Asia/Tokyo (stored)")
        self.assertIn("out of date", self.command("/settings set timezone Europe/Paris"))
        self.tap(card)
        outcomes = [(e["action"], e["outcome"]) for e in support.LAMBDA_ACTIVITY]
        self.assertEqual(outcomes.count(("apply", "approved")), 1)
        approved = next(e for e in support.LAMBDA_ACTIVITY if e["outcome"] == "approved")
        self.assertEqual(approved["details"]["origin_trace_id"], "t_12345678")
        self.assertNotIn("Asia/Tokyo", json.dumps(support.LAMBDA_ACTIVITY))

    def test_task_limit_checked_on_direct_set_and_rechecked_on_apply(self):
        from schedule_store import Schedule

        records = [(Schedule(id=f"t{index:04d}", expression="rate(1 hour)", enabled=True), {})
                   for index in range(4)]
        with mock.patch.object(tasks, "list_all", return_value=records):
            self.assertIn("4 schedules already exist", self.command("/settings set tasks_max 3"))
            self.assertEqual(self.store().effective("tasks_max"), (20, "default"))
            code, _, err = self.tool("propose", "tasks_max", "3")
            self.assertEqual(code, 3)
            self.assertIn("4 schedules already exist", err)
            fourth = records.pop()
            code, _, err = self.tool("propose", "tasks_max", "3")
            self.assertEqual(code, 0, err)
            card = self.sent[-1][1]
            records.append(fourth)
            applied = self.tap(card)
            self.assertIn("4 schedules already exist", json.loads(applied["body"])["text"])
            self.assertEqual(self.store().effective("tasks_max"), (20, "default"))
            self.assertEqual(len(records), 4)
            self.assertIn("Limit: 4 live", self.command("/settings set tasks_max 4", update_id=100))
            self.assertEqual(self.store().effective("tasks_max"), (4, "stored"))
            self.assertIn("4 live, including those awaiting confirmation", self.command("/settings limits"))
            records.pop()
            code, _, err = self.tool("propose", "tasks_max", "3")
            self.assertEqual(code, 0, err)
            compatible = self.sent[-1][1]
            self.assertIn("Scope: live, including those awaiting confirmation", compatible["text"])
            self.tap(compatible)
            self.assertEqual(self.store().effective("tasks_max"), (3, "stored"))
            self.assertEqual(len(records), 3)

    def test_last_day_schedule_can_be_created_and_cadence_tightened(self):
        from chats import parse

        expr = "cron(0,50 0,23 L * ? *)"
        now = datetime(2026, 3, 1, tzinfo=timezone.utc)
        records = []

        def create(schedule, description):
            records.append((schedule, schedule.task))

        with (mock.patch.object(tasks, "now_utc", return_value=now),
              mock.patch.object(tasks, "list_all", return_value=records),
              mock.patch.object(tasks.schedule_store, "list_ids", return_value=[]),
              mock.patch.object(tasks.schedule_store, "create", side_effect=create)):
            task_id = tasks.create(parse("42"), "42", "Run", "Last day", expr, enabled=True)
            self.assertEqual(records[0][0].id, task_id)
            self.assertIn("Limit: 30 minutes", self.command("/settings set tasks_min_interval 30"))
        self.assertEqual(self.store().effective("tasks_min_interval"), (30, "stored"))

    def test_spring_forward_cadence_blocks_direct_and_proposed_settings(self):
        from schedule_store import Schedule

        expr = "cron(0,45 1,3 * * ? *)"
        zone = ZoneInfo("America/Los_Angeles")
        now = datetime(2026, 3, 7, 12, tzinfo=zone)
        records = []
        schedule = Schedule(id="tabcd", expression=expr, enabled=True, timezone=zone.key)
        tasks.validate_expression(expr, minimum=15, now=now)
        with self.assertRaisesRegex(ValueError, "at least 30 minutes"):
            tasks.validate_expression(expr, minimum=30, now=now)
        with (mock.patch.object(tasks, "now_utc", return_value=now.astimezone(timezone.utc)),
              mock.patch.object(tasks, "list_all", return_value=records)):
            code, _, err = self.tool("propose", "tasks_min_interval", "30")
            self.assertEqual(code, 0, err)
            card = self.sent[-1][1]
            records.append((schedule, {}))
            self.assertIn("Schedule tabcd runs more often", self.command("/settings set tasks_min_interval 30"))
            self.assertIn("Schedule tabcd runs more often", json.loads(self.tap(card)["body"])["text"])
            self.assertEqual(self.store().effective("tasks_min_interval"), (15, "default"))

    def test_cron_skips_missing_time_and_uses_second_repeated_time(self):
        zone = ZoneInfo("America/Los_Angeles")
        spring = datetime(2026, 3, 8, 0, tzinfo=zone)
        self.assertEqual(tasks.next_run("cron(30 2 * * ? *)", spring, zone=zone).day, 9)
        fall = datetime(2026, 11, 1, 1, 45, tzinfo=zone, fold=0)
        repeated = tasks.next_run("cron(30 1 * * ? *)", fall, zone=zone)
        self.assertEqual(repeated.fold, 1)
        self.assertEqual(repeated.hour, 1)
        self.assertEqual(repeated.minute, 30)

    def test_limits_views_show_the_effective_gpu_install_override(self):
        import os

        parameter = "/test/gpu-model/runtime-default"
        for raw, shown in (("0.5", "0.5 hours"), ("0.0", "0 hours")):
            with (self.subTest(raw=raw), mock.patch.dict(os.environ, {"GPU_RUNTIME_DEFAULT_PARAMETER": parameter}),
                  mock.patch.object(handler, "ssm", support.FakeSSM({parameter: raw}))):
                self.assertIn(shown, self.command("/settings limits"))
                self.assertIn(shown, self.tool("show", "limits")[1])

    def test_host_proposal_fence_refuses_a_stale_reduction(self):
        import settings_host
        from ra_common import signed
        import time

        req = {"key": "routing", "issued": int(time.time()), "trace_id": "t_12345678"}
        req["sig"] = signed.mac(support.SIGN_KEY, user_settings.ADMISSION_DOMAIN, signed.canonical(req))

        def race():
            self.assertEqual(handler.handler({"settings_admission": req}, None)["limits"], [3, 10])

        with mock.patch.object(settings_host, "pending_count", return_value=1):
            self.objects.before_put = race
            self.assertIn("Settings changed", self.command("/settings set routing_pending 1"))
            self.assertEqual(self.store().effective("routing_pending"), (3, "default"))

        with mock.patch.object(settings_host, "pending_count", side_effect=OSError):
            self.assertIn("could not be checked", self.command("/settings set routing_pending 1"))
        with mock.patch.object(settings_host, "pending_count", return_value=1):
            self.assertIn("Quota changed", self.command("/settings set routing_pending 1"))
        self.assertEqual(handler.handler({"settings_admission": req}, None)["limits"], [1, 10])
        self.assertFalse(handler.handler({"settings_admission": dict(req, key="email")}, None)["ok"])

    def test_recurring_commitment_and_unavailable_check(self):
        from schedule_store import Schedule

        records = [(Schedule(id="tabcd", expression="cron(0 * * * ? *)", enabled=True), {})]
        with mock.patch.object(tasks, "list_all", return_value=records):
            self.assertIn("Schedule tabcd runs more often", self.command("/settings set tasks_min_interval 61"))
            self.assertIn("Limit: 60 minutes", self.command("/settings set tasks_min_interval 60"))
        with mock.patch.object(tasks, "list_all", side_effect=OSError):
            self.assertIn("could not be checked", self.command("/settings set tasks_max 3"))

    def test_limits_view_bounds_and_read_only(self):
        code, out, err = self.tool("show", "limits")
        self.assertEqual(code, 0, err)
        self.assertIn("3 waiting at once", out)
        self.assertIn("10 proposals per rolling 24 h", out)
        self.assertIn("owner's local calendar day", out)
        self.assertIn("per calendar day in the installed time zone, per alias", out)
        self.assertIn("System ceilings (read-only)", out)
        result = self.webhook(message={"from": {"id": 42}, "chat": {"id": 42}, "text": "/settings limits", "date": 100})
        payload = json.loads(result["body"])
        chat = payload["text"]
        fold = payload["entities"][-1]
        self.assertEqual(fold["type"], "expandable_blockquote")
        visible = chat.encode("utf-16-le")[:2 * fold["offset"]].decode("utf-16-le")
        self.assertIn("/settings set SETTING VALUE", visible)
        self.assertNotIn("email_pending", visible)
        self.assertNotIn("GitHub logs", visible)
        self.assertIn("email_pending", chat)
        self.assertIn("GitHub logs", chat)
        self.assertIn("per calendar day in the installed time zone, per alias", chat)
        self.assertIn("Unknown setting", self.command("/settings set github_rate 99"))
        self.assertIn("whole number", self.command("/settings set email_total 2.5"))
        self.assertIn("Use a number", self.command("/settings set model_gateway_daily_usd_luna nan"))

    def test_discard_and_stale_proposal(self):
        card = self.proposal("Asia/Tokyo")
        self.tap(card, button=1)
        self.tap(card)
        self.assertEqual(self.store().snapshot()["timezone"][1], "default")
        card = self.proposal("Asia/Tokyo")
        self.command("/settings set timezone Europe/Paris")
        self.tap(card)
        self.assertEqual(self.store().snapshot()["timezone"], ("Europe/Paris", "stored"))

    def test_expired_card_and_relabelled_button_are_refused(self):
        card = self.proposal("Asia/Tokyo")
        buttons = card["reply_markup"]["inline_keyboard"][0]
        swapped = {"inline_keyboard": [[dict(buttons[0], text="Discard")]]}
        self.tap(card, reply_markup=swapped)
        expires = self.store().read()[0]["pending"]["timezone"]["expires"]
        with mock.patch.object(telegram_settings.time, "time", return_value=expires + 1):
            self.tap(card)
        self.assertEqual(self.store().snapshot()["timezone"][1], "default")
        self.assertTrue(all(e["outcome"] == "refused" for e in support.LAMBDA_ACTIVITY if e["action"] == "apply"))

    def test_conflicting_writes_keep_the_winner(self):
        self.objects.before_put = lambda: self.store().set("timezone", "Europe/Paris", (100, 0))
        self.assertIn("Settings changed", self.command("/settings set timezone Asia/Tokyo"))
        self.assertEqual(self.store().snapshot()["timezone"], ("Europe/Paris", "stored"))
        card = self.proposal("Asia/Tokyo")
        self.objects.before_put = lambda: self.store().set("timezone", "Pacific/Auckland", (100, 3))
        self.tap(card)
        self.assertEqual(self.store().snapshot()["timezone"], ("Pacific/Auckland", "stored"))
        self.assertFalse(any(e["outcome"] == "approved" for e in support.LAMBDA_ACTIVITY))

    def test_handoff_history_setting_is_registered_and_read_by_the_handoff(self):
        spec = user_settings.REGISTRY["handoff_history_tokens"]
        self.assertEqual((spec.label, spec.default), ("Handoff history", 100_000))
        self.assertEqual(chat_handoff.CAP_TOKENS, spec.default)
        self.assertEqual(user_settings.parse("handoff_history_tokens", "10000"), 10_000)
        self.assertEqual(user_settings.parse("handoff_history_tokens", "1000000"), 1_000_000)
        for bad in ("9999", "1000001", "1.5e5"):
            with self.assertRaises(ValueError):
                user_settings.parse("handoff_history_tokens", bad)
        real = lambda loader: lambda key, fallback=None: user_settings.host_value(key, loader, fallback)  # noqa: E731
        with mock.patch.object(host_config, "operational_limit", real(self.store)):
            self.assertEqual(chat_handoff.cap_setting(), 100_000, "the default")
            changed = self.command("/settings set handoff_history_tokens 150000")
            self.assertIn("Limit: 150000 tokens of earlier turns", changed)
            self.assertEqual(self.store().effective("handoff_history_tokens"), (150_000, "stored"))
            self.assertEqual(chat_handoff.cap_setting(), 150_000)

        def unreadable():
            raise OSError("store down")

        with mock.patch.object(host_config, "operational_limit", real(unreadable)):
            self.assertEqual(chat_handoff.cap_setting(), 100_000, "an unreadable store gives the default")
        for odd in (0, -5, "150000", None, True):
            with mock.patch.object(host_config, "operational_limit", lambda key, fallback=None, v=odd: v):
                self.assertEqual(chat_handoff.cap_setting(), 100_000, odd)

    def test_feed_settings(self):
        from board import store
        from chat import chat_elsewhere

        self.assertIn("Feed in private chats: on (default)", self.command("/settings"))
        self.assertIn("Use on or off.", self.command("/settings set feed_private wrong"))
        self.assertIn("set to off", self.command("/settings set feed_non_private off"))
        self.assertEqual(self.store().effective("feed_private"), ("on", "default"))
        self.assertIn("Feed in non-private chats: off (stored)", self.command("/settings"))
        self.assertIn("Feed in non-private chats: off (stored)", self.tool("show")[1])
        with mock.patch.object(host_config, "owner_settings_store", side_effect=self.store), host_config.turn_settings():
            reads = self.objects.gets
            host_config.owner_tz_name()
            self.assertFalse(chat_elsewhere.enabled("non-private"))
            self.assertTrue(store.settings().known)
            self.assertEqual(self.objects.gets - reads, 1)
            self.assertIn("set to off", self.command("/settings set feed_private off"))
            self.assertTrue(chat_elsewhere.enabled("private"))
        with mock.patch.object(host_config, "owner_settings_store", side_effect=self.store):
            self.assertFalse(chat_elsewhere.enabled("private"))

    def test_open_loops_board_settings_take_never_and_reach_the_board(self):
        from board import store as board_store

        self.assertEqual(board_store.settings(self.store), board_store.Settings(8, "never", 3, True), "defaults")
        changed = self.command("/settings set board_agent_ttl_days never")
        self.assertIn("Limit: never (kept until closed)", changed)
        self.assertIn("Limit: 30 days an owner item", self.command("/settings set board_owner_ttl_days 30"))
        self.assertIn("Use a whole number from 1 to 365, or never.",
                      self.command("/settings set board_owner_ttl_days 0"))
        self.assertIn("Limit: 0 items shown", self.command("/settings set board_items_per_turn 0"))
        self.assertEqual(board_store.settings(self.store), board_store.Settings(0, 30, "never", True))
        limits = self.command("/settings limits")
        self.assertIn("Open loops from the agent · never (kept until closed) (stored)", limits)
        # The agent asks in chat; the owner's Apply makes it so.
        code, out, err = self.tool("propose", "board_agent_ttl_days", "5")
        self.assertEqual(code, 0, err)
        self.assertIn("Waiting for your approval to set board_agent_ttl_days to 5 days", out)
        self.tap(self.sent[-1][1])
        self.assertEqual(self.store().effective("board_agent_ttl_days"), (5, "stored"))
        code, out, err = self.tool("propose", "board_owner_ttl_days", "never")
        self.assertEqual(code, 0, err)
        self.assertIn("to never (kept until closed)", out)

    def test_next_host_turn_and_new_schedules_use_the_runtime_zone(self):
        instant = datetime(2026, 12, 10, 20, tzinfo=timezone.utc)
        sched = FakeScheduler(lambda: instant)
        with (mock.patch.object(eventbridge_schedules, "sched", sched),
              mock.patch.object(tasks, "now_utc", return_value=instant),
              mock.patch.object(host_config, "owner_settings_store", side_effect=self.store),
              mock.patch.object(turn_core, "_runtime_settings", True),
              host_config.turn_settings()):
            self.command("/every day 09:00: maintenance")
            self.assertIn("America/Los_Angeles]", turn_core.with_now("Hello"))
            self.tap(self.proposal("Asia/Tokyo"))
            self.assertIn("America/Los_Angeles]", turn_core.with_now("Still in this turn"))
            reads = self.objects.gets
            self.command("/at tomorrow 09:00: reminder")
            self.assertEqual(self.objects.gets - reads, 2)  # one timezone snapshot and one admission read
            self.command("/every day 10:00: recurring reminder")
            schedules = list(sched.schedules.values())
            old, new, recurring = schedules
            self.assertEqual(old["ScheduleExpressionTimezone"], "America/Los_Angeles")
            self.assertEqual(new["ScheduleExpressionTimezone"], "Asia/Tokyo")
            self.assertEqual(new["ScheduleExpression"], "at(2026-12-12T09:00:00)")
            self.assertEqual(recurring["ScheduleExpressionTimezone"], "Asia/Tokyo")
            self.assertIsNone(tasks.not_due(eventbridge_schedules.record(old), datetime(2026, 12, 11, 17, tzinfo=timezone.utc)))
        with (mock.patch.object(host_config, "owner_settings_store", side_effect=self.store),
              mock.patch.object(turn_core, "_runtime_settings", True), host_config.turn_settings()):
            self.assertIn("Asia/Tokyo]", turn_core.with_now("Next turn"))
        with (mock.patch.object(owner_tz, "_known", {}),
              mock.patch.object(user_settings, "host_store", side_effect=lambda *args: self.store()),
              mock.patch.object(approval, "aws", return_value=(None, None, None))):
            self.assertEqual(owner_tz.name(), "Asia/Tokyo")
