"""Conversation effort. Controls and prompts run in the same ordered chat lane."""

import execution_settings
import named_profiles
from chat import chat_selection, conversations, owner_notice
from chat.notice_format import notice
from ra_common import Failed
from tracing import tracing


def control(tb, channel, state, key, msg, turn):
    """A standalone control never takes a carried quote or starts an agent."""
    command = msg["reasoning"]
    mode, level = command["mode"], command.get("level")
    with turn.lock:
        chat = conversations.ensure(dict(state.get(key, {})), tb.default_agent())
    try:
        profiles, registry = chat_selection.catalog()
        target = chat_selection.current(chat, registry=registry)
        defaults = named_profiles.launch_args(profiles, target).get("execution_defaults", {})
        report = tb.task_execution.capabilities(target) if target else None
    except Failed:
        report, defaults = None, {}
    choices = ()
    if report and execution_settings.effort_control(report, None):
        choices = report.settings.reasoning_effort.domain.choices
    levels = ("Available", ", ".join(choices) or "No verified effort control")
    result = "ok", None
    if mode == "invalid" or level and level not in choices:
        result = "refused", "unsupported_effort"
        reason = f"This profile cannot request {level}." if level else "Use a supported level and command."
        answer = notice("❌ Reasoning unchanged", ("Reason", reason), levels,
                        "/reasoning once LEVEL [task], set LEVEL or reset")
    else:
        if mode != "status":
            with turn.lock:
                current = state.get(key) or {}
                if (turn.aborted or tb.older_than_new(state, key, turn)
                        or current.get("conv_id", chat["conv_id"]) != chat["conv_id"]):
                    return "refused", "superseded"
                chat.update(current)
                if mode == "reset":
                    chat.pop("effort", None)
                    chat.pop("next_effort", None)
                else:
                    chat["next_effort" if mode == "once" else "effort"] = level
                tb.save_chat(state, key, chat)
                turn.committed = True
        default = defaults.get("reasoning_effort")
        requested = chat.get("next_effort") or chat.get("effort") or default
        answer = notice("⚙️ Reasoning effort", ("Profile", chat_selection.name(chat["profile_id"], registry)
                                                if report else "Unavailable"),
                        ("Profile default", default or "Provider default"),
                        ("Conversation", chat.get("effort") or "Profile default"),
                        ("One turn", chat.get("next_effort")),
                        ("Next CLI setting", requested if requested in choices else "Provider default"),
                        ("Last request", chat.get("last_effort", {}).get("requested")),
                        ("Last CLI setting", chat.get("last_effort", {}).get("sent")), levels,
                        "The model’s actual effort is unknown.")
    if not channel.send_text(owner_notice.Origin(msg["chat_id"]), answer).ids:
        return "error", "send_failed"
    return result


def snapshot(chat, msg):
    """Freeze the override for every attempt of this message, including automatic fallback."""
    once = ((msg.get("reasoning") or {}).get("level") or (msg.get("rerun") or {}).get("once_effort")
            or chat.get("next_effort"))
    if once:
        return {"level": once, "source": "once"}
    if chat.get("effort"):
        return {"level": chat["effort"], "source": "conversation"}
    return None


def apply(trace, override):
    if override:
        trace.update(preferences={"reasoning_effort": override["level"]}, effort_source=override["source"])


def launched(channel, msg, trace):
    """Keep the actual launch separate from planned settings on a failed start."""
    execution = trace.get("execution") or {}
    # Older gateway sessions keep their original binding and have no execution settings.
    requested = execution.get("requested", trace.get("preferences", {})).get("reasoning_effort")
    sent = execution.get("effective", {}).get("launch_reasoning_effort")
    trace["effort_launch"] = {"requested": requested or "Provider default", "sent": sent or "Provider default"}
    if requested and not sent:
        tracing.write_action("bridge", "bridge.reasoning_launch", "refused", "unsupported_effort", trace["trace_id"])
        channel.send_text(owner_notice.Origin(msg["chat_id"]), notice(
            "⚠️ Reasoning skipped", ("Requested", requested),
            "This profile has no verified control for that level. The provider chooses the effort."))
