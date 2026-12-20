"""The wake bot's schedule store port (schedule_store.py) and its EventBridge adapter (eventbridge_schedules.py):
the stored shape and the create / update parameters must not change, because live schedules are never migrated.
"""

import json
import os
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from botocore.exceptions import ClientError

import support

import test_wake_bot_tasks as twt

import activity  # noqa: E402
import chats  # noqa: E402
import eventbridge_schedules  # noqa: E402
import handler as h  # noqa: E402
import schedule_store  # noqa: E402
import tasks  # noqa: E402
import telegram_bot  # noqa: E402

LA = twt.LA
GROUP = "bot-tasks"
ROLE = "arn:aws:iam::1:role/scheduler"
LAMBDA = "arn:aws:lambda:us-west-2:1:function:bot"
CREATED = datetime(2026, 11, 20, 17, 0, 0, 123000, tzinfo=timezone.utc)
RETRY = {"MaximumRetryAttempts": 2, "MaximumEventAgeInSeconds": 3600}
SAVED_INSTANCE = "32b4bf7ecc6afcfe46d484b8b139f417fde21309357e11e23c984900e1a20bd7"


class RecordingScheduler(twt.FakeScheduler):
    """FakeScheduler that keeps every write's parameters, in order."""

    def __init__(self, clock):
        super().__init__(clock)
        self.writes = []

    def create_schedule(self, **kw):
        self.writes.append(("create", kw))
        super().create_schedule(**kw)

    def update_schedule(self, **kw):
        self.writes.append(("update", kw))
        super().update_schedule(**kw)

    def delete_schedule(self, **kw):
        self.writes.append(("delete", kw))
        super().delete_schedule(**kw)


def live_schedule(task, expression, **fields):
    """A GetSchedule answer for a schedule stored before the port existed."""
    return {"ResponseMetadata": {"HTTPStatusCode": 200}, "Arn": f"arn:aws:scheduler:us-west-2:1:schedule/{task['id']}",
            "Name": task["id"], "GroupName": GROUP, "ScheduleExpression": expression,
            "ScheduleExpressionTimezone": "America/Los_Angeles", "FlexibleTimeWindow": {"Mode": "OFF"},
            "State": "ENABLED", "Description": "d", "CreationDate": CREATED, "LastModificationDate": CREATED,
            "Target": {"Arn": LAMBDA, "RoleArn": ROLE, "Input": json.dumps({"scheduled_task": task}),
                       "RetryPolicy": RETRY}, **fields}


def written(stored, **changes):
    """UpdateSchedule parameters that send a stored schedule back with some fields changed."""
    read_only = ("ResponseMetadata", "Arn", "CreationDate", "LastModificationDate")
    return {k: v for k, v in stored.items() if k not in read_only} | changes


class ScheduleStoreTest(unittest.TestCase):
    def setUp(self):
        self.now = twt.NOW
        self.sched = RecordingScheduler(lambda: self.now)
        self.sent, self.queued = [], []
        support.LAMBDA_ACTIVITY.clear()
        for mod, k, v in (
                (eventbridge_schedules, "sched", self.sched), (eventbridge_schedules, "GROUP", GROUP),
                (eventbridge_schedules, "SCHEDULER_ROLE", ROLE), (h, "FUNCTION_ARN", LAMBDA),
                (tasks, "TZ_NAME", "America/Los_Angeles"), (tasks, "now_utc", lambda: tasks.utc(self.now)),
                (chats, "owner_in", lambda chat: True), (tasks.pysecrets, "token_hex", lambda n: "ab" * n),
                (tasks.email_approval, "approval_key", lambda: support.SIGN_KEY),
                (telegram_bot, "telegram_api", lambda method, **kw: self.sent.append((method, kw)) or
                    {"ok": True, "result": {"message_id": len(self.sent)} if method == "sendMessage" else True}),
                (h, "send_to_bridge", self.queued.append), (h, "ensure_running", lambda *a, **kw: None)):
            self.enterContext(mock.patch.object(mod, k, v))
        self.enterContext(mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": "42"}))
        eventbridge_schedules._migrated.clear()
        self.addCleanup(eventbridge_schedules._migrated.clear)

    def request(self, **req):
        signed = support.signed_task({"chat_id": "42", "user_id": "42", **req}, None, self.now.timestamp())
        out = tasks.handle_request(signed)
        self.assertTrue(out["ok"], out)
        return signed["nonce"]

    def created(self):
        (kind, params), = self.sched.writes
        self.assertEqual(kind, "create")
        return params

    def expected(self, task, expression, state, description, **extra):
        return {"Name": task["id"], "GroupName": GROUP, "ScheduleExpression": expression,
                "ScheduleExpressionTimezone": "America/Los_Angeles", "FlexibleTimeWindow": {"Mode": "OFF"},
                "State": state, "Description": description,
                "Target": {"Arn": LAMBDA, "RoleArn": ROLE, "Input": json.dumps({"scheduled_task": task}),
                           "RetryPolicy": RETRY}, **extra}

    # --- parameters sent to EventBridge ---

    def test_one_time_task_parameters(self):
        nonce = self.request(action="create", prompt="Call mom", summary="Tomorrow 09:00", at="2026-11-25 09:00")
        task = {"id": "tabab", "platform": "telegram", "chat_id": 42, "user_id": "42", "profile_id": None,
                "prompt": "Call mom", "summary": "Tomorrow 09:00", "nonce": nonce}
        params = self.expected(task, "at(2026-11-25T09:00:00)", "DISABLED", "Tomorrow 09:00",
                               ActionAfterCompletion="NONE")
        self.assertEqual(self.created(), params)

        self.sched.writes.clear()
        schedule_store.update("tabab", enabled=True)
        moved = dict(task, chat_id=-1009)
        schedule_store.update("tabab", task=moved)
        self.assertEqual(self.sched.writes, [
            ("update", dict(params, State="ENABLED")),
            ("update", dict(params, State="ENABLED", Target=dict(
                params["Target"], Input=json.dumps({"scheduled_task": moved}))))])

    def test_cron_task_with_an_end_date_parameters(self):
        long_summary = "Weekdays " + "x" * 600
        tasks.create(twt.chat(42), "42", "Summarize", long_summary, "cron(0 9 ? * MON-FRI *)", "2026-12-31",
                     enabled=True)
        params = self.created()
        task = {"id": "tabab", "platform": "telegram", "chat_id": 42, "user_id": "42", "profile_id": None,
                "prompt": "Summarize", "summary": tasks.shorten(long_summary), "instance_id": "ab" * 16}
        end = datetime(2027, 1, 1, 7, 59, 59, tzinfo=timezone.utc)
        self.assertEqual(params, self.expected(task, "cron(0 9 ? * MON-FRI *)", "ENABLED", long_summary[:512],
                                               EndDate=end))
        self.sched.writes.clear()
        schedule_store.update("tabab", enabled=False)
        self.assertEqual(self.sched.writes, [("update", dict(params, State="DISABLED"))])

    def test_todo_parameters(self):
        nonce = self.request(action="create", kind="todo", prompt="Water the plants", summary="Daily",
                             schedule="cron(0 9 * * ? *)")
        task = {"id": "tabab", "platform": "telegram", "chat_id": 42, "user_id": "42", "profile_id": None,
                "prompt": "Water the plants", "summary": "Daily", "kind": "todo", "nonce": nonce}
        expected = self.expected(task, "cron(0 9 * * ? *)", "DISABLED", "Daily")
        timing = {"firing_key": "ab" * 32, "scheduled_time": "<aws.scheduler.scheduled-time>"}
        expected["Target"]["Input"] = json.dumps({"scheduled_task": task, **timing})
        self.assertEqual(self.created(), expected)
        moved = dict(task, chat_id=-1009)
        schedule_store.update("tabab", task=moved)
        self.assertEqual(json.loads(self.sched.schedules["tabab"]["Target"]["Input"]),
                         {"scheduled_task": moved, **timing})

    def test_followup_parameters(self):
        nonce = self.request(action="followup", prompt="Check mail", reason="Hotel reply", **{"in": "1d"})
        task = {"id": "fabab", "platform": "telegram", "chat_id": 42, "user_id": "42", "profile_id": None,
                "prompt": tasks.FOLLOWUP_PREAMBLE + "Check mail", "summary": "Follow-up: Hotel reply",
                "kind": "followup", "nonce": nonce}
        params = self.expected(task, "at(2026-11-25T18:28:00)", "ENABLED", "Follow-up: Hotel reply",
                               ActionAfterCompletion="NONE")
        self.assertEqual(self.created(), params)
        self.sched.writes.clear()
        self.assertTrue(tasks.handle_request({"action": "cancel", "id": "fabab"})["ok"])
        self.assertEqual(self.sched.writes, [("update", dict(params, State="DISABLED"))])

    # --- schedules stored before the port ---

    def store(self, task, expression, **fields):
        stored = live_schedule(task, expression, **fields)
        self.sched.schedules[task["id"]] = stored
        return stored

    def test_stored_schedules_list(self):
        base = {"chat_id": 42, "user_id": "42", "prompt": "p", "profile_id": None}
        self.store(dict(base, id="t0001", summary="Digest"), "cron(0 9 * * ? *)",
                   EndDate=datetime(2027, 1, 1, 7, 59, 59, tzinfo=timezone.utc),
                   LastModificationDate=CREATED + timedelta(days=1))
        self.store(dict(base, id="t0002", summary="Once"), "at(2026-11-25T09:00:00)", State="DISABLED",
                   ActionAfterCompletion="NONE")
        self.store(dict(base, id="f0003", summary="Follow-up: x", kind="followup",
                        prompt=tasks.FOLLOWUP_PREAMBLE + "look"), "at(2026-11-25T10:00:00)",
                   ActionAfterCompletion="NONE")
        listed = tasks.handle_request({"action": "list"})["tasks"]
        self.assertEqual([(t["id"], t["kind"], t["state"], t["schedule"], t["timezone"], t["until"], t["prompt"],
                           t["active_since"]) for t in listed], [
            ("t0001", "task", "active", "cron(0 9 * * ? *)", "America/Los_Angeles", "2026-12-31", "p",
             "2026-11-21T09:00:00-08:00"),
            ("t0002", "task", "pending", "at(2026-11-25T09:00:00)", "America/Los_Angeles", None, "p", None),
            ("f0003", "followup", "active", "at(2026-11-25T10:00:00)", "America/Los_Angeles", None, "look",
             "2026-11-20T09:00:00-08:00")])
        self.assertEqual(self.sched.writes, [])

    def test_stored_task_fires_and_is_deleted(self):
        task = {"id": "t0001", "chat_id": 42, "user_id": "42", "prompt": "p", "summary": "Once", "profile_id": None}
        self.store(task, "at(2026-11-24T20:30:00)", ActionAfterCompletion="NONE")
        self.now = datetime(2026, 11, 24, 20, 30, 2, tzinfo=LA)
        h.handle_scheduled({"id": "t0001", "prompt": "forged"})
        self.assertEqual([(m["text"], m["task"]["id"]) for m in self.queued], [("p", "t0001")])
        self.assertEqual(self.sched.writes, [("delete", {"Name": "t0001", "GroupName": GROUP})])

    def test_unreadable_or_mismatched_schedule_is_refused(self):
        task = {"id": "t0001", "chat_id": 42, "prompt": "p"}
        stored = self.store(task, "cron(30 20 * * ? *)")
        self.now = datetime(2026, 11, 24, 20, 30, 2, tzinfo=LA)
        for fields, reason in (({"Target": {"Input": "not json"}}, "unreadable task"),
                               ({"Target": {"Input": "{}"}}, "unreadable task"), ({"Target": {}}, "unreadable task"),
                               ({"Name": "t0002"}, "id mismatch"), ({"State": "DISABLED"}, "not active")):
            with self.subTest(reason=reason, fields=fields):
                self.sched.schedules["t0001"] = stored | fields
                self.assertEqual(tasks.fired({"id": "t0001"}), (None, reason))

    def test_stored_schedules_cancel(self):
        self.store({"id": "t0001", "chat_id": 42, "prompt": "p"}, "cron(0 9 * * ? *)")
        followup = self.store({"id": "f0002", "chat_id": 42, "prompt": "p", "kind": "followup"},
                              "at(2026-11-25T10:00:00)", ActionAfterCompletion="NONE")
        order = []
        record = activity.record
        with mock.patch.object(activity, "record", side_effect=lambda source, action, *a, **kw: order.append(
                (action, len(self.sched.writes))) or record(source, action, *a, **kw)):
            for task_id in ("t0001", "f0002"):
                self.assertTrue(tasks.handle_request({"action": "cancel", "id": task_id})["ok"])
        self.assertEqual(self.sched.writes, [("delete", {"Name": "t0001", "GroupName": GROUP}),
                                             ("update", written(followup, State="DISABLED"))])
        self.assertEqual(order, [("cancel_intent", 0), ("cancel", 1), ("cancel_intent", 1), ("cancel", 2)])

    def test_old_one_time_schedule_is_switched_unchanged(self):
        stored = self.store({"id": "t0001", "chat_id": 42, "prompt": "p"}, "at(2026-11-25T09:00:00)",
                            ActionAfterCompletion="DELETE")
        self.store({"id": "t0002", "chat_id": 42, "prompt": "p"}, "cron(0 9 * * ? *)")
        self.assertEqual(eventbridge_schedules.migrate_one_time(), 1)
        self.assertEqual(self.sched.writes, [("update", written(stored, ActionAfterCompletion="NONE"))])

    def test_task_settings_stay_bound_to_the_creation_time(self):
        self.store({"id": "t0001", "nonce": "n"}, "cron(0 9 * * ? *)")
        schedule, task = tasks.get("t0001")
        self.assertIs(schedule.created, CREATED)
        # sha256("2026-11-20T17:00:00.123000+00:00/n"): the value saved settings carry.
        self.assertEqual(tasks.task_settings.instance(schedule, task), SAVED_INSTANCE)

    # --- tasks stored before "platform" ---

    def store_without_platform(self):
        """One live private task, group task, group to-do and follow-up, as stored before "platform" existed."""
        base = {"user_id": "42", "profile_id": None}
        stored = [dict(base, id="t0001", chat_id=42, prompt="Digest", summary="Daily"),
                  dict(base, id="t0002", chat_id=-5405, prompt="News", summary="Daily", chat_title="Trips"),
                  dict(base, id="t0003", chat_id=-5405, prompt="Plants", summary="Daily", chat_title="Trips",
                       kind="todo")]
        for task in stored:
            self.store(task, "cron(30 20 * * ? *)")
        stored.append(dict(base, id="f0004", chat_id=42, prompt=tasks.FOLLOWUP_PREAMBLE + "look",
                           summary="Follow-up: x", kind="followup"))
        self.store(stored[-1], "at(2026-11-24T20:30:00)", ActionAfterCompletion="NONE")
        return stored

    def test_tasks_without_a_platform_fire_to_the_same_chat(self):
        """A task without a platform fires as a Telegram one: its queue body (a to-do's card event too) names
        telegram."""
        private, group, todo, followup = self.store_without_platform()
        self.now = datetime(2026, 11, 24, 20, 30, 2, tzinfo=LA)
        with mock.patch.object(activity, "new_trace_id", lambda: "trace"):
            for task in (private, group, todo, followup):
                h.handle_scheduled(task)
        self.assertEqual(self.queued, [
            {"chat_id": 42, "platform": "telegram", "user_id": "42", "text": "Digest", "trace_id": "trace",
             "task": {"id": "t0001", "profile_id": None, "summary": "Daily", "kind": "task"}},
            {"chat_id": -5405, "platform": "telegram", "user_id": "42", "text": "News", "trace_id": "trace",
             "task": {"id": "t0002", "profile_id": None, "chat_title": "Trips", "summary": "Daily", "kind": "task"}},
            {"group_card_event": "todo_fire", "chat_id": -5405, "platform": "telegram", "user_id": "42", "trace_id": "trace",
             "todo": {"id": "t0003", "text": "Plants", "summary": "Daily", "chat_title": "Trips",
                      "due": "2026-11-25T04:30:00Z", "recurring": True}},
            {"chat_id": 42, "platform": "telegram", "user_id": "42", "text": tasks.FOLLOWUP_PREAMBLE + "look", "trace_id": "trace",
             "task": {"id": "f0004", "profile_id": None, "summary": "Follow-up: x", "kind": "followup"}}])
        self.assertEqual([type(m["chat_id"]) for m in self.queued], [int] * 4)
        self.assertEqual(self.sched.writes, [], "nothing is rewritten")

    def migrated_api(self, method, **kw):
        """Group -5405 became -1006."""
        self.sent.append((method, kw))
        if method == "getChat" and kw["chat_id"] == -5405:
            return {"ok": False, "error_code": 400, "description": "Bad Request: upgraded",
                    "parameters": {"migrate_to_chat_id": -1006}}
        return {"ok": True, "result": {"id": kw.get("chat_id"), "type": "supergroup", "title": "Trips 2"}}

    def test_a_group_migration_moves_tasks_without_a_platform(self):
        def by_message():
            msg = {"message_id": 1, "date": 0, "chat": {"id": -5405, "type": "group"}, "migrate_to_chat_id": -1006}
            telegram_bot.handle_telegram({"body": json.dumps({"message": msg})}, {})

        def by_report():
            out = tasks.handle_request({"action": "chat_gone", "kind": "task", "id": "t0002", "chat_id": "-5405",
                                        "reason": "x", "sent_to": "-1006"})
            self.assertEqual((out["moved_to"], out["moved"]), ("-1006", ["t0002", "t0003"]))

        for migrate in (by_message, by_report):
            with self.subTest(migrate.__name__), mock.patch.object(telegram_bot, "telegram_api", self.migrated_api), \
                    mock.patch.object(h, "matches_secret", lambda *a: True), \
                    mock.patch.object(telegram_bot, "check_webhook_once", lambda: None):
                _, group, todo, _ = self.store_without_platform()
                stored = dict(self.sched.schedules)
                self.sched.writes.clear()
                migrate()
                self.assertEqual([kind for kind, _ in self.sched.writes], ["update", "update"])
                for (_, params), task in zip(self.sched.writes, (group, todo)):
                    moved = json.loads(params["Target"]["Input"])["scheduled_task"]
                    self.assertEqual(moved, dict(task, platform="telegram", chat_id=-1006, chat_title="Trips 2"))
                    self.assertEqual(params, written(stored[task["id"]], Target=params["Target"]))

    # --- errors ---

    def test_neutral_errors_keep_the_schedulers_text(self):
        with self.assertRaisesRegex(schedule_store.NotFound, "t9999"):
            schedule_store.get("t9999")
        with mock.patch.object(self.sched, "create_schedule", side_effect=twt.Invalid("Invalid Schedule Expression")):
            reply = tasks.handle_command("every", "/every day 09:00: p", 42, "42")
        self.assertIn("Scheduler rejected it: Invalid Schedule Expression", reply)

    def test_other_errors_propagate(self):
        throttled = ClientError({"Error": {"Code": "ThrottlingException"}}, "GetSchedule")
        with mock.patch.object(self.sched, "get_schedule", side_effect=throttled), \
                self.assertRaises(ClientError) as caught:
            schedule_store.get("t0001")
        self.assertIs(caught.exception, throttled)

    def test_list_reads_every_page_and_skips_deleted_schedules(self):
        self.store({"id": "t0001"}, "cron(0 9 * * ? *)")
        self.store({"id": "t0002"}, "cron(0 9 * * ? *)")
        pages = [{"Schedules": [{"Name": "t0001"}, {"Name": "t0009"}]}, {}, {"Schedules": [{"Name": "t0002"}]}]
        paginator = types.SimpleNamespace(paginate=lambda GroupName: pages if GroupName == GROUP else [])
        with mock.patch.object(self.sched, "get_paginator", return_value=paginator):
            self.assertEqual(schedule_store.list_ids(), ["t0001", "t0009", "t0002"])
            self.assertEqual([s.id for s in schedule_store.list_all()], ["t0001", "t0002"])


if __name__ == "__main__":
    unittest.main()
