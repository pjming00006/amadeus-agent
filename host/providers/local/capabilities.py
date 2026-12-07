"""Settings observed at the Codex-on-gateway launch boundary."""

from dataclasses import dataclass, field
import math

import host_config
from gateway import model_gateway
from model_capabilities import BRIDGE_DEADLINE, Domain, Effort, Reading, RunSettings, Setting, Tool, known, native
from chat.chat_turn import RUN_TIMEOUT

BUNDLE = "gateway/models.json"
CLIENT = "Gateway client context_windows"
LOCAL = "providers/local/provider.sh"


def member(obj, key):
    return obj.get(key) if isinstance(obj, dict) else None


def window_setting(default, runtime, minimum, live):
    value = known(runtime, CLIENT) if runtime else Reading("unset" if live else "unknown", CLIENT)
    return Setting(Domain("supported", LOCAL, minimum=minimum),
                   known(default, BUNDLE) if default else Reading("unknown", BUNDLE),
                   value,
                   value if runtime else Reading("unknown", "CLI model default" if live else CLIENT))


def timeout(provider, cfg):
    key = f"{provider}_turn_timeout_minutes"
    value = host_config.settings(cfg).get(key)
    # local_minutes accepts a positive decimal in the shell's signed integer range.
    raw = str(value)
    minutes = int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 19 else 0
    # Bash arithmetic interprets zero-prefixed arguments as octal. Uncertain launches stay unknown.
    odd = minutes > (2**63 - 1) // 60 or (minutes and raw.startswith("0"))
    if odd:
        override = effective = Reading("unknown", key)
    else:
        override = known(minutes * 60, key) if minutes else Reading("unset", key)
        deadline = (minutes or 15) * 60
        effective = known(min(deadline, RUN_TIMEOUT), BRIDGE_DEADLINE if deadline >= RUN_TIMEOUT else
                          (key if minutes else LOCAL))
    return Setting(Domain("supported", LOCAL, minimum=60, maximum=RUN_TIMEOUT),
                   known(900, LOCAL), override, effective)


@dataclass(frozen=True)
class Gateway:
    alias_ids: dict[str, str]
    login_ids: dict[str, str] = field(default_factory=dict)
    effort: Setting[Effort] = native(Domain("unverified", LOCAL))
    model_limit: Reading[int] = Reading("unknown", BUNDLE)

    def describe(self, destination, cfg):
        alias = destination.alias
        try:
            model = model_gateway.load_models().get(alias, {})
        except model_gateway.GatewayError:
            model = {}
        client = model_gateway.client()
        # Project numbers and a single boolean from gateway data. The client key, URLs and errors stay private.
        aliases = member(client, "aliases")
        live = isinstance(aliases, dict) and alias in aliases
        window = member(member(client, "context_windows"), alias) if live else None
        window = math.floor(window) if type(window) in (int, float) and 1024 <= window <= (2**63 - 1) // 2 else None
        default = model.get("context_window")
        text_only = member(client, "text_only")
        if live and isinstance(text_only, list):
            image = ("image_input",) if alias not in text_only else ()
            tools_source = "Gateway client text_only and Codex launch"
        else:
            image = ("image_input",) if model and model.get("vision", True) else ()
            tools_source = "Gateway bundle and Codex launch"
        limit = self.model_limit if model else Reading("unknown", BUNDLE)
        if model.get("backend") == "vllm" and default:
            limit = known(default, BUNDLE)
        tools: tuple[Tool, ...] = ("shell", "read_files", "document_input") + image
        return (
            limit,
            RunSettings(
                reasoning_effort=self.effort,
                context_window_tokens=window_setting(default, window, 1024, live),
                compaction_window_tokens=native(Domain("unsupported", LOCAL)),
                compaction_threshold_tokens=window_setting(default * 2 // 3 if default else None,
                                                           window * 2 // 3 if window else None, 1024 * 2 // 3, live),
                compaction_threshold_percent=native(Domain("unsupported", LOCAL)),
                turn_timeout_seconds=timeout(destination.provider, cfg),
            ),
            known(tools, tools_source),
        )


ADAPTER = Gateway({"local-qwen": "local", "luna": "local"})
