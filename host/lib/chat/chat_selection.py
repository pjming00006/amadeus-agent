"""Resolve a conversation's stable profile and its launch binding."""

import concurrent.futures
import re

import accounts
import host_config
import job_routes
import named_profiles
from ra_common import Failed, Refused, agent_profiles, destinations

NEW_USAGE = "Use /new [PROFILE] or /new PROFILE -- message. /profiles lists the choices."
MODEL_SETTING_RE = re.compile(r"^CHAT_MODEL_SETTING=([A-Za-z0-9_]+)\s*$", re.M)


def models_of(agent, root=None):
    """{word: alias} the agent offers per conversation (its CHAT_MODELS line, in order; {} without one)."""
    return destinations.chat_models(accounts.provider_text(agent, root or accounts.RA_ROOT))


def default_model(agent, root=None, cfg=None):
    """Providers that expose their default setting can resolve it here."""
    models = models_of(agent, root)
    if not models:
        return None
    m = MODEL_SETTING_RE.search(accounts.provider_text(agent, root or accounts.RA_ROOT))
    if m is None:
        return None  # The provider resolves its default at launch.
    configured = host_config.settings(cfg).get(m.group(1))
    return str(configured) if configured not in (None, "", False) else next(iter(models.values()))


def model_env(agent, model, root=None):
    """RA_MODEL for a turn or a feature check: the alias when it's one of the agent's models, else None (unset:
    never inherited)."""
    return model if model and model in models_of(agent, root).values() else None


def destination_model(dest, root=None):
    if named_profiles.is_profile(dest.ref.id) and dest.agent in agent_profiles.NATIVE_MODEL_AGENTS:
        return dest.alias
    return model_env(dest.agent, dest.alias, root)


def legacy_id(agent, account=None, model=None):
    """Map an older provider/login/model tuple to its built-in profile."""
    registry = named_profiles.registry({})
    account = accounts.default() if account is None else account
    if accounts.single_binding(agent):
        account = None
    alias = model_env(agent, model)
    if agent == "deepseek" and not alias:
        alias = model_env(agent, default_model(agent)) or "deepseek-flash"
    target = destinations.find(agent, account, alias, registry=registry)
    if target is None:
        target = destinations.find(agent, account, registry=registry)
    return target.ref.id if target else job_routes.destination(agent, account, alias, registry=registry).ref.id


def profile_id(chat, default=None):
    chat = chat or {}
    return chat.get("profile_id") or legacy_id(chat.get("agent") or default or host_config.default_agent(),
                                                chat.get("account"), chat.get("model"))


def catalog():
    """Return a current catalog and its registry together for one operation."""
    profiles = named_profiles.load()
    return profiles, named_profiles.registry(profiles)


def target(id_, registry):
    dest = registry.get(destinations.Ref(id_))
    if dest is None and id_.startswith("legacy:"):
        # A removed or third-party adapter may have had a saved session before the built-in catalog.
        parts = id_.split(":")
        if len(parts) >= 2 and destinations.ID.fullmatch(parts[1]):
            agent = parts[1]
            login = parts[2] if len(parts) > 2 and parts[2] in accounts.names() else None
            alias = parts[-1] if len(parts) > (3 if login else 2) else None
            return destinations.Destination(destinations.Ref(id_), agent, login, alias, id_)
    return dest


def current(chat, default=None, registry=None):
    if registry is None:
        try:
            _, registry = catalog()
        except Failed:
            registry = named_profiles.registry({})
    return target(profile_id(chat, default), registry)


def name(id_, registry=None):
    if registry is None:
        try:
            _, registry = catalog()
        except Failed:
            registry = named_profiles.registry({})
    dest = target(id_, registry)
    return dest.label if dest else id_


def new_text(id_, registry):
    dest = target(id_, registry)
    selector = dest.label if dest and registry.get(dest.ref) else id_
    try:
        parsed, _ = parse_new(f"/new {selector}")
        selected = agent_profiles.resolve_name(registry, parsed)
        if selected.ref.id != id_:
            selector = id_
    except Refused:
        selector = id_
    return f"/new {selector}"


def parse_new(text):
    parts = text.split(maxsplit=1)
    args = parts[1] if len(parts) == 2 else ""
    selector, delimiter, message = args.strip().partition(" -- ")
    if args.strip().startswith("-- "):
        return "", args.strip()[3:].strip()
    return selector.strip(), message.strip() if delimiter else ""


def choices(registry):
    return [f"{d.label} · {d.ref.id}" if d.label != d.ref.id else d.label for d in registry.values()]


def pick_new(chat, agents, selector, default, registry):
    if selector:
        dest = agent_profiles.resolve_name(registry, selector)
    else:
        dest = current(chat, default, registry)
    if dest is None or dest.agent not in agents:
        raise Refused("This profile is unavailable.")
    if named_profiles.is_profile(dest.ref.id):
        selection = job_routes.make_selection("chat", dest, "selected", "selected", ordered=True)
        if selection.blocked:
            raise Refused(f"{dest.label} cannot use its configured model.")
        if job_routes.problem(selection, agents):
            raise Refused(f"The login or model for {dest.label} is unavailable.")
    elif dest.account not in (None, accounts.default()):
        check_account_dir(dest.agent, dest.account, accounts.RA_ROOT)
    return dest


def chat_agent(chat, default=None):
    dest = current(chat, default)
    return dest.agent if dest else ""


def chat_account(chat, default=None):
    dest = current(chat, default)
    return dest.binding(accounts.default()) if dest else accounts.default()


def chat_model(chat, agent=None, root=None):
    dest = current(chat, agent)
    return destination_model(dest, root) if dest else None


def resume_account(chat, default=None, registry=None):
    dest = current(chat, default, registry)
    if dest and accounts.saved_gateway_session(dest.agent, chat.get("account"), chat.get("session")):
        return chat["account"]
    if flag := chat.get("gateway_work"):
        # The saved session's account; older records stored True, from when a second account was the only other one.
        return flag if isinstance(flag, str) else next(iter(accounts.names()[1:]), None)
    return dest.account if dest else None


def check_account_dir(agent, account, root):
    d = accounts.config_dir(agent, account, root=root)
    if d is None or not d.is_dir():
        raise ValueError("The profile login is unavailable.")


def check_resume(conv):
    dest = current(conv)
    if dest is None:
        raise ValueError("The profile is unavailable.")
    account = resume_account(conv)
    if account not in (None, accounts.default()):
        check_account_dir(dest.agent, account, accounts.RA_ROOT)


def fallback_ids(state, id_, registry, account=None):
    """Resolve the explicit chain, or translate the legacy install setting to profile IDs."""
    chain = state.get("chain")
    if chain is None:
        chain = []
        providers = {d.agent for d in registry.values()}
        for value in host_config.chat_fallback():
            if value in providers:
                dest = target(legacy_id(value, accounts.pick(value, account)), registry)
            else:
                try:
                    dest = agent_profiles.resolve_name(registry, value, missing_ok=True)
                except Refused:
                    continue
            if dest:
                chain.append(dest.ref.id)
        chain = list(dict.fromkeys(chain))
    mode = job_routes.chat_mode(state)
    if state.get("chain") is None and mode == "down" and id_ not in chain:
        return chain, mode
    return job_routes.fallback_order(chain, id_, mode)


def agent_report(chat, agents, default, checker=None):
    try:
        _, registry = catalog()
    except Failed:
        return "⚠️ Profile catalog unavailable."
    id_ = profile_id(chat, default)
    dest = target(id_, registry)
    lines = ["🤖 Chat profile", f"Profile: {name(id_, registry)}", f"ID: {id_}"]
    if dest:
        lines += [f"Provider: {dest.agent}", f"Login: {resume_account(chat or {}, default, registry) or 'Gateway'}"]
        if dest.alias:
            lines.append(f"Model: {dest.alias}")
    try:
        ids, mode = fallback_ids(job_routes.load(), id_, registry, dest.account if dest else None)
        lines.append(f"Chat fallback ({mode}): " + (" → ".join(name(i, registry) for i in ids) or "None"))
    except job_routes.RouteError:
        lines.append("Chat fallback: rules unavailable")

    def readiness(d):
        if d.agent not in agents:
            return "Unavailable"
        if checker is not None:
            return "Ready" if checker(d.agent, d.binding(accounts.default())) else "Login unavailable"
        sel = job_routes.make_selection("chat", d, "selected", "selected", ordered=True)
        return "Unavailable" if job_routes.problem(sel, agents) else "Ready"

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        entries = list(registry.values())
        for d, status in zip(entries, pool.map(readiness, entries)):
            lines.append(f"{'▶ ' if d.ref.id == id_ else ''}{d.label} · {status}")
    return "\n".join([*lines, "Switch with /new PROFILE. /profiles lists IDs."])
