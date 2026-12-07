"""The compact /agent capability view, backed by the same reports as agent-capabilities."""

from chat.telegram_format import notice

TITLE = "🤖 Agent capabilities"

TOOL_LABEL = {"shell": "shell", "read_files": "file reads", "image_input": "images",
              "document_input": "documents"}


def value(reading, unit=""):
    if reading.status == "known":
        return f"{reading.value:,}{unit}" if isinstance(reading.value, int) else str(reading.value)
    return reading.status.capitalize()


def setting_value(setting, unit=""):
    if setting.effective.status == "unknown" and setting.provider_default.status == "known":
        return f"Unknown · default {value(setting.provider_default, unit)}"
    return value(setting.effective, unit)


def render(report):
    d, s = report.destination, report.settings
    effort = setting_value(s.reasoning_effort)
    if s.reasoning_effort.domain.choices:
        effort += f" · {', '.join(s.reasoning_effort.domain.choices)}"
    compaction = [
        (label, setting_value(setting, unit))
        for label, setting, unit in (
            ("Compaction window", s.compaction_window_tokens, " tokens"),
            ("Compaction threshold", s.compaction_threshold_tokens, " tokens"),
            ("Compaction threshold", s.compaction_threshold_percent, "% of window"),
        ) if setting.domain.status != "unsupported"
    ]
    tools = report.available_tools
    return notice(TITLE, ("Agent", d.provider), ("Destination", d.id),
                  ("Account", d.account or ("Gateway binding" if report.selectable_logins == () and
                                            d.provider != "unknown" else "Unknown")),
                  ("Model", d.alias or ("CLI-managed" if report.alias_source == "cli_managed" else "Unknown")),
                  ("Reasoning effort", effort),
                  ("Model context limit", value(report.model_context_limit_tokens, " tokens")),
                  ("CLI context window", setting_value(s.context_window_tokens, " tokens")),
                  *compaction,
                  ("Turn timeout", setting_value(s.turn_timeout_seconds, " s")),
                  ("Tools", ", ".join(TOOL_LABEL[t] for t in tools.value) if tools.value else "Unknown"),
                  report.installed_cli.source)
