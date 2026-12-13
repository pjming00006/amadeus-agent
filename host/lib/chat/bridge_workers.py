"""The chat bridge's workers (a mixin of lib/chat/chat_bridge.py's Bridge): MAX_TURNS threads that run agent
turns, different chats at the same time, one chat's turns one at a time and in order.

pick() chooses what a free worker starts (with bridge.cond held):
  - one lane per chat (its chat id): a chat's turns of every kind run one at a time, in SentTimestamp order;
    a newer message never passes an older one of the same chat;
  - at most MAX_TURNS turns at once, across all chats (one constant: raise it when the host has the memory);
  - task-kind turns (scheduled tasks, follow-ups, mail, jobfail and decision turns: turn_core.turn_kind)
    use at most TASK_TURNS of them, so the last slot is always there for an owner's chat;
  - a read-only turn (turn_record.READ_ONLY) runs alone so root can attribute detached processes in the
    bridge's service to it (ra_common/turn.py).
Running turns are in bridge.running (lane -> Turn); /new, the stay button, /chats, idle notices and albums look
only at their chat's (lib/chat/bridge_controls.py). Each worker's thread knows its turn (chat_turn.current_turn()), so
the turn trace event gets queue_ms / slot_wait_ms / concurrency even for unattended turns (lib/tracing/tracing.py).

drain() (SIGTERM: a deploy restarts the bridge, or a power-off): nothing new starts (waiting messages stay in SQS
for the next bridge), running turns get DRAIN_SECONDS to finish (the unit's KillMode=mixed leaves provider_chat
alone meanwhile), then each chat whose turn still runs gets "⚠️ Reply interrupted" and its chat turn is stopped.
Turn core functions (handle, turn_kind) are reached through self.tb (lib/chat/turn_core.py), so tests that patch
them there patch them here.
"""

import json
import threading
import time

import awake_holds  # same directory
import idle_stop
from chat import DEFAULT_PLATFORM, channel_platform, owner_notice
from chat import chat_album, chat_decisions, mail_turns
from chat.bridge_controls import record_queued_here
from devjobs import job_failures
from tracing import tracing, turn_record
from chat.chat_turn import Turn, set_current_turn
from host_config import log, write_json  # same directory
from chat.notice_format import notice

MAX_TURNS = 2  # agent turns at once, across all chats (4 GB host: 2 chats + a dev job + Chromium)
TASK_TURNS = max(1, MAX_TURNS - 1)  # task-kind turns at once: the last slot is always free for an owner chat
DRAIN_SECONDS = 90  # on SIGTERM (deploy, power-off): how long running turns get to finish (unit: TimeoutStopSec)
CHECKIN_RECEIPT_TTL = 2 * 86400  # covers the 1-day SQS retention and Scheduler's retry window


def lane(body):
    """The serial lane a pending message runs in: its chat."""
    return str(body.get("chat_id"))


def exclusive(body):
    """A read-only turn runs with no other turn (pick)."""
    return (body.get("task") or {}).get("kind") in turn_record.READ_ONLY or any(
        body.get(k) for k in turn_record.READ_ONLY)


INTERRUPTED = {"chat": "Send your message again.", "task": "It runs again at its next scheduled time, if any."}


class Workers:
    tb = None  # the bridge module (set by Bridge)

    def start(self):
        for i in range(MAX_TURNS):
            threading.Thread(target=self.work, name=f"agent-worker-{i + 1}", daemon=True).start()

    def awake_tick(self):
        """Keeps one keep-awake hold (source "bridge", awake_holds) while chat turns, tasks included, are queued or
        running: refreshed every awake_holds.EVERY s, released once nothing waits. agentctl idle-check counts it."""
        if not self.keep_awake:
            return
        with self.cond:
            busy = bool(self.pending or self.running)
        now = time.monotonic()
        if busy == self.awake_busy and now - self.awake_at < awake_holds.EVERY:
            return
        if awake_holds.sync("bridge", {"turns": "chat turns queued or running"} if busy else {}):
            self.awake_busy, self.awake_at = busy, now

    def enqueue(self, mid, item):
        """Hand a pending item ({"handle", "sent", "body", ...}) to the workers. Call with self.cond held."""
        item.setdefault("at", time.monotonic())  # arrival: the turn event's queue_ms
        if "settings_waited" not in item:
            item["settings_waited"] = self.settings_barrier.blocked(
                lane(item["body"]), item["sent"], item.get("change"), queued_at=item["at"])
        self.pending[mid] = item
        self.cond.notify_all()  # every worker: one may be waiting inside chat_album.gather

    def queue_setting_turn(self, body, mid, receipt, sent):
        """Register the tap now and run it in its normal place in the turn queue."""
        body["trace_id"] = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()

        def enqueue(change):
            with self.cond:
                self.enqueue(mid, {"handle": receipt, "sent": sent, "body": body, "change": change})

        self.settings_barrier.submit(lane(body), sent, body, body["command"], enqueue,
                                     skip=lambda: self.delete(receipt))

    def bridge_note(self):
        """One line for /host about the chat queue."""
        with self.cond:
            waiting, starts = len(self.pending), [t.started_at for t in self.running.values()]
        more = f", {waiting} waiting" if waiting else ""
        if not starts:
            return f"Chat: idle{more}"
        mins = int((time.monotonic() - min(starts)) // 60)
        if len(starts) == 1:
            return f"Chat: agent turn running {mins}m{more}"
        return f"Chat: {len(starts)} agent turns running (longest {mins}m, max {MAX_TURNS}){more}"

    def pick(self):
        """MessageId of the pending message a free worker may start now, or None (rules: module docstring). With cond held."""
        if self.stopping or len(self.running) >= MAX_TURNS or any(t.exclusive for t in self.running.values()):
            return None
        tasks = sum(1 for t in self.running.values() if t.kind == "task")
        seen = set()
        for mid in sorted(self.pending, key=lambda k: (self.pending[k]["sent"], self.pending[k]["at"])):
            item = self.pending[mid]
            body = item["body"]
            key = lane(body)
            if key in self.running or key in seen:
                continue  # one turn per chat at a time; and never pass an older message of the same chat
            seen.add(key)
            if self.settings_barrier.blocked(key, item["sent"], item.get("change"), queued_at=item["at"]):
                continue
            if exclusive(body) and self.running:
                continue
            if self.tb.turn_kind(body) == "task" and tasks >= TASK_TURNS:
                continue
            return mid
        return None

    def settings_predecessors(self, key, sent):
        """Earlier turns already held for a change should run before a second change."""
        active = self.running.get(key)
        return (active and active.settings_waited and active.sent < sent) or any(
            item.get("settings_waited") and lane(item["body"]) == key and item["sent"] < sent
            for item in self.pending.values())

    def claim_checkin(self, body, *, started=False):
        """Record a pending or started check-in. Pending receipts can be picked up again. With cond held."""
        task = body.get("task") or {}
        if task.get("kind") != "checkin":
            return True
        occurrence = tracing.valid_trace_id(task.get("occurrence_id"))
        trace_id = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
        if not occurrence:
            tracing.write_action("bridge", "checkin.dispatch", "refused", "missing_occurrence", trace_id)
            return False
        path = self.tb.STATE_FILE.with_name("checkin-occurrences.json")
        try:
            receipts = json.loads(path.read_text())
        except FileNotFoundError:
            receipts = {}
        if not isinstance(receipts, dict):
            raise TypeError("check-in receipts must be a mapping")
        now = int(time.time())
        # Older receipts were integer timestamps and already meant the queue message was taken.
        receipts = {key: {"at": value, "started": True} if isinstance(value, int) else value
                    for key, value in receipts.items()}
        receipts = {key: value for key, value in receipts.items() if value["at"] > now - CHECKIN_RECEIPT_TTL}
        if receipts.get(occurrence, {}).get("started"):
            tracing.write_action("bridge", "checkin.dispatch", "noop", "already_taken", trace_id)
            return False
        receipts[occurrence] = {"at": now, "started": started}
        write_json(path, receipts)
        return True

    def checkin_receipt(self, body, *, started=False):
        """Return None when the receipt is unavailable so the worker leaves SQS unacknowledged."""
        try:
            return self.claim_checkin(body, started=started)
        except (OSError, ValueError, KeyError, TypeError) as e:
            log(f"couldn't record check-in receipt: {e!r}")
            tracing.write_action("bridge", "checkin.dispatch", "failed", "receipt_unavailable",
                                 tracing.valid_trace_id(body.get("trace_id")))
            return None

    def next_message(self):
        """Blocks until pick() allows a pending message; takes it as a running Turn in its lane."""
        with self.cond:
            while True:
                mid = self.pick()
                if mid is None:
                    self.cond.wait()
                    continue
                item = self.pending.pop(mid)
                claimed = self.checkin_receipt(item["body"])
                if claimed is None:
                    continue
                if claimed:
                    break
                self.done.append(mid)
                self.delete(item["handle"])
            body, now = item["body"], time.monotonic()
            if (body.get("task") or {}).get("kind") != "checkin":
                self.done.append(mid)
            turn = Turn(lane(body), self.tb.turn_kind(body), self.lock, item["sent"], body)
            turn.started_at, turn.exclusive = now, exclusive(body)
            turn.settings_waited = item.get("settings_waited", False)
            turn.change = item.get("change")
            self.running[turn.key] = turn
            at = item.get("at", now)
            # Slot wait: the part of the queue wait after its chat's previous turn ended (cap, task
            # reservation, a read-only turn); the rest was its own chat's earlier turns.
            turn.queue = {"queue_ms": int((now - at) * 1000),
                          "slot_wait_ms": int((now - max(at, self.lane_free.get(turn.key, at))) * 1000),
                          "concurrency": len(self.running)}
            log(f"turn started in chat {turn.key} ({turn.kind}): {len(self.running)}/{MAX_TURNS} running, "
                f"waited {turn.queue['queue_ms']} ms ({turn.queue['slot_wait_ms']} ms for a slot)")
            if chat_album.key(body):  # one photo of an album: wait for the rest, run them as one turn
                item = chat_album.gather(self, item, mid, turn)
            return item, turn

    def finished(self, turn, body):
        """A worker is done with turn: frees its lane and slot, updates the idle marker."""
        with self.cond:
            if self.running.get(turn.key) is turn:
                del self.running[turn.key]
            self.lane_free[turn.key] = time.monotonic()
            task = body.get("task") or (mail_turns.task(body["mail"]) if body.get("mail") else
                                        job_failures.task_of(body) or chat_decisions.task_of(body))
            self.mark(idle_stop.on_turn_done(self.marker, turn.kind, task.get("id"),
                                             not self.pending and not self.running, int(time.time())))
            self.cond.notify_all()

    def work(self):
        while True:
            item, turn = self.next_message()
            set_current_turn(turn)
            try:
                if (item["body"].get("task") or {}).get("kind") == "checkin":
                    self.run_checkin(item, turn)
                else:
                    # Delete first: a crash mid-run shouldn't replay the prompt to the agent.
                    for h in item.get("handles") or [item["handle"]]:
                        if h:
                            self.delete(h)
                    mail_turns.taken(item)  # a spooled forwarded-email turn or investigation runs at most once
                    job_failures.taken(item)
                    self.handle_message(item["body"], turn)
            finally:
                set_current_turn(None)
                self.finished(turn, item["body"])

    def run_checkin(self, item, turn):
        """Keep SQS unacknowledged until dispatch; persist the start before running the prompt."""
        with self.cond:
            started = self.checkin_receipt(item["body"], started=True)
        if started is None:
            return
        if started:
            self.handle_message(item["body"], turn)
        self.delete(item["handle"])

    def run_setting_turn(self, body, turn, change):
        """Release the worker at the settings deadline even if a check is still returning."""
        complete = False

        def run():
            nonlocal complete
            set_current_turn(turn)
            try:
                change.run(lambda: self.dispatch_turn(body, turn))
            finally:
                set_current_turn(None)
                with self.cond:
                    complete = True
                    self.cond.notify_all()

        with self.cond:
            if not change.done:
                threading.Thread(target=run, name="chat-settings-turn", daemon=True).start()
                self.cond.wait_for(lambda: complete or change.failed)
            if change.timed_out:
                turn.abort("timeout")

    def handle_message(self, body, turn):
        if turn.change:
            return self.run_setting_turn(body, turn, turn.change)
        return self.dispatch_turn(body, turn)

    def dispatch_turn(self, body, turn):
        """Dispatch a turn and record the terminal outcome of a queued /here."""
        try:
            if body.get("command") == "idle_summary":
                return self.run_idle_summary(body, turn)
            turn.channel = self.channel_of(body) or self.notices  # its body's platform's (Bridge.dispatch checked)
            result = self.tb.handle(turn.channel, self.allowed, self.state, body, turn)
        except Exception as e:  # noqa: BLE001
            log(f"error handling message: {e!r}")
            result = "error", "command_failed"
        finally:  # turn_core.commit_turn marks it when it commits; this covers a chat a turn wrote otherwise
            if getattr(turn, "channel", None) not in (None, self.notices):
                self.mark_platform(turn.key, turn.channel.platform)
        if body.get("queued_here") is not True:
            return result
        if result is None:  # provider and fallback outcomes are in the turn events
            if turn.aborted:
                result = "refused", "stopping" if turn.abort_reason == "stopping" else "superseded"
            else:
                result = "ok", "turn_handled"
        record_queued_here(body, *result)

    def drain(self, seconds=DRAIN_SECONDS):
        """Stopping (SIGTERM): start nothing new, give running turns `seconds` to finish, then tell each chat
        whose turn is still running that it was interrupted, and stop the chat turns (task turns end with the
        process). -> how many were interrupted."""
        start = time.monotonic()
        deadline = start + seconds
        with self.cond:
            self.stopping = True
            self.cond.notify_all()
            running = len(self.running)
            if self.running:
                log(f"stopping: waiting up to {seconds} s for {len(self.running)} running turn(s)")
            while self.running and deadline - time.monotonic() > 0:
                self.cond.wait(deadline - time.monotonic())
            # A turn already thrown away by /new, or whose reply is already saved and going out, isn't interrupted.
            left = [t for t in self.running.values() if not t.aborted and not t.committed]
        for turn in left:
            log(f"stopping: turn in chat {turn.key} ({turn.kind}) interrupted")
            if turn.kind == "chat":
                turn.abort("stopping")
            try:
                channel = getattr(turn, "channel", None) or self.channel_of(turn.body or {}) or self.notices
                chat = (turn.body or {}).get("chat_id", turn.key)  # the queued id, as the platform gave it
                if channel_platform(channel) == DEFAULT_PLATFORM and str(chat).lstrip("-").isdigit():
                    chat = int(chat)  # Telegram's chat ids are numbers
                text = notice("⚠️ Reply interrupted", "The chat bridge restarted (deploy or power-off) "
                              "while this was running.", INTERRUPTED[turn.kind])
                channel.send_text(owner_notice.Origin(chat), text,
                                  reply_to=(turn.body or {}).get("message_id") if turn.kind == "chat" else None)
            except Exception as e:  # noqa: BLE001
                log(f"couldn't send the interrupted notice to chat {turn.key}: {e!r}")
        tracing.write_action("bridge", "bridge.drain", "ok", "interrupted" if left else None, trace_id=tracing.new_trace_id(),
                             running=running, interrupted=len(left), chat=sum(t.kind == "chat" for t in left),
                             task=sum(t.kind == "task" for t in left), waited_ms=int((time.monotonic() - start) * 1000))
        return len(left)
