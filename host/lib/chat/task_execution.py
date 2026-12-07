"""Resolve scheduled invocation settings after routing has authorized the destination."""

import json

import accounts
import execution_settings
import host_config
import job_routes
import model_capabilities
import task_preferences
from chat import chat_selection
from tracing import tracing


def destination_for(agent, account, model, root):
    """Resolve the legacy launch to the same destination identity used by ordered routing."""
    alias = model or chat_selection.default_model(agent, root)
    return job_routes.destination(agent, account or accounts.DEFAULT, chat_selection.model_env(agent, alias, root), root)


def prepare(destination, preferences, bridge_timeout, defaults=None):
    """Resolve settings for the selected attempt using the provider's capability report."""
    target = model_capabilities.Destination(destination.ref.id, destination.agent, destination.account, destination.alias)
    report = model_capabilities.describe(target, host_config.load())
    values = report.settings
    deadline = values.turn_timeout_seconds
    provider_timeout = deadline.runtime_override
    if provider_timeout.status == "unset":
        provider_timeout = deadline.provider_default
    effort = values.reasoning_effort.domain
    # The native adapters forward the task effort. Acceptance by the selected model remains unknown.
    effort_control = (report.binding == "login" and effort.status in ("supported", "model_dependent")
                      and set(task_preferences.EFFORTS).issubset(effort.choices))
    policy = execution_settings.Policy(bridge_timeout, provider_timeout.value, effort_control,
                                       values.context_window_tokens.effective.value,
                                       values.compaction_threshold_tokens.effective.value)
    resolved = execution_settings.resolve(defaults or {}, preferences, policy)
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
    if resolved.missing:
        reason = "missing_reasoning_control"
        tracing.write_action("bridge", "bridge.task_settings", "refused", reason, trace["trace_id"],
                             task_id=trace.get("task_id"), agent=destination.agent, destination_id=config["destination_id"])
        if isinstance(caller, dict):
            caller.update(outcome="refused", reason=reason, execution=None)
        why = "This destination has no verified reasoning effort control."
        return None, None, (None, why, {"unavailable": why, "safe_retry": reason})
    trace.update(account=config["account"], execution={
        **config, "requested": resolved.requested, "sources": resolved.sources, "reasons": resolved.reasons,
        "execution_config_id": execution_settings.fingerprint(config), "attempt_id": tracing.new_trace_id(),
    })
    alias = destination.alias
    if alias is None and accounts.single_binding(agent, root):
        # The local registry entry follows the host's alias. Pin that alias for this launch.
        alias = config["model_alias"]
    return destination.account, alias, None


def launch_options(execution, env, bridge_timeout):
    """Apply the attempt's launch settings and return its bridge deadline."""
    effective = execution["effective"] if execution else {}
    env.update(RA_ATTEMPT_ID=execution["attempt_id"] if execution else None,
               RA_REASONING_EFFORT=effective.get("launch_reasoning_effort"))
    return effective.get("bridge_timeout_seconds", bridge_timeout)


def fallback(current, agents, ordered, logged_in, account, same_account, task_account_source, root):
    """Use the gateway binding for eligible scheduled tasks in the legacy provider order."""
    required_account = accounts.DEFAULT if account is None and task_account_source is not None else account
    for agent in ordered:
        if agent == current or agent not in agents:
            continue
        gateway = task_account_source is not None and accounts.single_binding(agent, root)
        if gateway and task_account_source == "explicit":
            continue
        if gateway:
            if same_account and account not in (None, accounts.DEFAULT) and task_account_source != "inherited":
                continue
            if logged_in(agent, accounts.DEFAULT):
                return agent, None
        else:
            binding = accounts.pick(agent, account)
            if same_account and binding != required_account:
                continue
            if logged_in(agent, binding):
                return agent, binding
    return None, None
