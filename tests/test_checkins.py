"""Signed check-ins, scheduling limits and the group-chat turn."""

import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import support
import test_fake_platform_e2e as fake
import test_wake_bot_tasks as wake
from ra_common import Refused, signed
from tracing import turn_record

import routes
import settings_runtime

tasks = wake.tasks


class CheckinAdmissionTest(unittest.TestCase):
    def setUp(self):
        self.now = wake.NOW
        self.schedule = wake.FakeScheduler(lambda: self.now)
        for obj, attrs in (
            (wake.eventbridge_schedules, {"sched": self.schedule, "migrate_one_time": mock.Mock()}),
            (tasks, {"TZ_NAME": str(wake.LA), "now_local": lambda: self.now, "now_utc": lambda: tasks.utc(self.now)}),
            (tasks.email_approval, {"approval_key": lambda: support.SIGN_KEY}),
            (wake.h, {"ALLOWED_USER_IDS": {"42"}, "CHAT_QUEUE_URL": "test", "send_to_bridge": mock.Mock(),
                      "ensure_running": mock.Mock()}),
            (wake.chats, {"owner_in": lambda chat: str(chat) in ("42", "-1009"), "title": lambda chat: None}),
            (tasks.activity, {"BUCKET": "", "write": mock.Mock()}),
            (tasks.cards, {"send": mock.Mock()}),
        ):
            patch = mock.patch.multiple(obj, **attrs)
            patch.start()
            self.addCleanup(patch.stop)

    def request(self, **kwargs):
        return {"action": "checkin", "chat_id": "-1009", "user_id": "42",
                "topic": "Dentist", "prompt": "Ask how the dentist went.", **kwargs}

    def sign(self, req):
        return signed.sign_task(support.SIGN_KEY, req, None, self.now.timestamp())

    def create(self, **kwargs):
        return tasks.handle_request(self.sign(self.request(**kwargs)))

    def test_window_edges(self):
        for duration, error in (("14m", "at least 15 minutes"), ("15m", None), ("30d", None), ("30d1m", "at most 30 days")):
            with self.subTest(duration=duration):
                out = self.create(**{"in": duration})
                if error:
                    self.assertFalse(out["ok"], out)
                    self.assertIn(error, out["error"])
                else:
                    self.assertTrue(out["ok"], out)
        self.assertEqual(len(self.schedule.schedules), 2)
        self.now += timedelta(seconds=30)
        self.assertEqual(self.create(**{"in": "15m"})["schedule"], "at(2026-11-24T18:44:00)")

    def test_quiet_hours_apply_before_daily_limit(self):
        cases = [
            ("2026-11-24 22:00", "2026-11-25T08:30:00"),
            ("2026-11-25 23:59", "2026-11-26T08:30:00"),
            ("2026-11-27 08:29", "2026-11-27T08:30:00"),
            ("2026-11-28 08:30", "2026-11-28T08:30:00"),
        ]
        for at, when in cases:
            with self.subTest(at=at):
                out = self.create(at=at)
                self.assertTrue(out["ok"], out)
                self.assertEqual(out["schedule"], f"at({when})")
                self.assertEqual(out.get("moved_from"), None if at.endswith("08:30") else at)
        self.assertTrue(self.create(at="2026-11-25 10:00")["ok"])
        out = self.create(at="2026-11-25 12:00")
        self.assertFalse(out["ok"], out)
        self.assertIn("2026-11-26", out["error"])
        self.assertTrue(self.create(at="2026-11-26 10:00")["ok"])
        self.assertTrue(self.create(at="2026-11-27 10:00")["ok"])
        out = self.create(at="2026-11-25 12:00")
        self.assertIn("2026-11-28", out["error"])

    def test_total_waiting_cap_and_separate_task_capacity(self):
        with mock.patch.object(tasks.settings_runtime, "values", return_value=(15, 1)):
            tasks.create(wake.chat("42"), "42", "p", "Existing task", "at(2026-11-29T10:00:00)")
            for day in range(1, 21):
                out = self.create(**{"in": f"{day}d"})
                self.assertTrue(out["ok"], out)
            out = self.create(**{"in": "21d"})
            self.assertIn("20 check-ins are waiting", out["error"])
            self.assertIsNone(tasks.limit_conflict("tasks_max", 1))
            self.assertIsNone(tasks.limit_conflict("followup_pending", 0))
            with self.assertRaisesRegex(ValueError, "Task limit is 1"):
                tasks.create(wake.chat("42"), "42", "p", "Second task", "at(2026-11-30T10:00:00)")

    def test_unsigned_and_chained_requests_are_refused(self):
        req = self.request(**{"in": "20m"})
        self.assertIn("Not signed by the host's root", tasks.handle_request(req)["error"])
        for kind in ("followup", "checkin"):
            with self.subTest(kind=kind):
                with self.assertRaises(Refused):
                    signed.sign_task(support.SIGN_KEY, req, kind, self.now.timestamp())
                # An authentic envelope with a disallowed origin is also refused by the Lambda.
                forged = dict(self.sign(req), origin_kind=kind)
                del forged["sig"]
                forged["sig"] = signed.mac(support.SIGN_KEY, signed.TASK_DOMAIN, signed.canonical(forged))
                self.assertIn("can't set a check-in", tasks.handle_request(forged)["error"])
        self.assertEqual(self.schedule.schedules, {})
        wake.h.send_to_bridge.assert_not_called()
        tasks.cards.send.assert_not_called()
        self.assertEqual(tasks.activity.write.call_args.args[0]["outcome"], "refused")

    def test_checkin_turn_is_recorded(self):
        proc = mock.Mock(pid=123)
        run = mock.Mock(return_value=mock.Mock(returncode=0))
        self.assertIsNone(turn_record.started(proc, "checkin", run=run))
        self.assertEqual(run.call_args.args[0], ["sudo", "-n", turn_record.RA_TURN, "begin", "checkin", "123"])

    def test_text_and_destination_checks(self):
        for req, error in (
            ({"topic": "x" * 201}, "--topic"),
            ({"topic": "two\nlines"}, "--topic"),
            ({"prompt": "x" * 2001}, "--prompt"),
            ({"chat_id": "-1010"}, "Choose a chat"),
        ):
            with self.subTest(req=req):
                self.assertIn(error, self.create(**{"in": "20m", **req})["error"])
        self.assertEqual(self.schedule.schedules, {})

    def test_cancel_and_replay(self):
        req = self.sign(self.request(**{"in": "20m"}))
        task_id = tasks.handle_request(req)["id"]
        self.assertIn("Task cancelled", tasks.handle_command("cancel", f"/cancel {task_id}", "42", "42"))
        self.assertIn("used already", tasks.handle_request(req)["error"])
        self.assertEqual(tasks.handle_request({"action": "list"})["tasks"], [])
        second = self.create(**{"in": "20m"})
        self.assertTrue(tasks.handle_request({"action": "cancel", "id": second["id"]})["ok"])
        self.assertEqual(tasks.handle_request({"action": "list"})["tasks"], [])
        intents = [call.args[0] for call in tasks.activity.write.call_args_list if call.args[0]["action"] == "cancel_intent"]
        self.assertEqual([event["request_id"] for event in intents], [task_id, second["id"]])
        self.assertIn(f"cancel-intent-{task_id}-", tasks.activity.event_key(intents[0]))

    def test_cancel_at_due_time_prevents_dispatch(self):
        task_id = self.create(**{"in": "20m"})["id"]
        s, t = tasks.get(task_id)
        self.now += timedelta(minutes=20)
        scheduled = tasks.utc(self.now).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertTrue(tasks.handle_request({"action": "cancel", "id": task_id})["ok"])
        wake.h.handle_scheduled(t, firing_key=s.firing_key, scheduled_time=scheduled)
        self.assertFalse(any("task" in call.args[0] for call in wake.h.send_to_bridge.call_args_list))
        wake.h.ensure_running.assert_not_called()

    def test_routes_command_recognizes_checkin(self):
        self.assertEqual(routes.parse("/routes set checkin claude-main down"),
                         ("set", "checkin", "claude-main", "", "down"))
        self.assertEqual(routes.parse("/routes reset checkin"), ("reset", "checkin", "", "", ""))

    def test_fired_slots_count_for_the_rest_of_the_day(self):
        first = self.create(**{"in": "20m"})
        self.assertTrue(self.create(**{"in": "35m"})["ok"])
        self.now += timedelta(minutes=20)
        s, t = tasks.get(first["id"])
        scheduled = tasks.utc(self.now).strftime("%Y-%m-%dT%H:%M:%SZ")
        wake.h.handle_scheduled(t)
        wake.h.send_to_bridge.assert_not_called()
        for _ in range(2):
            wake.h.handle_scheduled(t, firing_key=s.firing_key, scheduled_time=scheduled)
        wake.h.send_to_bridge.assert_called_once()
        self.assertEqual(wake.h.send_to_bridge.call_args.args[0]["task"]["kind"], "checkin")
        self.assertIn("2026-11-25", self.create(**{"in": "40m"})["error"])
        self.now = datetime(2026, 11, 25, 8, 30, tzinfo=wake.LA)
        tasks.handle_request({"action": "list"})
        self.assertNotIn(first["id"], self.schedule.schedules)

    def test_claimed_slot_counts_after_the_retry_window(self):
        first = self.create(**{"in": "20m"})
        self.assertTrue(self.create(**{"in": "2h"})["ok"])
        self.now += timedelta(minutes=20)
        s, t = tasks.get(first["id"])
        scheduled = tasks.utc(self.now).strftime("%Y-%m-%dT%H:%M:%SZ")
        with mock.patch.object(tasks, "finish_checkin_dispatch", side_effect=RuntimeError("scheduler unavailable")), \
                self.assertRaisesRegex(RuntimeError, "scheduler unavailable"):
            wake.h.handle_scheduled(t, firing_key=s.firing_key, scheduled_time=scheduled)
        wake.h.send_to_bridge.assert_called_once()
        self.now += tasks.FIRE_LATE + timedelta(minutes=1)
        self.assertIn("2026-11-25", self.create(at="2026-11-24 21:00")["error"])


class CheckinTurnTest(fake.Fixture, unittest.TestCase):
    def firing(self, schedule):
        when = tasks.next_run(schedule.expression, zone=tasks.schedule_zone(schedule))
        self.clock.jump(when + timedelta(seconds=5))
        return {"scheduled_task": {"id": schedule.id}, "firing_key": schedule.firing_key,
                "scheduled_time": tasks.utc(when).strftime("%Y-%m-%dT%H:%M:%SZ")}

    def fire_checkin(self, schedule):
        fake.h.handler(self.firing(schedule), None)

    def checkin_in_private(self, *when):
        env = {"RA_PLATFORM": "fakechat", "RA_USER_ID": self.owner, "RA_CHAT_ID": self.world.dm()}
        out = self.agent.agent_tasks(env, "checkin", *(when or ("--in", "20m")), "--topic", "Dentist",
                                     "--prompt", "Ask how the dentist went.")
        self.assertTrue(out["ok"], out)
        return self.store.get(out["id"])

    def test_read_only_checkin_waits_for_other_turns_and_runs_alone(self):
        self.bridge.drain()
        channel = fake.fakechat.Channel(self.world)
        bridge = fake.chat_bridge.Bridge(channel, self.queue, "q", {self.owner}, {}, owner=self.owner)
        destination = self.world.dm()
        task = {"id": "c1234", "kind": "checkin", "occurrence_id": fake.tb.tracing.new_trace_id()}
        with bridge.cond:
            bridge.enqueue("checkin", {"handle": None, "body": {"chat_id": destination, "task": task}, "sent": 1})
            bridge.running["other-room"] = fake.tb.Turn("other-room", "chat", bridge.lock, 0, {})
            self.assertIsNone(bridge.pick())
            bridge.running.clear()
            self.assertEqual(bridge.pick(), "checkin")
        _, turn = bridge.next_message()
        with bridge.cond:
            self.assertTrue(turn.exclusive)
            bridge.enqueue("other", {"handle": None, "body": {"chat_id": "other-room", "text": "Hi"}, "sent": 2})
            self.assertIsNone(bridge.pick())

    def test_queue_retry_after_scheduler_update_fails_delivers_once_across_restart(self):
        s = self.checkin_in_private()
        update = self.store.update

        def fail_after_queue(schedule_id, *, enabled=None, task=None):
            if task and task.get("fired"):
                raise RuntimeError("scheduler failed after enqueue")
            update(schedule_id, enabled=enabled, task=task)

        with mock.patch.object(self.store, "update", side_effect=fail_after_queue), \
                mock.patch.object(fake.h, "ensure_running", wraps=fake.h.ensure_running) as wake_host, \
                mock.patch.object(fake.h, "invoke_self") as retry, \
                self.assertRaisesRegex(RuntimeError, "after enqueue"):
            self.fire_checkin(s)

        [first] = self.chat_bodies()
        wake_host.assert_not_called()
        out = tasks.handle_request({"action": "cancel", "id": s.id})
        self.assertFalse(out["ok"])
        self.assertIn("already started dispatching", out["error"])
        # A stale group migration must leave the recorded occurrence intact.
        self.world.add_room("room-new", "Appointments", {self.owner})
        self.assertIsNone(tasks.retarget(s.id, s.task, tasks.chats.parse("room-new", "fakechat")))
        self.run_bridge("the first check-in")
        self.assertEqual(self.agent.turns, 1)
        self.bridge.drain()
        self.open_bridge(fake.fakechat.Channel(self.world))
        retry.assert_called_once()
        fake.h.handler(retry.call_args.args[0], None)
        _, second = self.chat_bodies()
        self.assertEqual(first["task"]["occurrence_id"], second["task"]["occurrence_id"])
        with mock.patch.object(fake.tb.tracing, "write_action", wraps=fake.tb.tracing.write_action) as actions:
            self.run_bridge("the duplicate check-in receipt")
        self.assertEqual(self.agent.turns, 1)
        self.assertEqual(len(self.world.in_chat(self.world.dm(), "host")), 1)
        actions.assert_any_call("bridge", "checkin.dispatch", "noop", "already_taken", second["trace_id"])

    def test_same_minute_firings_retry_after_contention(self):
        tomorrow = (self.clock.now() + timedelta(days=1)).date()
        first = self.checkin_in_private("--at", f"{tomorrow} 08:29")
        second = self.checkin_in_private("--at", f"{tomorrow} 08:30")
        first_event, second_event = self.firing(first), self.firing(second)
        self.assertEqual(first_event["scheduled_time"], second_event["scheduled_time"])
        send = fake.h.send_to_bridge
        elapsed = 0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        clock = mock.Mock(time=lambda: elapsed, monotonic=lambda: elapsed, sleep=advance)

        def send_during_contention(body):
            if body.get("task", {}).get("id") == first.id:
                with self.assertRaises(settings_runtime.AdmissionBusy):
                    fake.h.handler(second_event, None)
            return send(body)

        with mock.patch.object(settings_runtime, "time", clock), \
                mock.patch.object(fake.h, "send_to_bridge", side_effect=send_during_contention), \
                mock.patch.object(fake.h, "invoke_self") as retry:
            fake.h.handler(first_event, None)
            retry.assert_called_once()
            self.assertEqual(elapsed, fake.h.CHECKIN_LOCK_WAIT_SECONDS)
            deferred = retry.call_args.args[0]
            self.assertEqual(deferred["checkin_lock_retry"], 1)
            fake.h.handler(deferred, None)
            fake.h.handler(second_event, None)
        self.assertEqual([body["task"]["id"] for body in self.chat_bodies()], [first.id, second.id])

    def test_contention_retries_outlast_an_abandoned_lease(self):
        s = self.checkin_in_private()
        event = self.firing(s)
        elapsed = 0
        expires = settings_runtime.ADMISSION_LEASE_SECONDS
        key = settings_runtime.ADMISSION_KEY
        _, etag = settings_runtime.store().read(key)
        self.assertTrue(tasks.activity.put_versioned_json(key, {"expires": expires}, etag))

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        clock = mock.Mock(time=lambda: elapsed, monotonic=lambda: elapsed, sleep=advance)
        with mock.patch.object(settings_runtime, "time", clock), mock.patch.object(fake.h, "invoke_self") as retry:
            while elapsed + fake.h.CHECKIN_LOCK_WAIT_SECONDS < expires:
                with self.assertRaises(settings_runtime.AdmissionBusy):
                    fake.h.handler(event, None)
                retry.assert_called_once()
                event = retry.call_args.args[0]
                retry.reset_mock()
            fake.h.handler(event, None)
            retry.assert_not_called()
        self.assertEqual(elapsed, expires)
        self.assertEqual([body["task"]["id"] for body in self.chat_bodies()], [s.id])

    def test_redelivery_after_interruption_with_pending_receipt(self):
        s = self.checkin_in_private()
        self.fire_checkin(s)
        self.bridge.drain()
        channel = fake.fakechat.Channel(self.world)
        bridge = fake.chat_bridge.Bridge(channel, self.queue, "q", {self.owner}, {}, owner=self.owner)
        [message] = [msg for msg in self.queue.waiting if json.loads(msg["Body"]).get("task")]
        bridge.poll(0)
        item, _ = bridge.next_message()
        receipt = bridge.tb.STATE_FILE.with_name("checkin-occurrences.json")
        occurrence = item["body"]["task"]["occurrence_id"]
        self.assertFalse(json.loads(receipt.read_text())[occurrence]["started"])
        self.assertNotIn(message["ReceiptHandle"], self.queue.deleted)
        self.assertEqual(self.agent.turns, 0)

        self.open_bridge(channel)
        self.queue.waiting.append(dict(message, ReceiptHandle="redelivered"))
        self.run_bridge("the unstarted check-in after restart")
        self.assertEqual(self.agent.turns, 1)
        self.assertTrue(json.loads(receipt.read_text())[occurrence]["started"])
        self.assertIn("redelivered", self.queue.deleted)

    def test_failed_wake_retries_without_enqueueing_again(self):
        s = self.checkin_in_private()
        self.ec2.state = "stopped"
        with mock.patch.object(self.ec2, "start_instances", create=True,
                               side_effect=[RuntimeError("start failed"), {}]) as start, \
                mock.patch.object(fake.h, "invoke_self") as retry:
            with self.assertRaisesRegex(RuntimeError, "start failed"):
                self.fire_checkin(s)
            self.assertTrue(self.store.get(s.id).task["fired"])
            self.assertFalse(self.store.get(s.id).enabled)
            self.assertIn("already queued", tasks.handle_request({"action": "cancel", "id": s.id})["error"])
            fake.h.handle_scheduled({"id": s.id})
            start.assert_called_once()
            retry.assert_called_once()
            fake.h.handler(retry.call_args.args[0], None)
        self.assertEqual(start.call_count, 2)
        [queued] = self.chat_bodies()
        self.assertEqual(queued["task"]["id"], s.id)
        self.assertTrue(self.store.get(s.id).task["wake_handled"])
        self.assertTrue(any(event["request_id"] == s.id and event["details"].get("reason") == "retry_queued"
                            for event in tasks.activity.RECORDED))

    def test_repeat_after_delivery_does_not_wake_stopped_host(self):
        s = self.checkin_in_private()
        event = self.firing(s)
        fake.h.handler(event, None)
        self.run_bridge("the check-in reply")
        self.assertEqual(self.agent.turns, 1)
        self.ec2.state = "stopped"
        with mock.patch.object(self.ec2, "start_instances", create=True) as start:
            fake.h.handler(event, None)
        start.assert_not_called()
        self.assertEqual(len(self.chat_bodies()), 1)
        self.assertTrue(any(record["request_id"] == s.id and record["details"].get("reason") == "already_woken"
                            for record in tasks.activity.RECORDED))

    def test_wake_wait_releases_admission_during_host_shutdown(self):
        s = self.checkin_in_private()
        self.ec2.state = "stopping"

        def stop(**kwargs):
            self.assertTrue(self.store.get(s.id).task["fired"])
            with settings_runtime.admission(wait_seconds=0):
                self.ec2.state = "stopped"

        with mock.patch.object(self.ec2, "get_waiter", create=True) as waiter, \
                mock.patch.object(self.ec2, "start_instances", create=True) as start:
            waiter.return_value.wait.side_effect = stop
            self.fire_checkin(s)
        waiter.assert_called_once_with("instance_stopped")
        start.assert_called_once()
        self.assertTrue(self.store.get(s.id).task["wake_handled"])
        self.assertEqual(len(self.chat_bodies()), 1)

    def test_retry_is_bounded(self):
        s = self.checkin_in_private()
        self.ec2.state = "stopped"
        with mock.patch.object(self.ec2, "start_instances", create=True, side_effect=RuntimeError("start failed")), \
                mock.patch.object(fake.h, "invoke_self") as retry:
            with self.assertRaisesRegex(RuntimeError, "start failed"):
                self.fire_checkin(s)
            for attempt in (1, 2):
                event = retry.call_args.args[0]
                self.assertEqual(event["checkin_retry"], attempt)
                retry.reset_mock()
                with self.assertRaisesRegex(RuntimeError, "start failed"):
                    fake.h.handler(event, None)
            retry.assert_not_called()
        [queued] = self.chat_bodies()
        self.assertEqual(queued["task"]["id"], s.id)

    def test_group_create_list_fire_and_continue(self):
        group = "room-dentist"
        self.world.add_room(group, "Appointments", {self.owner})
        env = {"RA_PLATFORM": "fakechat", "RA_USER_ID": self.owner, "RA_CHAT_ID": group, "RA_TRACE_ID": "t_" + "a" * 32}
        # A different route for ordinary tasks makes a mistaken dispatch as task observable.
        rules = {"rules": {"task": {"ref": "codex-main"}, "checkin": {"ref": "claude-main"}},
                 "chain": ["codex-main", "claude-main"]}
        trace = fake.tb.tracing
        with mock.patch.object(trace, "write_action", wraps=trace.write_action) as actions:
            out = self.agent.agent_tasks(env, "checkin", "--in", "20m", "--topic", "Dentist",
                                         "--prompt", "Ask how the dentist went.")
        self.assertTrue(out["ok"], out)
        task_id = out["id"]
        s = self.store.get(task_id)
        self.assertEqual((s.enabled, out["kind"], out["chat"]), (True, "checkin", '"Appointments"'))
        self.assertEqual((self.world.messages, self.queue.bodies), ([], []))
        self.assertTrue(any(call.args[:3] == ("agent-tasks", "tasks.checkin", "ok") for call in actions.call_args_list))
        created = tasks.activity.RECORDED[-1]
        self.assertEqual((created["action"], created["request_id"], created["details"]["trace_id"]),
                         ("checkin", task_id, env["RA_TRACE_ID"]))
        [listed] = self.agent.agent_tasks(env, "list")["tasks"]
        self.assertEqual((listed["id"], listed["kind"], listed["prompt"]),
                         (task_id, "checkin", "Ask how the dentist went."))
        self.assertIn(f"{task_id} · check-in", tasks.handle_command("tasks", "/tasks", group, self.owner))

        self.fire_checkin(s)
        [queued] = self.chat_bodies()
        expected = "How did the dentist go?"

        def reply(agent, prompt, env):
            agent.turns += 1
            agent.envs.append(env)
            agent.prompts.append(prompt)
            return expected if env.get("RA_TASK_KIND") == "checkin" else "Good to hear."

        sessions = []
        start_agent = self.agent.start

        def start(agent, account, session, *args, **kwargs):
            sessions.append(session)
            return start_agent(agent, account, session, *args, **kwargs)

        with mock.patch.object(fake.tb.job_routes, "load", return_value=rules), \
                mock.patch.object(type(self.agent), "__call__", reply), \
                mock.patch.object(fake.tb.accounts, "start_chat", side_effect=start), \
                mock.patch.object(trace, "write_turn", wraps=trace.write_turn) as turns:
            self.run_bridge("the check-in question")
            [question] = self.world.in_chat(group, "host")
            self.assertEqual(question.text, expected)
            chat = self.bridge.state[group]
            conv_id = fake.tb.conversations.conv_of(chat, question.id)
            self.assertEqual(chat["convs"][conv_id]["session"], "s-1")
            fake.h.send_to_bridge({"chat_id": group, "platform": "fakechat", "user_id": self.owner,
                                   "text": "It went well.", "message_id": "owner-reply",
                                   "reply_to": {"message_id": question.id, "from": "bot", "text": question.text}})
            self.run_bridge("the owner's reply")
        self.assertEqual(sessions, [None, "s-1"])
        self.assertEqual(self.agent.envs[0]["RA_TASK_KIND"], "checkin")
        self.assertEqual(self.agent.envs[0]["RA_CHAT_ID"], group)
        self.assertIn(tasks.CHECKIN_PREAMBLE, self.agent.prompts[0])
        self.assertTrue(any(call.args[:3] == (queued["trace_id"], "scheduled", "claude")
                            for call in turns.call_args_list), turns.call_args_list)
        self.assertEqual(self.world.in_chat(self.world.dm(), "host"), [])
        self.assertEqual(self.agent.agent_tasks(env, "list")["tasks"], [])
        self.assertEqual((fake.TELEGRAM, fake.NETWORK, self.world.unsupported), ([], [], []))

    def test_explicit_chat_and_prompt_file(self):
        room = "room-origin"
        self.world.add_room(room, "Appointments", {self.owner})
        notes = Path(self.home) / "note.txt"
        notes.write_text("The dentist appointment was today.\nAsk how it went.", encoding="utf-8")
        env = {"RA_PLATFORM": "fakechat", "RA_USER_ID": self.owner, "RA_CHAT_ID": room}
        out = self.agent.agent_tasks(env, "checkin", "--in", "20m", "--topic", "Dentist",
                                     "--prompt-file", str(notes), "--chat", "private")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["chat"], "private")
        self.assertNotIn("note", out)
        self.assertEqual(self.world.messages, [])
        request = self.agent.requests[-1]
        self.assertEqual((request["from_chat_id"], request["chat_id"]), (room, self.world.dm()))
        self.assertEqual(request["prompt"], notes.read_text(encoding="utf-8"))

        self.fire_checkin(self.store.get(out["id"]))
        with mock.patch.object(type(self.agent), "__call__", return_value="NO_UPDATE"):
            self.run_bridge("the default check-in question")
        [question] = self.world.in_chat(self.world.dm(), "host")
        self.assertEqual(question.text, "How did it go? (Dentist)")
        self.assertEqual(self.world.in_chat(room, "host"), [])
