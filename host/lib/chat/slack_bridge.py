#!/usr/bin/env python3
"""Socket Mode entry point for the owner-only Slack mention pilot."""

import asyncio
from contextlib import asynccontextmanager
import fcntl
from html import escape
import json
import os
from pathlib import Path
import re
import signal
import sys
from threading import Condition
import time

if __name__ == "__main__":
    host = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(host / "lib"), str(host / "rootlib"), str(host)]

from chat.settings_barrier import SettingsBarrier  # noqa: E402
from chat.slack_api import RateLimited, SlackAPI, SlackError, SlackInstall  # noqa: E402
from chat.slack_state import TurnStore  # noqa: E402
from chat.text_turn import AuthenticatedActor, Destination, InboundText, MessageRef  # noqa: E402
from ra_common import instance_switches  # noqa: E402
from tracing import tracing  # noqa: E402

CONFIG = Path("/etc/remote-agent/slack.json")
PROMPT = Path(__file__).resolve().parents[1] / "prompts/channel-text.md"
SETUP_REPLY = "❌ Reply unavailable\nConfigure the Slack text model in the Slack pilot setup guide."
MODEL_ERROR = "❌ Reply unavailable\nCheck the Slack text model and try a new mention."
PART_SIZE = 3500
MAX_POST_RETRIES = 2


def action(name, outcome, trace_id, reason=None, **meta):
    tracing.write_action("slack", name, outcome, reason=reason, trace_id=trace_id, **meta)


def log(message):
    print(f"remote-agent-slack: {message}", file=sys.stderr, flush=True)


def string(value):
    return isinstance(value, str) and bool(value)


def normalize(install, bot_user, envelope, trace_id):
    payload = envelope.get("payload")
    if envelope.get("type") != "events_api" or not isinstance(payload, dict):
        return None
    if (payload.get("type") != "event_callback" or payload.get("api_app_id") != install.app_id
            or payload.get("team_id") != install.workspace_id or payload.get("is_ext_shared_channel") is True):
        return None
    event_id, event = payload.get("event_id"), payload.get("event")
    if not string(event_id) or not isinstance(event, dict) or event.get("type") != "app_mention":
        return None
    if (event.get("user") != install.owner_user_id or event.get("user") == bot_user
            or any(key in event for key in ("bot_id", "bot_profile", "subtype", "edited", "app_id"))
            or event.get("team", install.workspace_id) != install.workspace_id
            or event.get("user_team", install.workspace_id) != install.workspace_id):
        return None
    channel, message = event.get("channel"), event.get("ts")
    thread = event.get("thread_ts", message)
    if not all(string(value) for value in (channel, thread, message)):
        return None
    destination = Destination(install.install_id, "slack", channel, install.workspace_id, thread)
    if not install.allows(destination):
        return None
    text, mention = event.get("text"), f"<@{bot_user}>"
    if not isinstance(text, str) or len(text) > 40000 or mention not in text:
        return None
    prompt = text.replace(mention, "").replace("\x00", "").strip()
    if not prompt:
        return None
    actor = AuthenticatedActor(install.install_id, "slack", install.owner_user_id, install.workspace_id)
    return InboundText(actor, destination, prompt, MessageRef(destination, message),
                       MessageRef(destination, thread), trace_id, event_id)


class SlackBridge:
    def __init__(self, api, store, model, instruction):
        self.api = api
        self.store = store
        self.model = model
        self.instruction = instruction
        self.wake = asyncio.Event()
        self.verified = asyncio.Event()
        self.stopping = asyncio.Event()
        self.loop = None
        self.settings_barrier = SettingsBarrier(Condition(), self.setting_report, wake=self.wake_worker)

    def wake_worker(self):
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self.wake.set)

    def setting_report(self, body, control, outcome, reason):
        action("chat.settings", outcome, body["trace_id"], reason, control=control)

    def dispatchable(self, row):
        return row["phase"] != "queued" or not self.settings_barrier.blocked(
            self.store.scope(self.store.destination(row)), row["accepted_at"])

    async def receive(self, socket, bot_user):
        async for frame in socket:
            if self.stopping.is_set():
                return
            try:
                envelope = json.loads(frame)
            except ValueError:
                continue
            if not isinstance(envelope, dict):
                continue
            if envelope.get("type") == "disconnect":
                return
            envelope_id = envelope.get("envelope_id")
            if string(envelope_id):
                trace_id = tracing.new_trace_id()
                turn = normalize(self.api.install, bot_user, envelope, trace_id)
                accepted = await self.ingest(turn, trace_id)
                if accepted:
                    # A failed send leaves the durable row intact for redelivery.
                    try:
                        await socket.send(json.dumps({"envelope_id": envelope_id}))
                    finally:
                        self.wake.set()

    async def ingest(self, turn, trace_id):
        if turn is None:
            action("intake", "refused", trace_id, "ignored_event")
            return True
        if self.store.seen(turn):
            action("intake", "ok", turn.trace_id, "duplicate_event")
            return True
        try:
            await self.api.require_internal(turn.destination)
        except SlackError as exc:
            action("intake", "refused", turn.trace_id, exc.reason)
            return True
        self.store.prune()
        if not self.store.accept(turn):
            action("intake", "error", turn.trace_id, "inbox_full")
            return False
        action("intake", "ok", turn.trace_id, message_chars=len(turn.text))
        return True

    def recover(self):
        self.store.prune()
        for row in self.store.interrupted():
            if row["phase"] == "running":
                self.trace_turn(row, "aborted", "interrupted")
                self.store.requeue(row)
            else:
                action("post", "error", row["trace"], "delivery_unknown")
                self.store.finish(row)

    def trace_turn(self, row, outcome, reason=None, resumed=None, started=None):
        tracing.write_turn(row["trace"], "slack", "openai", outcome, reason=reason, resumed=resumed,
                           message_chars=len(row["prompt"]),
                           wall_ms=None if started is None else int((time.monotonic() - started) * 1000))

    async def dispatch(self, row, destination):
        model, instruction = self.model, self.instruction
        try:
            await self.api.require_internal(destination)
        except SlackError as exc:
            action("dispatch", "refused", row["trace"], exc.reason)
            self.store.finish(row, discard_prompt=True)
            return
        if self.stopping.is_set():
            return
        if model is None:
            action("dispatch", "refused", row["trace"], "model_not_configured")
            self.store.ready(row, SETUP_REPLY, notice=True)
            return
        messages = self.store.context(row)
        self.store.running(row)
        started = time.monotonic()
        try:
            reply = await asyncio.to_thread(
                model.reply, [{"role": "system", "content": instruction}, *messages],
            )
        except ValueError:
            self.store.ready(row, MODEL_ERROR, notice=True)
            self.trace_turn(row, "error", "model_error", len(messages) > 1, started)
            log("Text model request failed.")
        else:
            self.store.ready(row, reply)
            self.trace_turn(row, "ok", resumed=len(messages) > 1, started=started)

    async def deliver(self, row, destination):
        start = row["sent_chars"]
        # Keep one entry per source character so the saved offset never counts an entity twice.
        escaped_chars = []
        escaped_length = 0
        for char in row["reply"][start:start + PART_SIZE]:
            escaped = escape(char, quote=False)
            if escaped_length + len(escaped) > PART_SIZE:
                break
            escaped_chars.append(escaped)
            escaped_length += len(escaped)
        try:
            await self.api.post(destination, "".join(escaped_chars),
                                before_post=lambda: self.store.sending(row))
        except RateLimited as exc:
            action("post", "error", row["trace"], exc.reason)
            if row["retries"] < MAX_POST_RETRIES:
                self.store.retry(row, exc.delay)
            else:
                self.store.finish(row)
        except SlackError as exc:
            refused = exc.reason.startswith("channel_") or exc.reason == "destination_not_allowed"
            action("post", "refused" if refused else "error", row["trace"], exc.reason)
            self.store.finish(row)
        else:
            self.store.sent(row, len(escaped_chars))
            action("post", "ok", row["trace"], message_chars=len(escaped_chars))

    async def work(self):
        self.loop = asyncio.get_running_loop()
        self.recover()
        while not self.stopping.is_set():
            self.wake.clear()
            row = self.store.pending(self.dispatchable)
            if row is None:
                await self.wake.wait()
                continue
            destination = self.store.destination(row)
            if row["actor"] != self.api.install.owner_user_id or not self.api.install.allows(destination):
                action("dispatch", "refused", row["trace"], "install_changed")
                self.store.finish(row, discard_prompt=True)
            elif row["phase"] == "queued":
                await self.dispatch(row, destination)
            else:
                delay = row["retry_at"] - time.time()
                if delay > 0:
                    try:
                        await asyncio.wait_for(self.stopping.wait(), delay)
                    except TimeoutError:
                        pass
                    else:
                        return
                if self.stopping.is_set():
                    return
                await self.deliver(row, destination)

    async def connect(self, websocket):
        backoff = 1
        bot_user = None
        while True:
            trace_id = tracing.new_trace_id()
            try:
                if bot_user is None:
                    bot_user = await self.api.verify_install()
                url = await self.api.socket_url()
                async with websocket(url, open_timeout=5, close_timeout=1, max_size=512 * 1024) as socket:
                    await self.verify_socket(socket)
                    self.verified.set()
                    action("connect", "ok", trace_id)
                    backoff = 1
                    await self.receive(socket, bot_user)
                action("connect", "ok", trace_id, "refresh")
                delay = backoff
            except RateLimited as exc:
                action("connect", "error", trace_id, exc.reason)
                delay = max(backoff, exc.delay)
            except (SlackError, OSError, TimeoutError) as exc:
                reason = exc.reason if isinstance(exc, SlackError) else "socket_unavailable"
                action("connect", "error", trace_id, reason)
                log(f"Slack connection unavailable ({reason}).")
                delay = backoff
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, 30)

    async def verify_socket(self, socket):
        try:
            hello = json.loads(await asyncio.wait_for(socket.recv(), 5))
        except ValueError:
            raise SlackError("invalid_socket_hello") from None
        info = hello.get("connection_info") if isinstance(hello, dict) else None
        if (not isinstance(info, dict) or hello.get("type") != "hello"
                or info.get("app_id") != self.api.install.app_id):
            raise SlackError("socket_app_mismatch")

    async def run(self, websocket):
        async def work_when_verified():
            await self.verified.wait()
            await self.work()

        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, self.stopping.set)
        try:
            async with asyncio.TaskGroup() as group:
                intake = group.create_task(self.connect(websocket))
                worker = group.create_task(work_when_verified())
                await self.stopping.wait()
                intake.cancel()
                if not self.verified.is_set():
                    worker.cancel()
                # Wake an idle worker. An in-flight operation can save its result
                # before systemd's stop timeout.
                self.wake.set()
        finally:
            loop.remove_signal_handler(signal.SIGTERM)


def read_object(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def load_install(path):
    data = read_object(path)
    ids = tuple(data.get(key) for key in ("install_id", "workspace_id", "app_id", "owner_user_id"))
    channels = data.get("channels")
    if (not all(string(value) for value in ids) or not isinstance(channels, list)
            or not channels or not all(string(value) for value in channels)):
        raise ValueError("Check the install, workspace, app, owner and channel IDs")
    return SlackInstall(*ids, frozenset(channels)), data


def restricted_model(config, secrets):
    model, key = config.get("model"), secrets.get("model_key")
    if (config.get("backend") != "openai" or not string(model)
            or not re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", model) or not string(key)):
        return None
    from providers.openai_text.completions import OpenAIText

    return OpenAIText(model, key)


def main(config_path=CONFIG, *, websocket=None):
    # systemd supplies a private state directory and a read-only credential copy.
    os.umask(0o077)
    trace_id = tracing.new_trace_id()
    try:
        state = Path(os.environ["STATE_DIRECTORY"])
        os.environ["RA_TRACES"] = str(state / "traces")
        slack = instance_switches.load_channels()["slack"]
        if slack is False:
            log("Slack is disabled on this install")
            action("start", "refused", trace_id, "channel_disabled")
            return 3
        install, config = load_install(config_path)
        secrets = read_object(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "slack.tokens")
        app_token, bot_token = secrets.get("app_token"), secrets.get("bot_token")
        if (not string(app_token) or not app_token.startswith("xapp-")
                or not string(bot_token) or not bot_token.startswith("xoxb-")):
            raise ValueError("Check Slack tokens")
        model = restricted_model(config, secrets)
        if slack is True and model is None:
            log("Configure the Slack text model and its service credential.")
            action("start", "error", trace_id, "model_config_missing")
            return 1
        if websocket is None:
            from websockets.legacy.client import connect
            from websockets.exceptions import WebSocketException

            # Normalize library errors without leaking the ticketed URL.
            @asynccontextmanager
            async def slack_socket(url, **kwargs):
                try:
                    async with connect(url, **kwargs) as socket:
                        yield socket
                except WebSocketException:
                    raise SlackError("socket_disconnected") from None

            websocket = slack_socket
        with (state / "bridge.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            store = TurnStore(state / "turns.db")
            try:
                action("start", "ok", trace_id)
                if model is None:
                    log("Configure the Slack text model in the Slack pilot setup guide.")
                api = SlackAPI(install, app_token, bot_token)
                asyncio.run(SlackBridge(api, store, model, PROMPT.read_text(encoding="utf-8")).run(websocket))
            finally:
                store.close()
    except ImportError:
        log("Install python3-websockets before starting the Slack service.")
        action("start", "error", trace_id, "websocket_dependency_missing")
        return 1
    except instance_switches.SwitchError as exc:
        log(str(exc))
        action("start", "error", trace_id, "invalid_switches")
        return 1
    except (KeyError, OSError, ValueError):
        log("Check Slack settings, service credentials and the state directory.")
        action("start", "error", trace_id, "startup_failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
