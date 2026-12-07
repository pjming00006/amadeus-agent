"""Pure resolution and identity for one authorized execution destination."""

from dataclasses import dataclass
import hashlib
import json
import re

import task_preferences

# Stable reference IDs and aliases must come from a trusted registry or capability report.
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")


@dataclass(frozen=True)
class Policy:
    bridge_timeout: int
    provider_timeout: int | None = None
    effort_control: bool = False
    context_window: int | None = None
    compaction_threshold: int | None = None


@dataclass(frozen=True)
class Resolved:
    requested: dict
    effective: dict
    sources: dict
    reasons: dict
    missing: tuple[str, ...]


def resolve(defaults, overrides, policy):
    """Resolve anew for each destination using the original task overrides."""
    defaults = task_preferences.validate(defaults)
    overrides = task_preferences.validate(overrides)
    requested = defaults | overrides
    sources = {key: "task" if key in overrides else "destination" for key in requested}
    reasons = {}
    cap = min(policy.bridge_timeout, policy.provider_timeout or policy.bridge_timeout)
    timeout = requested.get("turn_timeout_seconds", cap)
    if timeout > cap:
        reasons["turn_timeout_seconds"] = "host_limit"
    effective = {"turn_timeout_seconds": min(timeout, cap),
                 "bridge_timeout_seconds": min(timeout, policy.bridge_timeout)
                 if "turn_timeout_seconds" in requested and timeout < cap else policy.bridge_timeout,
                 "provider_timeout_seconds": policy.provider_timeout,
                 "context_window_tokens": policy.context_window,
                 "compaction_threshold_tokens": policy.compaction_threshold,
                 "launch_reasoning_effort": None, "reasoning_effort": None}
    if effort := requested.get("reasoning_effort"):
        if policy.effort_control:
            effective["launch_reasoning_effort"] = effort
        else:
            reasons["reasoning_effort"] = "control_unverified"
    missing = () if policy.effort_control else tuple(requested.get("requires", ()))
    return Resolved(requested, effective, sources, reasons, missing)


def snapshot(destination_id, provider, account, model_alias, effective):
    """Allowlisted launch settings only. Null values record unknown observations."""
    values = {}
    for field in ("turn_timeout_seconds", "bridge_timeout_seconds", "provider_timeout_seconds",
                  "context_window_tokens", "compaction_threshold_tokens"):
        value = effective.get(field)
        values[field] = value if type(value) is int and 0 < value <= 2**63 - 1 else None
    for field in ("launch_reasoning_effort", "reasoning_effort"):
        value = effective.get(field)
        values[field] = value if value in task_preferences.EFFORTS else None

    def identifier(value):
        return value if isinstance(value, str) and IDENTIFIER.fullmatch(value) else None

    return {"destination_id": identifier(destination_id), "provider": identifier(provider),
            "account": account if account in ("main", "alt") else None,
            "model_alias": identifier(model_alias), "effective": values}


def fingerprint(config):
    """Version 1 SHA-256 over the canonical snapshot. Missing destination identity stays unassigned."""
    config = snapshot(config["destination_id"], config["provider"], config["account"], config["model_alias"],
                      config["effective"])
    if not config["destination_id"] or not config["provider"]:
        return None
    data = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "v1_" + hashlib.sha256(("execution-config/v1\n" + data).encode("ascii")).hexdigest()
