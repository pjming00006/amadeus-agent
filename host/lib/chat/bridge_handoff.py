"""The chat bridge's Switch model ▸ handlers (a mixin of lib/chat/chat_bridge.py's Bridge, beside
lib/chat/bridge_controls.py's Controls): the profile menu and Back on the tapped answer, and the profile tap that hands
the conversation to that profile through the transcript store (lib/chat/chat_handoff.py has the menu, the prompt
and the notices; lib/chat/bridge_buttons.py ACTIONS routes the taps).

Bridge functions are reached through self.tb, the turn core, as in Controls. Lock order as in the bridge: lock, then
cond.
"""

from copy import deepcopy

import named_profiles
import host_config
from chat import bridge_buttons
from chat.bridge_controls import OUT_OF_DATE
from chat import chat_handoff
from chat import chat_idle
from chat import chat_selection
from chat import conversations
from chat import owner_notice
from chat import transcript_record
from chat.chat_history import remember
from chat.chat_turn import run_with_typing
from chat.notice_format import notice
from ra_common import Failed, Refused, destinations
from tracing import tracing
from host_config import log  # same directory

class Handoff:

    def show_switch_menu(self, body):
        """Switch model ▸: the tapped answer's buttons become the profile menu (current marked) and Back. The catalog
        unreadable: a short notice, the buttons stay."""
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
        """◂ Back: the answer's buttons go back to the reply buttons."""
        chat_id, message_id = body["chat_id"], body.get("message_id")
        if message_id in (None, ""):
            return "refused", "no_message"
        done = self.notices.edit_buttons(owner_notice.Origin(chat_id), message_id, bridge_buttons.reply_buttons())
        return ("ok", None) if done else ("error", "edit_failed")

    @host_config.turn_settings()
    def run_switch_model(self, body, turn):
        """A profile's button in the Switch model ▸ menu: in the chat's worker lane (like New + Summary), hand the
        conversation current when the worker takes the tap to that profile (switch_model). Owner only. Superseded
        (the conversation changed meanwhile) is dropped silently; any other failure says "Not switched" and the chat
        stays where it is."""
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

        def record(outcome, reason=None):
            tracing.write_action("bridge", "chat.handoff_switch", outcome, reason, trace["trace_id"])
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
        try:
            history, cut = chat_handoff.turns(chat_id, turn.conv_id, since=chat.get("created"),
                                              skip_trace=chat.get("handoff_trace"))
        except chat_handoff.Unreadable:
            return record("error", "transcripts_unreadable")
        if not history:
            return record("refused", "no_records")
        options = dict(named_profiles.launch_args(profiles, dest), ordered=True)
        session, reply, limit, reason = None, "", None, "provider_error"
        try:  # summary only: the history is a record, not requests; tools come back with the owner's next message
            session, reply, limit = run_with_typing(tb.run_agent, self.notices, dest.agent, None,
                                                    chat_handoff.prompt(old_label, history, cut), body, turn,
                                                    account=dest.account, trace=trace, model=dest.alias,
                                                    summary_only=True, **options)
            reply = (reply or "").strip()
            if (limit or {}).get("unavailable"):
                why["detail"] = f"{dest.agent} isn't available ({limit['unavailable']})"
            elif limit is not None:
                reason = "limited"
                if limit.get("resets"):
                    why["detail"] = f"usage limit reached (resets {limit['resets']})"
            elif trace.get("reason") == "timeout":
                reason = "timeout"
            elif trace.get("outcome") == "ok":
                reason = None if reply else "empty_reply"
        except Exception as e:  # noqa: BLE001
            log(f"Switch model turn failed: {type(e).__name__}")
        conv, outcome = None, "refused" if reason == "limited" else "error"
        with self.lock, self.cond:  # whatever the result: a /new (or a restart) meanwhile wins, silently
            current = self.state.get(key) or {}
            if turn.aborted or current.get("conv_id") != turn.conv_id:
                reason = "stopping" if turn.abort_reason == "stopping" else "superseded"
                outcome = "aborted"
            elif reason is None:
                # A tap delivered after a newer /new keeps that /new's watermark: older messages stay older.
                fresh = tb.fresh_conversation(current, dest.ref.id, max(turn.sent, current.get("new_at") or 0))
                fresh["session"] = session
                fresh["handoff_trace"] = trace["trace_id"]  # this turn's record: a later handoff leaves it out
                if current.get("title"):
                    fresh["title"] = current["title"]
                remember(fresh, "assistant", reply, dest.ref.id)
                conv = conversations.record(fresh, tb.default_agent(), None, chat_idle.context_of(turn.metrics))
                tb.save_chat(self.state, key, fresh)
                turn.committed = True
        if conv is None:  # the chat stays in its conversation; the attempt is in the store, not ok
            transcript_record.record(self.notices, chat_id, "chat", trace, "", agent=dest.agent,
                                     profile_id=dest.ref.id, conv_id=turn.conv_id, outcome=outcome)
            return record("error" if outcome == "error" else "refused", reason)
        record("ok")
        ids, parts, display = [], [], reply
        try:
            try:
                self.notices.send_text(owner_notice.Origin(chat_id),
                                       chat_handoff.switched(dest.label, old_label, len(history), cut))
            except Exception as e:  # noqa: BLE001 (the new conversation is saved; its answer still goes out)
                log(f"couldn't send the Switch model notice: {type(e).__name__}")
            if dest.ref.id != chat_selection.legacy_id(tb.default_agent()):
                display = tb.labeled(dest.label, reply)
            buttons = tb.answer_buttons(self.notices, False)
            ids, parts = tb.send_turn_reply(self.notices, body, display, None, in_reply_to=False, buttons=buttons)
            conversations.save_reply(self.state, key, turn.lock, tb.save_state, conv, ids, reply, parts, bool(buttons))
        finally:
            transcript_record.record(self.notices, chat_id, "chat", trace, "", agent=dest.agent,
                                     profile_id=dest.ref.id, conv_id=conv,
                                     reply_text=transcript_record.delivered_text(parts, display) if ids else "",
                                     outcome=transcript_record.reply_outcome(trace, delivered=bool(ids)))
        return "ok", None
