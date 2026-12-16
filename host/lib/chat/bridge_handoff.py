"""The chat bridge's Switch model ▸ handlers (a mixin of lib/chat/chat_bridge.py's Bridge, beside
lib/chat/bridge_controls.py's Controls): the profile menu and Back on the tapped answer, and the profile tap that
switches the chat to that profile with a handoff pointer; the owner's next message carries the history
(lib/chat/chat_handoff.py has the menu, the pointer and the notices; lib/chat/bridge_buttons.py ACTIONS routes the
taps).

Bridge functions are reached through self.tb, the turn core, as in Controls. Lock order as in the bridge: lock, then
cond.
"""

from copy import deepcopy

import host_config
from chat import bridge_buttons
from chat.bridge_controls import OUT_OF_DATE
from chat import chat_handoff
from chat import chat_selection
from chat import conversations
from chat import owner_notice
from chat.notice_format import notice
from ra_common import Failed, Refused, destinations
from tracing import tracing
from host_config import log  # same directory

def traced(action, body, run):
    """run() -> (outcome, reason), written as a bridge action event with the tap's trace id (an exception: error,
    command_failed, logged and not raised: the menu taps run on their own thread)."""
    try:
        outcome, reason = run()
    except Exception as e:  # noqa: BLE001
        log(f"{action} failed: {type(e).__name__}")
        outcome, reason = "error", "command_failed"
    tracing.write_action("bridge", action, outcome, reason, body.get("trace_id"))
    return outcome, reason


class Handoff:

    def show_switch_menu(self, body):
        """Switch model ▸: the tapped answer's buttons become the profile menu (current marked) and Back. The catalog
        unreadable: a short notice, the buttons stay. Traced as chat.switch_menu."""
        return traced("chat.switch_menu", body, lambda: self.switch_menu(body))

    def switch_menu(self, body):
        chat_id, message_id = body["chat_id"], body.get("message_id")
        if message_id in (None, ""):
            return "refused", "no_message"
        try:
            _, registry = chat_selection.catalog()
        except Failed:
            self.notices.send_text(owner_notice.Origin(chat_id), notice("⚠️ Profile catalog unavailable"))
            return "refused", "catalog_unavailable"
        current = chat_selection.profile_id(self.chat_copy(chat_id), self.tb.default_agent())
        rows = chat_handoff.menu(registry, self.tb.chat_agents(), current)
        done = self.notices.edit_buttons(owner_notice.Origin(chat_id), message_id, rows)
        return ("ok", None) if done else ("error", "edit_failed")

    def hide_switch_menu(self, body):
        """◂ Back: the answer's buttons go back to the reply buttons. Traced as chat.switch_back."""
        return traced("chat.switch_back", body, lambda: self.reply_buttons_back(body))

    def reply_buttons_back(self, body):
        """The tapped answer's (body's message_id) buttons back to the three reply buttons: ◂ Back, and a profile tap
        that switched. -> (outcome, reason)."""
        chat_id, message_id = body["chat_id"], body.get("message_id")
        if message_id in (None, ""):
            return "refused", "no_message"
        done = self.notices.edit_buttons(owner_notice.Origin(chat_id), message_id, bridge_buttons.reply_buttons())
        return ("ok", None) if done else ("error", "edit_failed")

    def close_switch_menu(self, body):
        """After a switch: the profile menu closes like ◂ Back. A failed edit is logged and leaves the menu open; the
        switch stands. -> "closed" or why not (a reason code for chat.handoff_switch's metadata)."""
        try:
            outcome, reason = self.reply_buttons_back(body)
        except Exception as e:  # noqa: BLE001
            outcome, reason = "error", "edit_error"
            log(f"couldn't close the Switch model menu: {type(e).__name__}")
        if outcome != "ok":
            log(f"Switch model menu left open: {reason}")
        return "closed" if outcome == "ok" else reason

    @host_config.turn_settings()
    def run_switch_model(self, body, turn):
        """A profile's button in the Switch model ▸ menu: in the chat's worker lane (like New + Summary), switch the
        conversation current when the worker takes the tap to that profile (switch_model). Owner only. No provider
        runs: the history goes with the owner's next message, and the tapped answer's menu closes back to the reply
        buttons (close_switch_menu). Superseded (the conversation changed meanwhile) is dropped silently; any other
        failure says "Not switched", and the chat and the open menu stay as they are."""
        why = {}
        try:
            outcome, reason = self.switch_model(body, turn, why)
        except Exception as e:  # noqa: BLE001
            log(f"Switch model failed: {type(e).__name__}")
            outcome, reason = "error", "command_failed"
            tracing.write_action("bridge", "chat.handoff_switch", outcome, reason, body.get("trace_id"))
        if outcome != "ok" and reason != "superseded":
            text = OUT_OF_DATE if reason == "out_of_date" else chat_handoff.failed(
                why.get("label") or str(body.get("token") or "?"), reason, why.get("detail"), why.get("new_text"))
            try:
                self.notices.send_text(owner_notice.Origin(body["chat_id"]), text)
            except Exception as e:  # noqa: BLE001
                log(f"couldn't send the Switch model result: {type(e).__name__}")
        return outcome, reason

    def switch_model(self, body, turn, why):
        tb, key, chat_id = self.tb, turn.key, body["chat_id"]
        trace = {"trace_id": body["trace_id"], "entry": "telegram"}
        id_ = str(body.get("token") or "")

        def record(outcome, reason=None, **meta):
            tracing.write_action("bridge", "chat.handoff_switch", outcome, reason, trace["trace_id"], **meta)
            return outcome, reason

        if str(body.get("user_id")) != str(self.owner):  # as /new PROFILE (cmd_new)
            return record("refused", "not_owner")
        with self.lock:
            chat = deepcopy(self.state.get(key) or {})
            superseded = turn.aborted
            turn.conv_id = chat.get("conv_id")
        if superseded:
            return record("refused", "superseded")
        try:
            profiles, registry = chat_selection.catalog()
        except Failed:
            return record("refused", "catalog_unavailable")
        dest = registry.get(destinations.Ref(id_)) if destinations.ID.fullmatch(id_) else None
        if dest is None:  # the catalog changed since the menu was drawn (owner decision 2026-12-13: followup)
            return record("refused", "profile_unavailable")
        why["label"], why["new_text"] = dest.label, chat_selection.new_text(dest.ref.id, registry)
        if not chat_handoff.label_ok(body.get("label"), dest):
            return record("refused", "out_of_date")
        try:
            chat_selection.pick_new(chat, tb.chat_agents(), dest.ref.id, tb.default_agent(), registry)
        except (Failed, Refused, ValueError) as e:
            why["detail"] = str(e)
            return record("refused", "profile_unavailable")
        old_label = chat_selection.name(chat_selection.profile_id(chat, tb.default_agent()), registry)
        try:  # counted now, read again at the next message (records may be pruned or added meanwhile)
            history, cut = chat_handoff.turns(chat_id, [*(chat.get("handoff") or {}).get("from", []),
                                                        turn.conv_id],
                                              since=chat_handoff.pointer(chat, old_label, turn.sent)["since"],
                                              label=old_label, cap_tokens=chat_handoff.cap_setting())
        except chat_handoff.Unreadable:
            return record("error", "transcripts_unreadable")
        if not history:
            return record("refused", "no_records")
        with self.lock, self.cond:  # a /new (or a restart) meanwhile wins, silently
            current = self.state.get(key) or {}
            if turn.aborted or current.get("conv_id") != turn.conv_id:
                return record("aborted", "stopping" if turn.abort_reason == "stopping" else "superseded")
            # A tap delivered after a newer /new keeps that /new's watermark: older messages stay older.
            fresh = tb.fresh_conversation(current, dest.ref.id, max(turn.sent, current.get("new_at") or 0))
            fresh["handoff"] = chat_handoff.pointer(current, old_label, fresh["created"])
            if current.get("title"):
                fresh["title"] = current["title"]
            conversations.record(fresh, tb.default_agent(), None)
            tb.save_chat(self.state, key, fresh)
            turn.committed = True
        record("ok", menu=self.close_switch_menu(body))
        try:
            self.notices.send_text(owner_notice.Origin(chat_id),
                                   chat_handoff.switched(dest.label, old_label, len(history), cut))
        except Exception as e:  # noqa: BLE001 (the switch is saved; the next message still carries the history)
            log(f"couldn't send the Switch model notice: {type(e).__name__}")
        return "ok", None
