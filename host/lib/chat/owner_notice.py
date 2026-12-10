"""Synchronous owner notices and the Telegram binding used by the host today."""

import mimetypes
import os
from dataclasses import dataclass

import host_config
from chat import telegram_api, telegram_format
from chat.text_turn import Destination
from tracing import tracing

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


def _chat(destination):
    if isinstance(destination, Private):
        return destination.owner
    if isinstance(destination, Origin):
        chat = destination.chat
        if isinstance(chat, Destination):
            if chat.platform != "telegram" or chat.install_id != host_config.ra_name() or chat.thread_id:
                raise DeliveryError("unsupported owner notice destination")
            return int(chat.chat_id)
        return chat
    raise TypeError("expected a private or origin destination")


def telegram_channel(config, ssm):
    """Bind the existing chat config to the Telegram transport."""
    return telegram_api.Telegram(host_config.bot_token(config, ssm))


def worker_channel():
    """Return the configured transport and default private chat, if available."""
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


def send_text(channel, destination, text, *, trace_id=None, **options):
    """Send a notice and return the delivered message IDs."""
    if isinstance(destination, Dev):
        from chat import dev_chat

        chat, fallback = dev_chat.route(channel, destination.default, destination.owner)
        if not chat:
            return []
        return dev_chat.deliver(channel, chat, text, destination.owner, ("job", destination.job_id),
                                fallback, trace_id=trace_id, **options).ids or []
    if isinstance(destination, NamedGroup):
        return _send_named(channel, destination, text, trace_id, options)
    return channel.send(_chat(destination), text, **options)


def _send_named(channel, destination, text, trace_id, options):
    from chat import chat_titles, dev_chat

    ids, outcome, reason = [], "refused", "unknown_or_ambiguous_group"
    try:
        chat = chat_titles.named_group(destination.title)
        if chat:
            outcome, reason = "error", "delivery_failed"
            if dev_chat.owner_in(channel, chat, destination.owner, follow_migration=False, cached=False) is True:
                ids = send_text(channel, Origin(chat), text, **options)
                if ids:
                    outcome, reason = "ok", None
            else:
                outcome, reason = "refused", "membership_unverified"
        return ids
    finally:
        trace_id = tracing.valid_trace_id(trace_id) or tracing.current_trace_id() or tracing.new_trace_id()
        tracing.write_action("owner_notice", "owner_notice.named_group", outcome, reason, trace_id)


def edit_text(channel, destination, message_id, text, **options):
    """Replace previously rendered text, optionally keeping its formatting and buttons."""
    return channel.edit_text(_chat(destination), message_id, text, **options)


def edit_notice(channel, destination, message_id, text):
    """Replace a system notice, with the normal title formatting."""
    return hasattr(channel, "edit") and channel.edit(_chat(destination), message_id, text)


def typing_while(channel, destination, stop):
    channel.typing_while(_chat(destination), stop)


def edit_buttons(channel, destination, message_id):
    return channel.edit_buttons(_chat(destination), message_id)


def send_card(channel, destination, text, *, html=False):
    # A pin needs the single, unsplit send result, including an ambiguous API failure.
    formatting = {"parse_mode": "HTML"} if html else {"entities": telegram_format.title_entities(text)}
    return channel.call("sendMessage", chat_id=int(_chat(destination)), text=text, disable_web_page_preview=True,
                        disable_notification=True, **formatting)


def edit_card(channel, destination, message_id, text, *, html=False, buttons=None):
    params = telegram_api.Telegram._message(int(_chat(destination)), text, buttons=buttons)
    if html:
        return channel.call("editMessageText", message_id=message_id, parse_mode="HTML", **params)
    params.setdefault("reply_markup", {"inline_keyboard": []})
    return channel.call("editMessageText", message_id=message_id, entities=telegram_format.title_entities(text),
                        **params)


def pin(channel, destination, message_id):
    return channel.call("pinChatMessage", chat_id=int(_chat(destination)), message_id=message_id,
                        disable_notification=True)


def unpin(channel, destination, message_id):
    return channel.call("unpinChatMessage", chat_id=int(_chat(destination)), message_id=message_id)


# Queries and refusal classification used by routing and pin management.
def chat_info(channel, destination):
    return channel.call("getChat", chat_id=int(_chat(destination)))


def bot_info(channel):
    return channel.call("getMe")


def member_info(channel, destination, user_id):
    return channel.call("getChatMember", chat_id=int(_chat(destination)), user_id=user_id)


def private_group_failure(channel, destination, owner):
    return telegram_api.private_group_failure(channel, _chat(destination), owner)


chat_gone = telegram_api.chat_gone
membership_status = telegram_api.membership_status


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
    answer = channel.upload(method, _chat(destination), field, name, data, mime, caption or None)
    if not (answer or {}).get("ok"):
        raise DeliveryError(f"Telegram refused it: {(answer or {}).get('description') or 'no answer'}")
    return field
