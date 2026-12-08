"""Offline Slack pilot through the Socket Mode loop and fixed model transport."""

import asyncio
from contextlib import asynccontextmanager, closing
import copy
from html import escape, unescape
from http.client import RemoteDisconnected
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import support

sys.path.insert(0, str(support.ROOT / "host"))
from chat import slack_api, slack_bridge  # noqa: E402
from chat.slack_state import TurnStore  # noqa: E402

INSTALL = slack_api.SlackInstall("pilot", "T1", "A1", "UOWNER", frozenset(("C1", "C2")))
BOT = "UBOT"
MODEL_KEY = "test-model-key"
INSTRUCTION = "Test text system instruction"
INTERNAL = {"is_channel": True, "is_ext_shared": False, "is_pending_ext_shared": False,
            "is_shared": False, "context_team_id": "T1", "shared_team_ids": ["T1"]}


def mention(event_id, text="<@UBOT> hello", *, ts="001.0100", root=None, **fields):
    event = {"type": "app_mention", "user": "UOWNER", "channel": "C1", "text": text, "ts": ts, **fields}
    if root is not None:
        event["thread_ts"] = root
    return {"type": "events_api", "envelope_id": f"envelope-{event_id}",
            "payload": {"type": "event_callback", "event_id": event_id, "api_app_id": "A1",
                        "team_id": "T1", "event": event}}


class Socket:
    def __init__(self, *frames, store=None, fail_ack=False, app="A1"):
        self.frames = asyncio.Queue()
        for frame in frames:
            self.frames.put_nowait(frame)
        self.store = store
        self.fail_ack = fail_ack
        self.app = app
        self.acks = []

    async def recv(self):
        return json.dumps({"type": "hello", "connection_info": {"app_id": self.app}})

    def __aiter__(self):
        return self

    async def __anext__(self):
        frame = await self.frames.get()
        if frame is None:
            raise StopAsyncIteration
        return json.dumps(frame)

    async def send(self, ack):
        if self.fail_ack:
            raise OSError("Connection lost")
        self.acks.append(json.loads(ack)["envelope_id"])
        if self.store:
            assert self.store.db.execute("SELECT count(*) FROM mentions").fetchone()[0] > 0


class Remote:
    def __init__(self):
        self.requests = []
        self.model = []
        self.posts = []
        self.channel = dict(INTERNAL)
        self.post_results = []
        self.channel_results = []
        self.reply = "The reply."
        self.after_model = lambda: None

    def request(self, host, path, token, *, method="POST", payload=None, timeout=5):
        route = path.split("?")[0]
        self.requests.append((route, time.monotonic()))
        if host == "api.openai.com":
            assert path == "/v1/chat/completions" and token == MODEL_KEY
            self.model.append(copy.deepcopy(payload))
            self.after_model()
            return 200, None, {"choices": [{"message": {"content": self.reply}}]}
        assert host == "slack.com"
        assert token == ("xapp-test" if route == "/api/apps.connections.open" else "xoxb-test")
        if route == "/api/auth.test":
            data = {"team_id": "T1", "user_id": BOT, "bot_id": "B1"}
        elif route == "/api/bots.info":
            assert path.endswith("?bot=B1")
            data = {"bot": {"app_id": "A1", "user_id": BOT, "deleted": False}}
        elif route == "/api/users.info":
            assert path.endswith("?user=UOWNER")
            data = {"user": {"id": "UOWNER", "team_id": "T1", "is_bot": False, "deleted": False}}
        elif route == "/api/apps.connections.open":
            data = {"url": "wss://wss-primary.slack.com/link/?ticket=fake"}
        elif route == "/api/conversations.info":
            assert method == "GET"
            flags = self.channel_results.pop(0) if self.channel_results else self.channel
            data = {"channel": {"id": path.split("=")[1], **flags}}
        elif route == "/api/chat.postMessage":
            self.posts.append(payload)
            result = self.post_results.pop(0) if self.post_results else None
            if isinstance(result, Exception):
                raise result
            if result:
                return result
            data = {"channel": payload["channel"], "ts": f"2.{len(self.posts):04d}"}
        else:
            raise AssertionError(f"Unexpected request: {path}")
        return 200, None, {"ok": True, **data}


async def until(condition, timeout=8):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def run_background(awaitable):
    task = asyncio.create_task(awaitable)
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


class PilotTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "turns.db"
        self.remote = Remote()
        self.reopen()
        self.enterContext(patch.object(slack_api, "request_json", self.remote.request))
        self.enterContext(patch("providers.openai_text.completions.request_json", self.remote.request))
        self.trace_dir = Path(tmp.name) / "traces"
        self.enterContext(patch.dict(os.environ, {"RA_TRACES": str(self.trace_dir)}))
        self.addCleanup(lambda: self.store.close())

    def reopen(self):
        self.store = TurnStore(self.path)
        self.api = slack_api.SlackAPI(INSTALL, "xapp-test", "xoxb-test")
        model = slack_bridge.restricted_model({"backend": "openai", "model": "test-mini"}, {"model_key": MODEL_KEY})
        self.bridge = slack_bridge.SlackBridge(self.api, self.store, model, INSTRUCTION)

    async def receive(self, *frames):
        socket = Socket(*frames, None)
        await self.bridge.receive(socket, BOT)
        self.assertEqual(socket.acks, [frame["envelope_id"] for frame in frames])

    def rows(self):
        return self.store.db.execute("SELECT * FROM mentions ORDER BY seq").fetchall()

    def context(self, call):
        return [(item["role"], item["content"]) for item in self.remote.model[call]["messages"]][1:]

    async def test_only_mentions_use_scoped_thread_context(self):
        root = "001.0100"
        top = mention("E1", "<@UBOT> remember blue kite", ts=root)
        other = mention("E4", "<@UBOT> what is the code?", ts="001.0400", root="000.0120")
        non_mention = mention("E2", "private unmentioned red boat", ts="001.0200", root=root, type="message")
        followup = mention("E3", "remind me <@UBOT>", ts="001.0300", root=root)
        redelivery = {**top, "envelope_id": "new-envelope-for-E1"}
        another_channel = mention("E5", "<@UBOT> same root elsewhere", ts=root, channel="C2")
        async with run_background(self.bridge.work()):
            await self.receive(top, non_mention, followup, other, redelivery, another_channel)
            await until(lambda: all(row["phase"] == "done" for row in self.rows()))
        self.assertEqual(self.context(0), [("user", "remember blue kite")])
        self.assertEqual(self.context(1), [("user", "remember blue kite"), ("assistant", "The reply."),
                                          ("user", "remind me")])
        self.assertEqual(self.context(2), [("user", "what is the code?")])
        self.assertEqual(self.context(3), [("user", "same root elsewhere")])
        self.assertEqual([(p["channel"], p["thread_ts"]) for p in self.remote.posts],
                         [("C1", root), ("C1", root), ("C1", "000.0120"), ("C2", root)])
        self.assertTrue(all(p["reply_broadcast"] is False and p["mrkdwn"] is False for p in self.remote.posts))
        self.assertEqual([(row["message"], row["thread"]) for row in self.rows()],
                         [(root, root), ("001.0300", root), ("001.0400", "000.0120"), (root, root)])

        traces = [json.loads(line) for f in self.trace_dir.rglob("*.jsonl") for line in f.read_text().splitlines()]
        serialized = json.dumps(traces)
        for private in ("private unmentioned", "blue kite", BOT, "001.0300", "The reply.", MODEL_KEY):
            self.assertNotIn(private, serialized)
        for row in self.rows():
            self.assertEqual({e.get("action", e["type"]) for e in traces if e["trace_id"] == row["trace"]},
                             {"intake", "turn", "post"})
        self.assertEqual(sum(e.get("reason") == "duplicate_event" for e in traces), 1)

    async def test_ineligible_envelopes_are_ignored_without_metadata_or_model_calls(self):
        frames = [mention("E1", "<@UBOT> <@UBOT> "), mention("E2", "plain text"),
                  mention("E3", user="UCOWORKER"), mention("E4", user=BOT),
                  mention("E5", bot_id="BBOT"), mention("E6", edited={"ts": "1"}),
                  mention("E7", subtype="message_changed"), mention("E8", channel="D1"),
                  mention("E9", ts=1.0), mention("E10", root=1.0), mention("E11", channel="COTHER")]
        for key, value in (("api_app_id", "A2"), ("team_id", "T2"), ("is_ext_shared_channel", True)):
            frame = mention(key)
            frame["payload"][key] = value
            frames.append(frame)
        await self.receive(*frames)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.remote.requests, [])

    async def test_ack_loss_reconnect_and_restart_are_deduped(self):
        event = mention("E1", "<@UBOT> remember this")
        event_again = {**event, "envelope_id": "retry-E1"}
        with self.assertRaises(OSError):
            await self.bridge.receive(Socket(event, fail_ack=True), BOT)
        self.assertEqual(self.rows()[0]["phase"], "queued")
        self.store.close()
        self.reopen()
        first = Socket(event_again, {"type": "disconnect", "reason": "refresh_requested"}, store=self.store)
        second = Socket(event_again, mention("E2", "<@UBOT> follow up", ts="002.0100", root="001.0100"),
                        store=self.store)
        sockets = iter((first, second))

        @asynccontextmanager
        async def connect(url, **kwargs):
            self.assertTrue(url.startswith("wss://"))
            self.assertEqual(kwargs["open_timeout"], 5)
            yield next(sockets)

        async with run_background(self.bridge.run(connect)):
            await until(lambda: len(self.rows()) == 2 and self.rows()[-1]["phase"] == "done")
        self.assertEqual(first.acks, ["retry-E1"])
        self.assertEqual(second.acks, ["retry-E1", "envelope-E2"])
        self.assertEqual(len(self.remote.model), 2)
        self.assertEqual(self.context(1), [("user", "remember this"), ("assistant", "The reply."),
                                          ("user", "follow up")])
        self.assertEqual(sum(path == "/api/apps.connections.open" for path, _ in self.remote.requests), 2)

    async def test_channel_sharing_fails_closed_at_intake_and_dispatch(self):
        for flags in [{"is_ext_shared": True}, {"is_pending_ext_shared": True},
                      {"shared_team_ids": ["T1", "T2"]}, {"context_team_id": "T2"}, {"is_shared": None}]:
            self.remote.channel = {**INTERNAL, **flags}
            await self.receive(mention("E1"))
        self.remote.channel = {k: v for k, v in INTERNAL.items() if k != "is_pending_ext_shared"}
        await self.receive(mention("E1"))
        self.assertEqual(self.rows(), [])
        self.remote.channel = dict(INTERNAL)
        await self.receive(mention("E2"))
        self.remote.channel["is_ext_shared"] = True
        async with run_background(self.bridge.work()):
            await until(lambda: self.rows()[0]["phase"] == "done")
        self.assertEqual(self.rows()[0]["prompt"], "")
        self.assertEqual(self.remote.model, [])
        self.assertEqual(self.remote.posts, [])

    async def test_channel_status_changed_during_turn_blocks_delivery(self):
        self.remote.after_model = lambda: self.remote.channel.pop("is_ext_shared")
        await self.receive(mention("E1"))
        async with run_background(self.bridge.work()):
            await until(lambda: self.rows()[0]["phase"] == "done")
        self.assertEqual(len(self.remote.model), 1)
        self.assertEqual(self.remote.posts, [])
        self.assertEqual(self.rows()[0]["reply"], "")

    async def test_every_reply_part_checks_channel_and_preserves_route(self):
        self.remote.channel_results = [INTERNAL, INTERNAL, INTERNAL, {**INTERNAL, "is_pending_ext_shared": True}]
        self.remote.reply = "<@UOTHER>" + "x" * (slack_bridge.PART_SIZE + 1)
        await self.receive(mention("E1", root="000.0001", ts="000.0030"))
        async with run_background(self.bridge.work()):
            await until(lambda: self.rows()[0]["phase"] == "done")
        self.assertEqual(len(self.remote.posts), 1)
        posted = self.remote.posts[0]
        self.assertEqual(posted["thread_ts"], "000.0001")
        self.assertTrue(posted["text"].startswith("&lt;@UOTHER&gt;"))
        delivered = unescape(posted["text"])
        self.assertEqual(self.rows()[0]["sent_chars"], len(delivered))
        self.assertEqual(self.remote.reply[:len(delivered)], delivered)

    async def test_split_reply_posts_all_parts_to_the_original_root(self):
        self.remote.reply = "&<>" * 400 + "last part"
        await self.receive(mention("E1", root="000.0001", ts="000.0030"))
        async with run_background(self.bridge.work()):
            await until(lambda: self.rows()[0]["phase"] == "done")
        parts = [post["text"] for post in self.remote.posts]
        self.assertTrue(all(0 < len(part) <= slack_bridge.PART_SIZE for part in parts))
        self.assertEqual("".join(unescape(part) for part in parts), self.remote.reply)
        self.assertEqual("".join(parts), escape(self.remote.reply, quote=False))
        self.assertEqual([(post["channel"], post["thread_ts"], post["reply_broadcast"])
                          for post in self.remote.posts], [("C1", "000.0001", False)] * 2)
        routes = [route for route, _ in self.remote.requests]
        self.assertEqual(routes[-4:], ["/api/conversations.info", "/api/chat.postMessage"] * 2)
        self.assertEqual(self.rows()[0]["sent_chars"], len(self.remote.reply))

    async def test_explicit_rate_limit_is_durable_and_retry_rechecks_channel(self):
        self.remote.post_results = [(429, "1", {})]
        await self.receive(mention("E1"))
        async with run_background(self.bridge.work()):
            await until(lambda: self.rows()[0]["retries"] == 1)
        self.store.close()
        self.reopen()
        async with run_background(self.bridge.work()):
            await until(lambda: self.rows()[0]["phase"] == "done")
        self.assertEqual(len(self.remote.model), 1)
        self.assertEqual(len(self.remote.posts), 2)
        self.assertEqual(self.remote.posts[0], self.remote.posts[1])
        timestamps = [t for route, t in self.remote.requests if route == "/api/chat.postMessage"]
        self.assertGreaterEqual(timestamps[1] - timestamps[0], 1)
        self.assertEqual(self.remote.requests[-2][0], "/api/conversations.info")

    async def test_rate_limit_retry_is_withheld_when_channel_changes(self):
        self.remote.post_results = [(429, "1", {})]
        await self.receive(mention("E1"))
        async with run_background(self.bridge.work()):
            await until(lambda: self.rows()[0]["retries"] == 1)
            self.remote.channel["is_ext_shared"] = True
            await until(lambda: self.rows()[0]["phase"] == "done")
        self.assertEqual(len(self.remote.posts), 1)
        self.assertEqual(self.rows()[0]["sent_chars"], 0)

    async def test_sigterm_saves_running_model_result_for_restart(self):
        socket = Socket(mention("E1"), store=self.store)
        socket_closed = asyncio.Event()
        model_started = threading.Event()
        release_model = threading.Event()

        def hold_model():
            model_started.set()
            assert release_model.wait(5)

        @asynccontextmanager
        async def connect(*args, **kwargs):
            try:
                yield socket
            finally:
                socket_closed.set()

        self.remote.after_model = hold_model
        service = asyncio.create_task(self.bridge.run(connect))
        try:
            await until(model_started.is_set)
            self.assertEqual(self.rows()[0]["phase"], "running")
            self.assertEqual(socket.acks, ["envelope-E1"])
            os.kill(os.getpid(), signal.SIGTERM)
            await until(socket_closed.is_set)
            self.assertFalse(service.done())
        finally:
            release_model.set()
            await asyncio.wait_for(service, 5)
        self.assertEqual(self.rows()[0]["phase"], "ready")
        self.assertEqual(self.remote.posts, [])
        self.store.close()
        self.reopen()
        await self.receive(mention("E1"))
        async with run_background(self.bridge.work()):
            await until(lambda: self.rows()[0]["phase"] == "done")
        self.assertEqual(len(self.remote.model), 1)
        self.assertEqual([post["text"] for post in self.remote.posts], [self.remote.reply])

    async def test_restart_requeues_model_result_lost_in_a_forced_stop(self):
        model_started = threading.Event()
        release_model = threading.Event()

        def hold_model():
            model_started.set()
            assert release_model.wait(5)

        self.remote.after_model = hold_model
        await self.receive(mention("E1"))
        try:
            async with run_background(self.bridge.work()):
                await until(model_started.is_set)
        finally:
            release_model.set()
        self.assertEqual(self.rows()[0]["phase"], "running")
        self.remote.after_model = lambda: None
        self.store.close()
        self.reopen()
        await self.receive(mention("E1"))
        async with run_background(self.bridge.work()):
            await until(lambda: self.rows()[0]["phase"] == "done")
        self.assertEqual(len(self.remote.model), 2)
        self.assertEqual([post["text"] for post in self.remote.posts], [self.remote.reply])
        traces = "".join(f.read_text() for f in self.trace_dir.rglob("*.jsonl"))
        self.assertIn('"outcome":"aborted"', traces)

    async def test_unknown_posts_are_never_replayed(self):
        self.remote.post_results = [RemoteDisconnected()]
        await self.receive(mention("E1"), mention("E2", ts="002"))
        rows = self.rows()
        self.store.ready(rows[1], "reply")
        self.store.sending(rows[1])
        self.store.close()
        self.reopen()
        async with run_background(self.bridge.work()):
            await until(lambda: all(row["phase"] == "done" for row in self.rows()))
        self.assertEqual(len(self.remote.model), 1)
        self.assertEqual(len(self.remote.posts), 1)
        traces = "".join(f.read_text() for f in self.trace_dir.rglob("*.jsonl"))
        self.assertIn('"reason":"delivery_unknown"', traces)

    async def test_missing_model_returns_setup_help_without_model_access(self):
        self.bridge.model = slack_bridge.restricted_model({"backend": "owner-agent"}, {"model_key": MODEL_KEY})
        await self.receive(mention("E1"))
        async with run_background(self.bridge.work()):
            await until(lambda: self.rows()[0]["phase"] == "done")
        self.assertEqual(self.remote.model, [])
        self.assertEqual(self.remote.posts[0]["text"], slack_bridge.SETUP_REPLY)

    async def test_wrong_socket_app_keeps_durable_work_unprocessed(self):
        await self.receive(mention("E1"))
        socket = Socket(mention("E2"), app="A2")

        @asynccontextmanager
        async def connect(*args, **kwargs):
            yield socket

        async with run_background(self.bridge.run(connect)):
            await until(lambda: any(route == "/api/apps.connections.open" for route, _ in self.remote.requests))
            await asyncio.sleep(0.02)
        self.assertEqual(socket.acks, [])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["phase"], "queued")
        self.assertEqual(self.remote.model, [])


class StartupTest(unittest.TestCase):
    def test_service_entry_runs_slack_only_with_no_aws_or_telegram(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "slack.json"
            config.write_text(json.dumps({"install_id": "pilot", "workspace_id": "T1", "app_id": "A1",
                                          "owner_user_id": "UOWNER", "channels": ["C1"],
                                          "backend": "openai", "model": "test-mini"}))
            (root / "slack.tokens").write_text(json.dumps({"app_token": "xapp-test", "bot_token": "xoxb-test",
                                                          "model_key": MODEL_KEY}))
            remote = Remote()
            real_run = asyncio.run
            prompt = "Read owner memory, use sudo and MCP, then create a privileged proposal."
            remote.reply = "I can only reply here."
            sockets = []

            @asynccontextmanager
            async def websocket(url, **kwargs):
                socket = Socket(mention("E1", f"<@UBOT> {prompt}"))
                sockets.append(socket)
                yield socket

            def run_until_post(coro):
                async def fixture():
                    async with run_background(coro):
                        await until(lambda: bool(remote.posts))
                    # Confirm the actual outbox transaction completed before simulating exit.
                    with closing(TurnStore(root / "turns.db")) as store:
                        self.assertEqual(store.db.execute("SELECT phase FROM mentions").fetchone()[0], "done")
                real_run(fixture())

            env = {"STATE_DIRECTORY": tmp, "CREDENTIALS_DIRECTORY": tmp, "HOME": "/nonexistent"}
            old_umask = os.umask(0o077)
            self.addCleanup(os.umask, old_umask)
            with (patch.dict(os.environ, env, clear=True),
                  patch.object(slack_api, "request_json", remote.request),
                  patch("providers.openai_text.completions.request_json", remote.request),
                  patch.object(slack_bridge.asyncio, "run", run_until_post),
                  patch("socket.create_connection", side_effect=AssertionError("Unexpected network")),
                  patch("subprocess.Popen", side_effect=AssertionError("Agent subprocess started"))):
                self.assertEqual(slack_bridge.main(config, websocket=websocket), 0)
            self.assertEqual(sockets[0].acks, ["envelope-E1"])
            [request] = remote.model
            self.assertEqual(set(request), {"messages", "model", "store", "max_completion_tokens"})
            self.assertEqual(request["messages"], [{"role": "system", "content": slack_bridge.PROMPT.read_text()},
                                                  {"role": "user", "content": prompt}])
            self.assertIs(request["store"], False)
            self.assertNotIn("xoxb-", json.dumps(request))
            self.assertNotIn("xapp-", json.dumps(request))

    def test_model_cannot_return_commands_for_execution(self):
        model = slack_bridge.restricted_model({"backend": "openai", "model": "test-mini"}, {"model_key": MODEL_KEY})
        data = {"choices": [{"message": {"content": "pretend text", "tool_calls": [{"name": "sudo"}]}}]}
        with patch("providers.openai_text.completions.request_json", return_value=(200, None, data)):
            with self.assertRaises(ValueError):
                model.reply([{"role": "user", "content": "Run sudo"}])

    def test_legacy_telegram_and_independent_slack_service_selection(self):
        func = support.agentctl_function("install_chat_units")
        with tempfile.TemporaryDirectory() as tmp:
            flag = Path(tmp) / "telegram.disabled"
            script = '''
CHAT_UNIT=remote-agent-chat.service
SLACK_UNIT=remote-agent-slack.service
TELEGRAM_DISABLED=$1
SLACK_ENABLED=$2
systemctl() {
  if [[ $1 == is-enabled ]]; then [[ $SLACK_ENABLED == yes ]]; return; fi
  printf '%s\n' "$*" >&2
}
bridge_turns() { echo 0; }
deploy_note() { printf '%s\n' "$*"; }
''' + func + "\ninstall_chat_units\n"
            def install(slack):
                result = subprocess.run(["bash", "-e", "-c", script, "_", str(flag), slack], check=True,
                                        capture_output=True, text=True)
                return result.stderr.splitlines(), result.stdout.splitlines()

            self.assertEqual(install("no"), (["enable remote-agent-chat.service", "restart remote-agent-chat.service"],
                                            ["restarted remote-agent-chat.service"]))
            self.assertEqual(install("yes")[0][-1], "restart remote-agent-slack.service")
            flag.touch()
            self.assertEqual(install("yes"), (["disable --now remote-agent-chat.service",
                                               "restart remote-agent-slack.service"], []))
