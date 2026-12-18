"""Resolve scheduled invocation settings after routing has authorized the destination."""

import json

import accounts
import execution_settings
import host_config
import job_routes
import model_capabilities
import task_preferences
from tracing import tracing

from chat import chat_selection


def destination_for(agent, account, model, root):
    """Resolve the legacy launch to the same destination identity used by ordered routing."""
    alias = model or chat_selection.default_model(agent, root)
    return job_routes.destination(agent, account or accounts.default(), chat_selection.model_env(agent, alias, root), root)


def capabilities(destination):
    target = model_capabilities.Destination(destination.ref.id, destination.agent, destination.account, destination.alias)
    return model_capabilities.describe(target, host_config.load())


def prepare(destination, preferences, bridge_timeout, defaults=None):
    """Resolve settings for the selected attempt using the provider's capability report."""
    defaults = task_preferences.validate(defaults or {})
    preferences = task_preferences.validate(preferences)
    requested_effort = (defaults | preferences).get("reasoning_effort")
    report = capabilities(destination)
    target = report.destination
    values = report.settings
    deadline = values.turn_timeout_seconds
    provider_timeout = deadline.runtime_override
    if provider_timeout.status == "unset":
        provider_timeout = deadline.provider_default
    effort_control = execution_settings.effort_control(report, requested_effort)
    policy = execution_settings.Policy(bridge_timeout, provider_timeout.value, effort_control,
                                       values.context_window_tokens.effective.value,
                                       values.compaction_threshold_tokens.effective.value)
    resolved = execution_settings.resolve(defaults, preferences, policy)
    config = execution_settings.snapshot(target.id, target.provider, target.account, report.observed_model_alias,
                                         resolved.effective)
    return resolved, config


def result_line(execution):
    """Compact result for a task with saved preferences."""
    requested, effective, reasons = (execution[k] for k in ("requested", "effective", "reasons"))
    parts = []
    if "turn_timeout_seconds" in requested:
        timeout = f"{effective['turn_timeout_seconds']} s timeout"
        parts.append(timeout + (" (host limit)" if "turn_timeout_seconds" in reasons else ""))
    if "reasoning_effort" in requested:
        effort = effective["launch_reasoning_effort"]
        parts.append(f"{effort} effort passed to the CLI" if effort else "effort skipped (control unverified)")
    return "Execution settings: " + " · ".join(parts) if parts else None


def task_attempts(task_id, runs=3):
    """Recent scheduled settings results, including silent replies. Group by logical run."""
    attempts, traces = [], set()
    for path in sorted((tracing.base_dir() / "turns").glob("????-??-??.jsonl"), reverse=True):
        try:
            lines = path.read_text().splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if (not isinstance(event, dict) or event.get("type") != "turn" or event.get("task_id") != task_id
                    or not tracing.valid_trace_id(event.get("attempt_id"))):
                continue
            trace = tracing.valid_trace_id(event.get("trace_id"))
            if not trace:
                continue
            if trace not in traces and len(traces) >= runs:
                continue
            traces.add(trace)
            attempts.append({key: event.get(key) for key in ("ts", "trace_id", "attempt_id", "fallback", "outcome",
                                                              "reason", "execution")})
    return attempts


def begin(trace, caller, agent, account, model, destination, timeout, defaults, root):
    """Return the exact launch binding and alias, or a capability refusal."""
    destination = destination or destination_for(agent, account, model, root)
    if destination.agent != agent:
        raise ValueError("The scheduled destination's provider does not match the launch provider.")
    resolved, config = prepare(destination, trace.get("preferences", {}), timeout, defaults)
    if trace.get("effort_source"):
        resolved.sources["reasoning_effort"] = trace["effort_source"]
    if resolved.missing:
        reason = "missing_reasoning_control"
        tracing.write_action("bridge", "bridge.task_settings", "refused", reason, trace["trace_id"],
                             task_id=trace.get("task_id"), agent=destination.agent, destination_id=config["destination_id"])
        if isinstance(caller, dict):
            caller.update(outcome="refused", reason=reason, execution=None)
        why = "This destination has no verified reasoning effort control."
        return None, None, (None, why, {"unavailable": why, "safe_retry": reason})
    trace.update(account=config["account"],
                 execution=execution_settings.attempt_metadata(resolved, config, tracing.new_trace_id()))
    alias = destination.alias
    if alias is None and accounts.single_binding(agent, root):
        # The local registry entry follows the host's alias. Pin that alias for this launch.
        alias = config["model_alias"]
    return destination.account, alias, None


def launch_options(execution, env, bridge_timeout):
    """Apply the attempt's launch settings and return its bridge deadline."""
    effective = execution["effective"] if execution else {}
    env.update(execution_settings.launch_env(execution))
    return effective.get("bridge_timeout_seconds", bridge_timeout)
