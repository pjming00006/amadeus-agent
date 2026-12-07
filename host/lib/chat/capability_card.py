"""The compact /agent capability view, backed by the same reports as agent-capabilities."""

from chat.telegram_format import notice

TITLE = "🤖 Agent capabilities"

TOOL_LABEL = {"shell": "shell", "read_files": "file reads", "image_input": "images",
              "document_input": "documents"}
SETUP_LABEL = {"configured": "Configured", "setup_required": "Setup required", "unavailable": "Unavailable"}


def value(reading, unit=""):
    if reading.status == "known":
        return f"{reading.value:,}{unit}" if isinstance(reading.value, int) else str(reading.value)
    return reading.status.capitalize()


def setting_value(setting, unit=""):
    effective = value(setting.effective, unit)
    if setting.effective.status in ("unknown", "unavailable"):
        if setting.runtime_override.status == "known":
            return f"{effective} · configured {value(setting.runtime_override, unit)}"
        if setting.provider_default.status == "known":
            return f"{effective} · default {value(setting.provider_default, unit)}"
    return effective


def model_value(report):
    model = report.observed_model_alias or "Unknown"
    if report.alias_source == "cli_managed":
        return "CLI-managed"
    if report.alias_source == "host_setting":
        return f"{model} (host setting)"
    return model


def setup_value(report):
    return SETUP_LABEL.get(report.gateway_setup.value, "Unknown") if report.gateway_setup else None


def gateway_binding(report):
    return {"gateway": "Gateway binding", "saved_gateway": "Saved gateway Alt directory",
            "unsupported": "Unsupported stored login", "unknown": "Unknown"}[report.binding]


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
                  ("Account", d.account if report.binding == "login" else gateway_binding(report)),
                  ("Model", model_value(report)),
                  ("Gateway setup", setup_value(report)),
                  ("Reasoning effort", effort),
                  ("Model context limit", value(report.model_context_limit_tokens, " tokens")),
                  ("CLI context window", setting_value(s.context_window_tokens, " tokens")),
                  *compaction,
                  ("Turn timeout", setting_value(s.turn_timeout_seconds, " s")),
                  ("Tools", ", ".join(TOOL_LABEL[t] for t in tools.value) if tools.value else "Unknown"),
                  report.installed_cli.source)
