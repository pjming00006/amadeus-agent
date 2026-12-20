"""Task grants (wake-bot src/grants.py): set only at creation from the owner's chat turn, shown on the Confirm card,
checked once in the Lambda against root's signed record of which task fired the run (origin_task).

- create --grant: stored, on the Confirm card's summary (and the Confirm tap still verifies), in list; unknown,
  to-do and one-time grants refused
- a scheduled run sets a check-in only when its task holds checkin.create, with every check-in limit unchanged;
  follow-up and check-in runs stay refused; the decision is in the activity event and the trace (names only)
- whatever a task, follow-up or check-in run creates records created_by and gets no grants
- root records and signs the firing task's id; a forged environment or client field doesn't count
"""

import io
import json
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

import support
import test_wake_bot_tasks as wake
from support import live_turn
from ra_common import Refused, signed, turn
from tracing import turn_record

import grants  # noqa: E402 (wake-bot src, on the path through test_wake_bot_tasks)

tasks = wake.tasks
CRON = "cron(0 22 * * ? *)"
ENV_WITHOUT_KIND = {k: v for k, v in os.environ.items() if k not in ("RA_TASK_KIND", "RA_TASK_ID")}


class GrantsModuleTest(unittest.TestCase):
    def test_narrow_interface(self):
        owner, mail = grants.Run(None), grants.Run("mail")
        held = grants.Run("task", "t1111", {"id": "t1111", "grants": ["checkin.create"]})
        bare = grants.Run("task", "t2222", {"id": "t2222"})
        self.assertEqual(grants.grants_of({"grants": ["checkin.create", "made.up"]}), ("checkin.create",))
        self.assertEqual(grants.grants_of({"grants": "checkin.create"}), ())
        for run, may in ((owner, True), (mail, True), (held, True), (bare, False),
                         (grants.Run("followup", "f1111", {"id": "f1111", "grants": ["checkin.create"]}), False),
                         (grants.Run("checkin", "c1111"), False), (grants.Run("peer_mail"), False),
                         (grants.Run("jobfail"), False), (grants.Run("unknown"), False)):
            with self.subTest(kind=run.kind, task=run.task_id):
                self.assertIs(grants.may(run, "checkin.create"), may)
        self.assertFalse(grants.may(owner, "made.up"))
        self.assertEqual(grants.child_grants(owner), {"checkin.create"})
        for parent in (mail, held, bare, grants.Run("followup"), grants.Run("checkin")):
            self.assertEqual(grants.child_grants(parent), frozenset(), parent.kind)
        self.assertEqual(grants.requested(["checkin.create", "checkin.create"], owner), ("checkin.create",))
        self.assertEqual(grants.requested(None, held), ())
        with self.assertRaisesRegex(ValueError, "owner's chat"):
            grants.requested(["checkin.create"], held)
        self.assertEqual(grants.created_by(held), {"kind": "task", "id": "t1111"})
        self.assertIsNone(grants.created_by(owner))

    def test_run_of_takes_only_roots_fields(self):
        stored = {"t1111": {"id": "t1111", "grants": ["checkin.create"]}}
        run = grants.run_of({"origin_kind": "task", "origin_task": "t1111"}, stored.get, tasks.is_task_id)
        self.assertTrue(grants.may(run, "checkin.create"))
        for req in ({"origin_kind": None, "origin_task": "t1111"},  # a chat turn has no firing task
                    {"origin_kind": "task", "origin_task": "T1111"},
                    {"origin_kind": "task"}):
            with self.subTest(req=req):
                self.assertEqual(grants.run_of(req, stored.get, tasks.is_task_id).task, {})
        gone = grants.run_of({"origin_kind": "task", "origin_task": "t1111"}, lambda _: None, tasks.is_task_id)
        self.assertFalse(grants.may(gone, "checkin.create"))


class LambdaGrantsTest(unittest.TestCase):
    def setUp(self):
        self.now = wake.NOW
        self.sched = wake.FakeScheduler(lambda: self.now)
        self.sent = []
        for obj, attrs in (
            (wake.eventbridge_schedules, {"sched": self.sched, "migrate_one_time": mock.Mock()}),
            (tasks, {"TZ_NAME": str(wake.LA), "now_local": lambda: self.now, "now_utc": lambda: tasks.utc(self.now)}),
            (tasks.email_approval, {"approval_key": lambda: support.SIGN_KEY}),
            (wake.telegram_bot, {"telegram_api": lambda method, **kw: self.sent.append((method, kw)) or
                    {"ok": True, "result": {"message_id": len(self.sent)} if method == "sendMessage" else True}}),
            (wake.h, {"ALLOWED_USER_IDS": {"42"}, "send_to_bridge": mock.Mock(), "ensure_running": mock.Mock()}),
            (wake.chats, {"owner_in": lambda chat: str(chat) in ("7", "42"), "title": lambda chat: None}),
        ):
            patch = mock.patch.multiple(obj, **attrs)
            patch.start()
            self.addCleanup(patch.stop)
        support.LAMBDA_ACTIVITY.clear()

    def sign(self, req, kind=None, task=None):
        return support.signed_task(req, kind, self.now.timestamp(), task=task)

    def create(self, origin=None, task=None, **req):
        return tasks.handle_request(self.sign({"action": "create", "chat_id": "7", "user_id": "42", "summary": "Nightly",
                                               "schedule": CRON, "prompt": "Review today's chats.", **req}, origin, task))

    def checkin(self, origin=None, task=None, **req):
        return tasks.handle_request(self.sign({"action": "checkin", "chat_id": "42", "user_id": "42", "topic": "Dentist",
                                               "prompt": "Ask how it went.", "in": "1d", **req}, origin, task))

    def confirmed(self, **req):
        out = self.create(**req)
        self.assertTrue(out["ok"], out)
        p = self.sent[-1][1]
        msg = {"chat": {"id": 7}, "message_id": 5, "date": int(self.now.timestamp()), "text": p["text"],
               "entities": p.get("entities", []), "reply_markup": p["reply_markup"]}
        cq = {"id": "cq", "from": {"id": 42}, "data": f"task:on:{out['id']}", "message": msg}
        body = json.loads(tasks.handle_callback(wake.telegram_cards.parse(cq))["body"])
        self.assertIn("✅ Confirmed", body["text"])
        return out

    def last_activity(self):
        return support.LAMBDA_ACTIVITY[-1]

    def stored(self, task_id):
        return tasks.get(task_id)[1]

    def test_grant_on_create_is_on_the_confirm_card_summary_and_in_list(self):
        out = self.confirmed(grants=["checkin.create"])
        self.assertEqual(out["grants"], ["checkin.create"])
        self.assertEqual(self.stored(out["id"])["grants"], ["checkin.create"])
        text = self.sent[0][1]["text"]
        summary, fold = text.split("\n\n", 1)
        self.assertIn("Grants: checkin.create (its runs may set check-ins)", summary.splitlines())
        self.assertNotIn("Grants", fold)
        self.assertEqual(self.sched.schedules[out["id"]]["State"], "ENABLED")
        listed = {t["id"]: t for t in tasks.handle_request({"action": "list"})["tasks"]}
        self.assertEqual(listed[out["id"]]["grants"], ["checkin.create"])
        self.assertNotIn("created_by", listed[out["id"]])
        details = support.LAMBDA_ACTIVITY[0]["details"]
        self.assertEqual((details["grants"], support.LAMBDA_ACTIVITY[0]["action"]), (["checkin.create"], "create"))

    def test_owner_task_cards_show_grants(self):
        held, bare = self.confirmed(grants=["checkin.create"]), self.confirmed(summary="Plain")
        cards = {tid: tasks.card(*tasks.get(tid))[0] for tid in (held["id"], bare["id"])}
        self.assertIn("  Grants: checkin.create (its runs may set check-ins)", cards[held["id"]].splitlines())
        self.assertNotIn("Grants", cards[bare["id"]])

    def test_edit_and_move_keep_the_grants(self):
        held = self.confirmed(grants=["checkin.create"])
        settings = {}
        with mock.patch.object(tasks.task_settings, "read", lambda s, t: (dict(settings), "e1")), \
                mock.patch.object(tasks.task_settings, "write", lambda tid, state, etag: settings.update(state) or "e2"), \
                mock.patch.object(tasks.email_approval, "owner_chat", lambda: "42"):
            out = tasks.handle_request(self.sign({"action": "edit", "id": held["id"], "chat_id": "7", "user_id": "42",
                                                  "preferences": {"reasoning_effort": "low"},
                                                  "grants": ["checkin.create", "made.up"]}))
            self.assertTrue(out["ok"], out)
        self.assertEqual(self.stored(held["id"])["grants"], ["checkin.create"])
        self.assertNotIn("grants", json.dumps(settings))
        tasks.retarget(held["id"], self.stored(held["id"]), wake.chat("42"))  # a confirmed move or a migrated group
        self.assertEqual(self.stored(held["id"])["grants"], ["checkin.create"])
        self.assertEqual(str(self.stored(held["id"])["chat_id"]), "42")
        self.assertTrue(self.checkin("task", held["id"])["ok"])

    def test_no_grant_leaves_the_card_and_task_as_before(self):
        out = self.confirmed()
        self.assertNotIn("grants", self.stored(out["id"]))
        self.assertNotIn("Grants", self.sent[0][1]["text"])
        self.assertNotIn("grants", tasks.handle_request({"action": "list"})["tasks"][0])

    def test_unknown_one_time_and_todo_grants_are_refused(self):
        for req, error in (({"grants": ["calendar.write"]}, "Unknown grant: calendar.write"),
                           ({"grants": ["<b>x</b>"]}, "Unknown grant: (malformed)"),
                           ({"grants": "checkin.create"}, "--grant takes grant names"),
                           ({"grants": ["checkin.create"], "schedule": None, "at": "2026-11-25 09:00"}, "recurring"),
                           ({"grants": ["checkin.create"], "kind": "todo"}, "recurring")):
            with self.subTest(req=req):
                out = self.create(**req)
                self.assertFalse(out["ok"], out)
                self.assertIn(error, out["error"])
        self.assertEqual(self.sched.schedules, {})
        self.assertEqual(self.sent, [])

    def test_only_the_owners_chat_turn_hands_out_grants(self):
        parent = self.confirmed(grants=["checkin.create"])
        for kind, task in (("task", parent["id"]), ("followup", "f1111"), ("mail", None), ("peer_mail", None)):
            with self.subTest(kind=kind):
                out = self.create(kind, task, grants=["checkin.create"])
                self.assertFalse(out["ok"], out)
                self.assertIn("only be set from the owner's chat", out["error"])
        self.assertEqual(list(self.sched.schedules), [parent["id"]])

    def test_a_granted_task_run_sets_a_check_in(self):
        parent = self.confirmed(grants=["checkin.create"])
        out = self.checkin("task", parent["id"])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["grant"], {"name": "checkin.create", "outcome": "used"})
        self.assertEqual(self.stored(out["id"])["created_by"], {"kind": "task", "id": parent["id"]})
        self.assertNotIn("grants", self.stored(out["id"]))
        ev = self.last_activity()
        self.assertEqual((ev["action"], ev["outcome"]), ("checkin", "started"))
        self.assertEqual((ev["details"]["grant"], ev["details"]["grant_outcome"]), ("checkin.create", "used"))
        listed = {t["id"]: t for t in tasks.handle_request({"action": "list"})["tasks"]}
        self.assertEqual(listed[out["id"]]["created_by"], {"kind": "task", "id": parent["id"]})

    def test_refusal_without_the_grant(self):
        bare = self.confirmed()
        cases = [("task", bare["id"]), ("task", None), ("task", "t9999")]  # no grant, no recorded id, no such task
        held = self.confirmed(grants=["checkin.create"])
        tasks.handle_request({"action": "cancel", "id": held["id"]})
        cases.append(("task", held["id"]))  # cancelled during its run: nothing to hold the grant
        for kind, task in cases:
            with self.subTest(task=task):
                out = self.checkin(kind, task)
                self.assertFalse(out["ok"], out)
                self.assertIn("doesn't hold the checkin.create grant", out["error"])
                self.assertEqual(out["grant"], {"name": "checkin.create", "outcome": "refused"})
                ev = self.last_activity()
                self.assertEqual((ev["outcome"], ev["details"]["grant_outcome"]), ("refused", "refused"))
        self.assertFalse(any(t.get("kind") == "checkin" for _, t in tasks.list_all()))

    def test_check_in_and_follow_up_runs_stay_refused(self):
        held = self.confirmed(grants=["checkin.create"])
        for kind in ("followup", "checkin", "peer_mail", "jobfail"):
            with self.subTest(kind=kind):
                # As root would never sign these: an authentic envelope with that origin, re-signed by hand.
                req = {"action": "checkin", "chat_id": "42", "user_id": "42", "topic": "t", "prompt": "p", "in": "1d"}
                forged = dict(self.sign(req), origin_kind=kind, origin_task=held["id"])
                del forged["sig"]
                forged["sig"] = signed.mac(support.SIGN_KEY, signed.TASK_DOMAIN, signed.canonical(forged))
                out = tasks.handle_request(forged)
                self.assertIn("can't set a check-in", out["error"])
                self.assertNotIn("grant", out)
        self.assertTrue(self.checkin()["ok"], "the owner's chat turn still sets check-ins without a grant")
        self.assertTrue(self.checkin("mail")["ok"], "so does the owner's own email turn")

    def test_children_get_no_grants_and_record_who_made_them(self):
        parent = self.confirmed(grants=["checkin.create"])
        child = self.create("task", parent["id"], summary="Child")
        self.assertTrue(child["ok"], child)
        self.assertEqual(self.stored(child["id"])["created_by"], {"kind": "task", "id": parent["id"]})
        self.assertNotIn("grants", self.stored(child["id"]))
        follow = tasks.handle_request(self.sign({"action": "followup", "chat_id": "42", "user_id": "42", "reason": "r",
                                                 "prompt": "p", "in": "1d"}, "task", parent["id"]))
        self.assertTrue(follow["ok"], follow)
        self.assertEqual(self.stored(follow["id"])["created_by"], {"kind": "task", "id": parent["id"]})
        from_followup = self.create("followup", follow["id"], summary="From a follow-up")
        self.assertEqual(self.stored(from_followup["id"])["created_by"], {"kind": "followup", "id": follow["id"]})
        self.assertNotIn("created_by", self.stored(parent["id"]))

    def test_check_in_limits_are_unchanged_for_a_granted_run(self):
        parent = self.confirmed(grants=["checkin.create"])
        quiet = self.checkin("task", parent["id"], **{"in": None, "at": "2026-11-24 23:00"})
        self.assertEqual((quiet["schedule"], quiet["moved_from"]), ("at(2026-11-25T08:30:00)", "2026-11-24 23:00"))
        self.assertTrue(self.checkin("task", parent["id"], **{"in": None, "at": "2026-11-25 12:00"})["ok"])
        full = self.checkin("task", parent["id"], **{"in": None, "at": "2026-11-25 15:00"})
        self.assertIn("Two check-ins are already set", full["error"])
        self.assertIn("at most 30 days", self.checkin("task", parent["id"], **{"in": "31d"})["error"])
        with mock.patch.object(tasks, "CHECKIN_MAX_PENDING", 2):
            self.assertIn("2 check-ins are waiting", self.checkin("task", parent["id"], **{"in": "3d"})["error"])

    def test_the_fired_task_still_carries_no_grants_to_the_host(self):
        parent = self.confirmed(grants=["checkin.create"])
        self.now += timedelta(hours=4)  # 22:28: the 22:00 run is due
        self.now = self.now.replace(hour=22, minute=0)
        wake.h.handle_scheduled(self.stored(parent["id"]))
        body = wake.h.send_to_bridge.call_args.args[0]
        self.assertEqual(body["task"]["id"], parent["id"])
        self.assertNotIn("grants", json.dumps(body))


class RootRecordTest(unittest.TestCase):
    """Root records the firing task with a scheduled turn and signs it; the environment never counts."""

    def test_begin_records_a_task_id_for_task_kinds_only(self):
        child = wake_child(self)
        bridge = (os.getpid(), os.getpid())
        turns = self.tmp
        with mock.patch.object(turn, "ROOT_UID", os.geteuid()):
            with self.assertRaisesRegex(Refused, "has no task"):
                turn.begin("jobfail", child.pid, os.geteuid(), *bridge, turns, task="t1111")
            with self.assertRaisesRegex(Refused, "not a task id"):
                turn.begin("task", child.pid, os.geteuid(), *bridge, turns, task="t1111/../x")
            r = turn.begin("task", child.pid, os.geteuid(), *bridge, turns, task="t1a2b")
            self.assertEqual(r["task"], "t1a2b")
            self.assertEqual(turn.task_of(child.pid, turns), "t1a2b")
            self.assertIsNone(turn.task_of(os.getpid(), turns), "not under that turn")

    def test_the_bridge_passes_the_firing_task_for_scheduled_kinds(self):
        run = mock.Mock(return_value=mock.Mock(returncode=0))
        proc = mock.Mock(pid=123)
        for kind, want in (("task", ["t1a2b"]), ("followup", ["t1a2b"]), ("checkin", ["t1a2b"]), ("jobfail", []),
                           ("mail", [])):
            with self.subTest(kind=kind):
                self.assertIsNone(turn_record.started(proc, kind, run=run, env={"RA_TASK_ID": "t1a2b"}))
                self.assertEqual(run.call_args.args[0], ["sudo", "-n", turn_record.RA_TURN, "begin", kind, "123", *want])
        turn_record.started(proc, "task", run=run, env={"RA_TASK_ID": "t1a2b; rm"})
        self.assertEqual(run.call_args.args[0][-1], "123", "a malformed id isn't passed")

    def test_sign_task_takes_the_task_from_root_only(self):
        req = {"action": "checkin", "origin_task": "t9999", "origin_kind": "task"}
        out = signed.sign_task(support.SIGN_KEY, req, "task", 0, task="t1a2b")
        self.assertEqual((out["origin_kind"], out["origin_task"]), ("task", "t1a2b"))
        out = signed.sign_task(support.SIGN_KEY, req, None, 0, task="t1a2b")
        self.assertNotIn("origin_task", out, "a chat turn has no firing task")
        self.assertIsNone(out["origin_kind"])

    def test_forged_environment_is_ignored(self):
        """agent-tasks in a task turn root recorded for t1a2b, with RA_TASK_ID / RA_TASK_KIND pointing elsewhere."""
        agent_tasks = support.load_tool("agent-tasks")
        sent = []

        class Lam:
            def invoke(self, FunctionName, Payload):
                sent.append(json.loads(Payload)["task_request"])
                return {"Payload": io.BytesIO(json.dumps({"ok": False, "error": "x", "grant": {
                    "name": "checkin.create", "outcome": "refused"}}).encode())}

        cfg = {"telegram_user_ids": ["42"], "function_name": "bot"}
        argv = ["agent-tasks", "checkin", "--in", "1d", "--topic", "t", "--prompt", "p"]
        cases = (("task", "t1a2b", "t1a2b"), (None, None, None))
        for kind, recorded, want in cases:
            with self.subTest(kind=kind), \
                    (live_turn(kind, task=recorded) if kind else mock.patch.object(turn, "KINDS", turn.KINDS)), \
                    mock.patch.dict(os.environ, dict(ENV_WITHOUT_KIND, RA_TASK_ID="t7777", RA_TASK_KIND="task"),
                                    clear=True), \
                    mock.patch.object(agent_tasks.host_config, "chat_config", lambda **k: cfg), \
                    mock.patch.object(agent_tasks.host_config, "env_file_defaults", lambda: None), \
                    mock.patch.object(agent_tasks.host_config, "aws_client", return_value=Lam()) as client, \
                    mock.patch.object(agent_tasks.tracing, "write_action") as write, \
                    mock.patch.object(sys, "argv", argv), mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(agent_tasks.main(), 1)
                self.assertEqual(client.call_args.kwargs["config"].retries, {"total_max_attempts": 1})
                self.assertEqual(sent[-1].get("origin_task"), want)
                self.assertEqual(sent[-1]["origin_kind"], kind)
                meta = write.call_args.kwargs
                self.assertEqual((meta["grant"], meta["grant_outcome"]), ("checkin.create", "refused"))

    def setUp(self):
        import tempfile
        import shutil
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.tmp = os.path.join(self.tmp, "turns")


def wake_child(test):
    import subprocess
    p = subprocess.Popen(["sleep", "60"])
    test.addCleanup(p.wait)
    test.addCleanup(p.kill)
    return p


if __name__ == "__main__":
    unittest.main()
