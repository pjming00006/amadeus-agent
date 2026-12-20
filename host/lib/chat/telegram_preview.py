"""Telegram live replies. One latest value per attempt, one writer, no queue of edits."""

import secrets
import threading
import time

from chat import telegram_api
from chat.notice_format import BUTTON
from ra_common.text import clip_units
from tracing import tracing


class Private:
    interval, refresh = 1.05, 20  # the ephemeral draft expires after 30 seconds
    message = None

    def __init__(self, client, chat):
        self.client, self.chat = client, chat
        self.token = str(secrets.randbelow(2**31 - 1) + 1)

    def update(self, text):
        result = self.client.preview_call("sendMessageDraft", chat_id=self.chat, draft_id=int(self.token),
                                          text=text, can_stop=True)
        return bool(result and result.get("ok"))

    def clear(self):
        # A native Stop dismisses the draft. A normal send (including /new) supersedes it.
        return True


class Group:
    interval, refresh = 3.5, None  # stay below 20 updates/minute in a group

    def __init__(self, client, chat, reply_to):
        self.client, self.chat, self.reply_to = client, chat, reply_to
        self.token = secrets.token_hex(12)
        self.message = None

    def request(self, method, **params):
        try:
            result = self.client.preview_call(method, **params)
            return result if isinstance(result, dict) else {}
        except Exception:  # noqa: BLE001 (the final send must not depend on the preview transport)
            return {}

    def update(self, text):
        buttons = [(BUTTON["stop_reply"], f"chat:stop:{self.token}")]
        params = telegram_api.Telegram._message(self.chat, text, self.reply_to if not self.message else None, buttons)
        if self.message:
            result = self.request("editMessageText", message_id=self.message, **params)
            return bool(result.get("ok"))
        result = self.request("sendMessage", disable_notification=True, **params)
        if result.get("ok"):
            self.message = result["result"]["message_id"]
        return bool(self.message)

    def clear(self):
        if not self.message:
            return True
        params = dict(chat_id=self.chat, message_id=self.message)
        if self.request("deleteMessage", **params).get("ok"):
            return True
        return bool(self.request("editMessageReplyMarkup", **params, reply_markup={"inline_keyboard": []}).get("ok"))

    def replace(self, params):
        """Retry an ambiguous edit only against the same id. A new send needs a definite refusal."""
        params.pop("reply_parameters", None)
        params.setdefault("reply_markup", {"inline_keyboard": []})
        for attempt in range(2):
            result = self.request("editMessageText", message_id=self.message, **params)
            if result.get("ok") or (result.get("error_code") == 400
                                    and "message is not modified" in str(result.get("description")).lower()):
                return {"ok": True, "result": {"message_id": self.message}}
            if attempt == 0 and result.get("error_code") in (400, 403, 429):
                self.clear()
                return NotImplemented
        # Lost responses: only a confirmed deletion makes another persistent send safe.
        if self.request("deleteMessage", chat_id=self.chat, message_id=self.message).get("ok"):
            return NotImplemented
        return None


class Preview:
    def __init__(self, target, send_answer, trace_id, started):
        self.target, self.send_answer = target, send_answer
        self.trace_id, self.started = trace_id, started
        self.condition = threading.Condition()
        self.worker_cleaned = False
        self.closed = self.finished = self.cancelled = False
        self.text = self.answer = ""
        self.stats = dict(updates=0, failures=0)
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()

    def matches(self, token, message_id):
        return (not self.closed and self.target.token == token
                and self.target.message == message_id and (message_id is not None or isinstance(self.target, Private)))

    def progress(self, text):
        self.publish("progress", text)

    def answer_delta(self, text):
        self.publish("answer", text)

    def publish(self, kind, text):
        with self.condition:
            if self.closed:
                return
            self.stats.setdefault(f"first_{kind}_ms", int((time.monotonic() - self.started) * 1000))
            if kind == "answer":
                self.answer = clip_units(self.answer + text, telegram_api.TG_LIMIT)
                text = self.answer
            self.text = clip_units(text, telegram_api.TG_LIMIT)
            self.condition.notify()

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
            if self.worker_cleaned and not self.target.clear():
                self.stats["failures"] += 1

    def cancel(self):
        """Called under the bridge lock. Never wait for a network operation here."""
        with self.condition:
            self.closed = self.cancelled = True
            self.condition.notify()

    def abort(self):
        if not self.finished:
            self.cancel()
            self.close()
            self.record()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.worker.join(1.75)
        if self.worker.is_alive():
            self.cancel()
            self.stats["failures"] += 1
        elif self.cancelled and not self.worker_cleaned:
            if not self.target.clear():
                self.stats["failures"] += 1
        self.finished = True

    def record(self):
        failed = self.stats["failures"] > 0
        tracing.write_action("bridge", "bridge.preview", "error" if failed else "ok",
                             "preview_failed" if failed else None, self.trace_id,
                             cancelled=self.cancelled, **self.stats)

    def finalize(self, destination, text, **options):
        self.stats.setdefault("first_answer_ms", int((time.monotonic() - self.started) * 1000))
        self.close()

        def edit(params):
            result = self.target.replace(params)
            if result is None or result is NotImplemented:
                self.stats["failures"] += 1
            return result

        try:
            if self.cancelled or not self.target.message:
                return None
            return self.send_answer(destination, text, edit_first=edit, **options)
        finally:
            self.record()
