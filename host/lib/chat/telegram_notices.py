"""Telegram delivery for host notices, files and agent turns (turn_channel.TurnChannel)."""

import mimetypes
import os
import time

import host_config
from ra_common import user_settings
from chat import chat_kind, chat_reply, telegram_api, telegram_format, telegram_preview
from chat.owner_notice import CommandButton, Delivery, DeliveryError, Dev, NamedGroup, Origin, Private, SendFailure
from chat.telegram_failures import decide
from chat.telegram_groups import TelegramGroups, telegram_destination
from chat.text_turn import Destination, MessageRef
from chat.turn_channel import Answer, delivery, polling
from ra_common.text import Detailed, clip_units


PLATFORM = "telegram"  # chat.configured_notice_adapter(PLATFORM) is this module
LABEL = "Telegram"  # the platform's name in messages (tg-send's limits and result line)
MAX_BYTES = user_settings.CHAT_FILE
MAX_PHOTO_BYTES = user_settings.CHAT_PHOTO
MAX_CAPTION = user_settings.CHAT_CAPTION
DOWNLOAD_LIMIT = user_settings.CHAT_DOWNLOAD  # Bot API getFile limit
PHOTO_EXTENSIONS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
TEXT_LIMIT = telegram_api.TG_LIMIT


def _process_lead(texts):
    """Keep the shared newest-tail and fence rules, then account for links and Telegram's HTML overhead."""
    source = "\n\n".join(texts)
    cap = chat_reply.PROCESS_CAP
    while cap > 0:
        body, cut = chat_reply.capped_process([source], cap)
        if cut:
            body = telegram_format.process_tail(source, body)
        part = telegram_format.process_block(body, cut)
        excess = telegram_format.size(part.html) - TEXT_LIMIT
        if excess <= 0:
            return part, cut
        # Each & can expand to five units. Recheck the actual rendering after each smaller cut.
        cap = min(cap, len(body)) - max(1, excess // 5)
    return telegram_format.process_block("", True), True


def configured_private(config, preferred=None):
    users = host_config.chat_users(config)
    if not users:
        raise DeliveryError("no Telegram owner configured (telegram_user_ids is empty)")
    return Private(preferred if preferred in users else users[0])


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


# A neutral CommandButton's callback data (the Lambda parses it: wake-bot handler.CALLBACKS). {token} is the button's.
# Telegram takes at most 64 bytes: a profile ID is at most 32 (ra_common.destinations.ID), so chat:sw:<id> fits.
CALLBACK_DATA = {"decide_job": "jobdecision:{token}", "new": "chat:new", "switch_menu": "chat:model", "switch_back": "chat:back", "switch_model": "chat:sw:{token}",
                 "revoke_pr_sub": "chat:subrevoke:{token}"}
CALLBACK_BYTES = 64


def callback(button):
    data = CALLBACK_DATA[button.command].format(token=button.token)
    if len(data.encode()) > CALLBACK_BYTES:
        raise ValueError(f"callback data for {button.command} is over {CALLBACK_BYTES} bytes")
    return data


def rendered(buttons):
    """CommandButtons -> one row of (label, callback data), or rows of them -> rows; other buttons (already
    (label, data) pairs) as they are."""
    if not buttons:
        return buttons
    if isinstance(buttons[0], list) and buttons[0] and isinstance(buttons[0][0], CommandButton):
        return [[(b.label, callback(b)) for b in row] for row in buttons]
    if not isinstance(buttons[0], CommandButton):
        return buttons
    return [(b.label, callback(b)) for b in buttons]


def _card_html(text):
    """A Markdown card as one HTML message: cut at the message limit like the overview always was."""
    return telegram_format.card_html(text)[:TEXT_LIMIT]


class TelegramNotices:
    """Bind the Telegram client at the entry point. Callers use logical destinations and delivery results."""

    platform = PLATFORM
    label = LABEL
    download_limit = DOWNLOAD_LIMIT

    def __init__(self, client, config=None):
        self._client = client
        self._config = config
        self.groups = TelegramGroups(client)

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
            return self.groups.send_named(destination, text, self.send_text, trace_id, options)
        if isinstance(destination, Private) and destination.owner is None:
            if self._config is None:
                return Delivery([])
            destination = configured_private(self._config)
        chat = _chat(destination)
        errors, parts = [], []
        first = buttons[0] if buttons else None
        if isinstance(first, list):
            first = first[0] if first else None
        if isinstance(first, CommandButton) or (first and first[1].startswith(("joblease:", "chat:sync:"))):
            options["buttons"] = rendered(buttons)
            # Keep the title and buttons on the same message, with space for the tap result.
            card_limit = TEXT_LIMIT - 350
            if markdown and len(telegram_format.chunks(text, card_limit)) > 1:
                options["markdown"] = False
            if telegram_format.size(text) > card_limit:
                clipped = clip_units(text, card_limit)
                text = Detailed.restore(clipped) if isinstance(text, Detailed) else clipped
        if (turn := delivery.get()) is not None and hasattr(self._client, "preview_call"):
            # Pre-commit notices can be interrupted even while the turn is between attempts.
            def send_part(_, send):
                def wait(decision):
                    turn.defer(time.monotonic() + decision.delay)
                    return turn.wait()

                return None if turn.wait() else send(wait)

            options["send_part"] = send_part
        elif polling.get() and hasattr(self._client, "preview_call"):
            # Unmigrated inline controls and feature ticks keep their single attempt.
            # A caller that needs a result after cooldown must run off the poll thread.
            if delay := self.groups.retry_after(int(chat)):
                return Delivery([], telegram_destination(chat), failed=True, retry_after=delay)

            def hold(decision):
                self.groups.defer(int(chat), decision.delay)
                return True

            options["send_part"] = lambda _, send: send(hold)
        ids = self._client.send(chat, text, errors=errors, sent=parts, **options)
        status = errors[-1] if errors else None
        failure = None
        if status and not ids and status.chat_reason:
            failure = SendFailure(status.reason, status.chat_reason, str(status.moved_to) if status.moved_to else None)
        return Delivery(ids, telegram_destination(chat), failure, bool(status), parts=tuple(parts),
                        unconfirmed=bool(status and status.outcome == "unknown"), retry_after=status.delay if status else 0)

    def preview(self, destination, *, reply_to, trace_id, started):
        if not hasattr(self._client, "preview_call"):
            return None
        chat = _chat(destination)
        if chat_kind.is_private(chat):
            target = telegram_preview.Private(self._client, int(chat))
        elif chat_kind.is_group(chat):
            target = telegram_preview.Group(self._client, int(chat), reply_to)
        else:
            return None
        return telegram_preview.Preview(target, self.send_answer, trace_id, started)

    def send_answer(self, destination, text, *, reply_to=None, buttons=None, process=None, send_part=None):
        """Send an agent's Markdown as Telegram HTML, long answers in parts; buttons on the last part. process: the
        turn's earlier messages, first, in one expandable blockquote (the newest part, chat_reply.capped_process)."""
        parts, extra, cut = [], {}, False
        if send_part:
            extra["send_part"] = send_part
        if process and process.texts:
            extra["lead"], cut = _process_lead(process.texts)
        ids = self._client.send(_chat(destination), text, reply_to=int(reply_to) if reply_to else None,
                                markdown=True, sent=parts, buttons=rendered(buttons), **extra)
        return Answer(list(ids or ()), parts, process_truncated=cut)

    def download(self, file_id, out):
        return self._client.download(file_id, out, self.download_limit)

    def dev_route(self, default, owner):
        from chat import dev_chat

        return dev_chat.route(self.groups, default, owner)

    def send_dev(self, chat, text, owner, what, fallback=None, *, trace_id=None, reply_to=None,
                 buttons=None, markdown=False, silent=False, title=None):
        """Use an already selected dev route, returning the actual destination and message references."""
        from chat import dev_chat

        return dev_chat.deliver(self, chat, text, owner, what, fallback, trace_id=trace_id, reply_to=reply_to,
                                buttons=buttons, markdown=markdown, silent=silent, title=title)

    def edit_text(self, destination, message_id, text, *, html=False, buttons=None):
        return self._client.edit_text(_chat(destination), message_id, text, html=html, buttons=rendered(buttons))

    def render_card(self, text):
        return telegram_format.card_html(text)

    def send_card(self, destination, text, *, markdown=False):
        if markdown:
            return self.groups.send_card(_chat(destination), _card_html(text), html=True)
        return self.groups.send_card(_chat(destination), text)

    def edit_card(self, destination, message_id, text, *, markdown=False, buttons=None):
        if markdown:
            return self.groups.edit_card(_chat(destination), message_id, _card_html(text), html=True,
                                         buttons=buttons)
        return self.groups.edit_card(_chat(destination), message_id, text, buttons=buttons)

    def edit_notice(self, message, text):
        return self._client.edit(_chat(Origin(message.destination)), int(message.message_id), text)

    def finish_card(self, message, text, footer, *, presentation=None):
        """Append the outcome and clear buttons, preserving formatting from the tapped message."""
        footer = clip_units(footer, TEXT_LIMIT - 3)
        room = TEXT_LIMIT - telegram_format.size(footer) - 2
        if telegram_format.size(text) > room:
            text = clip_units(text, room)
            presentation = None  # offsets no longer describe the displayed card
        return self._client.edit_text(_chat(Origin(message.destination)), int(message.message_id),
                                      f"{text}\n\n{footer}", entities=presentation)

    def message_ref(self, destination, message_id):
        """Restore a reference from a previously saved chat and message ID."""
        return MessageRef(telegram_destination(_chat(destination)), str(message_id))

    def typing_while(self, destination, stop):
        self._client.typing_while(_chat(destination), stop)

    def edit_buttons(self, destination, message_id, buttons=None):
        """Set a sent message's buttons (None: remove them), its text untouched."""
        return self._client.edit_buttons(_chat(destination), message_id, rendered(buttons))

    def send_file(self, destination, name, data, *, caption=None, meta=None):
        """Upload bytes already cleared by the caller's file policy."""
        method, field, mime = _file_details(name, len(data), meta)
        if self._config is not None and isinstance(destination, Private):
            destination = configured_private(self._config, destination.owner)
        answer = self._client.upload(method, _chat(destination), field, name, data, mime, caption or None)
        decision = decide("upload", answer)
        if not decision.ok:
            raise DeliveryError(f"Telegram upload failed: {decision.reason}")
        return field


def telegram_channel(config, ssm):
    """Bind the host chat config to the Telegram adapter."""
    return TelegramNotices(telegram_api.Telegram(host_config.bot_token(config, ssm)), config)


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
        host_config.log(f"telegram unavailable ({type(e).__name__})")
    return None, None


def _file_type(name, size):
    ext = os.path.splitext(name)[1].lower()
    if ext in PHOTO_EXTENSIONS and size <= MAX_PHOTO_BYTES:
        return "sendPhoto", "photo", PHOTO_EXTENSIONS[ext]
    return "sendDocument", "document", mimetypes.guess_type(name)[0] or "application/octet-stream"


def _file_details(name, size, meta):
    method, field, mime = _file_type(name, size)
    if meta is not None:
        meta.update(bytes=size, kind=field)
    return method, field, mime


def send_configured_file(destination, name, data, *, caption=None, meta=None):
    """Use the configured bot and its private-chat allowlist for the file CLI."""
    try:
        ssm = host_config.aws_client("ssm")
        config = host_config.chat_config(ssm)
        channel = telegram_channel(config, ssm)
    except Exception as e:  # noqa: BLE001
        _file_details(name, len(data), meta)
        raise DeliveryError(f"Telegram isn't set up or not reachable ({e.__class__.__name__}); "
                            "is the wake bot deployed (make telegram-setup)?") from None
    return channel.send_file(destination, name, data, caption=caption, meta=meta)
