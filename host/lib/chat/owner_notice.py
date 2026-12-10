"""Synchronous owner notices and the Telegram binding used by the host today."""

import mimetypes
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

import host_config
from chat import telegram_api, telegram_format
from chat.telegram_failures import chat_failure_reason
from chat.text_turn import Destination, MessageRef
from tracing import tracing

if TYPE_CHECKING:
    from chat.chat_delivery import Fallback

MAX_BYTES = 50 * 1024 * 1024
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_CAPTION = 1024
PHOTO_EXTENSIONS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
TEXT_LIMIT = telegram_api.TG_LIMIT


class DeliveryError(Exception):
    """The channel could not be configured or refused the delivery."""


@dataclass(frozen=True)
class Private:
    owner: str | int | None

    @classmethod
    def configured(cls, config, preferred=None):
        users = host_config.chat_users(config)
        if not users:
            raise DeliveryError("no Telegram owner configured (telegram_user_ids is empty)")
        return cls(preferred if preferred in users else users[0])


@dataclass(frozen=True)
class Origin:
    """A turn's channel destination or a chat reference from existing host state."""

    chat: Destination | str | int


@dataclass(frozen=True)
class Dev:
    default: str | int | None
    owner: str | int | None
    job_id: str


@dataclass(frozen=True)
class NamedGroup:
    title: str
    owner: str | int


@dataclass(frozen=True)
class SendFailure:
    reason: str
    code: str
    moved_to: str | None


@dataclass(frozen=True)
class Delivery:
    ids: list | None
    destination: Destination | None = None
    failure: SendFailure | None = None
    failed: bool = False
    reason: str | None = None
    moved_to: str | None = None
    fell_back: bool = False
    asked: str = ""
    fallback: "Fallback | None" = None

    @property
    def messages(self):
        return tuple(MessageRef(self.destination, str(mid)) for mid in self.ids or ())

    @property
    def chat_id(self):
        return self.destination.chat_id if self.destination else ""


@dataclass(frozen=True)
class CardResult:
    ok: bool
    message: MessageRef | None
    moved_to: int | None
    missing: bool
    definitively_refused: bool
    recheck_permission: bool
    description: str | None


@dataclass(frozen=True)
class ChatInfo:
    title: str | None
    has_pin: bool
    chat_id: int | None
    kind: str | None


@dataclass(frozen=True)
class ChatLookup:
    info: ChatInfo | None
    moved_to: int | None
    missing: bool
    recheck_permission: bool
    unavailable: bool


@dataclass(frozen=True)
class MemberInfo:
    present: bool | None
    can_pin: bool
    checked: bool
    moved_to: int | None
    description: str | None


def _chat(destination):
    if isinstance(destination, Private):
        return destination.owner
    if isinstance(destination, Origin):
        chat = destination.chat
        if isinstance(chat, Destination):
            if (chat.platform != "telegram" or chat.install_id != host_config.ra_name()
                    or chat.thread_id or chat.workspace_id):
                raise DeliveryError("unsupported owner notice destination")
            return int(chat.chat_id)
        return chat
    raise TypeError("expected a private or origin destination")


def _scope(chat):
    return Destination(host_config.ra_name(), "telegram", str(chat))


def _result(answer):
    result = answer.get("result") if isinstance(answer, dict) and answer.get("ok") else None
    return result if isinstance(result, dict) else None


def _migration(answer):
    if isinstance(answer, dict) and not answer.get("ok"):
        return (answer.get("parameters") or {}).get("migrate_to_chat_id")
    return None


def _card_result(answer, chat, *, edit=False, unpin=False):
    # Keep the distinction between a definite refusal and a send with no confirmed outcome.
    answer = answer if isinstance(answer, dict) else {}
    description = answer.get("description")
    desc = str(description or "").lower()
    missing = any(part in desc for part in ("message to edit not found", "message to pin not found",
                                           "message not found"))
    ok = (bool(answer.get("ok")) or (edit and "message is not modified" in desc)
          or (unpin and (missing or "message to unpin not found" in desc or "message is not pinned" in desc)))
    mid = (_result(answer) or {}).get("message_id")
    code = answer.get("error_code") or 0
    return CardResult(ok, MessageRef(_scope(chat), str(mid)) if mid else None,
                      _migration(answer), missing, 400 <= code < 500, code in (400, 403), description)


class TelegramNotices:
    """Bind the Telegram client at the entry point. Callers use logical destinations and delivery results."""

    def __init__(self, client):
        self._client = client

    def send_text(self, destination, text, *, trace_id=None, reply_to=None, buttons=None,
                  markdown=False, silent=False, title=None):
        """Send text with the usual notice title or light Markdown. Return references to delivered parts."""
        options = {"reply_to": reply_to, "buttons": buttons, "markdown": markdown, "silent": silent,
                   "title": title}
        if isinstance(destination, Dev):
            chat, fallback = self.dev_route(destination.default, destination.owner)
            if not chat:
                return Delivery([])
            return self.send_dev(chat, text, destination.owner, ("job", destination.job_id), fallback,
                                 trace_id=trace_id, **options)
        if isinstance(destination, NamedGroup):
            return self._send_named(destination, text, trace_id, options)
        chat = _chat(destination)
        errors = []
        ids = self._client.send(chat, text, errors=errors, **options)
        gone = telegram_api.chat_gone(errors[-1]) if errors and not ids else None
        failure = SendFailure(gone[0], chat_failure_reason(errors[-1]), gone[1]) if gone else None
        return Delivery(ids, _scope(chat), failure, bool(errors))

    def dev_route(self, default, owner):
        from chat import dev_chat

        return dev_chat.route(self, default, owner)

    def send_dev(self, chat, text, owner, what, fallback=None, *, trace_id=None, reply_to=None,
                 buttons=None, markdown=False, silent=False, title=None):
        """Use an already selected dev route, returning the actual destination and message references."""
        from chat import dev_chat

        return dev_chat.deliver(self, chat, text, owner, what, fallback, trace_id=trace_id, reply_to=reply_to,
                                buttons=buttons, markdown=markdown, silent=silent, title=title)

    def _send_named(self, destination, text, trace_id, options):
        from chat import chat_titles

        outcome, reason = "refused", "unknown_or_ambiguous_group"
        try:
            matches = set()
            checked = {}
            for cached_chat in chat_titles.known():
                chat = int(cached_chat)
                if chat in checked:
                    continue
                lookup = self.chat_info(Origin(chat))
                checked[chat] = lookup
                if lookup.moved_to is not None:
                    moved_to = lookup.moved_to
                    if type(moved_to) is not int or moved_to >= 0 or moved_to == chat:
                        reason = "title_unverified"
                        return Delivery([])
                    # Telegram upgrades a basic group once. Check the live supergroup under its new ID.
                    chat = moved_to
                    if chat not in checked:
                        checked[chat] = self.chat_info(Origin(chat))
                    lookup = checked[chat]
                if lookup.unavailable and lookup.moved_to is None:
                    continue
                info = lookup.info
                if (lookup.moved_to is not None or not info or info.chat_id != chat or not isinstance(info.title, str)
                        or info.kind not in ("group", "supergroup", "channel")):
                    reason = "title_unverified"
                    return Delivery([])
                if info.kind in ("group", "supergroup") and info.title == destination.title:
                    matches.add(str(chat))
            if len(matches) != 1:
                return Delivery([])
            chat, = matches
            target = Origin(chat)
            member = self.member_info(target, destination.owner, strict=True)
            if member.present is not True:
                reason = "membership_unverified"
                return Delivery([])
            outcome, reason = "error", "delivery_failed"
            result = self.send_text(target, text, **options)
            if result.messages:
                outcome, reason = "ok", None
            return result
        except Exception:  # noqa: BLE001  (a lookup failure leaves the destination unverified)
            if outcome == "error":
                raise
            outcome, reason = "error", "lookup_failed"
            return Delivery([])
        finally:
            trace_id = tracing.valid_trace_id(trace_id) or tracing.current_trace_id() or tracing.new_trace_id()
            tracing.write_action("owner_notice", "owner_notice.named_group", outcome, reason, trace_id)

    def edit_text(self, destination, message_id, text, *, html=False, buttons=None):
        return self._client.edit_text(_chat(destination), message_id, text, html=html, buttons=buttons)

    def edit_notice(self, message, text):
        return self._client.edit(_chat(Origin(message.destination)), int(message.message_id), text)

    def message_ref(self, destination, message_id):
        """Restore a reference from a previously saved chat and message ID."""
        return MessageRef(_scope(_chat(destination)), str(message_id))

    def typing_while(self, destination, stop):
        self._client.typing_while(_chat(destination), stop)

    def edit_buttons(self, destination, message_id):
        return self._client.edit_buttons(_chat(destination), message_id)

    def send_card(self, destination, text, *, html=False):
        # Pinning needs a single, unsplit send and the exact outcome of that request.
        chat = int(_chat(destination))
        formatting = {"parse_mode": "HTML"} if html else {"entities": telegram_format.title_entities(text)}
        answer = self._client.call("sendMessage", chat_id=chat, text=text, disable_web_page_preview=True,
                                   disable_notification=True, **formatting)
        return _card_result(answer, chat)

    def edit_card(self, destination, message_id, text, *, html=False, buttons=None):
        chat = int(_chat(destination))
        params = telegram_api.Telegram._message(chat, text, buttons=buttons)
        if html:
            answer = self._client.call("editMessageText", message_id=message_id, parse_mode="HTML", **params)
        else:
            params.setdefault("reply_markup", {"inline_keyboard": []})
            answer = self._client.call("editMessageText", message_id=message_id,
                                       entities=telegram_format.title_entities(text), **params)
        return _card_result(answer, chat, edit=True)

    def pin(self, destination, message_id):
        chat = int(_chat(destination))
        answer = self._client.call("pinChatMessage", chat_id=chat, message_id=message_id, disable_notification=True)
        return _card_result(answer, chat)

    def unpin(self, destination, message_id, *, missing_ok=False):
        chat = int(_chat(destination))
        answer = self._client.call("unpinChatMessage", chat_id=chat, message_id=message_id)
        return _card_result(answer, chat, unpin=missing_ok)

    def chat_info(self, destination):
        chat = int(_chat(destination))
        answer = self._client.call("getChat", chat_id=chat)
        result = _result(answer)
        info = None
        if result is not None:
            info = ChatInfo(result.get("title"), bool(result.get("pinned_message")),
                            result.get("id"), result.get("type"))
        status = _card_result(answer, chat)
        return ChatLookup(info, status.moved_to, status.missing, status.recheck_permission,
                          telegram_api.chat_unavailable(answer))

    def bot_id(self):
        return (_result(self._client.call("getMe")) or {}).get("id")

    def member_info(self, destination, user_id, *, strict=False, bot=False):
        answer = self._client.call("getChatMember", chat_id=int(_chat(destination)), user_id=int(user_id))
        answer = answer if isinstance(answer, dict) else {}
        member = _result(answer) or {}
        present = telegram_api.membership_status(answer)
        if strict and member.get("status") == "restricted":
            present = member.get("is_member") is True
        if bot and telegram_api.chat_gone(answer):
            present = False
        can_pin = member.get("status") == "administrator" and member.get("can_pin_messages") is True
        return MemberInfo(present, can_pin, bool(answer.get("ok")), _migration(answer),
                          answer.get("description"))

    def private_group_failure(self, destination, owner):
        return telegram_api.private_group_failure(self._client, _chat(destination), owner)

    def _upload_file(self, destination, method, field, name, data, mime, caption):
        answer = self._client.upload(method, _chat(destination), field, name, data, mime, caption)
        if not (answer or {}).get("ok"):
            raise DeliveryError(f"Telegram refused it: {(answer or {}).get('description') or 'no answer'}")


def telegram_channel(config, ssm):
    """Bind the host chat config to the Telegram adapter."""
    return TelegramNotices(telegram_api.Telegram(host_config.bot_token(config, ssm)))


def worker_channel():
    """Return the configured notice sender and default private chat, if available."""
    try:
        if not host_config.instance_policy().telegram_clients_enabled():
            return None, None
        ssm = host_config.aws_client("ssm")
        try:
            config = host_config.chat_config(ssm)
        except ssm.exceptions.ParameterNotFound:
            return None, None
        if config:
            users = host_config.chat_users(config)
            return telegram_channel(config, ssm), (users[0] if users else None)
    except Exception as e:  # noqa: BLE001
        host_config.log(f"telegram unavailable: {e!r}")
    return None, None


def _file_type(name, size):
    ext = os.path.splitext(name)[1].lower()
    if ext in PHOTO_EXTENSIONS and size <= MAX_PHOTO_BYTES:
        return "sendPhoto", "photo", PHOTO_EXTENSIONS[ext]
    return "sendDocument", "document", mimetypes.guess_type(name)[0] or "application/octet-stream"


def send_file(destination, name, data, *, caption=None, meta=None):
    """Send bytes already cleared by the caller's file policy. Return photo/document for the CLI."""
    method, field, mime = _file_type(name, len(data))
    if meta is not None:
        meta.update(bytes=len(data), kind=field)
    try:
        ssm = host_config.aws_client("ssm")
        config = host_config.chat_config(ssm)
        channel = telegram_channel(config, ssm)
    except Exception as e:  # noqa: BLE001
        raise DeliveryError(f"Telegram isn't set up or not reachable ({e.__class__.__name__}); "
                            "is the wake bot deployed (make telegram-setup)?") from None
    if isinstance(destination, Private):
        destination = Private.configured(config, destination.owner)
    channel._upload_file(destination, method, field, name, data, mime, caption or None)
    return field
