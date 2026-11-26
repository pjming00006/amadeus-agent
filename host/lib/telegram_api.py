"""Minimal Telegram Bot API client for the chat bridge and dev jobs (host side, outbound only)."""

import json
import urllib.request

TG_LIMIT = 4000  # Telegram caps messages at 4096 characters


def log(msg):
    print(msg, flush=True)


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}"

    def call(self, method, **params):
        req = urllib.request.Request(f"{self.base}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=20).read())
        except Exception as e:  # noqa: BLE001
            log(f"telegram {method} failed: {e}")
            return None

    def send(self, chat_id, text, reply_to=None, buttons=None):
        """buttons: [(label, callback_data), ...] as one row of inline buttons on the last part."""
        text = text.strip() or "(empty reply)"
        for i in range(0, len(text), TG_LIMIT):
            params = {"chat_id": chat_id, "text": text[i:i + TG_LIMIT], "disable_web_page_preview": True}
            if reply_to and i == 0:
                params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
            if buttons and i + TG_LIMIT >= len(text):
                params["reply_markup"] = {"inline_keyboard": [
                    [{"text": label, "callback_data": data} for label, data in buttons]]}
            self.call("sendMessage", **params)

    def typing_while(self, chat_id, stop):
        while not stop.wait(0):
            self.call("sendChatAction", chat_id=chat_id, action="typing")
            stop.wait(4.5)
