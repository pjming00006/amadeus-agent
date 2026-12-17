"""Read-only capability and settings vocabulary for host provider adapters.

Chat compaction (docs/architecture/chat-compaction.md): each provider adapter reports the context window its
CLI used for a chat turn ("context_window" in the provider_chat metrics). record_window() keeps the last one
per profile (provider, account, model), so a new conversation on that profile starts with it. compact_at()
turns the owner's chat_compact_at_tokens setting into the profile's compaction point, and each adapter's
chat_launch() maps that point to its CLI's flag or environment variable. Run by provider.sh through
lib/common.sh chat_compaction:
  launch PROVIDER ACCOUNT MODEL [WINDOW]   the compaction point, cached window (0 = unknown), then the adapter's
                                           launch items, one per line
  record PROVIDER ACCOUNT MODEL WINDOW     saves an observed window (a chat.context_window action event)
"""

from dataclasses import dataclass, field, replace
import fcntl
from functools import lru_cache
import json
import math
import pathlib
import sys
import time
from typing import Generic, Literal, Protocol, TypeVar

import accounts
import host_config
import named_profiles
from chat import chat_selection, chat_turn
from ra_common import destinations
from tracing import tracing

PROVIDERS = ("claude", "codex", "deepseek", "local")
T = TypeVar("T")
Effort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
AliasSource = Literal["conversation", "destination", "provider_default", "host_setting", "unknown", "cli_managed"]
Tool = Literal["shell", "read_files", "image_input", "document_input"]
GatewaySetup = Literal["configured", "setup_required", "unavailable", "unknown"]
Binding = Literal["login", "gateway", "saved_gateway", "unsupported", "unknown"]


@dataclass(frozen=True)
class Reading(Generic[T]):
    status: Literal["known", "unknown", "unset", "unsupported", "unavailable"]
    source: str
    value: T | None = None


def known(value: T, source: str) -> Reading[T]:
    return Reading("known", source, value)


@dataclass(frozen=True)
class Domain(Generic[T]):
    status: Literal["supported", "model_dependent", "unverified", "unsupported"]
    source: str
    choices: tuple[T, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    multiple_of: int | None = None


@dataclass(frozen=True)
class Setting(Generic[T]):
    domain: Domain[T]
    provider_default: Reading[T]
    runtime_override: Reading[T]
    effective: Reading[T]
    host_policy: Domain[T] | None = None


def native(domain: Domain[T]) -> Setting[T]:
    status = "unsupported" if domain.status == "unsupported" else "unknown"
    value = Reading(status, domain.source)
    return Setting(domain, value, value, value)


@dataclass(frozen=True)
class RunSettings:
    reasoning_effort: Setting[Effort]
    context_window_tokens: Setting[int]
    compaction_window_tokens: Setting[int]
    compaction_threshold_tokens: Setting[int]
    compaction_threshold_percent: Setting[int]
    turn_timeout_seconds: Setting[int]


@dataclass(frozen=True)
class Destination:
    """A fixed tuple. An unresolved or unsupported selection has no built-in ID."""

    id: str | None
    provider: str
    account: str | None
    alias: str | None


@dataclass(frozen=True)
class Report:
    destination: Destination
    selectable_logins: tuple[str, ...]
    alias_source: AliasSource
    observed_model_alias: str | None
    binding: Binding
    model_context_limit_tokens: Reading[int]
    settings: RunSettings
    available_tools: Reading[tuple[Tool, ...]]
    gateway_setup: Reading[GatewaySetup] | None = None
    tool_inventory: Reading[tuple[Tool, ...]] = field(
        default=Reading("unknown", "Run-specific permissions, plugins and MCP servers"))
    installed_cli: Reading[str] = field(
        default=Reading("unknown", "Installed CLI capabilities unverified"))


class Adapter(Protocol):
    def describe(self, destination: Destination, cfg: dict) -> tuple[
        Reading[int], RunSettings, Reading[tuple[Tool, ...]], Reading[GatewaySetup] | None,
    ]: ...

    def chat_launch(self, destination: Destination, compact_at: int, window: int | None, *,
                    configured_window: int | None = None) -> list[str]:
        """The CLI's flags or environment assignments for a chat turn's compaction point."""
        ...

    def launch_window(self, destination: Destination) -> int | None:
        """The window the adapter configures itself (a gateway's client file), or None to use the observed one."""
        ...

    def chat_settings(self, report: "Report", compact_at: int, window: int | None) -> RunSettings:
        """The report's settings with the chat compaction point as the CLI gets it."""
        ...


COMPACT_SETTING = "chat_compact_at_tokens"
COMPACT_DEFAULT = 200_000  # = the registry default (ra_common/user_settings.py), for offline launches
UNKNOWN_WINDOW_COMPACT = 128_000  # the compaction point's cap while a profile's window is unknown
NUDGE_MARGIN = 1.25  # the long-chat nudge fires past the compaction point + 25% (lib/chat/chat_idle.py)
OBSERVED = "Observed chat context window (CLI report or configured gateway window)"
WINDOWS = pathlib.Path.home() / ".local/state/remote-agent/context-windows.json"
MAX_WINDOW = 2**31


def window_value(value):
    """A plausible token count, or None."""
    return value if type(value) is int and 1024 <= value <= MAX_WINDOW else None


def compact_at(setting, window):
    """The profile's compaction point: min(setting, 2/3 of its window), or min(setting, 128K) when the window is
    unknown. Never guessed from a model name."""
    setting = setting if type(setting) is int and setting > 0 else COMPACT_DEFAULT
    window = window_value(window)
    return min(setting, window * 2 // 3 if window else UNKNOWN_WINDOW_COMPACT)


def nudge_at(point):
    """The first context size that is at least 25% above the requested compaction point."""
    return math.ceil(point * NUDGE_MARGIN)


def compact_setting():
    """The owner's chat_compact_at_tokens (runtime settings), or the default when the store can't be read."""
    value = host_config.operational_limit(COMPACT_SETTING, COMPACT_DEFAULT)
    return value if type(value) is int and value > 0 else COMPACT_DEFAULT


def profile_key(provider, account, model):
    """The provider, login and resolved launch model (empty for a CLI-managed default)."""
    return f"{provider}/{account or accounts.default()}/{model or ''}"


def _windows(path):
    try:
        data = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def observed_window(provider, account, model, path=None):
    """The last window observed for this profile, or None."""
    entry = _windows(path or WINDOWS).get(profile_key(provider, account, model))
    return window_value(entry.get("window")) if isinstance(entry, dict) else None


def record_window(provider, account, model, window, path=None, now=None):
    """Keep the window a chat turn reported for its profile. False when it isn't a plausible window."""
    window = window_value(window)
    if window is None or provider not in PROVIDERS:
        return False
    path = pathlib.Path(path or WINDOWS)
    key = profile_key(provider, account, model)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _windows(path)
        entry = data.get(key)
        if isinstance(entry, dict) and entry.get("window") == window:
            return True
        data[key] = {"window": window, "at": int(now if now is not None else time.time())}
        host_config.write_json(path, data, unique_temp=True)
    return True


def chat_report(report: Report, setting=None, path=None, *, cfg=None) -> Report:
    """Project the configured or last observed window and the compaction point for chat."""
    d = report.destination
    if d.provider not in PROVIDERS:
        return report
    impl = adapter(d.provider)
    model = report.observed_model_alias or d.alias
    if d.provider == "codex" and not d.alias and report.alias_source == "host_setting":
        raw, _ = host_model(host_config.load() if cfg is None else cfg, "codex_model")
        model = raw if isinstance(raw, str) else model
    window = window_value(impl.launch_window(replace(d, alias=model)))
    window = window or observed_window(d.provider, d.account, model, path)
    limit, settings = report.model_context_limit_tokens, report.settings
    if window and (report.gateway_setup is None or
                   (report.binding == "gateway" and report.gateway_setup.value == "configured")):
        limit = known(window, OBSERVED)
        settings = replace(settings, context_window_tokens=replace(settings.context_window_tokens, effective=limit))
    point = compact_at(compact_setting() if setting is None else setting, window)
    report = replace(report, model_context_limit_tokens=limit, settings=settings)
    return replace(report, settings=impl.chat_settings(report, point, window))


def chat_launch(provider, account, model, window=None, setting=None, path=None):
    """Return the compaction point, cached window and launch items. A supplied window of 0 means
    the launcher's client file has no override.
    """
    destination = Destination(None, provider, account, model or None)
    impl = adapter(provider)
    configured = window_value(impl.launch_window(destination) if window is None else window)
    cached = observed_window(provider, account, model, path)
    window = configured or cached
    point = compact_at(compact_setting() if setting is None else setting, window)
    return point, cached, impl.chat_launch(destination, point, window, configured_window=configured)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 3 and not args[2]:
        args[2] = accounts.default()  # RA_ACCOUNT unset: the default account
    if len(args) in (4, 5) and args[0] == "launch":
        window = None
        if len(args) == 5:
            window = int(args[4]) if args[4].isdecimal() else 0
        point, cached, items = chat_launch(*args[1:4], window)
        print("\n".join([str(point), str(cached or 0), *items]))
        return 0
    if len(args) == 5 and args[0] == "record":
        provider = args[1] if args[1] in PROVIDERS else None
        window = int(args[4]) if args[4].isdecimal() else None
        try:
            saved = record_window(*args[1:4], window)
        except OSError:
            tracing.write_action("chat", "chat.context_window", "error", "write_failed", provider=provider)
            return 1
        if not saved:
            tracing.write_action("chat", "chat.context_window", "refused", "invalid_window", provider=provider)
            return 2
        tracing.write_action("chat", "chat.context_window", "ok", None, provider=provider, window=window)
        return 0
    print("usage: model_capabilities.py launch PROVIDER ACCOUNT MODEL [WINDOW] | record PROVIDER ACCOUNT MODEL WINDOW",
          file=sys.stderr)
    return 2


@lru_cache
def adapter(provider: str) -> Adapter:
    """Load the bundle's provider adapter, following the usage.py provider convention."""
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider")
    module = accounts.load_provider_module(provider, "capabilities")
    if module is None:
        raise FileNotFoundError(f"Capability adapter missing for {provider}")
    return module.ADAPTER


def selectable_logins(provider: str) -> tuple[str, ...]:
    return accounts.accounts_of(provider) if accounts.binding_kind(provider) == "multi" else ()


def all_destinations() -> list[Destination]:
    return [Destination(d.ref.id, d.agent, d.account, d.alias) for d in named_profiles.registry({}).values()]


def host_model(cfg: dict, key: str) -> tuple[object, bool]:
    raw = host_config.settings(cfg).get(key)
    return raw, raw is not None and raw is not False and raw != ""


def selected(provider: str, account: str | None, model: str | None, cfg: dict, *, session=None) -> Report:
    """Resolve the routing identity and observe the model the harness will use."""
    if provider not in PROVIDERS:
        # No arbitrary provider, account or model strings are echoed.
        return describe(Destination(None, "unknown", None, None), cfg, "unknown")
    if selectable_logins(provider):
        binding = accounts.pick(provider, account)
        d = destinations.find(provider, binding)
        return describe(Destination(d.ref.id if d else None, provider, binding, None), cfg)

    own = chat_selection.model_env(provider, model)
    alias = own or chat_selection.default_model(provider, cfg=cfg)
    alias = alias if alias in chat_selection.models_of(provider).values() else None
    binding = account if account in accounts.names() and account != accounts.default() else None
    d = destinations.find(provider, binding, alias)
    source = ("conversation" if own else
              "host_setting" if host_model(cfg, f"{provider}_model_alias")[1] else "provider_default")
    return describe(Destination(d.ref.id if d else None, provider, binding, alias), cfg, source,
                    saved_gateway=accounts.saved_gateway_session(provider, binding, session))


def describe(destination: Destination, cfg: dict, alias_source: AliasSource | None = None, *,
             saved_gateway=False) -> Report:
    """Inspect a resolved, trusted destination. Future profile references can supply their own IDs."""
    provider = destination.provider
    logins = selectable_logins(provider)
    observed_alias = destination.alias
    setup = None
    if provider in PROVIDERS:
        observed_destination = destination
        if provider == "local" and destination.alias is None:
            raw, explicit = host_model(cfg, "local_model_alias")
            raw = raw if explicit else "local-qwen"
            observed_alias = raw if isinstance(raw, str) and raw in adapter(provider).reportable_aliases else None
            observed_destination = Destination(destination.id, provider, destination.account, observed_alias)
            alias_source = "host_setting" if explicit else "provider_default"
        binding = ("login" if destination.account in logins else "gateway" if not logins and
                   destination.account is None else "saved_gateway" if saved_gateway else "unsupported")
        limit, settings, tools, setup = adapter(provider).describe(observed_destination, cfg)
    else:
        binding = "unknown"
        limit = tools = Reading("unknown", "No capability adapter")
        setting = native(Domain("unverified", "No capability adapter"))
        settings = RunSettings(setting, setting, setting, setting, setting, bridge_timeout())
    if alias_source is None:
        alias_source = "destination" if destination.alias else "cli_managed" if destination.account else "unknown"
        if provider == "codex" and destination.alias is None:
            raw, explicit = host_model(cfg, "codex_model")
            if explicit:
                alias_source = "host_setting"
                if isinstance(raw, str) and raw in adapter(provider).reportable_aliases:
                    observed_alias = raw
    return Report(destination, logins, alias_source, observed_alias, binding, limit, settings, tools, setup)


BRIDGE_DEADLINE = "Telegram bridge turn deadline"
BRIDGE_TIMEOUT_POLICY = Domain[int]("supported", BRIDGE_DEADLINE, maximum=chat_turn.RUN_TIMEOUT)


def bridge_timeout() -> Setting[int]:
    return Setting(Domain("unsupported", BRIDGE_DEADLINE),
                   Reading("unset", "No provider turn deadline"),
                   Reading("unset", "No provider turn deadline"),
                   known(chat_turn.RUN_TIMEOUT, BRIDGE_DEADLINE), BRIDGE_TIMEOUT_POLICY)
