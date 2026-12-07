"""Host reader and launch adapter for root-approved profiles."""

from importlib.util import find_spec
from pathlib import Path

import job_routes  # sets up the host's ra_common import path
from ra_common import Failed, Refused, agent_profiles


def load():
    """Capture one catalog for routing and launch so an edit can't mix generations."""
    def validate(value):
        if find_spec("task_preferences") is None:
            raise Failed("The execution settings validator is missing.")
        import task_preferences

        return task_preferences.validate(value)

    return agent_profiles.load(Path(job_routes.ROUTES_FILE).parent, validate, owner=job_routes.OWNER_UID)


def route_status(profiles, state):
    """Compact /routes status. Retired destinations stay visible where referenced."""
    if not profiles:
        return []
    lines = [f"Saved profiles: {sum(not p.retired for p in profiles.values())}"]
    for profile in profiles.values():
        refs = agent_profiles.route_references(state, profile.id)
        if profile.retired and refs:
            lines.append(f"⚠️ Retired profile {profile.id}: " + ", ".join(refs))
        elif not profile.retired:
            lines.append(f"{profile.name} · {profile.id}")
    return lines


def registry(profiles):
    from ra_common import destinations

    return agent_profiles.registry(profiles, destinations)


def report(destination, config):
    """Project the stable resolved ID and binding into the capability report."""
    import model_capabilities

    target = model_capabilities.Destination(destination.ref.id, destination.agent, destination.account,
                                            destination.alias)
    return model_capabilities.describe(target, config)


def launch_args(profiles, destination):
    """Use the same resolved profile for alias, credential binding and settings."""
    if destination is None:
        return {}
    id_ = destination.ref.id
    if not agent_profiles.PROFILE_ID.fullmatch(id_):
        return {"destination": destination}
    profile = agent_profiles.active(profiles, id_)
    if (profile.agent, profile.account, profile.alias) != (destination.agent, destination.account, destination.alias):
        raise Refused("The resolved profile does not match its saved destination.")
    return {"destination": destination, "execution_defaults": dict(profile.defaults)}
