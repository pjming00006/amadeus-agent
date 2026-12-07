"""Host reader and launch adapter for root-approved profiles."""

from dataclasses import replace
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


def available():
    """A main-only bundle can read the catalog but cannot launch profiles."""
    return (find_spec("ra_common.destinations") is not None
            and find_spec("chat.task_execution") is not None
            and find_spec("model_capabilities") is not None)


def selected(id_):
    if not available():
        raise ValueError("Agent profiles need ordered destinations, capabilities and execution settings.")
    try:
        catalog = load()
        profile = agent_profiles.active(catalog, id_)
        from ra_common.destinations import Ref

        return profile, registry(catalog)[Ref(id_)]
    except (Failed, Refused) as e:
        raise ValueError(str(e)) from None


def is_profile(id_):
    return isinstance(id_, str) and bool(agent_profiles.PROFILE_ID.fullmatch(id_))


def chat_options(chat, agents):
    """Profile entries use stable IDs as commands, even when names collide."""
    current = (chat or {}).get("profile_id")
    if not available():
        return []
    try:
        catalog = load()
    except Failed:
        return ["⚠️ Saved profiles are unreadable."]
    lines = []
    for profile in catalog.values():
        if profile.retired or profile.agent not in agents:
            continue
        prefix = "▶ " if profile.id == current else ""
        binding = f" ({profile.account})" if profile.account else ""
        lines.append(f"{prefix}{profile.name} · {profile.agent}{binding} · /new {profile.id}")
    if current:
        profile = catalog.get(current)
        if not profile or profile.retired or profile.agent not in agents:
            lines.append(f"⚠️ Saved profile unavailable: {current}")
        else:
            import host_config
            import task_preferences
            from ra_common.destinations import Ref

            details = report(registry(catalog)[Ref(current)], host_config.load())
            if details.observed_model_alias:
                lines.append(f"Profile model: {details.observed_model_alias}")
            lines.append(f"Profile defaults: {task_preferences.summary(profile.defaults)}")
    return ["", "Saved profiles", *lines] if lines else []


def launch_options(id_, agent):
    """Resolve the live catalog for a restored conversation."""
    if not id_:
        return {}
    profile, dest = selected(id_)
    if dest.agent != agent:
        raise ValueError("The saved profile belongs to another provider.")
    return launch_args({profile.id: profile}, dest)


def plan(kind, default_agent, agent=None, account=None, inherited=None, *, keep_account=False, account_source=None):
    """Resolve a saved task selection and return the shared planner's ordered candidates."""
    if not available():
        if is_profile(agent):
            raise job_routes.RouteError("Saved profiles are unavailable.")
        return (job_routes.resolve(kind, default_agent, agent, account, inherited),)
    try:
        catalog = load()
        state = job_routes.load()
        if is_profile(agent):
            profile = agent_profiles.active(catalog, agent)
            if account and profile.account != account:
                raise Refused("This profile cannot use the required login.")
            state = dict(state, rules={**state["rules"], kind: {"ref": agent}})
            agent = None
        candidates = job_routes.plan(kind, default_agent, agent, account, inherited, state=state,
                                     registry=registry(catalog), keep_account=keep_account)
        if account and account_source == "explicit":
            candidates = tuple(
                replace(sel, blocked="This destination cannot use the required login.")
                if not sel.blocked and sel.destination is not None and sel.destination.account is None
                and agent != sel.destination.agent else sel for sel in candidates
            )
        return candidates
    except (Failed, Refused) as e:
        raise job_routes.RouteError(str(e)) from None


def route_launch(selection):
    """Adapt the selected destination for the shared attempt producer."""
    dest = getattr(selection, "destination", None)
    if dest is None or not is_profile(dest.ref.id):
        return {}
    return launch_options(dest.ref.id, dest.agent)
