"""Settings observed at the Codex-on-gateway launch boundary."""

from dataclasses import dataclass, replace
import math

import host_config
from gateway import model_gateway
from model_capabilities import (
    BRIDGE_DEADLINE, BRIDGE_TIMEOUT_POLICY, COMPACT_SETTING, Domain, Effort, GatewaySetup, Reading, RunSettings,
    Setting, Tool, adapter, known, native,
)
from chat.chat_turn import RUN_TIMEOUT

BUNDLE = "gateway/models.json"
CLIENT = "Gateway client context_windows"
SETUP = "Gateway client configuration"
LOCAL = "providers/local/provider.sh"
MAX_MINUTES = (2**63 - 1) // 60


def member(obj, key):
    return obj.get(key) if isinstance(obj, dict) else None


def window_setting(default, runtime, minimum, has_alias):
    value = known(runtime, CLIENT) if runtime else Reading("unset" if has_alias else "unknown", CLIENT)
    return Setting(Domain("supported", LOCAL, minimum=minimum),
                   known(default, BUNDLE) if default else Reading("unknown", BUNDLE),
                   value,
                   value if runtime else Reading("unknown", "CLI model default" if has_alias else CLIENT))


def timeout(provider, cfg):
    key = f"{provider}_turn_timeout_minutes"
    value = host_config.settings(cfg).get(key)
    # local_minutes accepts a positive decimal in the shell's signed integer range.
    raw = str(value)
    minutes = int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 19 else 0
    # Bash arithmetic interprets zero-prefixed arguments as octal. Uncertain launches stay unknown.
    odd = minutes > MAX_MINUTES or (minutes and raw.startswith("0"))
    if odd:
        override = effective = Reading("unknown", key)
    else:
        override = known(minutes * 60, key) if minutes else Reading("unset", key)
        deadline = (minutes or 15) * 60
        effective = known(min(deadline, RUN_TIMEOUT), BRIDGE_DEADLINE if deadline >= RUN_TIMEOUT else
                          (key if minutes else LOCAL))
    return Setting(Domain("supported", LOCAL, minimum=60, maximum=MAX_MINUTES * 60, multiple_of=60),
                   known(900, LOCAL), override, effective, BRIDGE_TIMEOUT_POLICY)


def client_window(client, alias):
    """The alias's window from the gateway client file (context_windows), or None."""
    aliases = member(client, "aliases")
    if not (isinstance(aliases, dict) and alias is not None and alias in aliases):
        return None
    window = member(member(client, "context_windows"), alias)
    return math.floor(window) if type(window) in (int, float) and 1024 <= window <= (2**63 - 1) // 2 else None


def gateway_setup(client, alias) -> Reading[GatewaySetup]:
    if alias is None:
        return Reading("unknown", "No allowlisted gateway alias")
    aliases = member(client, "aliases")
    if any(not isinstance(member(client, field), str) or not client[field] for field in ("base_url", "api_key")):
        return known("unavailable", SETUP)
    if not isinstance(aliases, dict) or alias not in aliases or aliases[alias] not in (None, ""):
        return known("setup_required", SETUP)
    return known("configured", SETUP)


@dataclass(frozen=True)
class Gateway:
    reportable_aliases: tuple[str, ...] = ("local-qwen", "luna", "deepseek-flash", "deepseek-pro")
    effort: Setting[Effort] = native(Domain("unverified", LOCAL))
    model_limit: Reading[int] = Reading("unknown", BUNDLE)

    def describe(self, destination, cfg):
        alias = destination.alias
        try:
            model = model_gateway.load_models().get(alias, {})
        except model_gateway.GatewayError:
            model = {}
        client = model_gateway.client()
        # Project only numbers, tool categories and a fixed setup status from client metadata.
        aliases = member(client, "aliases")
        has_alias = isinstance(aliases, dict) and alias is not None and alias in aliases
        setup = gateway_setup(client, alias)
        window = client_window(client, alias)
        default = model.get("context_window")
        text_only = member(client, "text_only")
        if has_alias and isinstance(text_only, list):
            image = ("image_input",) if alias not in text_only else ()
            tools_source = "Gateway client text_only and Codex launch"
        else:
            image = ("image_input",) if model and model.get("vision", True) else ()
            tools_source = "Gateway bundle and Codex launch"
        limit = self.model_limit if model else Reading("unknown", BUNDLE)
        if model.get("backend") == "vllm" and default:
            limit = known(default, BUNDLE)
        tools: tuple[Tool, ...] = ("shell", "read_files", "document_input") + image
        effort = self.effort
        context = window_setting(default, window, 1024, has_alias)
        compact = window_setting(default * 2 // 3 if default else None,
                                 window * 2 // 3 if window else None, 1024 * 2 // 3, has_alias)
        deadline = timeout(destination.provider, cfg)
        if setup.value != "configured" or destination.account is not None:
            if setup.value == "configured":
                effective = Reading("unknown", "Settings for the saved gateway directory are unverified")
            else:
                effective = Reading("unavailable" if setup.status == "known" else "unknown", setup.source)
            effort, context, compact, deadline = (
                replace(setting, effective=effective) for setting in (effort, context, compact, deadline)
            )
        return limit, RunSettings(
            reasoning_effort=effort,
            context_window_tokens=context,
            compaction_window_tokens=native(Domain("unsupported", LOCAL)),
            compaction_threshold_tokens=compact,
            compaction_threshold_percent=native(Domain("unsupported", LOCAL)),
            turn_timeout_seconds=deadline,
        ), known(tools, tools_source), setup

    def launch_window(self, destination):
        """Codex doesn't know a gateway model's window: the client file's, passed per run."""
        return client_window(model_gateway.client(), destination.alias)

    def chat_launch(self, destination, compact_at, window, *, configured_window=None):
        """Set a client-configured window and use the shared Codex compaction flag."""
        items = ["-c", f"model_context_window={configured_window}"] if configured_window else []
        return items + adapter("codex").chat_launch(destination, compact_at, window)

    def chat_settings(self, report, compact_at, window):
        settings = report.settings
        if report.destination.account is not None or (report.gateway_setup and
                                                      report.gateway_setup.value != "configured"):
            return settings
        point = known(compact_at, COMPACT_SETTING)
        return replace(settings, compaction_threshold_tokens=replace(
            settings.compaction_threshold_tokens, runtime_override=point, effective=point))


ADAPTER = Gateway({"local-qwen": "local-qwen", "luna": "local-luna",
                   "deepseek-flash": "local-deepseek-flash", "deepseek-pro": "local-deepseek-pro"})
