"""Host reader and launch adapter for root-approved profiles."""

from importlib.util import find_spec
from pathlib import Path

import accounts
import host_config
import job_routes  # sets up the host's ra_common import path
from ra_common import Failed, Refused, agent_profiles


def load():
    """Read one generation of the root-approved catalog."""
    def validate(value):
        if find_spec("task_preferences") is None:
            raise Failed("The execution settings validator is missing.")
        import task_preferences

        return task_preferences.validate(value)

    directory = Path(job_routes.ROUTES_FILE).parent
    return host_config.turn_value(("profiles", directory, job_routes.OWNER_UID),
                                  lambda: agent_profiles.load(directory, validate, owner=job_routes.OWNER_UID))


def route_status(profiles, state, catalog):
    """Show built-in sandbox levels and saved profiles, including referenced retired profiles."""
    settings = accounts.sandbox_settings()
    lines = []
    for dest in catalog.values():
        if dest.ref.id in profiles or dest.agent not in agent_profiles.CODEX_AGENTS:
            continue
        label = f"{dest.label} · {dest.ref.id}" if dest.label != dest.ref.id else dest.ref.id
        lines.append(label + agent_profiles.sandbox_label(dest.agent, dest.sandbox, settings))
    if lines:
        lines.insert(0, "Built-in chat profiles")
    if profiles:
        lines.append(f"Saved profiles: {sum(not p.retired for p in profiles.values())}")
    for profile in profiles.values():
        refs = agent_profiles.route_references(state, profile.id)
        if profile.retired and refs:
            lines.append(f"⚠️ Retired profile {profile.id}: " + ", ".join(refs))
        elif not profile.retired:
            sandbox = agent_profiles.sandbox_label(profile.agent, profile.sandbox, settings)
            lines.append(f"{profile.name} · {profile.id}{sandbox}")
    return lines


def registry(profiles):
    from ra_common import destinations

    return agent_profiles.registry(profiles, destinations, accounts.provider_text("local"))


def task_list_catalog():
    """Current task display metadata, keyed by stable profile ID."""
    try:
        profiles = load()
    except Failed:
        return None
    return {**{p.id: None for p in profiles.values() if p.retired},
            **{ref.id: dest.label for ref, dest in registry(profiles).items()}}


def report(destination, config):
    """Project the stable resolved ID and binding into the capability report, as a chat turn on the profile
    launches (observed window, chat compaction point)."""
    import model_capabilities

    target = model_capabilities.Destination(destination.ref.id, destination.agent, destination.account,
                                            destination.alias)
    return model_capabilities.chat_report(model_capabilities.describe(target, config), cfg=config)


def launch_args(profiles, destination):
    """Use the same resolved profile for alias, credential binding and settings."""
    if destination is None:
        return {}
    id_ = destination.ref.id
    options = {"destination": destination}
    if destination.sandbox:
        # Old gateway sessions of a non-default account omit the destination to keep their legacy login directory.
        options["sandbox"] = destination.sandbox
    if not agent_profiles.PROFILE_ID.fullmatch(id_):
        return options
    profile = agent_profiles.active(profiles, id_)
    if (profile.agent, profile.account, profile.alias, profile.sandbox) != (
        destination.agent, destination.account, destination.alias, destination.sandbox
    ):
        raise Refused("The resolved profile does not match its saved destination.")
    return dict(options, execution_defaults=dict(profile.defaults))


def available():
    """A main-only bundle can read the catalog but cannot launch profiles."""
    if not (find_spec("ra_common.destinations") and find_spec("chat.task_execution")
            and find_spec("model_capabilities")):
        return False
    from chat import unattended_turn

    return callable(getattr(unattended_turn, "dispatch", None))


def is_profile(id_):
    return isinstance(id_, str) and bool(agent_profiles.PROFILE_ID.fullmatch(id_))


def launch_options(id_, agent):
    """Resolve the live catalog for a restored conversation."""
    if not id_:
        return {}
    try:
        catalog = load()
        dest = agent_profiles.active(catalog, id_) if is_profile(id_) else None
        if dest is not None and dest.agent != agent:
            raise Refused("The saved profile belongs to another provider.")
        target = next((d for d in registry(catalog).values() if d.ref.id == id_), None)
        return launch_args(catalog, target)
    except (Failed, Refused) as e:
        raise ValueError(str(e)) from None


def resolve_pin(value, profiles=None):
    try:
        return agent_profiles.resolve_name(registry(load() if profiles is None else profiles), value)
    except (Failed, Refused) as e:
        raise ValueError(str(e)) from None


def route_launch(selection):
    """Adapt a fresh route, including its stable built-in ID, for the attempt producer."""
    dest = getattr(selection, "destination", None)
    if dest is None:
        return {}
    if not available():
        if is_profile(dest.ref.id):
            raise ValueError("Saved profiles are unavailable.")
        return {}
    if not is_profile(dest.ref.id):
        return launch_args({}, dest)
    try:
        return launch_args(load(), dest)
    except (Failed, Refused) as e:
        raise ValueError(str(e)) from None
