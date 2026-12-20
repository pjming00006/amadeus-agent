"""Telegram live replies. One latest value per attempt, one writer, no queue of edits."""

import secrets
import threading
import time

from chat import telegram_api
from chat.notice_format import BUTTON
from ra_common.text import clip_units
from tracing import tracing


class Target:
    """A preview refusal must not trigger more requests during a flood-control interval."""
    cooldown = 0
    floods = 0

    def flooded(self, result):
        if not result or result.get("ok") or result.get("error_code") != 429:
            return False
        params = result.get("parameters")
        delay = params.get("retry_after") if isinstance(params, dict) else None
        self.cooldown = time.monotonic() + (delay if type(delay) is int and delay > 0 else 1)
        self.floods += 1
        return True

    def request(self, method, **params):
        try:
            result = self.client.preview_call(method, **params)
            if not isinstance(result, dict):
                return {}
            self.flooded(result)
            return result
        except Exception:  # noqa: BLE001 (the final send must not depend on the preview transport)
            return {}

    def wait_for_delivery(self):
        """Only the committed reply waits here, outside the bridge lock and preview worker."""
        wait = self.cooldown - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.cooldown = 0


class Private(Target):
    interval, refresh = 1.05, 20  # the ephemeral draft expires after 30 seconds
    message = None

    def __init__(self, client, chat):
        self.client, self.chat = client, chat
        self.token = str(secrets.randbelow(2**31 - 1) + 1)

    def update(self, text):
        result = self.request("sendMessageDraft", chat_id=self.chat, draft_id=int(self.token),
                              text=text, can_stop=True)
        return bool(result and result.get("ok"))

    def matches(self, message_id):
        return message_id is None

    def clear(self):
        # A native Stop dismisses the draft. A normal send (including /new) supersedes it.
        return True


class Group(Target):
    interval, refresh = 3.5, None  # stay below 20 updates/minute in a group

    def __init__(self, client, chat, reply_to):
        self.client, self.chat, self.reply_to = client, chat, reply_to
        self.token = secrets.token_hex(12)
        self.message = None
        self.pending = False
        self.lock = threading.Lock()

    def matches(self, message_id):
        # Only called after owner, chat and attempt token match. A callback can
        # arrive before the send response, or be our only proof of delivery.
        if type(message_id) is not int or message_id <= 0:
            return False
        with self.lock:
            if self.pending and self.message is None:
                self.message = message_id
            return self.message == message_id

    def update(self, text):
        buttons = [(BUTTON["stop_reply"], f"chat:stop:{self.token}")]
        params = telegram_api.Telegram._message(self.chat, text, self.reply_to if not self.message else None, buttons)
        if self.message:
            result = self.request("editMessageText", message_id=self.message, **params)
            return bool(result.get("ok"))
        with self.lock:
            self.pending = True
        result = self.request("sendMessage", disable_notification=True, **params)
        with self.lock:
            if result.get("ok"):
                self.message = result["result"]["message_id"]
            if self.message or result.get("error_code") in (400, 403, 429):
                self.pending = False
            return bool(self.message)

    def clear(self):
        """None means a prior flood limit prevented even attempting cleanup."""
        if not self.message:
            return True
        if self.cooldown > time.monotonic():
            return None
        self.cooldown = 0
        params = dict(chat_id=self.chat, message_id=self.message)
        if self.request("deleteMessage", **params).get("ok"):
            return True
        if self.cooldown > time.monotonic():
            return False
        return bool(self.request("editMessageReplyMarkup", **params, reply_markup={"inline_keyboard": []}).get("ok"))

    def replace(self, params):
        """Retry an ambiguous edit only against the same id. A new send needs a definite refusal."""
        params.pop("reply_parameters", None)
        params.setdefault("reply_markup", {"inline_keyboard": []})
        ambiguous = False
        for attempt in range(2):
            result = self.request("editMessageText", message_id=self.message, **params)
            if result.get("ok") or (result.get("error_code") == 400
                                    and "message is not modified" in str(result.get("description")).lower()):
                return {"ok": True, "result": {"message_id": self.message}}
            code = result.get("error_code")
            if code == 429:
                self.wait_for_delivery()
                if not attempt:
                    continue
            if not ambiguous and code in (400, 403, 429):
                if not self.clear() and self.cooldown:
                    self.wait_for_delivery()
                    self.clear()
                self.wait_for_delivery()
                return NotImplemented
            ambiguous = True
        # Lost responses: only a confirmed deletion makes another persistent send safe.
        deletion = self.request("deleteMessage", chat_id=self.chat, message_id=self.message)
        if deletion.get("error_code") == 429:
            return deletion
        if deletion.get("ok"):
            return NotImplemented
        return None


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
        self.worker_cleaned = False
        self.closed = self.finished = self.cancelled = False
        self.text = self.answer = ""
        self.first = self.last = None
        self.stats = dict(updates=0, failures=0)
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()

    def matches(self, token, message_id):
        return not self.closed and self.target.token == token and self.target.matches(message_id)

    def progress(self, text):
        self.publish("progress", text)

    def answer_delta(self, text):
        self.publish("answer", text)

    def publish(self, kind, text):
        with self.condition:
            if self.closed:
                return
            elapsed = int((time.monotonic() - self.started) * 1000)
            self.stats.setdefault(f"first_{kind}_ms", elapsed)
            if kind == "answer":
                self.answer = clip_units(self.answer + text, telegram_api.TG_LIMIT)
                text = self.answer
            else:
                self.last = (" ".join(text.split()), elapsed)
                self.first = self.first or self.last
            self.text = clip_units(text, telegram_api.TG_LIMIT)
            self.condition.notify()

    def resolved(self, reply):
        """Completed assistant messages have no phase. Match the parsed final before counting them."""
        if not reply:
            return
        final = " ".join(reply.split())
        with self.condition:
            elapsed = int((time.monotonic() - self.started) * 1000)
            if self.last and self.last[0] == final:
                elapsed = self.last[1]
            if self.first and self.first[0] == final:
                self.stats.pop("first_progress_ms", None)
                elapsed = self.first[1]
            self.stats.setdefault("first_answer_ms", elapsed)

    def run(self):
        # A quiet model still needs a Stop control. Give a fast first note a chance to replace the placeholder.
        due, last, sent = time.monotonic() + 0.5, None, 0
        try:
            while True:
                with self.condition:
                    while not self.closed:
                        text = self.text or "⏳ Working…"
                        if last is None:
                            delay = 0 if self.text else due - time.monotonic()
                        elif last != text:
                            delay = sent + self.target.interval - time.monotonic()
                        elif self.target.refresh:
                            delay = sent + self.target.refresh - time.monotonic()
                        else:
                            delay = None
                        if delay is not None and delay <= 0:
                            break
                        self.condition.wait(delay)
                    if self.closed:
                        return
                if not self.target.update(text):
                    self.stats["failures"] += 1
                    return
                self.stats["updates"] += 1
                last, sent = text, time.monotonic()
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

    def abort(self, reason):
        if not self.finished:
            self.cancel()
            self.close()
            self.record(reason)
        return self.target.cooldown

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.worker.join(1.75)
        if self.worker.is_alive():
            self.cancel()
            self.stats["failures"] += 1
        elif self.cancelled and not self.worker_cleaned:
            self.cleanup()
        self.finished = True

    def record(self, reason=None):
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
                replace = False
                result = self.target.replace(params)
                if result is NotImplemented or not result or not result.get("ok"):
                    self.stats["failures"] += 1
                if result is not NotImplemented:
                    return result
            # A definite refusal permits one retry of this send only. An ambiguous
            # edit or send must never turn into another persistent copy.
            result = send()
            if self.target.flooded(result):
                self.target.wait_for_delivery()
                result = send()
                if self.target.flooded(result):
                    self.stats["failures"] += 1
            return result

        try:
            self.target.wait_for_delivery()
            if self.cancelled:
                return None
            return self.send_answer(destination, text, send_part=send_part, **options)
        finally:
            self.record()
