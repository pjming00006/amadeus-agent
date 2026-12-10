"""Telegram group lookups, migration handling and pinned cards."""

from dataclasses import dataclass

import host_config
from chat import chat_titles, telegram_api, telegram_format
from chat.owner_notice import Delivery, Origin
from chat.telegram_failures import chat_failure_reason
from chat.text_turn import Destination, MessageRef
from tracing import tracing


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


def telegram_destination(chat):
    return Destination(host_config.ra_name(), "telegram", str(chat))


def _result(answer):
    result = answer.get("result") if isinstance(answer, dict) and answer.get("ok") else None
    return result if isinstance(result, dict) else None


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
    return CardResult(ok, MessageRef(telegram_destination(chat), str(mid)) if mid else None,
                      telegram_api.migration_target(answer), missing, 400 <= code < 500, code in (400, 403), description)


class TelegramGroups:
    def __init__(self, client):
        self._client = client

    def send_card(self, chat, text, *, html=False):
        # Pinning needs a single, unsplit send and the exact outcome of that request.
        chat = int(chat)
        formatting = {"parse_mode": "HTML"} if html else {"entities": telegram_format.title_entities(text)}
        answer = self._client.call("sendMessage", chat_id=chat, text=text, disable_web_page_preview=True,
                                   disable_notification=True, **formatting)
        return _card_result(answer, chat)

    def edit_card(self, chat, message_id, text, *, html=False, buttons=None):
        chat = int(chat)
        params = telegram_api.Telegram._message(chat, text, buttons=buttons)
        if html:
            answer = self._client.call("editMessageText", message_id=message_id, parse_mode="HTML", **params)
        else:
            params.setdefault("reply_markup", {"inline_keyboard": []})
            answer = self._client.call("editMessageText", message_id=message_id,
                                       entities=telegram_format.title_entities(text), **params)
        return _card_result(answer, chat, edit=True)

    def pin(self, chat, message_id):
        chat = int(chat)
        answer = self._client.call("pinChatMessage", chat_id=chat, message_id=message_id, disable_notification=True)
        return _card_result(answer, chat)

    def unpin(self, chat, message_id, *, missing_ok=False):
        chat = int(chat)
        answer = self._client.call("unpinChatMessage", chat_id=chat, message_id=message_id)
        return _card_result(answer, chat, unpin=missing_ok)

    def chat_info(self, chat):
        chat = int(chat)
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

    def member_info(self, chat, user_id, *, strict=False, bot=False):
        answer = self._client.call("getChatMember", chat_id=int(chat), user_id=int(user_id))
        answer = answer if isinstance(answer, dict) else {}
        member = _result(answer) or {}
        present = telegram_api.membership_status(answer)
        if strict and member.get("status") == "restricted":
            present = member.get("is_member") is True
        if bot and telegram_api.chat_gone(answer):
            present = False
        can_pin = member.get("status") == "administrator" and member.get("can_pin_messages") is True
        return MemberInfo(present, can_pin, bool(answer.get("ok")), telegram_api.migration_target(answer),
                          answer.get("description"))

    def private_group_failure(self, chat, owner):
        """Reason the existing owner-and-bot check failed, or None when it passed."""
        try:
            answer = self._client.call("getChatMember", chat_id=int(chat), user_id=int(owner))
            member = telegram_api.membership_status(answer)
            if member is False:
                return "owner_absent"
            if member is None:
                return chat_failure_reason(answer)
            answer = self._client.call("getChatMemberCount", chat_id=int(chat))
        except Exception:  # noqa: BLE001
            return "check_failed"
        if isinstance(answer, dict) and answer.get("ok"):
            count = answer.get("result")
            return None if type(count) is int and count == 2 else "check_failed"
        return chat_failure_reason(answer)

    def send_named(self, destination, text, send_text, trace_id, options):
        outcome, reason = "refused", "unknown_or_ambiguous_group"
        try:
            matches = set()
            checked = {}
            for cached_chat in chat_titles.known():
                chat = int(cached_chat)
                if chat in checked:
                    continue
                lookup = self.chat_info(chat)
                checked[chat] = lookup
                if lookup.moved_to is not None:
                    moved_to = lookup.moved_to
                    if type(moved_to) is not int or moved_to >= 0 or moved_to == chat:
                        reason = "title_unverified"
                        return Delivery([])
                    # Telegram upgrades a basic group once. Check the live supergroup under its new ID.
                    chat = moved_to
                    if chat not in checked:
                        checked[chat] = self.chat_info(chat)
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
            member = self.member_info(chat, destination.owner, strict=True)
            if member.present is not True:
                reason = "membership_unverified"
                return Delivery([])
            outcome, reason = "error", "delivery_failed"
            result = send_text(target, text, **options)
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
