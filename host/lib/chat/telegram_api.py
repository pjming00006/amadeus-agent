"""Minimal Bot API client for the host's Telegram adapter."""

import http.client
import json
import uuid
import urllib.error
import urllib.request

from chat import telegram_failures, telegram_format
from host_config import log  # noqa: F401  (same directory)
from ra_common.text import clip_units
from ra_common.user_settings import CHAT_MESSAGE

TG_LIMIT = CHAT_MESSAGE  # Telegram caps messages at 4096 characters
UNAVAILABLE_TEXT = ("chat not found", "bot was kicked", "bot is not a member", "chat was deleted", "bot was blocked",
                    "user is deactivated")
# A send can also fail while the chat still exists.
GONE_TEXT = UNAVAILABLE_TEXT + ("have no rights to send", "not enough rights to send", "chat_write_forbidden",
                                "upgraded to a supergroup")


def chat_unavailable(answer):
    """Whether Telegram explicitly says a chat can't be reached by the bot."""
    return (isinstance(answer, dict) and not answer.get("ok") and answer.get("error_code") in (400, 403)
            and any(text in str(answer.get("description") or "").lower() for text in UNAVAILABLE_TEXT))


def migration_target(answer):
    """Return the new chat ID from a refused Bot API response."""
    if isinstance(answer, dict) and not answer.get("ok"):
        return (answer.get("parameters") or {}).get("migrate_to_chat_id")
    return None


def chat_gone(answer):
    """Telegram's refusal of a send -> (reason, new chat id or None) when the chat is gone or unusable (chat not
    found, bot kicked / not a member / blocked, no right to post, a group migrated to a supergroup: the new id),
    else None (sent, unreachable, or a problem with the message itself)."""
    if not isinstance(answer, dict) or answer.get("ok"):
        return None
    desc = " ".join(str(answer.get("description") or "").split())[:200]
    new = migration_target(answer)
    if new:
        return desc or "the group became a supergroup", str(new)
    if answer.get("error_code") == 403 or any(t in desc.lower() for t in GONE_TEXT):
        return desc or "forbidden", None
    return None


def membership_status(answer):
    """True/False for a known membership, None if Telegram couldn't check."""
    member = (answer.get("result") or {}) if isinstance(answer, dict) and answer.get("ok") else {}
    if not isinstance(member, dict):
        return None
    status = member.get("status")
    if status in ("left", "kicked") or (status == "restricted" and member.get("is_member") is False):
        return False
    if status in ("creator", "administrator", "member", "restricted"):
        return True
    return None


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"

    def call(self, method, **params):
        """-> the Bot API's JSON answer ({"ok": false, "description": ...} on a refusal such as
        HTTP 400 "can't parse entities"), or None when Telegram couldn't be reached."""
        return self._request(method, params)

    def preview_call(self, method, **params):
        """A short, silent request. Never log a response body, URL or preview text."""
        return self._request(method, params, preview=True)

    def _request(self, method, params, preview=False):
        req = urllib.request.Request(f"{self.base}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            answer = json.loads(urllib.request.urlopen(req, timeout=1.5 if preview else 20).read())
            return answer if isinstance(answer, dict) else None
        except urllib.error.HTTPError as e:  # Telegram explains refusals in the JSON body
            try:
                answer = json.loads(e.read())
            except Exception:  # noqa: BLE001  (unreadable body: IncompleteRead, OSError, not JSON)
                answer = None
            if e.code >= 500 or not isinstance(answer, dict):
                answer = {"ok": False, "description": f"HTTP {e.code}"}
            if not preview:
                log(f"telegram {method} failed: HTTP {e.code}")
            return answer
        except Exception as e:  # noqa: BLE001
            if not preview:
                log(f"telegram {method} failed: {type(e).__name__}")
            return None

    def _with_entities(self, method, *, flood=None, **params):
        """HTML fallback can split the part, so the chunk renderer handles that case."""
        operation = "edit" if "message_id" in params else "create"

        def request():
            if operation == "edit":  # existing notice and card edits stay single-shot
                return self.call(method, **params)
            return telegram_failures.deliver(operation, lambda: self.call(method, **params), flood=flood)

        answer = request()
        if telegram_failures.decide(operation, answer, formatted=bool(params.get("entities"))).outcome == "plain":
            del params["entities"]
            return request()
        return answer

    def send(self, chat_id, text, reply_to=None, buttons=None, markdown=False, silent=False, title=None,
             errors=None, sent=None, lead=None, send_part=None):
        """buttons: [(label, callback_data), ...] as one row of inline buttons on the last part (or a list of
        such rows).
        markdown=True (agent replies): the text is Markdown, sent as Telegram HTML split between
        blocks (lib/chat/telegram_format.py). Use the safe plain version if Telegram refuses the HTML
        or if a URL only fits without HTML escaping.
        silent=True: disable_notification (no sound/alert). title (default: not markdown): the first
        line is the system message's title, sent bold (telegram_format "System messages").
        errors: a list that gets each refused or failed call's answer (dict, or None when unreachable); a chat
        that's gone (chat_gone) stops the send at once.
        sent: a list that gets each delivered part as {"id", "text", "html"} (html: sent with parse_mode HTML),
        so the bridge can append a line to its last part later (edit_text; the idle notice, lib/chat/chat_idle.py).
        When transcript text differs from a single delivered part, the first part carries it.
        It carries None if delivery is incomplete.
        lead (markdown only): a telegram_format.MessageChunk shown before the text (the process block,
        telegram_format.process_block), in the first part when both fit, else as a part of its own; the text's
        own parts stay as they are.
        send_part: a live reply can edit the first part or retry a refused part before it is indexed.
        -> the sent parts' message_ids
        (the bridge indexes them, lib/chat/conversations.py); [] when nothing got through."""
        detail = getattr(text, "detail", "") if not markdown else ""
        text = text.strip() or "(empty reply)"
        title = not markdown if title is None else title
        if markdown:
            parts = telegram_format.message_chunks(text, TG_LIMIT)
            if lead is not None:
                if parts[0].html is not None and telegram_format.size(lead.html + "\n\n" + parts[0].html) <= TG_LIMIT:
                    parts[0] = telegram_format.combine_parts([lead, parts[0]])
                else:
                    parts.insert(0, lead)
        else:
            # Between blocks (a list's cards), then lines: a long /jobs list arrives as whole cards.
            parts = [telegram_format.MessageChunk(None, p, "", "")
                     for p in telegram_format.split_messages(text, TG_LIMIT)]
        ids = []
        first_sent = len(sent) if sent is not None else 0

        class Incomplete(Exception):
            pass

        def call(params, **extra):
            if silent:
                params["disable_notification"] = True

            def send(flood=None):
                return self._with_entities("sendMessage", flood=flood, **params, **extra)

            answer = send_part({**params, **extra}, send) if send_part else send()
            html = extra.get("parse_mode") == "HTML"
            decision = telegram_failures.decide("create", answer, formatted=html)
            result = answer.get("result") if decision.outcome == "ok" else None
            mid = result.get("message_id") if isinstance(result, dict) else None
            if mid:
                ids.append(mid)
                if sent is not None:
                    sent.append({"id": mid, "text": params.get("text"), "html": html})
                return True
            if errors is not None:
                errors.append(answer)
            if decision.outcome == "plain":
                return False
            raise Incomplete  # Never advance past an unconfirmed part.

        try:
            expected, spans = self._send_parts(parts, chat_id, reply_to, buttons, title, call, detail)
            complete = len(ids) == expected
        except Incomplete:
            complete = False
        if sent is not None and ids:
            if not complete:
                sent[first_sent]["transcript_text"] = None
                sent[-1]["buttons"] = False  # stopped before the keyboard-bearing last part
            else:
                continuous = "".join(spans).removeprefix("\n\n") if markdown else text
                if len(ids) > 1 or continuous != sent[first_sent]["text"]:
                    sent[first_sent]["transcript_text"] = continuous
        return ids

    def _send_parts(self, parts, chat_id, reply_to, buttons, title, call, detail):
        expected, spans = 0, []
        for n, part in enumerate(parts):
            html, plain = part.html, part.plain
            first, last = n == 0, n == len(parts) - 1
            if html is not None:
                answer = call(self._message(chat_id, html, reply_to if first else None,
                                            buttons if last else None), parse_mode="HTML")
                if answer:
                    expected += 1
                    spans.append(part.transcript_html)
                    continue
                log("telegram refused HTML formatting, sending that part as plain text")
            pieces = list(telegram_format.plain_parts(plain or "(empty reply)", TG_LIMIT))
            expected += len(pieces)
            spans.append(part.transcript_plain)
            for k, piece in enumerate(pieces):
                params = self._message(chat_id, piece, reply_to if first and k == 0 else None,
                                       buttons if last and k == len(pieces) - 1 else None)
                entities = (telegram_format.notice_entities(piece, detail, title)
                            if html is None and first and k == 0 else [])
                call(params, **({"entities": entities} if entities else {}))
        return expected, spans

    def edit(self, chat_id, message_id, text):
        """Replace a system message's text (first line bold, as send() makes it) and remove its buttons
        (lib/devjobs/pr_sync.py marks an out-of-date card). -> True when Telegram took it."""
        shown = clip_units(text, TG_LIMIT)
        params = {"chat_id": chat_id, "message_id": message_id, "text": shown,
                  "disable_web_page_preview": True, "reply_markup": {"inline_keyboard": []}}
        bold = telegram_format.notice_entities(shown, getattr(text, "detail", ""))
        if bold:
            params["entities"] = bold
        answer = self._with_entities("editMessageText", **params)
        return bool(answer and answer.get("ok"))

    def edit_text(self, chat_id, message_id, text, html=False, buttons=None, *, entities=None):
        """Replace text and buttons (default: none), with HTML or the original message entities.
        -> True when Telegram took it."""
        params = self._message(chat_id, text, buttons=buttons)
        params["message_id"] = message_id
        if not buttons:
            params["reply_markup"] = {"inline_keyboard": []}
        if entities:
            params["entities"] = entities
        answer = self._with_entities("editMessageText", **params, **({"parse_mode": "HTML"} if html else {}))
        return bool(answer and answer.get("ok"))

    def edit_buttons(self, chat_id, message_id, buttons=None):
        """Set a message's buttons (send()'s buttons format; None: remove them), text untouched.
        -> True when Telegram took it."""
        markup = self._message(chat_id, "", buttons=buttons).get("reply_markup") or {"inline_keyboard": []}
        answer = self.call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id, reply_markup=markup)
        return bool(answer and answer.get("ok"))

    @staticmethod
    def _message(chat_id, text, reply_to=None, buttons=None):
        params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if buttons:
            rows = buttons if isinstance(buttons[0], list) else [buttons]  # one row, or a list of rows
            params["reply_markup"] = {"inline_keyboard": [
                [{"text": label, "callback_data": data} for label, data in row] for row in rows]}
        return params

    def typing_while(self, chat_id, stop):
        while not stop.wait(0):
            self.call("sendChatAction", chat_id=chat_id, action="typing")
            stop.wait(4.5)

    def download(self, file_id, out, limit):
        """getFile + download into the binary file object `out`, at most `limit` bytes.
        -> bytes written. Raises ValueError (too big, no file_path) or OSError (network).
        The URL holds the bot token: errors are re-raised without it."""
        r = self.call("getFile", file_id=file_id)
        info = (r or {}).get("result") or {}
        if not (r or {}).get("ok") or not info.get("file_path"):
            raise ValueError(f"getFile failed: {(r or {}).get('description') or 'no answer'}")
        if (info.get("file_size") or 0) > limit:
            raise ValueError(f"the file is {info['file_size']} bytes, over the {limit // (1024 * 1024)} MB limit")
        try:
            with urllib.request.urlopen(f"{self.file_base}/{info['file_path']}", timeout=60) as resp:
                total = 0
                want = info.get("file_size") or int(resp.headers.get("Content-Length") or 0)
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        if want and total != want:  # cut short: read() just returns b""
                            raise OSError(f"download incomplete ({total} of {want} bytes)")
                        return total
                    total += len(chunk)
                    if total > limit:
                        raise ValueError(f"the file is over the {limit // (1024 * 1024)} MB limit")
                    out.write(chunk)
        except urllib.error.URLError as e:
            raise OSError(f"download failed: {getattr(e, 'reason', e.__class__.__name__)}") from None
        except http.client.HTTPException as e:  # e.g. IncompleteRead; never echo the URL (token)
            raise OSError(f"download failed: {e.__class__.__name__}") from None

    def upload(self, method, chat_id, field, filename, data, mime="application/octet-stream", caption=None):
        """sendPhoto / sendDocument as multipart/form-data -> the Bot API's JSON answer (dict).
        Raises OSError on network trouble (message without the token)."""
        boundary = uuid.uuid4().hex
        safe = "".join("_" if c in '"\\\r\n' else c for c in filename)
        parts = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode()]
        if caption:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n".encode()
                         + caption.encode() + b"\r\n")
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{safe}\"\r\n"
                     f"Content-Type: {mime}\r\n\r\n".encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(f"{self.base}/{method}", data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:  # Telegram explains refusals in the JSON body
            try:
                return json.loads(e.read())
            except ValueError:
                return {"ok": False, "description": f"HTTP {e.code}"}
        except urllib.error.URLError as e:
            raise OSError(f"upload failed: {getattr(e, 'reason', e.__class__.__name__)}") from None
