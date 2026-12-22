"""Telegram live replies. One latest value per attempt, one writer, no queue of edits."""

import secrets
import threading
import time

from chat import telegram_api, telegram_failures, turn_channel
from chat.notice_format import BUTTON
from ra_common.text import clip_units
from tracing import tracing

WORKING = "⏳ Working…"
WORKING_DELAY_S = 0.5


class Target:
    """A preview refusal must not trigger more requests during a flood-control interval."""
    floods = 0

    def __init__(self, client, chat):
        self.client, self.chat = client, chat
        self.delivery = turn_channel.delivery.get() or turn_channel.TurnDelivery(threading.Event())

    @property
    def cooldown(self):
        return self.delivery.not_before

    def flood(self, decision):
        self.delivery.defer(time.monotonic() + decision.delay)
        self.floods += 1

    def send_flood(self, decision):
        self.flood(decision)
        if decision.retry:
            self.wait_for_delivery()

    def request(self, method, **params):
        return telegram_failures.receive(lambda: self.client.preview_call(method, **params))

    def update_request(self, operation, method, *, retried=False, **params):
        result = self.request(method, **params)
        decision = telegram_failures.decide(operation, result, retried=retried)
        if decision.delay:
            self.flood(decision)
        return decision

    def wait_for_delivery(self):
        """Only the committed reply waits here, outside the bridge lock and preview worker."""
        deadline = self.cooldown
        wait = deadline - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.delivery.elapsed(deadline)


class Private(Target):
    interval, refresh = 1.05, 20  # the ephemeral draft expires after 30 seconds
    message = None

    def __init__(self, client, chat):
        super().__init__(client, chat)
        self.token = str(secrets.randbelow(2**31 - 1) + 1)

    def update(self, text, *, retried=False):
        decision = self.update_request("draft", "sendMessageDraft", chat_id=self.chat, draft_id=int(self.token),
                                       text=text, can_stop=True, retried=retried)
        return decision, text

    def matches(self, message_id):
        return message_id is None

    def clear(self):
        # A native Stop dismisses the draft. A normal send (including /new) supersedes it.
        return True


class Group(Target):
    interval, refresh = 3.5, None  # stay below 20 updates/minute in a group

    def __init__(self, client, chat, reply_to):
        super().__init__(client, chat)
        self.reply_to = reply_to
        self.token = secrets.token_hex(12)
        self.message = None
        self.pending = False
        self.lock = threading.Lock()

    def matches(self, message_id):
        # Either the send response or a callback verified against the owner,
        # chat and attempt token can be our first proof of delivery.
        if type(message_id) is not int or message_id <= 0:
            return False
        with self.lock:
            if self.pending and self.message is None:
                self.message = message_id
            return self.message == message_id

    def update(self, text, *, retried=False):
        buttons = [(BUTTON["stop_reply"], f"chat:stop:{self.token}")]
        if self.message:
            params = telegram_api.Telegram._message(self.chat, text, None, buttons)
            decision = self.update_request("edit", "editMessageText", message_id=self.message, retried=retried, **params)
            return decision, text
        # A lost acknowledgement can leave this message beyond our reach.
        params = telegram_api.Telegram._message(self.chat, WORKING, self.reply_to, buttons)
        with self.lock:
            self.pending = True
        decision = self.update_request("create", "sendMessage", disable_notification=True, retried=retried, **params)
        if decision.ok and not self.matches(decision.message_id):
            decision = telegram_failures.decide("create", None)
        with self.lock:
            if self.message or decision.outcome != "unknown":
                self.pending = False
            return decision, WORKING

    def clear(self):
        """None means a prior flood limit prevented even attempting cleanup."""
        if not self.message:
            return True
        self.delivery.elapsed(time.monotonic())
        if self.cooldown:
            return None
        params = dict(chat_id=self.chat, message_id=self.message)
        decision = self.update_request("delete", "deleteMessage", **params)
        if decision.outcome == "ok":
            return True
        if decision.delay:
            return False
        decision = self.update_request("edit", "editMessageReplyMarkup", **params,
                                       reply_markup={"inline_keyboard": []})
        return decision.outcome == "ok"

    def replace(self, params):
        """An uncertain edit permits a fresh send only after confirmed deletion."""
        params.pop("reply_parameters", None)
        params.setdefault("reply_markup", {"inline_keyboard": []})

        def edit():
            return self.request("editMessageText", message_id=self.message, **params)

        result = telegram_failures.deliver("edit", edit, flood=self.send_flood)
        decision = telegram_failures.decide("edit", result, formatted=bool(params.get("parse_mode")))
        if decision.outcome == "ok":
            return {"ok": True, "result": {"message_id": self.message}}
        if decision.outcome == "plain":
            return result  # keep this ID for the first plain part
        self.wait_for_delivery()
        if decision.outcome == "unknown":
            deletion = telegram_failures.deliver(
                "delete", lambda: self.request("deleteMessage", chat_id=self.chat, message_id=self.message),
                flood=self.send_flood)
            if telegram_failures.decide("delete", deletion).outcome != "ok":
                return None
        else:
            if not self.clear() and self.cooldown:
                self.wait_for_delivery()
                self.clear()
            self.wait_for_delivery()
        return NotImplemented


def delayed_cleanup(target, trace_id):
    """One retry for this retired attempt only. Never look up the chat's current preview."""
    cleared = target.clear()
    tracing.write_action("bridge", "bridge.preview_cleanup", "ok" if cleared else "error",
                         None if cleared else "cleanup_failed", trace_id, flood_limits=target.floods)


class Preview:
    def __init__(self, target, send_answer, trace_id, started):
        self.target, self.send_answer = target, send_answer
        self.trace_id, self.started = trace_id, started
        self.condition = threading.Condition()
        self.retry = None
        self.worker_cleaned = False
        self.closed = self.finished = self.cancelled = False
        self.paused = self.sending = False
        self.text = self.answer = ""
        self.first = self.last = self.message = None
        self.stats = dict(updates=0, failures=0)
        self.worker = None

    def start(self, retried=False):
        with self.condition:
            if not self.closed:
                worker = threading.Thread(target=self.run, args=(retried,), daemon=True)
                try:
                    worker.start()
                except RuntimeError:
                    self.stats["failures"] += 1
                else:
                    self.worker = worker

    def matches(self, token, message_id):
        return self.target.token == token and self.target.matches(message_id)

    def working(self, text):
        """A readiness notice in the preview keeps the private Stop control on screen."""
        with self.condition:
            if not self.closed and not self.paused:
                self.text = text
                self.condition.notify()

    def progress(self, text):
        self.publish("progress", text)

    def answer_delta(self, text, *, message=None):
        self.publish("answer", text, message)

    def invalidate(self, message):
        with self.condition:
            if message == self.message:
                self.text = self.answer = ""
                if self.first is self.last:
                    self.first = None
                self.last = self.message = None
                self.condition.notify()

    def publish(self, kind, text, message=None):
        with self.condition:
            if self.closed or self.paused:
                return
            elapsed = int((time.monotonic() - self.started) * 1000)
            if kind == "answer":
                if message != self.message:
                    self.answer = ""
                # The reader bounds the candidate. Only the display copy below
                # may have an ellipsis that isn't part of the final answer.
                self.answer += text
                text = self.answer
            # Numbered messages have no phase until we see the parsed final.
            # Keep the time of the first fragment as the candidate grows.
            continuing = message is not None and message == self.message
            self.message = message
            if kind == "progress" or message is not None:
                first = self.first is None or (continuing and self.first is self.last)
                self.last = (" ".join(text.split()), self.last[1] if continuing else elapsed)
                if first:
                    self.first = self.last
                self.stats.setdefault("first_progress_ms", elapsed)
            else:
                self.stats.setdefault("first_answer_ms", elapsed)
            self.text = clip_units(text, telegram_api.TG_LIMIT)
            self.condition.notify()

    def resolved(self, reply):
        """Completed assistant messages have no phase. Match the parsed final before counting them."""
        if not reply:
            return
        final = " ".join(reply.split())
        with self.condition:
            elapsed = int((time.monotonic() - self.started) * 1000)
            if self.last and (self.last[0] == final or (self.message and final.startswith(self.last[0]))):
                elapsed = self.last[1]
                if self.first is self.last:
                    self.stats.pop("first_progress_ms", None)
            if self.first and self.first[0] == final:
                self.stats.pop("first_progress_ms", None)
                elapsed = self.first[1]
            self.stats.setdefault("first_answer_ms", elapsed)

    def schedule(self, delay, retried):
        self.retry = threading.Timer(delay, self.start, (retried,))
        self.retry.daemon = True
        self.retry.start()

    def run(self, retried=False):
        # A quiet model still needs a Stop control. A fast first note can start delivery early.
        due, last, sent = time.monotonic() + WORKING_DELAY_S, None, 0
        try:
            while True:
                with self.condition:
                    while not self.closed:
                        text = self.text or WORKING
                        if self.paused and text != last:
                            text = WORKING
                        if self.paused and self.target.message:
                            return  # the group's existing button persists without refresh
                        if last is None:
                            delay = 0 if self.text and not self.paused else due - time.monotonic()
                        elif last != text:
                            delay = sent + self.target.interval - time.monotonic()
                        elif self.target.refresh:
                            delay = sent + self.target.refresh - time.monotonic()
                        else:
                            delay = None
                        if delay is not None and delay <= 0:
                            cooldown = self.target.cooldown - time.monotonic()
                            if cooldown > 0:
                                self.schedule(cooldown, retried)
                                return
                            self.sending = True
                            break
                        self.condition.wait(delay)
                    if self.closed:
                        return
                try:
                    decision, displayed = self.target.update(text, retried=retried)
                finally:
                    with self.condition:
                        self.sending = False
                        self.condition.notify_all()
                if decision.outcome != "ok":
                    self.stats["failures"] += 1
                    with self.condition:
                        if not self.closed and decision.retry:
                            self.schedule(decision.delay or self.target.interval, True)
                    return
                retried = False
                self.stats["updates"] += 1
                last, sent = displayed, time.monotonic()
        except Exception:  # noqa: BLE001
            self.stats["failures"] += 1
        finally:
            self.worker_cleaned = self.cancelled
            if self.worker_cleaned:
                self.cleanup()

    def cleanup(self):
        cleared = self.target.clear()
        if cleared:
            return
        if cleared is False:
            self.stats["failures"] += 1
        if self.target.cooldown:
            delay = max(0, self.target.cooldown - time.monotonic())
            retry = threading.Timer(delay, delayed_cleanup, (self.target, self.trace_id))
            retry.daemon = True
            retry.start()

    def cancel(self):
        """Called under the bridge lock. Never wait for a network operation here."""
        with self.condition:
            self.closed = self.cancelled = True
            self.condition.notify()

    def pause(self):
        """Drop queued progress. Still publish Working or renew an existing private draft."""
        with self.condition:
            self.paused = True
            self.condition.notify_all()
            self.condition.wait_for(lambda: not self.sending, timeout=1.75)
        self.target.delivery.wait()

    def supersede(self):
        """The old token remains active until cleanup and its bounded retry finish."""
        self.close()
        if not self.worker_cleaned:
            cleared = self.target.clear()
            if not cleared and self.target.cooldown:
                if self.target.delivery.wait():
                    self.cleanup()
                else:
                    delayed_cleanup(self.target, self.trace_id)
                    self.target.delivery.wait()
            elif not cleared:
                self.stats["failures"] += 1
        self.record("superseded")

    def abort(self, reason):
        if not self.finished:
            self.cancel()
            self.close()
            self.record(reason)

    def close(self):
        with self.condition:
            self.closed = True
            if self.retry:
                self.retry.cancel()
            self.condition.notify()
        if self.worker is None:
            return
        self.worker.join(1.75)
        if self.worker.is_alive():
            self.cancel()
            self.stats["failures"] += 1
        elif self.cancelled and not self.worker_cleaned:
            self.cleanup()

    def record(self, reason=None):
        self.finished = True
        failed = self.stats["failures"] > 0
        tracing.write_action("bridge", "bridge.preview", "error" if failed else "ok",
                             "preview_failed" if failed else None, self.trace_id,
                             cancelled=reason == "owner_stop", superseded=reason == "superseded",
                             flood_limits=self.target.floods, **self.stats)

    def finalize(self, destination, text, **options):
        self.close()
        replace = bool(self.target.message)

        def send_part(params, send):
            nonlocal replace
            if replace:
                result = self.target.replace(params)
                status = telegram_failures.decide("edit", result, formatted=bool(params.get("parse_mode")))
                if status.outcome == "plain":
                    return result
                replace = False
                if not status.ok:
                    self.stats["failures"] += 1
                if result is not NotImplemented:
                    return result
            result = send(self.target.send_flood)
            if telegram_failures.decide("create", result).delay:
                self.stats["failures"] += 1
            return result

        try:
            self.target.wait_for_delivery()
            if self.cancelled:
                return None
            return self.send_answer(destination, text, send_part=send_part, **options)
        finally:
            self.record()
