"""The chat bridge's queue loop (Bridge): long-polls the SQS queue the chat webhook fills, answers commands at once
(lib/chat/bridge_controls.py), hands host button taps to lib/chat/bridge_buttons.py and runs agent turns on worker
threads (lib/chat/bridge_workers.py) through lib/chat/turn_core.py. Platform-neutral: it takes its
turn_channel.TurnChannels; lib/chat/telegram_bridge.py builds the Telegram one and starts the loop.

Channels: one per platform (Bridge.channels; today only Telegram's is configured). The first is the main channel
(Bridge.notices): commands, host buttons, reactions, approvals, owner notices and the bridge's own features (overview,
idle and GPU notices, group cards) use it. A queued body belongs to its "platform" (none: telegram, like every older
body). A chat's body for a platform with no channel here is never answered on another one: it is dropped with a
traced refusal (bridge.platform, no_channel). On another configured channel only agent turns run (chat messages and
scheduled tasks, on that channel: Turn.channel); anything else from it is dropped the same way (main_channel_only).
Bodies without a chat (the Lambda's activity events, PR rescans, CI runs) are the main channel's.
"""

import collections
import json
import re
import threading
import time

import host_config  # same directory
import idle_stop
from chat.settings_barrier import SettingsBarrier
from chat import DEFAULT_PLATFORM, channel_platform, turn_channel
from chat import bridge_buttons, chat_album, chat_decisions, group_cards, overview
from chat import email_relay, gateway_budget_notice, gpu_idle_notice, mail_turns, turn_core
from chat.bridge_controls import Controls, command_name
from chat.bridge_handoff import Handoff
from chat.bridge_workers import Workers
from devjobs import job_failures, pr_sub_turns
from tracing import tracing

log = host_config.log

# --- Main loop -----------------------------------------------------------------
# A main loop and MAX_TURNS workers, so a long agent turn doesn't hold up commands like /host or /new,
# or another chat:
#   main loop (Bridge.poll)  long-polls SQS. Slash commands (COMMANDS) are answered right
#                            away; chat text, reply-button taps and scheduled tasks are
#                            added to `pending` (and forwarded-email turns: lib/chat/mail_turns.py).
#   workers (Bridge.work)    MAX_TURNS threads (lib/chat/bridge_workers.py): each takes the next pending
#                            message pick() allows: one turn per chat at a time and in order,
#                            different chats at once, at most MAX_TURNS in all, task-kind turns
#                            never the last slot, a read-only turn alone. Running: `running`.
#
# /new holds later turns while it resolves the requested profile. Once applied, it kills the
# older running chat turn of that chat only (provider_chat's process group; Turn.aborted makes its
# worker send and save nothing from it), drops that chat's older waiting messages, and
# resets the chat state. Scheduled task runs aren't part of the conversation and are left alone.
# Chat state is shared by all threads, so it's only touched under `lock`. Lock order:
# `lock` before `cond`, never the other way round.
#
# SQS bookkeeping (the queue's visibility timeout is 60 s; only Receive/Delete are used):
#   - A pending message is NOT deleted while it waits. If the bridge stops (deploy
#     restart, crash), it becomes visible again and the next bridge runs it.
#   - While it waits it also becomes visible every 60 s and is received again. We
#     recognise it by MessageId and keep only the newest receipt handle (the one SQS
#     guarantees will delete it).
#   - A worker deletes a message just before running it, as before: a crash mid-turn
#     must not replay the prompt. Its MessageId goes into `done`, so a copy received in
#     the meantime is deleted and dropped instead of run twice.
#   - Commands are deleted when handled. Exception: "/new PROFILE -- message" stays in
#     SQS as the pending turn for <message> (if the bridge restarts first, the /new is simply
#     done again).
#
# Stopping (SIGTERM: deploy restart, power-off): Bridge.drain (lib/chat/bridge_workers.py).


def queue_timestamp(message):
    return int((message.get("Attributes") or {}).get("SentTimestamp") or 0)


PLATFORM_NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")  # a platform's name in a refusal's trace event


def body_platform(body):
    """The chat platform a queued body belongs to: its "platform"; none (every body before platforms): telegram."""
    return str(body.get("platform") or DEFAULT_PLATFORM)


def turn_only(body):
    """A body another (not the main) channel may run: a chat message (a file's caption too, even one that starts with
    "/": dispatch never reads a caption as a command) or a scheduled task's run, which become an agent turn on that
    channel. Commands (a /here caption included), host buttons, reactions, approvals, group cards and group
    lifecycle events are the main channel's."""
    if body.get("task"):
        return True
    if (body.get("command") or email_relay.wanted(body)
            or {"group_card_event", "reaction", chat_decisions.PUSH_KEY} & body.keys()):
        return False
    text = (body.get("text") or "").strip()
    if not text.startswith("/"):
        return True
    return bool(body.get("file")) and command_name(text) != "here"  # as dispatch reads it


class Bridge(Controls, Handoff, Workers):
    tb = turn_core  # bridge_controls and bridge_workers reach the turn core's functions through it

    def __init__(self, channels, sqs_client, queue_url, allowed, state, marker_path=None, activity=None, owner=None,
                 keep_awake=False):
        """channels: a turn_channel.TurnChannel, or a list of them (one per platform; the first is the main one)."""
        self.sqs, self.queue_url = sqs_client, queue_url
        channels = list(channels) if isinstance(channels, (list, tuple)) else [channels]
        self.channels = {channel_platform(c): c for c in channels}
        if len(self.channels) != len(channels):
            raise ValueError("one channel per platform")
        self.notices = channels[0]      # the main channel: commands, buttons, notices, features (see the module doc)
        self.groups = self.notices.groups
        self.tb.NOTICES = self.notices  # run_agent's side notices outside a bridge turn (gpu_wake)
        self.owner = owner              # the owner's chat (= user) id for forwarded-email turns; None: off
        # idle_stop marker (None: don't keep one, e.g. tests); activity() -> the default
        # agent's last transcript write (epoch), snapshotted when a task is queued.
        self.marker_path, self.activity = marker_path, activity or (lambda: 0)
        self.marker = idle_stop.read_marker(marker_path) if marker_path else {}
        # A keep-awake hold while turns are queued or running (awake_tick; off in tests).
        self.keep_awake, self.awake_busy, self.awake_at = keep_awake, None, 0.0
        self.allowed = allowed          # replaced (not mutated) by main() on refresh
        self.state = state              # chat state: only under self.lock
        self.lock = threading.RLock()   # guards state (main thread: /new, /agent; workers: turns)
        self.pending = {}               # MessageId -> {"handle", "sent", "body", "at"} (enqueue)
        self.done = collections.deque(maxlen=500)  # MessageIds already taken by a worker
        self.cond = threading.Condition()  # guards pending/done/running/stopping; wakes the workers
        self.settings_barrier = SettingsBarrier(self.cond, self.setting_report)
        self.running = {}               # lane (chat id) -> the Turn a worker runs there
        self.lane_free = {}             # lane -> monotonic end of its last turn (slot wait, next_message)
        self.stopping = False           # drain(): start nothing new
        self.init_ci()
        self.album_seen = {}            # chat_album.key -> monotonic arrival of its latest photo
        # A busy marker left by a restart or power-off mid-task (nothing runs yet in a new
        # process) has a stale human_at: fall back to the normal clock from now.
        with self.cond:
            self.mark(idle_stop.on_restart(self.marker, int(time.time())))

    # Main thread ------------------------------------------------------------

    def poll(self, wait=20):
        """One SQS long poll; dispatches whatever arrived."""
        r = self.sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=10,
                                     WaitTimeSeconds=wait, AttributeNames=["SentTimestamp"])
        for m in sorted(r.get("Messages", []), key=queue_timestamp):
            self.dispatch(m)

    @turn_channel.poll_thread()
    def run(self, refresh_allowed=None, stop=None, wait=20, backoff=5):
        """Main loop. Never lets an AWS/network error end the process: the worker may be
        in the middle of an agent turn whose message is already deleted, and exiting
        would lose it. Log, back off briefly, go on; only the worker decides a turn's fate."""
        refreshed = time.monotonic()
        while not (stop and stop.is_set()):
            try:
                if refresh_allowed and time.monotonic() - refreshed > 300:
                    refreshed = time.monotonic()
                    refresh_allowed()
                self.ci_tick()
                self.poll(wait)
                # spooled turns, decisions, pinned cards, GPU idle and gateway budget notices
                for feature in (mail_turns, pr_sub_turns, job_failures, chat_decisions, overview, group_cards,
                                gpu_idle_notice, gateway_budget_notice):
                    feature.tick(self)
                self.idle_tick()
                self.awake_tick()
            except Exception as e:  # noqa: BLE001
                log(f"poll error (retrying in {backoff} s): {e!r}")
                time.sleep(backoff)

    def dispatch(self, m):
        mid, receipt = m["MessageId"], m["ReceiptHandle"]
        with self.cond:
            if mid in self.done:  # re-delivered after the worker took it
                self.delete(receipt)
                return
            if mid in self.pending:  # still waiting: just remember the newest handle
                self.pending[mid]["handle"] = receipt
                return
        try:
            body = json.loads(m["Body"])
        except ValueError:
            log(f"dropping unreadable message {mid}")
            self.delete(receipt)
            return
        channel = self.channel_of(body)
        if channel is None:
            return self.refuse_platform(body, receipt, "no_channel")
        if channel is not self.notices and not turn_only(body):
            return self.refuse_platform(body, receipt, "main_channel_only")
        sent = queue_timestamp(m)
        cards = getattr(self, "group_cards", None)
        if kind := body.get("group_card_event"):
            if cards and kind in ("observe", "membership", "migration", "tap", "todo_fire", "todo_clear"):
                if kind == "tap" and body.get("action") == "go" and cards.owner(body):
                    body["trace_id"] = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
                    self.settings_barrier.submit(str(body["chat_id"]), sent, body, "go",
                                                 lambda change: cards.submit(kind, body, receipt, change=change),
                                                 skip=lambda: self.delete(receipt))
                else:
                    cards.submit(kind, body, receipt)
            else:
                self.delete(receipt)
            return
        if email_relay.wanted(body):
            if email_relay.changes_routing(body):
                def apply():
                    self.delete(receipt)
                    email_relay.run_routes_approval(self.notices, body, complete=self.setting_result)

                self.start_setting(body, sent, "routing", apply, receipt)
                return
            self.delete(receipt)
            threading.Thread(target=email_relay.relay, args=(self.notices, body), daemon=True).start()
            return
        if ("reaction" in body or chat_decisions.PUSH_KEY in body  # never a turn, a reply or owner activity
                or body.get("command") in ("pr_rescan", "ci_run")):
            return self.unattended(body, receipt)
        text = (body.get("text") or "").strip()
        task = body.get("task")
        if (cards and channel is self.notices and body.get("group_interaction") and cards.owner(body) and not task
                and not (text.startswith("/") and command_name(text) == "overview")):
            cards.submit("observe", body)
        if task:
            activity = self.activity()  # outside the lock: runs provider.sh
        elif str(body.get("user_id")) in self.allowed:
            with self.cond:
                self.mark(idle_stop.on_owner(self.marker, int(time.time())))
        if bridge_buttons.handle(self, body, mid, receipt, sent):  # host buttons: answered now or queued as a turn
            return
        if body.get("reasoning") and not text.startswith("/"):
            return self.cmd_reasoning(body, mid, receipt, sent)
        if body.get("file") and text.startswith("/") and command_name(text) == "here":  # /here as a caption
            body = dict(body, text="".join(text.split(None, 1)[1:]), here=True)
        elif not task and not body.get("file") and text.startswith("/"):  # other captions are never commands
            name = command_name(text)
            if str(body.get("user_id")) in self.allowed and (name == "new" or
                                                            name == "chats" and len(text.split()) > 1):
                self.start_setting(body, sent, name, lambda: self.command(body, text, mid, receipt, sent), receipt)
                return
            try:
                self.command(body, text, mid, receipt, sent)
            except Exception as e:  # noqa: BLE001
                log(f"error answering {text.split()[0]}: {e!r}")
            return
        with self.cond:
            self.enqueue(mid, {"handle": receipt, "sent": sent, "body": body})
            chat_album.arrived(self.album_seen, body)
            if task:
                self.mark(idle_stop.on_task_queued(self.marker, task.get("id"), activity, int(time.time())))

    def channel_of(self, body):
        """The channel a queued body is answered on: its platform's (None: no channel for it here). A body that
        names no chat and no platform (the Lambda's activity events, PR rescans, CI runs) is the main channel's; a
        group event without a chat_id (a migration) still belongs to the platform it names."""
        if not isinstance(body, dict) or not {"chat_id", "platform", "group_card_event"} & body.keys():
            return self.notices
        platform = body_platform(body)
        if platform == channel_platform(self.notices):
            return self.notices
        return self.channels.get(platform)

    def mark_platform(self, key, platform):
        """A chat on another channel than the main one: its state names the platform (a main-channel chat's never
        does), so the idle notices, which go to the main channel, leave it alone."""
        with self.lock:
            chat = self.state.get(key)
            if isinstance(chat, dict) and chat.get("platform") != platform:
                chat["platform"] = platform
                self.tb.save_state(self.state)

    def refuse_platform(self, body, receipt, reason):
        """Drop a body this bridge mustn't answer (see the module doc): deleted, with a traced refusal."""
        self.delete(receipt)
        platform = body_platform(body)
        tracing.write_action("bridge", "bridge.platform", "refused", reason,
                             tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id(),
                             platform=platform if PLATFORM_NAME.fullmatch(platform) else "(other)",
                             task=bool(body.get("task")))
        log(f"dropped a message for platform {platform[:40]!r}: {reason}")

    def mark(self, marker):
        """Saves the idle_stop marker. Call with self.cond held, so the main thread and the
        worker write it in order."""
        if marker == self.marker:
            return
        self.marker = marker
        if self.marker_path:
            try:
                idle_stop.write_marker(self.marker_path, marker)
            except OSError as e:
                log(f"couldn't write {self.marker_path}: {e!r}")

    def delete(self, receipt):
        if not receipt:  # an in-memory message (a re-run): nothing in SQS
            return
        try:
            self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=receipt)
        except Exception as e:  # noqa: BLE001
            log(f"sqs delete failed: {e!r}")
