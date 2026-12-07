"""Read-only capability and settings vocabulary for host provider adapters."""

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Generic, Literal, Protocol, TypeVar

import accounts
import host_config
from chat import chat_turn

PROVIDERS = ("claude", "codex", "deepseek", "local")
T = TypeVar("T")
Effort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
AliasSource = Literal["conversation", "destination", "provider_default", "host_setting", "unknown", "cli_managed"]
Tool = Literal["shell", "read_files", "image_input", "document_input"]
GatewaySetup = Literal["configured", "setup_required", "unavailable", "unknown"]
Binding = Literal["login", "gateway", "unsupported", "unknown"]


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
    # ID projections for the existing built-ins. The routing registry can supply IDs directly later.
    login_ids: dict[str, str]
    alias_ids: dict[str, str]

    def describe(self, destination: Destination, cfg: dict) -> tuple[
        Reading[int], RunSettings, Reading[tuple[Tool, ...]], Reading[GatewaySetup] | None,
    ]: ...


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
    return tuple(adapter(provider).login_ids) if provider in PROVIDERS else ()


def all_destinations() -> list[Destination]:
    result = []
    for provider in PROVIDERS:
        a = adapter(provider)
        if a.login_ids:
            result.extend(Destination(id_, provider, account, None) for account, id_ in a.login_ids.items())
            result.extend(Destination(f"{id_}-{alias_id}", provider, account, alias)
                          for account, id_ in a.login_ids.items() for alias, alias_id in a.alias_ids.items())
        else:
            result.extend(Destination(id_, provider, None, alias) for alias, id_ in a.alias_ids.items())
    return result


def host_model(cfg: dict, key: str) -> tuple[object, bool]:
    raw = host_config.settings(cfg).get(key)
    return raw, raw is not None and raw is not False and raw != ""


def selected(provider: str, account: str | None, model: str | None, cfg: dict) -> Report:
    """Project the main-based selection. Only a legacy personal sentinel maps to the gateway binding."""
    if provider not in PROVIDERS:
        # No arbitrary provider, account or model strings are echoed.
        return describe(Destination(None, "unknown", None, None), cfg, "unknown")
    a = adapter(provider)
    if a.login_ids:
        binding = accounts.pick(provider, account)
        base_id = a.login_ids.get(binding)
        if provider == "codex":
            raw, explicit = host_model(cfg, "codex_model")
            if explicit:
                alias = raw if isinstance(raw, str) and raw in a.alias_ids else None
                id_ = f"{base_id}-{a.alias_ids[alias]}" if base_id and alias else None
                return describe(Destination(id_, provider, binding, alias), cfg, "host_setting")
        return describe(Destination(base_id, provider, binding, None), cfg, "cli_managed")

    raw, explicit = host_model(cfg, f"{provider}_model_alias")
    own = None
    if provider == "local":
        raw = raw if explicit else "local-qwen"
    else:
        from chat import chat_selection

        own = chat_selection.model_env(provider, model)
        raw = own or (raw if explicit else chat_selection.default_model(provider, cfg=cfg))
    source = "conversation" if own else "host_setting" if explicit else "provider_default"
    alias = raw if isinstance(raw, str) and raw in a.alias_ids else None
    binding = account if account in accounts.ACCOUNTS and account != accounts.DEFAULT else None
    id_ = a.alias_ids.get(alias) if binding is None else None
    return describe(Destination(id_, provider, binding, alias), cfg, source)


def describe(destination: Destination, cfg: dict, alias_source: AliasSource | None = None) -> Report:
    """Inspect a resolved, trusted destination. Future profile references can supply their own IDs."""
    provider = destination.provider
    logins = selectable_logins(provider)
    observed_alias = destination.alias
    setup = None
    if provider in PROVIDERS:
        limit, settings, tools, setup = adapter(provider).describe(destination, cfg)
        binding = ("login" if destination.account in logins else "gateway" if not logins and
                   destination.account is None else "unsupported")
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
                if isinstance(raw, str) and raw in adapter(provider).alias_ids:
                    observed_alias = raw
    return Report(destination, logins, alias_source, observed_alias, binding, limit, settings, tools, setup)


BRIDGE_DEADLINE = "Telegram bridge turn deadline"
BRIDGE_TIMEOUT_POLICY = Domain[int]("supported", BRIDGE_DEADLINE, maximum=chat_turn.RUN_TIMEOUT)


def bridge_timeout() -> Setting[int]:
    return Setting(Domain("unsupported", BRIDGE_DEADLINE),
                   Reading("unset", "No provider turn deadline"),
                   Reading("unset", "No provider turn deadline"),
                   known(chat_turn.RUN_TIMEOUT, BRIDGE_DEADLINE), BRIDGE_TIMEOUT_POLICY)
