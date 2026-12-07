"""Plan and check routing attempts for fresh background work."""

import dataclasses
import pathlib
import sys

import accounts  # same directory
from tracing import tracing

_ROOTLIB = str(pathlib.Path(__file__).resolve().parent.parent / "rootlib")
if _ROOTLIB not in sys.path:
    sys.path.append(_ROOTLIB)
from ra_common import Failed  # noqa: E402
from ra_common import destinations, routes  # noqa: E402

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
KINDS = routes.KINDS
LABELS = routes.LABELS
ROUTES_FILE = routes.ROUTES_FILE
OWNER_UID = 0  # who must own the rules file (tests: themselves)


class RouteError(Exception):
    """The routing rules can't be trusted or read."""


@dataclasses.dataclass(frozen=True)
class AttemptSettings:
    """Resolved, immutable provider arguments for an attempt. Alias is the only setting today."""

    requested_alias: str | None = None
    effective_alias: str | None = None


@dataclasses.dataclass(frozen=True)
class Selection:
    kind: str
    agent: str
    account: str | None
    agent_source: str    # explicit | route | default
    account_source: str  # explicit | route | default
    rule: dict = None    # the rule that was applied, or None
    destination: destinations.Destination | None = None
    settings: AttemptSettings = AttemptSettings()
    blocked: str | None = None
    ordered: bool = False
    candidate: destinations.Ref | None = None
    mode: str | None = None

    @property
    def strict(self):
        return self.rule is not None or self.ordered or self.blocked is not None

    def label(self):
        return self.destination.label if self.destination else (self.candidate.id if self.candidate else self.agent)

    def note(self):
        """One line for a "Not run" notice: which rule chose it."""
        return f"Routing rule: {LABELS[self.kind]} -> {routes.rule_text(self.rule)}" \
            if self.rule else None


def load(path=None, owner=None):
    """The rules ({"changed", "rules"}); RouteError when they can't be read."""
    try:
        return routes.load(path or ROUTES_FILE, OWNER_UID if owner is None else owner)
    except Failed as e:
        raise RouteError(str(e)) from None


def provider_text(agent, root=None):
    if not routes.AGENT.fullmatch(str(agent)):
        return None
    try:
        return ((root or RA_ROOT) / "providers" / agent / "provider.sh").read_text(errors="replace")
    except OSError:
        return None


def chat_capable(root=None):
    """Providers here that implement provider_chat (the bridge's chat_agents)."""
    found = []
    for p in sorted(((root or RA_ROOT) / "providers").glob("*/provider.sh")):
        facts = routes.provider_facts(p.read_text(errors="replace"))
        if facts and facts["chat"]:
            found.append(p.parent.name)
    return found


def dev_capable(agent, root=None):
    """False for a provider whose provider.sh says DEV_JOBS=no (e.g. deepseek)."""
    facts = routes.provider_facts(provider_text(agent, root))
    return bool(facts and facts["chat"] and facts["dev"])


def binding(agent, account, root=None):
    return None if accounts.single_binding(agent, root or RA_ROOT) and account in (None, accounts.DEFAULT) else account


def destination(agent, account, alias=None, root=None, *, registry=None):
    """Canonical identity for a resolved runtime tuple; also used by Telegram."""
    account = binding(agent, account, root)
    matched = destinations.find(agent, account, alias, registry=registry)
    if matched:
        return matched
    id_ = "legacy:" + ":".join(filter(None, (agent, account, alias)))
    return destinations.Destination(destinations.Ref(id_), agent, account, alias, f"{agent} · {alias}" if alias else None)


def from_rule(rule, root=None, registry=None):
    if "ref" in rule:
        return destinations.resolve(destinations.Ref(rule["ref"]), registry)
    # An unqualified legacy DeepSeek default still follows the host's alias setting.
    from chat import chat_selection
    agent = rule["agent"]
    return destination(agent, rule["account"], chat_selection.default_model(agent, root or RA_ROOT), root)


def make_selection(kind, dest, asrc, csrc, rule=None, ordered=False, ref=None, blocked=None, root=None):
    from chat import chat_selection
    alias = dest.alias if dest else None
    effective = chat_selection.model_env(dest.agent, alias, root or RA_ROOT) if alias else None
    if alias and not effective:
        blocked = blocked or "model alias isn't available"
    return Selection(kind, dest.agent if dest else "", dest.binding if dest else accounts.DEFAULT, asrc, csrc, rule,
                     dest, AttemptSettings(alias, effective), blocked, ordered, ref or (dest.ref if dest else None))


def primary(kind, default_agent, agent, account, inherited_account, rule, root, keep_account, configured=None,
            ordered=False):
    """Resolve the primary, applying saved account requirements and pinning ordered model picks."""
    from chat import chat_selection

    if rule and not configured and not agent:
        return make_selection(kind, None, "route", "route", rule, ordered, ref=destinations.Ref(rule["ref"]),
                              blocked="destination isn't registered")
    agent_, asrc = (agent, "explicit") if agent else (
        (configured.agent, "route") if configured else (default_agent, "default"))
    matched = configured if configured and configured.agent == agent_ else None
    if account:
        keep = asrc == "route" or keep_account or accounts.single_binding(agent_, root)
        account_, csrc = (account if keep else accounts.pick(agent_, account, root)), "explicit"
    elif matched:
        account_, csrc = matched.binding, "route"
    else:
        account_, csrc = accounts.pick(agent_, inherited_account, root), "default"
    alias = matched.alias if matched else chat_selection.default_model(agent_, root) if ordered else None
    dest = matched if matched and matched.binding == account_ else destination(agent_, account_, alias, root)
    applied = rule if "route" in (asrc, csrc) else None
    blocked = "no selectable account" if accounts.single_binding(agent_, root) and account_ != accounts.DEFAULT else None
    return make_selection(kind, dest, asrc, csrc, applied, ordered, blocked=blocked, root=root)


def plan(kind, default_agent, agent=None, account=None, inherited_account=None, state=None, root=None,
         keep_account=False, registry=None):
    """Plan candidates by reference ID. Eligibility is checked during dispatch, in order.

    An explicit agent or binding constrains every candidate. With an unset chain, the original
    field-by-field routing supplies the single primary and the caller keeps its legacy fallback.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown routing kind {kind!r}")
    state = load() if state is None else state
    root = root or RA_ROOT
    rule, chain = state["rules"].get(kind), state.get("chain")
    mode = (rule or {}).get("mode")
    configured = from_rule(rule, root, registry) if rule else None
    if not chain:
        selected = primary(kind, default_agent, agent, account, inherited_account, rule, root,
                           keep_account or chain == [], configured, ordered=chain == [])
        return (dataclasses.replace(selected, mode="none" if selected.strict else "legacy"),)

    candidates = [(destinations.Ref(id_), "chain", None) for id_ in chain]
    if agent and account and not (account == accounts.DEFAULT and accounts.single_binding(agent, root)):
        selected = primary(kind, default_agent, agent, account, inherited_account, rule, root, True, configured,
                           ordered=True)
        ids, effective = fallback_order(chain, selected.candidate.id, mode if selected.rule else None)
        return (dataclasses.replace(selected, mode=effective),
                *ordered_candidates(kind, chain_candidates(ids), agent, account, root, registry, mode=effective))
    if agent and (not configured or configured.agent != agent):
        matching = tuple(ordered_candidates(kind, candidates, agent, account, root, registry, mode="down"))
        if any(not sel.blocked for sel in matching):
            return matching
        # The job explicitly chose an off-list provider or binding.
        selected = primary(kind, default_agent, agent, account, inherited_account, None, root, True, ordered=True)
        return (dataclasses.replace(selected, mode="top"),
                *(dataclasses.replace(sel, mode="top") for sel in matching))
    if rule:
        ref = destinations.Ref(rule["ref"]) if "ref" in rule else configured.ref
        ids, mode = fallback_order(chain, ref.id, mode)
        candidates = [(ref, "route", configured), *chain_candidates(ids)]
    return tuple(ordered_candidates(kind, candidates, agent, account, root, registry, rule, mode or "down"))


def fallback_order(chain, start, mode=None):
    """Return remaining IDs and the effective mode for this start."""
    ranked = start in chain
    mode = mode or ("down" if ranked else "top")
    if mode == "top":
        return [id_ for id_ in chain if id_ != start], mode
    if mode == "down" and ranked:
        return chain[chain.index(start) + 1:], mode
    return [], mode


def chain_candidates(ids):
    return [(destinations.Ref(id_), "chain", None) for id_ in ids]


def chat_mode(state):
    return state["rules"].get(destinations.CHAT, {}).get("mode", "down")


def chat_candidates(ids, registry, mode):
    return ordered_candidates(destinations.CHAT, chain_candidates(ids), None, None, RA_ROOT, registry, mode=mode)


def ordered_candidates(kind, candidates, agent, account, root, registry, rule=None, mode=None):
    for ref, source, configured in candidates:
        dest = configured or destinations.resolve(ref, registry)
        blocked = None
        if dest is None:
            blocked = "destination isn't registered"
        elif agent and dest.agent != agent:
            blocked = f"requires {agent}"
        elif account and dest.account != account and not (
            agent == dest.agent and account == accounts.DEFAULT and binding(agent, account, root) is None
        ):
            blocked = f"requires the {account} account"
        selection = make_selection(kind, dest, "explicit" if agent else source, "explicit" if account else source,
                                   rule if source == "route" else None, True, ref, blocked, root)
        yield dataclasses.replace(selection, mode=mode)


def resolve(*args, **kwargs):
    """Primary selection for callers inspecting a route. Dispatchers consume plan()."""
    return plan(*args, **kwargs)[0]


def problem(sel, agents=None, check_login=True, root=None):
    """None when a strict selection can run now, else why not (one plain line). Unrouted ones: always None (their
    callers keep their own checks and fallback)."""
    if sel.blocked:
        return sel.blocked
    if not sel.strict:
        return None
    # The legacy provider checks use personal for a single gateway credential.
    login = sel.account or accounts.DEFAULT
    why = routes.support_problem(sel.kind, sel.agent, login, provider_text(sel.agent, root))
    if why:
        return why
    if agents is not None and sel.agent not in agents:
        return f"{sel.agent} isn't available on this host"
    model = sel.settings.effective_alias
    if sel.ordered and sel.kind == "dev":
        if model:
            return "model aliases aren't supported for dev jobs"
        if check_login and not accounts.logged_in(sel.agent, login, root or RA_ROOT, require_ready=True):
            return "login or gateway isn't ready"
        return None
    exact = {"model": model} if model and (sel.ordered or "ref" in (sel.rule or {})) else {}
    if check_login and not accounts.logged_in(sel.agent, login, root or RA_ROOT, **exact):
        return f"{sel.label()} isn't logged in or ready"
    return None


def skip_code(sel, agents=None, root=None):
    """Fixed trace reasons. Human-readable diagnostics stay on the notice."""
    if sel.blocked:
        if sel.destination is None:
            return "unregistered"
        if sel.settings.requested_alias and not sel.settings.effective_alias:
            return "alias_unavailable"
        return "selection_constraint"
    if routes.support_problem(sel.kind, sel.agent, sel.account or accounts.DEFAULT, provider_text(sel.agent, root)):
        return "unsupported"
    if agents is not None and sel.agent not in agents:
        return "provider_unavailable"
    if sel.ordered and sel.kind == "dev" and sel.settings.effective_alias:
        return "unsupported_alias"
    return "not_ready"


def record(sel, outcome, reason=None, trace_id=None, tool="bridge", **meta):
    """The route.resolve action event (metadata only). sel None: the rules couldn't be read (reason says why)."""
    if sel is not None:
        meta.update(kind=sel.kind, agent=sel.agent or None, account=sel.destination.account if sel.destination else None,
                    agent_source=sel.agent_source, account_source=sel.account_source, strict=sel.strict,
                    candidate=sel.candidate.id if sel.candidate else None, alias=sel.settings.effective_alias,
                    mode=sel.mode,
                    requested_alias=sel.settings.requested_alias if sel.settings.effective_alias else None)
    return tracing.write_action(tool, "route.resolve", outcome, reason, trace_id, **meta)


def ordered(entries, chain):
    """Ranked references first, then remaining entries in their original order."""
    by_id = {entry.ref.id: entry for entry in entries}
    ids = () if chain is None else chain
    ranked = [(by_id[id_], rank) for rank, id_ in enumerate(ids, 1) if id_ in by_id]
    return ranked + [(entry, None) for entry in entries if entry.ref.id not in ids]


def ui_destinations(providers, root=None):
    """Expand each provider into its selectable identities in its legacy position."""
    from chat import chat_selection

    root = root or RA_ROOT
    entries = []
    for agent in providers:
        aliases = tuple(chat_selection.models_of(agent, root).values())
        for account in accounts.accounts_of(agent, root):
            # A built-in without an alias follows the host default even when explicit picks exist.
            if not aliases or destinations.find(agent, binding(agent, account, root)):
                entries.append(destination(agent, account, root=root))
            entries.extend(destination(agent, account, alias, root) for alias in aliases)
    return entries


def display_order(rank, chain):
    if rank is not None:
        return f"{rank}. "
    return "Unranked · " if chain is not None else ""


def ui_chain():
    try:
        return load().get("chain")
    except RouteError:
        # Viewing or switching conversations must still work with an unreadable routing file.
        return None


def status_lines(agents=None, check_login=True, state=None, root=None, registry=None):
    """Report the start of each route and static eligibility of ranked choices."""
    import host_config

    state = load() if state is None else state
    chain = state.get("chain")
    out = []
    for kind in KINDS:
        candidates = plan(kind, host_config.default_agent(), state=state, root=root, registry=registry)
        sel = candidates[0]
        if chain is None and not sel.rule:
            out.append(f"{LABELS[kind]}: default · Fallback: legacy")
            continue
        if kind == "dev" and sel.destination and sel.destination.ref not in destinations.BUILTINS:
            why = "destination is unavailable for dev jobs"
        else:
            why = problem(sel, agents, check_login, root)
        rank = f" · rank {chain.index(sel.candidate.id) + 1}" if chain and sel.candidate.id in chain else (
            " · off-list" if chain is not None and sel.rule else "")
        position = " · strict" if chain is None else rank
        saved_mode = sel.rule.get("mode") if not chain and sel.rule else None
        fallback = routes.fallback_text(sel.mode, saved_mode)
        out.append(f"{LABELS[kind]}: {sel.label()}{position} · Fallback: {fallback} · " +
                   (f"⚠️ {why}" if why else "ready"))
    saved_chat_mode = state["rules"].get(destinations.CHAT, {}).get("mode")
    chat_fallback = (chat_mode(state) if chain is not None else
                     routes.fallback_text("legacy", saved_chat_mode, chat=True))
    out.append(f"{LABELS[destinations.CHAT]}: selected conversation · Fallback: {chat_fallback}")
    out.append(f"Global chain: {routes.chain_text(chain, registry)}")
    for id_ in chain or ():
        dest = destinations.resolve(destinations.Ref(id_), registry)
        if not dest:
            out.append(f"⚠️ {id_}: destination isn't registered")
        elif dest.ref not in destinations.BUILTINS or not dev_capable(dest.agent, root):
            out.append(f"⚠️ {dest.label}: unavailable for dev jobs")
    return out
