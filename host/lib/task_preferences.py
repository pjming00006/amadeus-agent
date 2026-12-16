"""Allowlisted scheduled-task preferences, shared by the host and the wake bot."""

EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
REASONING_CONTROL = "reasoning_effort_control"


def validate(value):
    if not isinstance(value, dict) or value.keys() - {"reasoning_effort", "turn_timeout_seconds", "requires"}:
        raise ValueError("Use only the supported execution settings.")
    if "reasoning_effort" in value and value["reasoning_effort"] not in EFFORTS:
        raise ValueError("Reasoning effort must be low, medium, high, xhigh, max or ultra.")
    if "turn_timeout_seconds" in value:
        seconds = value["turn_timeout_seconds"]
        if type(seconds) is not int or not 1 <= seconds <= 86400:
            raise ValueError("Timeout must be between 1 and 86400 seconds.")
    if "requires" in value and value["requires"] != [REASONING_CONTROL]:
        raise ValueError("The supported requirement is a reasoning effort control.")
    return dict(value)


def summary(value):
    fields = []
    if "reasoning_effort" in value:
        fields.append(f"{value['reasoning_effort']} reasoning effort")
    if "turn_timeout_seconds" in value:
        fields.append(f"{value['turn_timeout_seconds']} s timeout")
    if value.get("requires"):
        fields.append("requires a reasoning effort control")
    return " · ".join(fields) or "Destination defaults"
