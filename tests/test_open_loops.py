"""The open-loops board (lib/board/, host/bin/loops, lib/chat/board_share.py; docs/architecture/open-loops.md).

- store: add / update / close, one global list, text at most 200 characters on one line, the live cap, owner items
  first then most recently updated, expiry from the last update per author (never, days, unknown settings)
- settings: the three registry entries and their defaults, "never" accepted for both TTLs, 0 turns the block off
- turn kinds from root's record: scheduled runs only close, read-only kinds and correspondent mail never write,
  unreadable records fail closed; RA_TASK_KIND is never read
- the chat adapter's share answer is the only seam: Telegram says yes for every owner chat, an unknown platform no
- the turn block: order, cap, size limit, nothing for an empty board, never fails a turn
- traces: one metadata-only action event per run, never the text, id or space
"""

import io
import json
import os
import pathlib
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import support

support.stub_boto3()
from board import context, store  # noqa: E402
from chat import board_share  # noqa: E402
from ra_common import turn, user_settings  # noqa: E402

T0 = 1_766_100_000  # 2025-12-18T23:20:00Z
DAY = 86400
TZ = "UTC"
KNOWN = store.Settings(8, user_settings.NEVER, 3, True)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.board = store.Board(self.dir / "state/open-loops.json")

    def test_add_update_close_one_global_list(self):
        a = self.board.add("wait until the migration is done before deploying", "owner", KNOWN, space="chat-1", now=T0)
        b = self.board.add("  PR #331\n waits for\treview  ", "agent", KNOWN, now=T0 + 60)
        self.assertEqual(b["text"], "PR #331 waits for review")
        self.assertEqual([i["id"] for i in self.board.items(KNOWN, T0 + 120)], [a["id"], b["id"]])
        self.assertRegex(a["id"], r"^[0-9a-f]{6}$")
        data = json.loads(self.board.path.read_text())
        self.assertEqual(set(data), {"v", "items"})  # not keyed by chat: the space is a label inside an item
        self.assertEqual(oct(self.board.path.stat().st_mode & 0o777), "0o600")
        updated = self.board.update(b["id"], KNOWN, text="PR #331 approved, waits for merge", now=T0 + 300)
        self.assertEqual((updated["author"], updated["updated"], updated["created"]), ("agent", T0 + 300, T0 + 60))
        touched = self.board.update(a["id"], KNOWN, now=T0 + 400)
        self.assertEqual((touched["author"], touched["text"], touched["space"]), ("owner", a["text"], "chat-1"))
        self.assertEqual(self.board.update(a["id"], KNOWN, clear_space=True, now=T0 + 401)["space"], None)
        self.board.close(b["id"], KNOWN, now=T0 + 500)
        self.assertEqual([i["id"] for i in self.board.items(KNOWN, T0 + 500)], [a["id"]])
        with self.assertRaises(store.Refused) as e:
            self.board.close(b["id"], KNOWN, now=T0 + 600)
        self.assertEqual(e.exception.reason, "not_found")

    def test_text_rules(self):
        self.assertEqual(self.board.add("x" * 200, "agent", KNOWN, now=T0)["text"], "x" * 200)
        for bad, reason in (("x" * 201, "text_too_long"), ("   \n\t ", "empty_text"), ("\u200b\u202e", "empty_text")):
            with self.subTest(reason=reason), self.assertRaises(store.Refused) as e:
                self.board.add(bad, "agent", KNOWN, now=T0)
            self.assertEqual(e.exception.reason, reason)
        self.assertEqual(self.board.add("a\u200bb\u202ec", "agent", KNOWN, now=T0)["text"], "abc")
        for space in ("has space", "", "x" * 65, "<b>"):
            with self.subTest(space=space), self.assertRaises(store.Refused):
                self.board.add("ok", "agent", KNOWN, space=space, now=T0)
        with self.assertRaises(store.Refused):
            self.board.add("ok", "someone", KNOWN, now=T0)
        self.assertEqual(len(self.board.read()), 2, "refusals wrote nothing")

    def test_live_cap(self):
        for n in range(store.MAX_LIVE):
            self.board.add(f"item {n}", "agent", KNOWN, now=T0)
        with self.assertRaises(store.Refused) as e:
            self.board.add("one more", "owner", KNOWN, now=T0)
        self.assertEqual(e.exception.reason, "board_full")
        self.board.close(self.board.read()[0]["id"], KNOWN, now=T0)
        self.board.add("one more", "owner", KNOWN, now=T0)

    def test_order_owner_first_then_most_recently_updated(self):
        old_owner = self.board.add("o1", "owner", KNOWN, now=T0)
        agent = self.board.add("a1", "agent", KNOWN, now=T0 + 10)
        system = self.board.add("s1", "system", KNOWN, now=T0 + 20)
        new_owner = self.board.add("o2", "owner", KNOWN, now=T0 + 5)
        self.board.update(agent["id"], KNOWN, now=T0 + 30)
        self.assertEqual([i["text"] for i in self.board.items(KNOWN, T0 + 40)], ["o2", "o1", "a1", "s1"])
        self.assertEqual({old_owner["id"], new_owner["id"], system["id"]} < {i["id"] for i in self.board.read()}, True)

    def test_expiry_from_the_last_update_per_author(self):
        owner = self.board.add("owner item", "owner", KNOWN, now=T0)
        agent = self.board.add("agent item", "agent", KNOWN, now=T0)
        system = self.board.add("system item", "system", KNOWN, now=T0)
        self.assertEqual(store.expires(owner, KNOWN), None)
        self.assertEqual(store.expires(agent, KNOWN), T0 + 3 * DAY)
        self.assertEqual(store.public(agent, KNOWN)["expires"], "2025-12-21T23:20:00Z")
        self.assertEqual(store.public(owner, KNOWN)["expires"], None)
        self.board.update(agent["id"], KNOWN, now=T0 + 2 * DAY)  # a touch restarts it
        later = T0 + 3 * DAY + 1
        self.assertEqual([i["id"] for i in self.board.items(KNOWN, later)], [owner["id"], agent["id"]])
        self.assertNotIn(system["id"], {i["id"] for i in self.board.items(KNOWN, later)})
        self.assertIn(system["id"], {i["id"] for i in self.board.read()}, "hidden on read, dropped at a write")
        self.board.add("new", "agent", KNOWN, now=later)
        self.assertNotIn(system["id"], {i["id"] for i in self.board.read()})
        # A settings change applies to every item at once; owner items can expire too.
        short = store.Settings(8, 1, user_settings.NEVER, True)
        self.assertEqual([i["text"] for i in self.board.items(short, T0 + 400 * DAY)], ["new", "agent item"])
        # Unknown settings (store unreadable): defaults, and nothing expires or is dropped.
        unknown = store.Settings()
        self.assertEqual(len(self.board.items(unknown, T0 + 900 * DAY)), 3)
        self.board.add("during an outage", "agent", unknown, now=T0 + 900 * DAY)
        self.assertEqual(len(self.board.read()), 4)

    def test_a_refused_write_leaves_the_file_alone(self):
        self.board.add("keep", "agent", KNOWN, now=T0)
        before = self.board.path.read_text()
        with self.assertRaises(store.Refused):
            self.board.update("abcdef", KNOWN, text="x", now=T0 + 1)
        self.assertEqual(self.board.path.read_text(), before)

    def test_unreadable_board(self):
        self.board.path.parent.mkdir(parents=True)
        for text in ("not json", "[]", '{"items": 3}'):
            self.board.path.write_text(text)
            with self.subTest(text=text), self.assertRaises(store.Unreadable):
                self.board.read()
        self.board.path.write_text(json.dumps({"v": 1, "items": [{"id": "zz"}, {
            "id": "a1b2c3", "text": "ok", "author": "agent", "space": None, "created": T0, "updated": T0}]}))
        self.assertEqual([i["id"] for i in self.board.read()], ["a1b2c3"], "malformed items are skipped")


class SettingsTest(unittest.TestCase):
    def test_registry_defaults_and_never(self):
        reg = user_settings.REGISTRY
        self.assertEqual((reg["board_items_per_turn"].default, reg["board_owner_ttl_days"].default,
                          reg["board_agent_ttl_days"].default), (8, "never", 3))
        self.assertEqual(store.Settings(), store.Settings(8, "never", 3, False))
        for key in ("board_owner_ttl_days", "board_agent_ttl_days"):
            with self.subTest(key=key):
                self.assertEqual(user_settings.parse(key, "never"), "never")
                self.assertEqual(user_settings.parse(key, " Never "), "never")
                self.assertEqual(user_settings.parse(key, "7"), 7)
                self.assertEqual(user_settings.validate(key, "never"), "never")
                for bad in ("0", "366", "1.5", "forever", ""):
                    with self.assertRaises(ValueError):
                        user_settings.parse(key, bad)
                self.assertEqual(user_settings.limit_text(key, "never"), "never (kept until closed)")
                self.assertTrue(user_settings.limit_text(key, 3).startswith("3 days"))
        self.assertEqual(user_settings.parse("board_items_per_turn", "0"), 0)
        for bad in ("-1", "51", "never"):
            with self.assertRaises(ValueError):
                user_settings.parse("board_items_per_turn", bad)
        # Quotas without a never text still refuse it.
        with self.assertRaises(ValueError):
            user_settings.parse("raw_log_retention_days", "never")

    def test_one_read_of_the_owner_settings(self):
        class FakeStore(user_settings.Store):
            reads = 0

            def read(self, key=user_settings.STATE_KEY):
                FakeStore.reads += 1
                return {"values": {"board_agent_ttl_days": "never", "board_items_per_turn": 2}}, "e1"

        cfg = store.settings(lambda: FakeStore(None, "b", {}))
        self.assertEqual(cfg, store.Settings(2, "never", "never", True))
        self.assertEqual(FakeStore.reads, 1)

        def down():
            raise OSError("store down")

        self.assertEqual(store.settings(down), store.Settings())


class PolicyTest(unittest.TestCase):
    def test_turn_kinds(self):
        for kind in (None, "mail"):
            for verb in store.WRITES:
                self.assertIsNone(store.policy(verb, kind), (verb, kind))
        for kind in ("task", "followup"):
            self.assertIsNone(store.policy("close", kind))
            for verb in ("add", "update"):
                self.assertEqual(store.policy(verb, kind).reason, "turn_kind", (verb, kind))
        for kind in (*turn.READ_ONLY, "peer_mail", "unknown"):
            for verb in store.WRITES:
                self.assertEqual(store.policy(verb, kind).reason, "read_only", (verb, kind))
        for verb in store.WRITES:
            self.assertEqual(store.policy(verb, "outside").reason, "not_owner_turn", verb)
        for kind in (*turn.KINDS, None, "unknown", "outside"):
            self.assertIsNone(store.policy("list", kind))
        self.assertEqual(set(turn.KINDS) - {"mail", *turn.QUIET_KINDS}, set(store.CLOSE_ONLY) | (set(store.NO_WRITE) - {"unknown", "outside"}),
                         "every recorded kind has a rule")


class InBridgeTurnTest(unittest.TestCase):
    """turn_record.in_bridge_turn: under one of the chat bridge's provider_chat turns, from /proc; else False."""

    def test_only_processes_under_a_bridge_turn(self):
        from tracing import turn_record
        tree = {300: [(300, 3), (100, 1), (50, 5)], 400: [(400, 4), (60, 6)], 100: [(100, 1), (50, 5)]}
        with mock.patch.object(turn, "bridge_turns", return_value=[(100, 1)]) as turns, \
                mock.patch.object(turn, "ancestry", side_effect=lambda pid, proc=None: tree[pid]):
            self.assertTrue(turn_record.in_bridge_turn(300, bridge_pid=50), "a tool run by a chat turn")
            self.assertTrue(turn_record.in_bridge_turn(100, bridge_pid=50), "the turn itself")
            self.assertFalse(turn_record.in_bridge_turn(400, bridge_pid=50), "a dev job or another session")
            turns.assert_called_with(50, None)
        with mock.patch.object(turn, "bridge_turns", return_value=[]):
            self.assertFalse(turn_record.in_bridge_turn(300, bridge_pid=0), "no bridge running")
        with mock.patch.object(turn_record, "SYSTEMCTL", "/nonexistent/systemctl"):
            self.assertFalse(turn_record.in_bridge_turn(300), "can't tell: refused")

    def test_a_fake_systemctl_on_path_changes_nothing(self):
        from tracing import turn_record
        bins = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, main_pid in (("evil/systemctl", 999), ("real/systemctl", 50)):
            script = bins / name
            script.parent.mkdir()
            script.write_text(f"#!/bin/sh\necho {main_pid}\n")
            script.chmod(0o755)
        mains = []

        def turns(main, proc=None):
            mains.append(main)
            return [(100, 1)] if main == 999 else []  # only the fake bridge PID would make this a chat turn

        with mock.patch.object(turn_record, "SYSTEMCTL", str(bins / "real/systemctl")), \
                mock.patch.dict(os.environ, {"PATH": f"{bins / 'evil'}:{os.environ.get('PATH', '')}"}), \
                mock.patch.object(turn, "bridge_turns", side_effect=turns), \
                mock.patch.object(turn, "ancestry", return_value=[(300, 3), (100, 1)]):
            self.assertFalse(turn_record.in_bridge_turn(300), "PATH's systemctl is never asked")
        self.assertEqual(mains, [50])
        self.assertEqual(turn_record.SYSTEMCTL, "/usr/bin/systemctl")


class ToolTest(unittest.TestCase):
    def setUp(self):
        self.tool = support.load_tool("loops")
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.board = store.Board(self.dir / "open-loops.json")
        self.enterContext(mock.patch.object(self.tool.host_config, "env_file_defaults"))
        self.actions = self.enterContext(mock.patch.object(self.tool.tracing, "write_action"))
        self.kind = None
        self.enterContext(mock.patch.object(self.tool.turn_record, "current", side_effect=lambda: self.kind))
        self.enterContext(mock.patch.object(self.tool.turn_record, "sandboxed", return_value=False))
        self.in_bridge = True  # an owner chat turn: under one of the chat bridge's turns
        self.enterContext(mock.patch.object(self.tool.turn_record, "in_bridge_turn", side_effect=lambda: self.in_bridge))

    def run_tool(self, *argv, now=T0):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.tool.main(list(argv), board=self.board, cfg=KNOWN, now=now)
        return code, json.loads(buf.getvalue())

    def test_list_add_update_close(self):
        code, out = self.run_tool("add", "wait until the migration is done", "--by", "owner", "--space", "c1")
        self.assertEqual((code, out["ok"], out["item"]["author"], out["item"]["space"]), (0, True, "owner", "c1"))
        item_id = out["item"]["id"]
        self.assertEqual(self.run_tool("add", "check CI")[1]["item"]["author"], "agent")
        code, out = self.run_tool("list")
        self.assertEqual((code, out["total"], [i["author"] for i in out["items"]]), (0, 2, ["owner", "agent"]))
        self.assertEqual(set(out["items"][0]), {"id", "text", "author", "space", "created", "updated", "expires"})
        code, out = self.run_tool("update", item_id, "--text", "migration done, deploy is next")
        self.assertEqual((code, out["item"]["author"]), (0, "agent"))
        self.assertEqual(self.run_tool("update", item_id, "--by", "owner")[0], 2, "--by needs --text")
        self.assertEqual(self.run_tool("close", item_id)[0], 0)
        self.assertEqual(self.run_tool("list")[1]["total"], 1)
        code, out = self.run_tool("close", item_id)
        self.assertEqual((code, out["ok"]), (3, False))
        self.assertEqual(self.run_tool("add", "x", "--by", "system")[0], 2, "the command never writes system items")

    def test_turn_kind_refusals_are_explicit_and_change_nothing(self):
        item_id = self.run_tool("add", "keep")[1]["item"]["id"]
        before = self.board.path.read_text()
        for kind, verbs in (("task", ("add", "update")), ("followup", ("add", "update")),
                            ("jobfail", store.WRITES), ("checkin", store.WRITES), ("peer_mail", store.WRITES),
                            ("unknown", store.WRITES)):
            self.kind = kind
            for verb in verbs:
                with self.subTest(kind=kind, verb=verb):
                    argv = {"add": ("add", "new"), "update": ("update", item_id), "close": ("close", item_id)}[verb]
                    code, out = self.run_tool(*argv)
                    self.assertEqual((code, out["ok"]), (3, False))
                    self.assertTrue(out["error"].startswith("Not changed:"), out["error"])
                    self.assertEqual(self.board.path.read_text(), before)
            self.assertEqual(self.run_tool("list")[0], 0, "reading is never refused")
        self.kind = "task"
        self.assertEqual(self.run_tool("close", item_id)[0], 0, "a scheduled run may close")

    def test_dev_jobs_and_other_sessions_may_not_write(self):
        item_id = self.run_tool("add", "from an owner chat turn")[1]["item"]["id"]
        before = self.board.path.read_text()
        self.in_bridge = False  # no turn record and not under a chat bridge turn: a dev or review job, another session
        for argv in (("add", "from a dev job"), ("update", item_id, "--text", "x"), ("close", item_id)):
            with self.subTest(argv=argv):
                code, out = self.run_tool(*argv)
                self.assertEqual((code, out["ok"]), (3, False))
                self.assertIn("isn't an owner chat turn", out["error"])
                self.assertEqual(self.board.path.read_text(), before)
        self.assertEqual(self.actions.call_args.args[:4], ("loops", "loops.close", "refused", "not_owner_turn"))
        self.assertEqual(self.actions.call_args.kwargs, {"turn_kind": "outside"})
        self.assertEqual(self.run_tool("list")[0], 0, "reading is never refused")
        self.in_bridge = True
        self.assertEqual(self.run_tool("add", "owner chat turn again")[0], 0)
        # A recorded kind decides by itself: the owner's own email turn isn't a chat turn but may write.
        self.in_bridge, self.kind = False, "mail"
        self.assertEqual(self.run_tool("add", "from the owner's email")[0], 0)

    def test_sandboxed_run_is_told_to_rerun_plainly(self):
        self.kind = "unknown"
        with mock.patch.object(self.tool.turn_record, "sandboxed", return_value=True):
            code, out = self.run_tool("add", "x")
        self.assertEqual(code, 3)
        self.assertIn("one plain command", out["error"])

    def test_the_environment_is_not_the_turn_kind(self):
        # Root's record says this is a check-in; an agent-set RA_TASK_KIND can't make it an owner turn.
        self.kind = "checkin"
        with mock.patch.dict(os.environ, {"RA_TASK_KIND": "chat"}):
            self.assertEqual(self.run_tool("add", "x")[0], 3)
        # And a forged read-only RA_TASK_KIND doesn't matter either way: root's record decides.
        self.kind = None
        with mock.patch.dict(os.environ, {"RA_TASK_KIND": "jobfail"}):
            self.assertEqual(self.run_tool("add", "x")[0], 0)
        for path in ("host/bin/loops", "host/lib/board/store.py"):
            self.assertNotIn("os.environ", (support.ROOT / path).read_text(), path)

    def test_one_metadata_only_event_per_run(self):
        secret = "Kyoto hotel plan"
        self.run_tool("add", secret, "--space", "trip-space")
        self.kind = "checkin"
        self.run_tool("add", secret)
        self.kind = None
        self.run_tool("bogus")
        events = [c.args + (c.kwargs,) for c in self.actions.call_args_list]
        self.assertEqual([e[:4] for e in events], [("loops", "loops.add", "ok", None),
                                                   ("loops", "loops.add", "refused", "read_only"),
                                                   ("loops", "loops.command", "refused", "bad_args")])
        self.assertEqual(events[0][4], {"turn_kind": "owner", "author": "agent", "chars": len(secret)})
        self.assertEqual(events[1][4], {"turn_kind": "checkin"})
        dumped = json.dumps(events)
        for leak in (secret, "trip-space", self.board.read()[0]["id"]):
            self.assertNotIn(leak, dumped)

    def test_broken_board_fails(self):
        self.board.path.write_text("not json")
        code, out = self.run_tool("list")
        self.assertEqual((code, out["ok"]), (1, False))
        self.assertEqual(self.actions.call_args.args[:4], ("loops", "loops.list", "error", "unreadable"))


class ShareTest(unittest.TestCase):
    def test_the_adapter_answers(self):
        for chat in ("123456", "-1001234567890", 42, -100):
            self.assertTrue(board_share.shares("telegram", chat), chat)
            self.assertTrue(board_share.shares(None, chat), "no platform: Telegram (chat.DEFAULT_PLATFORM)")
        self.assertFalse(board_share.shares("telegram", "room/general"))
        self.assertFalse(board_share.shares("slack", "C0123"), "no adapter yet: shares nothing")
        with mock.patch.dict(board_share.ADAPTERS, {"rooms": lambda key: key != "dm/other"}):
            self.assertTrue(board_share.shares("rooms", "room/general"))
            self.assertFalse(board_share.shares("rooms", "dm/other"))
        with mock.patch.dict(board_share.ADAPTERS, {"rooms": mock.Mock(side_effect=RuntimeError)}):
            self.assertFalse(board_share.shares("rooms", "x"))

    def test_the_board_knows_no_platform(self):
        for path in (support.ROOT / "host/lib/board").glob("*.py"):
            text = path.read_text().lower()
            for word in ("telegram", "chat_kind", "is_group", "is_private", "slack"):
                self.assertNotIn(word, text, f"{path.name}: {word}")


class ContextTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.board = store.Board(self.dir / "open-loops.json")
        self.traces = self.dir / "traces"
        self.enterContext(mock.patch.dict(os.environ, {"RA_TRACES": str(self.traces)}))

    def events(self):
        return [json.loads(x) for f in (self.traces / "turns").glob("*.jsonl") for x in f.read_text().splitlines()]

    def turn(self, shares=True, cfg=KNOWN, now=T0 + 600):
        return context.for_turn("hello", shares, TZ, now=now, board=self.board, cfg=cfg)

    def test_block_order_and_cap(self):
        for n in range(10):
            self.board.add(f"agent {n}", "system" if n in (0, 8) else "agent", KNOWN, now=T0 + n)
        self.board.add("wait for the migration", "owner", KNOWN, space="c1", now=T0 - DAY)
        text = self.turn()
        lines = text.splitlines()
        self.assertEqual(lines[0], "[Open loops, shared by the owner's chats (owner items first, 8 of 11; `loops list` "
                                   "for all):")
        self.assertRegex(lines[1], r"^- [0-9a-f]{6} · owner · 12/17 23:20 · \[c1\] wait for the migration$")
        self.assertRegex(lines[2], r"^- [0-9a-f]{6} · agent · 23:20 · agent 9$")
        self.assertTrue(lines[8].endswith("agent 3]"))
        self.assertEqual(lines[9], "hello")
        self.assertEqual([(e["action"], e["outcome"], e["meta"]) for e in self.events()],
                         [("board.context", "ok", {"shown": 8, "total": 11, "system": 1, "agent": 6,
                                                   "owner": 1, "chars": len(text) - len("\nhello")})])
        self.assertNotIn("wait for the migration", json.dumps(self.events()))

    def test_block_size_is_bounded(self):
        for n in range(store.MAX_LIVE):
            self.board.add(chr(0x4E00 + n) * store.TEXT_MAX, "agent", KNOWN, space="s" * 64, now=T0)
        for per_turn in (1, 8, 50):
            cfg = store.Settings(per_turn, user_settings.NEVER, 3, True)
            block = self.turn(cfg=cfg).removesuffix("\nhello")
            with self.subTest(per_turn=per_turn):
                self.assertEqual(block.count("\n- "), per_turn)
                self.assertLessEqual(len(block), context.block_limit(per_turn))
        self.assertLess(context.block_limit(8), 2600, "the default block stays short")

    def test_nothing_to_add(self):
        self.assertEqual(self.turn(), "hello", "no board file")
        with mock.patch.object(store, "settings", side_effect=AssertionError("no settings read for an empty board")):
            self.assertEqual(context.for_turn("hello", True, TZ, board=self.board), "hello")
        self.board.add("x", "agent", KNOWN, now=T0)
        self.assertEqual(self.turn(shares=False), "hello", "this chat doesn't share the board")
        self.assertEqual(self.turn(cfg=store.Settings(0, "never", 3, True)), "hello", "0 turns it off")
        self.assertEqual(self.turn(now=T0 + 4 * DAY), "hello", "only expired items")
        self.assertEqual(self.events(), [])

    def test_a_broken_board_never_fails_the_turn(self):
        self.board.path.write_text("not json")
        self.assertEqual(self.turn(), "hello")
        self.assertEqual([(e["action"], e["outcome"], e["reason"]) for e in self.events()],
                         [("board.context", "error", "Unreadable")])

    def test_turn_core_asks_the_adapter(self):
        source = (support.ROOT / "host/lib/chat/turn_core.py").read_text()
        self.assertIn("board_context.for_turn(prompt, board_share.shares(channel_platform(channel), key)", source)


if __name__ == "__main__":
    unittest.main()
