"""Resolve scheduled invocation settings after routing has authorized the destination."""

from importlib.util import find_spec
import json
import re
import subprocess

import accounts
import execution_settings
import host_config
import job_routes
from gateway.model_gateway import GatewayError, load_models
from tracing import tracing


def gateway_binding(agent, root=accounts.RA_ROOT):
    """Legacy launch path until the routing registry supplies the binding."""
    return bool(re.search(r"^USES_MODEL_GATEWAY=1\s*$", accounts.provider_text(agent, root), re.M))


def launch_target(agent, account, model, destination, scheduled, selector, root):
    """Use the authorized destination's binding and exact alias at launch."""
    if scheduled and destination is not None:
        if destination.agent != agent:
            raise ValueError("The scheduled destination's provider does not match the launch provider.")
        return destination.account, destination.alias
    if scheduled and not model:
        model = selector.default_model(agent, root=root)
    if scheduled and gateway_binding(agent, root) and account == accounts.DEFAULT:
        account = None
    return account, selector.model_env(agent, model, root)


def prepare(agent, binding, model, preferences, bridge_timeout, destination=None, defaults=None, root=accounts.RA_ROOT):
    """A trusted destination can supply its stable ID, optional account and exact model alias.

    The main-based capability projection is optional until it ships. It supplies identity for
    legacy dispatch only. Ordered dispatch should pass its own resolved destination.
    """
    provider_text = accounts.provider_text(agent, root)
    gateway = gateway_binding(agent, root)
    effort = bool(re.search(r"^CHAT_REASONING_CONTROL=1\s*$", provider_text, re.M))
    destination_id, alias = None, model
    account = None if gateway and binding in (None, accounts.DEFAULT) else (binding or accounts.DEFAULT)
    gateway_timeout = None
    context_window = compaction_threshold = None
    if destination is not None:
        destination_id, account, alias = destination.ref.id, destination.account, destination.alias
    if find_spec("model_capabilities") is not None:
        import model_capabilities

        config = host_config.load()
        if destination is None:
            report = model_capabilities.selected(agent, binding, model, config)
        else:
            target = model_capabilities.Destination(destination_id, agent, account, alias)
            report = model_capabilities.describe(target, config)
        destination_id = report.destination.id
        account = report.destination.account
        alias = report.observed_model_alias

    if gateway:
        # The local adapter uses the same shell helpers at launch. A failed probe
        # leaves the provider bound unknown and the bridge bound still applies.
        try:
            extra = accounts.env(agent, binding or accounts.DEFAULT, root=root)
            extra.pop("RA_MODEL", None)
            extra["RA_TASK_KIND"] = "task"
            if model:
                extra["RA_MODEL"] = model
            probe = subprocess.run(
                ["bash", "-c", accounts.provider_script(agent, "provider_turn_metadata", root, optional=True)],
                env=extra, capture_output=True, text=True, timeout=3, check=True)
            observed_alias, seconds, *options = probe.stdout.splitlines()
            gateway_timeout = int(seconds)
            if not 0 < gateway_timeout <= 2**63 - 1:
                gateway_timeout = None
            if alias is None and observed_alias in load_models(root):
                alias = observed_alias
            for option in options:
                if option.startswith("model_context_window="):
                    context_window = int(option.partition("=")[2])
                elif option.startswith("model_auto_compact_token_limit="):
                    compaction_threshold = int(option.partition("=")[2])
        except (OSError, ValueError, GatewayError, subprocess.SubprocessError):
            pass

    resolved = execution_settings.resolve(defaults or {}, preferences,
                                          execution_settings.Policy(bridge_timeout, gateway_timeout, effort,
                                                                    context_window, compaction_threshold))
    config = execution_settings.snapshot(destination_id, agent, account, alias, resolved.effective)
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


def begin(trace, caller, agent, account, model, timeout, destination, defaults, root):
    """Record a capability refusal or prepare the metadata for the launch."""
    if destination is None:
        destination = job_routes.destination(agent, account or accounts.DEFAULT, model, root)
    resolved, config = prepare(agent, account, model, trace.get("preferences", {}), timeout,
                               destination, defaults, root=root)
    if resolved.missing:
        reason = "missing_reasoning_control"
        tracing.write_action("bridge", "bridge.task_settings", "refused", reason, trace["trace_id"],
                             task_id=trace.get("task_id"), agent=agent, destination_id=config["destination_id"])
        if isinstance(caller, dict):
            caller.update(outcome="refused", reason=reason, execution=None)
        why = "This destination has no verified reasoning effort control."
        return None, why, {"unavailable": why, "safe_retry": reason}
    trace.update(account=config["account"], execution={
        **config, "requested": resolved.requested, "sources": resolved.sources, "reasons": resolved.reasons,
        "execution_config_id": execution_settings.fingerprint(config), "attempt_id": tracing.new_trace_id(),
    })
    return None


def fallback(current, agents, ordered, logged_in, account, same_account, task_account_source, root):
    """Use the gateway binding for eligible scheduled tasks in the legacy provider order."""
    for agent in ordered:
        if agent == current or agent not in agents:
            continue
        gateway = task_account_source is not None and gateway_binding(agent, root)
        if gateway and task_account_source == "explicit":
            continue
        if gateway:
            if same_account and account not in (None, accounts.DEFAULT) and task_account_source != "inherited":
                continue
            if logged_in(agent, accounts.DEFAULT):
                return agent, None
        else:
            binding = accounts.pick(agent, account)
            if same_account and binding != (account or accounts.DEFAULT):
                continue
            if logged_in(agent, binding):
                return agent, binding
    return None, None
