"""Owner to-dos (`agent-tasks create --todo`): the Lambda's kind, firing and Clear tap, and the bridge's durable
occurrences on the pinned group card (lib/chat/todos.py, lib/chat/group_cards.py). No network."""

import json
import pathlib
import unittest
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

import support  # noqa: F401  (sys.path for host/lib, wake-bot src)
import test_group_cards as gc
from chat import chat_titles, group_cards, todos
from tracing import task_report

OWNER, FIRST, SECOND = gc.OWNER, gc.FIRST, gc.SECOND


def todo_body(task_id="t1a2b", due="2026-12-07T17:00:00Z", chat=FIRST, text="Call the dentist", recurring=False,
              chat_title=None):
    return {"group_card_event": "todo_fire", "chat_id": chat, "user_id": OWNER, "trace_id": "t_0123456789abcdef",
            "todo": {"id": task_id, "text": text, "summary": "Mon 09:00", "due": due, "recurring": recurring,
                     **({"chat_title": chat_title} if chat_title else {})}}


def wake_bot_tests():
    """test_wake_bot_tasks, imported when a test runs: importing the wake-bot's handler at discovery time, before
    test_wake_bot_deploy installs its own fake boto3 and environment, would break that module's tests."""
    global chats, chat, h, tasks, LA
    import test_wake_bot_tasks as wt
    chats, chat, h, tasks, LA = wt.chats, wt.chat, wt.h, wt.tasks, wt.LA
    return wt


def borrowed(cls_name, name):
    def method(self, *args, **kw):
        return getattr(getattr(wake_bot_tests(), cls_name), name)(self, *args, **kw)
    return method


class TodoLambdaTest(unittest.TestCase):
    """The Lambda side: kind at creation, previews and lists, the firing body, occurrence times."""

    setUp, sign, create, confirmation, confirm, fire_setup, stored = (
        borrowed("TasksTest", n) for n in ("setUp", "sign", "create", "confirmation", "confirm", "fire_setup",
                                           "stored"))

    def test_explicit_kind_is_marked_on_preview_list_and_tasks_and_confirms(self):
        out = self.create(at="2026-11-24 20:30", summary="Tonight 20:30", kind="todo", prompt="Call the dentist")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["kind"], "todo")
        task = self.stored(out["id"])
        self.assertEqual((task["kind"], task["prompt"]), ("todo", "Call the dentist"))
        text = self.sent[-1][1]["text"]
        self.assertTrue(text.startswith("⏰ New to-do: confirm?\nNext run: Tue Nov 24 20:30 PST"), text)
        self.assertIn("· to-do · pending ·", text)
        self.assertIn("To-do:\nCall the dentist", text)
        self.assertNotIn("default agent", text)
        self.assertEqual(self.confirm(out["id"], self.confirmation(out))["statusCode"], 200)
        self.assertEqual(self.sched.schedules[out["id"]]["State"], "ENABLED")
        [listed] = tasks.handle_request({"action": "list"})["tasks"]
        self.assertEqual(listed["kind"], "todo")
        self.assertIn(f"{out['id']} · to-do", tasks.handle_command("tasks", "/tasks", 7, "42"))

    def test_default_kind_and_bad_kinds_stay_compatible(self):
        out = self.create(at="2026-11-24 20:30", summary="Tonight 20:30")
        self.assertNotIn("kind", out)
        self.assertNotIn("kind", self.stored(out["id"]))
        self.assertTrue(self.sent[-1][1]["text"].startswith("⏰ New task: confirm?"))
        for bad in ({"kind": "followup"}, {"kind": "todo", "schedule": "rate(1 day)"},
                    {"kind": "todo", "prompt": "x" * 1001}):
            req = dict({"summary": "s", "at": "2026-11-24 20:30"}, **bad)
            if "schedule" in req:
                req.pop("at")
            self.assertFalse(self.create(**req)["ok"], bad)

    def test_one_time_fire_queues_a_card_not_a_prompt_and_deletes_the_schedule(self):
        sent = self.fire_setup()
        with mock.patch.object(chats, "title", return_value="Trips"):
            tid = tasks.create(chat("-1009"), "42", "Call the dentist", "Tonight", "at(2026-11-24T20:30:00)",
                               enabled=True, kind="todo")
        self.now = datetime(2026, 11, 24, 20, 30, 2, tzinfo=LA)
        h.handle_scheduled(self.stored(tid))
        [m] = sent
        self.assertEqual(m["group_card_event"], "todo_fire")
        self.assertNotIn("task", m)
        self.assertNotIn("text", m)
        self.assertEqual(m["todo"], {"id": tid, "text": "Call the dentist", "summary": "Tonight",
                                     "due": "2026-11-25T04:30:00Z", "recurring": False, "chat_title": "Trips"})
        self.assertEqual(tasks.activity.RECORDED[-1]["details"]["kind"], "todo")
        self.assertNotIn(tid, self.sched.schedules)
        h.handle_scheduled({"id": tid})
        self.assertEqual(len(sent), 1, "a deleted one-time schedule can't fire twice")

    def test_recurring_occurrence_time_survives_a_retry(self):
        sent = self.fire_setup()
        tid = tasks.create(chat("7"), "42", "Water the plants", "Daily 09:00", "cron(0 9 * * ? *)",
                           enabled=True, kind="todo")
        # Existing schedules carry only the stored task.
        self.sched.schedules[tid]["Target"]["Input"] = json.dumps({"scheduled_task": self.stored(tid)})
        for minute in (0, 40):  # first try, then a Scheduler retry 40 min later
            self.now = datetime(2026, 11, 25, 9, minute, 3, tzinfo=LA)
            h.handle_scheduled({"id": tid})
        self.now = datetime(2026, 11, 26, 9, 0, 1, tzinfo=LA)
        h.handle_scheduled({"id": tid})
        self.assertEqual([m["todo"]["due"] for m in sent],
                         ["2026-11-25T17:00:00Z", "2026-11-25T17:00:00Z", "2026-11-26T17:00:00Z"])
        self.assertTrue(all(m["todo"]["recurring"] for m in sent))
        self.assertIn(tid, self.sched.schedules)


class TodoWebhookTest(unittest.TestCase):
    """handler.py: the card's Clear and the pinned menu's to-do buttons."""

    setUp = gc.WebhookGroupCardTest.setUp
    webhook = gc.WebhookGroupCardTest.webhook

    def clear(self, user=42, chat=None, data="todo:clear:0123456789ab"):
        chat = chat or gc.group()
        return self.webhook({"callback_query": {"id": "cb", "from": {"id": user}, "data": data,
                                                "message": {"chat": chat, "message_id": 10, "date": 12}}})

    def test_only_the_owners_clear_is_queued_with_its_chat_and_card(self):
        self.clear(user=99)
        self.clear(chat={"id": 99, "type": "private"})  # someone else's private chat
        self.clear(data="todo:clear:zz")
        self.assertEqual(self.queue, [])
        self.assertTrue(all(e["outcome"] == "refused" for e in self.activity))
        self.clear()
        [body] = self.queue
        self.assertEqual((body["group_card_event"], body["chat_id"], body["message_id"], body["occurrence"]),
                         ("todo_clear", FIRST, 10, "0123456789ab"))
        self.assertEqual(self.activity[-1]["action"], "group_card_todo_clear")
        self.clear(chat={"id": 42, "type": "private"})
        self.assertEqual(self.queue[-1]["chat_id"], 42)
        self.h.ec2.start_instances.assert_not_called()

    def test_a_clear_while_the_host_is_off_waits_in_the_queue_and_starts_it(self):
        with mock.patch.object(self.h, "instance", return_value={"State": {"Name": "stopped"}}):
            self.clear()
        self.assertEqual(len(self.queue), 1)
        self.h.ec2.start_instances.assert_called_once()

    def test_menu_buttons_are_queued(self):
        for data, action, target in (("todos", "todos", None), ("open:0123456789ab", "open", "0123456789ab"),
                                     ("clear:0123456789ab", "clear", "0123456789ab"), ("page:2", "page", "2"),
                                     ("go:abcdef", "go", "abcdef")):
            self.webhook({"callback_query": {"id": "cb", "from": {"id": 42}, "data": f"gcard:0123456789ab:{data}",
                                             "message": {"chat": gc.group(), "message_id": 10, "date": 12}}})
            self.assertEqual((self.queue[-1]["action"], self.queue[-1]["target"]), (action, target))


class TodoCardTest(unittest.TestCase):
    """The bridge: one durable occurrence per firing, its card, the pinned To-dos menu and both Clear paths."""

    setUp = gc.GroupCardTest.setUp
    patch, dispatch, flush, event, invite, promote = (gc.GroupCardTest.patch, gc.GroupCardTest.dispatch,
                                                      gc.GroupCardTest.flush, gc.GroupCardTest.event,
                                                      gc.GroupCardTest.invite, gc.GroupCardTest.promote)
    card, message, button, tap = (gc.GroupCardTest.card, gc.GroupCardTest.message, gc.GroupCardTest.button,
                                  gc.GroupCardTest.tap)

    def reload(self):
        gc.GroupCardTest.reload(self)
        self.tg.ids = True  # tg.send answers with message ids, like the real one

    def fire(self, **kw):
        self.dispatch(todo_body(**kw))

    def todo_cards(self, chat=FIRST):
        return [s for s in self.tg.sent if s["chat_id"] == chat and s["text"].startswith("⏰ To-do\n")]

    def oid(self, task_id="t1a2b", due="2026-12-07T17:00:00Z"):
        return todos.occurrence_id(task_id, due)

    def edits(self, mid):
        """Edits of a to-do card (the fake's send() and call() can hand out the same id: match the card's title)."""
        return [p for m, p in self.tg.calls if m == "editMessageText" and p.get("message_id") == mid
                and p["text"].startswith("⏰ To-do\n")]

    def clear_tap(self, oid, mid, chat=FIRST, user=OWNER):
        self.event("todo_clear", chat, user, message_id=mid, occurrence=oid)

    def test_fire_delivers_once_and_lists_on_the_pin_across_retries_and_restart(self):
        self.promote()
        self.fire()
        [sent] = self.todo_cards()
        self.assertIn("Due: Mon Dec 7 09:00 PST", sent["text"])
        self.assertIn("Call the dentist", sent["text"])
        self.assertEqual(sent["buttons"], [("Clear", f"todo:clear:{self.oid()}")])
        self.assertIn("To-dos: 1 open", self.message()["text"])
        self.fire()  # webhook/Scheduler retry or SQS re-delivery
        self.reload()  # bridge restart
        self.fire()
        self.flush()
        self.assertEqual(len(self.todo_cards()), 1)
        self.assertEqual(len(self.cards.todos.open_in(FIRST)), 1)
        self.assertIn("To-dos: 1 open", self.message()["text"])
        self.assertEqual(self.bridge.marker.get("kind"), "task", "counts for the idle clock like a task")

    def test_close_scheduler_firings_and_retry_deliver_two_cards(self):
        lambda_test = TodoLambdaTest()
        lambda_test.setUp()
        self.addCleanup(lambda_test.doCleanups)
        queued = lambda_test.fire_setup()
        self.promote()

        with mock.patch.object(tasks.settings_runtime, "values", return_value=(3, 20)):
            tid = tasks.create(chat(FIRST), OWNER, "Water the plants", "Morning", "cron(0,3,15,30,45 9 * * ? *)",
                               enabled=True, kind="todo")
        event = json.loads(lambda_test.sched.schedules[tid]["Target"]["Input"])
        self.assertEqual(event["scheduled_time"], "<aws.scheduler.scheduled-time>")

        lambda_test.now = datetime(2026, 11, 25, 9, 0, 10, tzinfo=LA)
        event["scheduled_time"] = "2026-11-25T17:00:00Z"
        for invalid, reason in (({"firing_key": None}, "bad firing key"),
                                ({"firing_key": "0" * 64}, "bad firing key"),
                                ({"scheduled_time": "bogus"}, "bad scheduled time"),
                                ({"scheduled_time": "2026-11-25T17:15:00Z"}, "not due")):
            h.dispatch(event | invalid, None)
            self.assertEqual(queued, [])
            self.assertEqual(tasks.activity.RECORDED[-1]["details"]["reason"], reason)

        for delivered, scheduled in ((0, 0), (3, 3), (44, 0)):
            lambda_test.now = datetime(2026, 11, 25, 9, delivered, 10, tzinfo=LA)
            h.dispatch(dict(event, scheduled_time=f"2026-11-25T17:{scheduled:02d}:00Z"), None)
            self.assertNotIn(event["firing_key"], json.dumps(queued[-1]))
            self.dispatch(queued[-1])
        self.assertEqual(len(queued), 3)
        self.assertEqual([body["todo"]["due"] for body in queued],
                         ["2026-11-25T17:00:00Z", "2026-11-25T17:03:00Z", "2026-11-25T17:00:00Z"])
        self.assertEqual(len(self.todo_cards()), 2)
        self.assertEqual(len(self.cards.todos.open_in(FIRST)), 2)

    def test_clear_from_the_card_is_durable_and_repeat_unauthorized_and_cross_group_taps_are_harmless(self):
        self.promote()
        self.promote(SECOND)
        self.fire()
        oid, mid = self.oid(), self.todo_cards()[0]["ids"][-1]
        self.clear_tap(oid, mid, user="99")
        self.clear_tap(oid, mid, chat=SECOND)
        self.clear_tap(oid, mid + 1)  # a card this occurrence doesn't list
        self.clear_tap("0" * 12, mid)
        self.assertEqual(self.cards.todos.get(oid)["state"], "open")
        self.clear_tap(oid, mid)
        self.assertEqual(self.cards.todos.get(oid)["state"], "cleared")
        [edit] = self.edits(mid)
        self.assertTrue(edit["text"].endswith("\n\n✅ Cleared"))
        self.assertEqual(edit["reply_markup"], {"inline_keyboard": []})
        self.assertNotIn("To-dos:", self.message()["text"])
        self.clear_tap(oid, mid)  # repeat tap
        self.reload()
        self.fire()  # a late retry of the same firing
        self.assertEqual(self.cards.todos.get(oid)["state"], "cleared", "never revived")
        self.assertEqual(len(self.todo_cards()), 1)
        self.assertEqual(len(self.edits(mid)), 1)

    def test_pinned_menu_lists_pages_opens_resends_and_clears(self):
        self.promote()
        for day in range(1, 8):
            self.fire(due=f"2026-12-0{day}T17:00:00Z", recurring=True)
        self.tap("todos")
        text = self.message()["text"]
        self.assertTrue(text.startswith("⏰ To-dos\nOpen: 7\nPage: 1/2\n1. 12/01 09:00 · Call the dentist"), text)
        self.assertEqual(self.button("page:1")["text"], "Next")
        self.tap("page:1")
        self.assertIn("6. 12/06 09:00", self.message()["text"])
        target = self.oid(due="2026-12-06T17:00:00Z")
        stale = self.card()["revision"]
        self.tap(f"open:{target}")
        self.assertIn("Due: Sun Dec 6 09:00 PST", self.message()["text"])
        self.tap(f"clear:{target}", revision=stale)  # an old menu: refused
        self.assertEqual(self.cards.todos.get(target)["state"], "open")
        original = self.todo_cards()[5]["ids"][-1]
        self.tg.sent_cards.pop((FIRST, original), None)  # the original message is gone
        in_todo = self.card()["revision"]
        self.tap(f"resend:{target}")
        resent = self.todo_cards()[-1]
        self.assertEqual(resent["buttons"], [("Clear", f"todo:clear:{target}")])
        self.assertEqual(self.card()["view"], "main", "a resend that worked closes the menu")
        self.assertIn("To-dos: 7 open", self.message()["text"])
        self.tap(f"clear:{target}", revision=in_todo)  # the closed menu's Clear: refused
        self.assertEqual(self.cards.todos.get(target)["state"], "open")
        self.tap("todos")
        self.tap("page:1")
        self.tap(f"open:{target}")
        self.tap(f"clear:{target}")
        item = self.cards.todos.get(target)
        self.assertEqual(item["state"], "cleared")
        self.assertEqual(len(self.edits(resent["ids"][-1])), 1, "the resent card is marked too")
        self.assertEqual(self.card()["view"], "main", "a clear that worked closes the menu")
        self.assertIn("To-dos: 6 open", self.message()["text"])
        self.tap("todos")
        self.tap("page:1")
        self.assertIn("Open: 6", self.message()["text"])
        self.assertNotIn("12/06", self.message()["text"])
        before = self.card()["revision"]
        self.tap(f"clear:{target}", revision=before)  # a repeat tap on a menu that moved on
        self.assertEqual(len(self.edits(resent["ids"][-1])), 1)
        self.assertEqual(len(self.cards.todos.open_in(FIRST)), 6, "other occurrences of the recurring to-do stay")
        self.fire(due="2026-12-08T17:00:00Z", recurring=True)  # the next firing still notifies
        self.assertEqual(len(self.todo_cards()), 9)
        self.reload()
        self.flush()
        self.tap("back")
        self.assertIn("To-dos: 7 open", self.message()["text"])

    def test_pinned_menu_resend_that_fails_keeps_the_to_do_open(self):
        """A Resend that reaches nobody keeps the menu on that to-do, so another tap is one away."""
        self.promote()
        self.fire()
        target = self.oid()
        self.tap("todos")
        self.tap(f"open:{target}")
        with mock.patch.object(self.cards, "send_todo_card", return_value=False) as send:
            self.tap(f"resend:{target}")
        send.assert_called_once()
        self.assertEqual((self.card()["view"], self.card()["todo"]), ("todo", target))
        self.assertIn("Due: Mon Dec 7 09:00 PST", self.message()["text"])
        self.tap(f"resend:{target}")
        self.assertEqual(len(self.todo_cards()), 2)
        self.assertEqual(self.card()["view"], "main")

    def test_menu_is_scoped_to_its_group(self):
        self.promote()
        self.promote(SECOND)
        self.fire(chat=SECOND, text="Other group's to-do")
        self.tap("todos")
        self.assertIn("No open to-dos.", self.message()["text"])
        self.tap(f"open:{self.oid()}")
        self.assertIn("No open to-dos.", self.message()["text"])
        self.tap("todos", chat=SECOND)
        self.assertIn("Other group's to-do", self.message(SECOND)["text"])

    def test_unknown_send_acknowledges_the_firing_without_replaying_the_card(self):
        self.promote()
        self.tg.refuse = {str(FIRST): {"ok": False, "error_code": 502}}
        self.fire()
        self.assertEqual(self.cards.todos.get(self.oid())["delivery"], "unknown")
        receipts = [c.kwargs["ReceiptHandle"] for c in self.sqs.delete_message.call_args_list]
        self.assertIn(str(self.serial), receipts)
        self.tg.refuse = {}
        self.reload()
        self.fire()
        self.assertEqual(len(self.todo_cards()), 1)

    def test_unsent_card_is_retried_from_the_queue_and_migration_moves_items(self):
        self.promote()
        self.tg.refuse = {str(FIRST): {"ok": False, "error_code": 429, "parameters": {"retry_after": 1}}}
        with mock.patch.object(group_cards.chat_delivery, "report"):
            self.fire()
        self.assertEqual(self.cards.todos.get(self.oid())["delivery"], "failed")
        receipts = [c.kwargs["ReceiptHandle"] for c in self.sqs.delete_message.call_args_list]
        self.assertNotIn(str(self.serial), receipts, "kept for SQS to deliver again")
        self.tg.refuse = {}
        self.fire()
        self.assertEqual(self.cards.todos.get(self.oid())["delivery"], "sent")
        self.cards.migrate(str(FIRST), str(SECOND))
        self.assertEqual(self.cards.todos.get(self.oid())["chat"], str(SECOND))
        self.assertEqual(self.cards.todos.get(self.oid())["mids"], [])

    def test_private_chat_todo_clears_from_its_card(self):
        self.fire(chat=int(OWNER))
        [sent] = self.todo_cards(int(OWNER))
        self.assertNotIn("↪️ Sent here:", sent["text"])
        self.clear_tap(self.oid(), sent["ids"][-1], chat=int(OWNER))
        self.assertEqual(self.cards.todos.get(self.oid())["state"], "cleared")

    def test_unusable_group_todo_has_one_fallback_line_and_still_clears(self):
        self.promote()
        self.tg.refuse = {str(FIRST): support.FakeTelegram.GONE}
        with mock.patch.object(group_cards.chat_delivery, "report"), \
                mock.patch.object(chat_titles, "migrations", return_value={}), \
                mock.patch.object(chat_titles, "cached_title", return_value=None):
            self.fire(chat_title="Trips")
        [sent] = self.todo_cards(OWNER)
        self.assertEqual(sent["text"].count("↪️ Sent here:"), 1)
        self.assertIn('to-do t1a2b chat "Trips" is not usable (bot removed); Ask the agent to move the to-do',
                      sent["text"])
        self.assertEqual(self.cards.todos.get(self.oid())["delivery"], "fell_back")
        self.clear_tap(self.oid(), sent["ids"][-1], chat=int(OWNER))
        self.assertEqual(self.cards.todos.get(self.oid())["state"], "cleared")


class TodoStoreTest(unittest.TestCase):
    def test_cleared_tombstones_age_out_and_open_ones_never_do(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            store = todos.Store(pathlib.Path(d) / "todos.json")
            old = 1_000_000
            store.items = {"a" * 12: {"chat": "1", "state": "open", "fired_at": old},
                           "b" * 12: {"chat": "1", "state": "cleared", "cleared_at": old}}
            store.save()
            self.assertEqual(list(todos.Store(store.path).items), ["a" * 12])

    def test_parse_refuses_bad_bodies(self):
        for bad in ({"todo": None}, todo_body(task_id="f1a2b"), todo_body(due="tomorrow"), todo_body(text=" "),
                    dict(todo_body(), chat_id="x")):
            self.assertIsNone(todos.parse(bad)[0], bad)


class TodoReportTest(unittest.TestCase):
    def test_delivered_card_counts_as_the_tasks_run(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            turns = pathlib.Path(d) / "turns"
            turns.mkdir()
            ev = {"type": "action", "ts": "2026-12-07T17:00:01Z", "trace_id": "t_0123456789abcdef", "outcome": "ok",
                  "action": "group_card.todo_card", "meta": {"task_id": "t1a2b", "fire": True}}
            resend = dict(ev, trace_id="t_1111111111111111", meta={"task_id": "t1a2b", "fire": False})
            (turns / "2026-12-07.jsonl").write_text(json.dumps(ev) + "\n" + json.dumps(resend) + "\n")
            start = datetime(2026, 12, 7, tzinfo=ZoneInfo("America/Los_Angeles"))
            runs = task_report.trace_runs(start, start + timedelta(days=1), d)
        self.assertEqual([r["outcome"] for r in runs["t1a2b"]], ["ok"])


