"""Read-only capability and settings vocabulary for host provider adapters."""

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Generic, Literal, Protocol, TypeVar
import types

import accounts
import host_config
from chat import chat_turn

ROOT = host_config.RA_ROOT
PROVIDERS = ("claude", "codex", "deepseek", "local")
T = TypeVar("T")
Effort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
AliasSource = Literal["conversation", "destination", "provider_default", "host_setting", "unknown", "cli_managed"]
Tool = Literal["shell", "read_files", "image_input", "document_input"]


@dataclass(frozen=True)
class Reading(Generic[T]):
    status: Literal["known", "unknown", "unset", "unsupported"]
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


@dataclass(frozen=True)
class Setting(Generic[T]):
    domain: Domain[T]
    provider_default: Reading[T]
    runtime_override: Reading[T]
    effective: Reading[T]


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
    """Read projection of an existing selection. ID is absent if its alias cannot be resolved."""

    id: str | None
    provider: str
    account: str | None
    alias: str | None


@dataclass(frozen=True)
class Report:
    destination: Destination
    selectable_logins: tuple[str, ...]
    alias_source: AliasSource
    model_context_limit_tokens: Reading[int]
    settings: RunSettings
    available_tools: Reading[tuple[Tool, ...]]
    tool_inventory: Reading[tuple[Tool, ...]] = field(
        default=Reading("unknown", "Run-specific permissions, plugins and MCP servers"))
    installed_cli: Reading[str] = field(
        default=Reading("unknown", "Installed CLI capabilities unverified"))


class Adapter(Protocol):
    # ID projections for the existing built-ins. The routing registry can supply IDs directly later.
    login_ids: dict[str, str]
    alias_ids: dict[str, str]

    def describe(self, destination: Destination, cfg: dict) -> tuple[
        Reading[int], RunSettings, Reading[tuple[Tool, ...]]
    ]: ...


@lru_cache
def adapter(provider: str) -> Adapter:
    """Load the bundle's provider adapter, following the usage.py provider convention."""
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider")
    path = ROOT / "providers" / provider / "capabilities.py"
    module = types.ModuleType(f"ra_capabilities_{provider}")
    exec(compile(path.read_text(), str(path), "exec"), module.__dict__)  # noqa: S102
    return module.ADAPTER


def selectable_logins(provider: str) -> tuple[str, ...]:
    return tuple(adapter(provider).login_ids) if provider in PROVIDERS else ()


def all_destinations(cfg: dict) -> list[Destination]:
    result = []
    for provider in PROVIDERS:
        a = adapter(provider)
        if a.login_ids:
            result.extend(Destination(id_, provider, account, None) for account, id_ in a.login_ids.items())
        elif provider == "local":
            result.append(local_destination(cfg))
        else:
            result.extend(Destination(id_, provider, None, alias) for alias, id_ in a.alias_ids.items())
    return result


def local_destination(cfg: dict) -> Destination:
    # This is one built-in destination with a host-configured alias. Keep the ID when the alias is unknown.
    raw = host_config.settings(cfg).get("local_model_alias")
    value = "local-qwen" if raw in (None, False, "") else raw
    alias = value if isinstance(value, str) and value in adapter("local").alias_ids else None
    return Destination("local", "local", None, alias)


def selected(provider: str, account: str | None, model: str | None, cfg: dict) -> Report:
    """Project the actual selection. A gateway account is absent even with a legacy sentinel."""
    if provider not in PROVIDERS:
        # No arbitrary provider, account or model strings are echoed.
        return describe(Destination(None, "unknown", None, None), cfg, "unknown")
    a = adapter(provider)
    if a.login_ids:
        binding = accounts.pick(provider, account)
        return describe(Destination(a.login_ids.get(binding), provider, binding, None), cfg, "cli_managed")

    if provider == "local":
        d = local_destination(cfg)
        setting = host_config.settings(cfg).get("local_model_alias")
        source = "provider_default" if setting in (None, False, "") else "host_setting"
        return describe(d, cfg, source if d.alias else "unknown")

    from chat import chat_selection

    own = chat_selection.model_env(provider, model)
    alias = own or chat_selection.default_model(provider, cfg=cfg)
    setting = host_config.settings(cfg).get("deepseek_model_alias")
    source = "conversation" if own else "host_setting" if setting not in (None, False, "") else "provider_default"
    id_ = a.alias_ids.get(alias)
    return describe(Destination(id_, provider, None, alias if id_ else None), cfg, source if id_ else "unknown")


def describe(destination: Destination, cfg: dict, alias_source: AliasSource | None = None) -> Report:
    """Inspect a resolved, trusted destination. Future profile references can supply their own IDs."""
    provider = destination.provider
    if provider in PROVIDERS:
        limit, settings, tools = adapter(provider).describe(destination, cfg)
    else:
        limit = tools = Reading("unknown", "No capability adapter")
        setting = native(Domain("unverified", "No capability adapter"))
        settings = RunSettings(setting, setting, setting, setting, setting, bridge_timeout())
    if alias_source is None:
        alias_source = "destination" if destination.alias else "cli_managed" if destination.account else "unknown"
    return Report(destination, selectable_logins(provider), alias_source, limit, settings, tools)


BRIDGE_DEADLINE = "Telegram bridge turn deadline"


def bridge_timeout() -> Setting[int]:
    return Setting(Domain("unsupported", BRIDGE_DEADLINE),
                   Reading("unset", "No provider turn deadline"),
                   Reading("unset", "No provider turn deadline"),
                   known(chat_turn.RUN_TIMEOUT, BRIDGE_DEADLINE))
