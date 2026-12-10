"""Minimal Bot API client for the host's Telegram adapter."""

import http.client
import json
import uuid
import urllib.error
import urllib.request

from chat import telegram_format
from chat.telegram_failures import chat_failure_reason
from host_config import log  # noqa: F401  (same directory)

TG_LIMIT = 4000  # Telegram caps messages at 4096 characters
UNAVAILABLE_TEXT = ("chat not found", "bot was kicked", "bot is not a member", "chat was deleted", "bot was blocked",
                    "user is deactivated")
# A send can also fail while the chat still exists.
GONE_TEXT = UNAVAILABLE_TEXT + ("have no rights to send", "not enough rights to send", "chat_write_forbidden",
                                "upgraded to a supergroup")


def chat_unavailable(answer):
    """Whether Telegram explicitly says a chat can't be reached by the bot."""
    return (isinstance(answer, dict) and not answer.get("ok") and answer.get("error_code") in (400, 403)
            and any(text in str(answer.get("description") or "").lower() for text in UNAVAILABLE_TEXT))


def chat_gone(answer):
    """Telegram's refusal of a send -> (reason, new chat id or None) when the chat is gone or unusable (chat not
    found, bot kicked / not a member / blocked, no right to post, a group migrated to a supergroup: the new id),
    else None (sent, unreachable, or a problem with the message itself)."""
    if not isinstance(answer, dict) or answer.get("ok"):
        return None
    desc = " ".join(str(answer.get("description") or "").split())[:200]
    new = (answer.get("parameters") or {}).get("migrate_to_chat_id")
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


def private_group_failure(tg, chat, owner):
    """Reason the existing owner-and-bot check failed, or None when it passed."""
    try:
        answer = tg.call("getChatMember", chat_id=int(chat), user_id=int(owner))
        member = membership_status(answer)
        if member is False:
            return "owner_absent"
        if member is None:
            return chat_failure_reason(answer)
        answer = tg.call("getChatMemberCount", chat_id=int(chat))
    except Exception:  # noqa: BLE001
        return "check_failed"
    if isinstance(answer, dict) and answer.get("ok"):
        count = answer.get("result")
        return None if type(count) is int and count == 2 else "check_failed"
    return chat_failure_reason(answer)


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"

    def call(self, method, **params):
        """-> the Bot API's JSON answer ({"ok": false, "description": ...} on a refusal such as
        HTTP 400 "can't parse entities"), or None when Telegram couldn't be reached."""
        req = urllib.request.Request(f"{self.base}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=20).read())
        except urllib.error.HTTPError as e:  # Telegram explains refusals in the JSON body
            try:
                answer = json.loads(e.read())
            except Exception:  # noqa: BLE001  (unreadable body: IncompleteRead, OSError, not JSON)
                answer = None
            if not isinstance(answer, dict):
                answer = {"ok": False, "description": f"HTTP {e.code}"}
            log(f"telegram {method} failed: {answer.get('description') or e.code}")
            return answer
        except Exception as e:  # noqa: BLE001
            log(f"telegram {method} failed: {e}")
            return None

    def send(self, chat_id, text, reply_to=None, buttons=None, markdown=False, silent=False, title=None,
             errors=None, sent=None):
        """buttons: [(label, callback_data), ...] as one row of inline buttons on the last part (or a list of
        such rows).
        markdown=True (agent replies): the text is Markdown, sent as Telegram HTML split between
        blocks (lib/chat/telegram_format.py); a part Telegram refuses goes again as its plain Markdown.
        silent=True: disable_notification (no sound/alert). title (default: not markdown): the first
        line is the system message's title, sent bold (telegram_format "System messages").
        errors: a list that gets each refused or failed call's answer (dict, or None when unreachable); a chat
        that's gone (chat_gone) stops the send at once.
        sent: a list that gets each delivered part as {"id", "text", "html"} (html: sent with parse_mode HTML),
        so the bridge can append a line to its last part later (edit_text; the idle notice, lib/chat/chat_idle.py).
        -> the sent parts' message_ids
        (the bridge indexes them, lib/chat/conversations.py); [] when nothing got through."""
        text = text.strip() or "(empty reply)"
        title = not markdown if title is None else title
        if markdown:
            parts = telegram_format.chunks(text, TG_LIMIT)
        else:
            # Between blocks (a list's cards), then lines: a long /jobs list arrives as whole cards.
            parts = [(None, p) for p in telegram_format.split_messages(text, TG_LIMIT)]
        ids = []

        class Gone(Exception):
            pass

        def call(params, **extra):
            if silent:
                params["disable_notification"] = True
            answer = self.call("sendMessage", **params, **extra)
            mid = ((answer or {}).get("result") or {}).get("message_id") if (answer or {}).get("ok") else None
            if mid:
                ids.append(mid)
                if sent is not None:
                    sent.append({"id": mid, "text": params.get("text"), "html": extra.get("parse_mode") == "HTML"})
            elif errors is not None:
                errors.append(answer)
            if chat_gone(answer):
                raise Gone(answer)
            return answer

        try:
            self._send_parts(parts, chat_id, reply_to, buttons, title, call)
        except Gone as e:
            log(f"telegram: chat {chat_id} can't be used ({chat_gone(e.args[0])[0]}); rest not sent")
        return ids

    def _send_parts(self, parts, chat_id, reply_to, buttons, title, call):
        for n, (html, plain) in enumerate(parts):
            first, last = n == 0, n == len(parts) - 1
            if html is not None:
                answer = call(self._message(chat_id, html, reply_to if first else None,
                                            buttons if last else None), parse_mode="HTML")
                if answer is None or answer.get("ok"):  # None: unreachable, plain text wouldn't get through either
                    continue
                log(f"telegram refused the HTML ({answer.get('description')}); sending that part as plain text")
            pieces = [plain[i:i + TG_LIMIT] for i in range(0, len(plain), TG_LIMIT)] or ["(empty reply)"]
            for k, piece in enumerate(pieces):
                bold = title and html is None and first and k == 0 and telegram_format.title_entities(piece)
                call(self._message(chat_id, piece, reply_to if first and k == 0 else None,
                                   buttons if last and k == len(pieces) - 1 else None),
                     **({"entities": bold} if bold else {}))

    def edit(self, chat_id, message_id, text):
        """Replace a system message's text (first line bold, as send() makes it) and remove its buttons
        (lib/devjobs/pr_sync.py marks an out-of-date card). -> True when Telegram took it."""
        params = {"chat_id": chat_id, "message_id": message_id, "text": text[:TG_LIMIT],
                  "disable_web_page_preview": True, "reply_markup": {"inline_keyboard": []}}
        bold = telegram_format.title_entities(params["text"])
        if bold:
            params["entities"] = bold
        answer = self.call("editMessageText", **params)
        return bool(answer and answer.get("ok"))

    def edit_text(self, chat_id, message_id, text, html=False, buttons=None):
        """Replace a message's text as it was sent (html: parse_mode HTML, else plain) with these buttons
        (default: none). Keeps formatting only when the caller passes it the way it was sent (send(sent=...)).
        -> True when Telegram took it."""
        params = self._message(chat_id, text, buttons=buttons)
        params["message_id"] = message_id
        if not buttons:
            params["reply_markup"] = {"inline_keyboard": []}
        answer = self.call("editMessageText", **params, **({"parse_mode": "HTML"} if html else {}))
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
