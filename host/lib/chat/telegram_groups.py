"""Telegram group lookups, migration handling and pinned cards."""

import math
import time
from dataclasses import dataclass

import host_config
from chat import chat_titles, telegram_api, telegram_format
from chat.owner_notice import CardResult, Delivery, Origin
from chat.telegram_failures import chat_failure_reason, decide, membership_status, with_entities
from chat.text_turn import Destination, MessageRef
from tracing import tracing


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
    result = answer["result"] if decide("read", answer).ok else None
    return result if isinstance(result, dict) else None


def _card_result(answer, chat, operation):
    status = decide(operation, answer)
    message = MessageRef(telegram_destination(chat), str(status.message_id)) if status.message_id else None
    return CardResult(status.ok, message, status.moved_to, status.missing, status.refused,
                      status.recheck_permission, status.reason or None)


class TelegramGroups:
    def __init__(self, client):
        self._client = client
        self._limits = {}

    def retry_after(self, chat):
        remaining = self._limits.get(chat, 0) - time.monotonic()
        return max(0, math.ceil(remaining))

    def defer(self, chat, delay):
        if delay:
            self._limits[chat] = max(self._limits.get(chat, 0), time.monotonic() + delay)

    def _call(self, method, **params):
        # Card maintenance and group checks run on ticks. Never sleep on the poll thread.
        chat = params.get("chat_id")
        if delay := self.retry_after(chat):
            return {"ok": False, "error_code": 429, "parameters": {"retry_after": delay}}
        answer = self._client.call(method, **params)
        self.defer(chat, decide("read", answer).delay)
        return answer

    def send_card(self, chat, text, *, html=False):
        # Pinning needs a single, unsplit send and the exact outcome of that request.
        chat = int(chat)
        formatting = {"parse_mode": "HTML"} if html else {"entities": telegram_format.title_entities(text)}
        params = dict(chat_id=chat, text=text, disable_web_page_preview=True, disable_notification=True, **formatting)
        answer = with_entities("card", lambda **kw: self._call("sendMessage", **kw), params)
        return _card_result(answer, chat, "card")

    def edit_card(self, chat, message_id, text, *, html=False, buttons=None):
        chat = int(chat)
        params = telegram_api.Telegram._message(chat, text, buttons=buttons)
        if html:
            params["parse_mode"] = "HTML"
        else:
            params.setdefault("reply_markup", {"inline_keyboard": []})
            params["entities"] = telegram_format.title_entities(text)
        params["message_id"] = message_id
        answer = with_entities("edit", lambda **kw: self._call("editMessageText", **kw), params)
        return _card_result(answer, chat, "edit")

    def pin(self, chat, message_id):
        chat = int(chat)
        answer = self._call("pinChatMessage", chat_id=chat, message_id=message_id, disable_notification=True)
        return _card_result(answer, chat, "pin")

    def unpin(self, chat, message_id, *, missing_ok=False):
        chat = int(chat)
        answer = self._call("unpinChatMessage", chat_id=chat, message_id=message_id)
        return _card_result(answer, chat, "unpin_missing_ok" if missing_ok else "unpin")

    def chat_info(self, chat):
        chat = int(chat)
        answer = self._call("getChat", chat_id=chat)
        result = _result(answer)
        info = None
        if result is not None:
            info = ChatInfo(result.get("title"), bool(result.get("pinned_message")),
                            result.get("id"), result.get("type"))
        status = decide("read", answer)
        return ChatLookup(info, status.moved_to, status.missing, status.recheck_permission,
                          status.unavailable)

    def bot_id(self):
        return (_result(self._call("getMe")) or {}).get("id")

    def member_info(self, chat, user_id, *, bot=False):
        answer = self._call("getChatMember", chat_id=int(chat), user_id=int(user_id))
        status = decide("read", answer)
        member = _result(answer) or {}
        present = membership_status(answer)
        if bot and status.chat_reason:
            present = False
        can_pin = member.get("status") == "administrator" and member.get("can_pin_messages") is True
        return MemberInfo(present, can_pin, present is not None, status.moved_to, status.reason or None)

    def private_group_failure(self, chat, owner):
        """Reason the existing owner-and-bot check failed, or None when it passed."""
        try:
            answer = self._call("getChatMember", chat_id=int(chat), user_id=int(owner))
            member = membership_status(answer)
            if member is False:
                return "owner_absent"
            if member is None:
                return chat_failure_reason(answer)
            answer = self._call("getChatMemberCount", chat_id=int(chat))
        except Exception:  # noqa: BLE001
            return "check_failed"
        if decide("read", answer).ok:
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
            member = self.member_info(chat, destination.owner)
            if member.present is not True:
                reason = "membership_unverified"
                return Delivery([])
            outcome, reason = "error", "delivery_failed"
            result = send_text(target, text, **options)
            if result.complete:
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
