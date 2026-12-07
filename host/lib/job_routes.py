"""Job routing, the host's side: which provider and account runs a fresh email turn, a scheduled task, a follow-up
or a new dev job (docs/architecture/routing.md).

The rules are root's (ra_common/routes.py: /srv/agent/routing/routes.json, written only by `ra-routes` on the
owner's signed /routes command or Approve tap); this module only reads them. resolve() picks each field on its own:

  agent:   the job's explicit agent, else the rule's agent, else the default (the host's default agent)
  account: the job's explicit account, else the rule's account when the agent is the rule's, else the default
           (the inherited account: the creating chat's for a task, personal for email, RA_ACCOUNT for a dev job)

A selection with any field from a rule is strict (Selection.strict): it runs on exactly that provider and account
or fails visibly (problem(): not installed, can't do that kind of work, lacks the account, not logged in or not
ready), and the usage-limit fallback is off. Without a rule nothing changes: the default and its fallback, as
before. Unreadable rules (a damaged or foreign file) raise RouteError: the caller fails visibly rather than guess.

record() writes the route.resolve action event (metadata only: kind, agent, account, where each came from,
strict, outcome). The turn event of the run itself carries the provider and account it really ran on.
"""

import dataclasses
import pathlib
import sys

import accounts  # same directory
from tracing import tracing

_ROOTLIB = str(pathlib.Path(__file__).resolve().parent.parent / "rootlib")
if _ROOTLIB not in sys.path:
    sys.path.append(_ROOTLIB)
from ra_common import Failed  # noqa: E402
from ra_common import routes  # noqa: E402

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
KINDS = routes.KINDS
LABELS = routes.LABELS
ROUTES_FILE = routes.ROUTES_FILE
OWNER_UID = 0  # who must own the rules file (tests: themselves)


class RouteError(Exception):
    """The routing rules can't be trusted or read."""


@dataclasses.dataclass(frozen=True)
class Selection:
    kind: str
    agent: str
    account: str | None
    agent_source: str    # explicit | route | default
    account_source: str  # explicit | route | default
    rule: dict = None    # the rule that was applied, or None

    @property
    def strict(self):
        return self.rule is not None

    def label(self):
        return accounts.label(self.agent, self.account) if self.account is not None else self.agent

    def note(self):
        """One line for a "Not run" notice: which rule chose it."""
        if self.rule is None:
            return None
        target = self.rule["agent"] if self.account is None else routes.label(self.rule["agent"], self.rule["account"])
        return f"Routing rule: {LABELS[self.kind]} -> {target}"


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


def resolve(kind, default_agent, agent=None, account=None, inherited_account=None, state=None, root=None,
            keep_account=False):
    """The Selection for one job of `kind`. agent / account: the job's explicit choices (None: none). inherited_account:
    the account the job would use without a rule (None: personal). state: load()'s result (default: read now).
    keep_account: an explicit account is never swapped for personal (agent-dev refuses it instead, as before)."""
    if kind not in KINDS:
        raise ValueError(f"unknown routing kind {kind!r}")
    rule = (load() if state is None else state)["rules"].get(kind)
    if agent:
        agent_, asrc = agent, "explicit"
    elif rule:
        agent_, asrc = rule["agent"], "route"
    else:
        agent_, asrc = default_agent, "default"
    root = root or RA_ROOT
    if rule and rule["agent"] == agent_ and not account:
        account_, csrc = rule["account"], "route"
    elif account:
        # Unrouted: as before (a provider without that account runs it on main). Routed: kept as is, so a
        # mismatch fails visibly (problem()) instead of switching account.
        account_ = account if asrc == "route" or keep_account else accounts.pick(agent_, account, root)
        csrc = "explicit"
    else:
        account_, csrc = accounts.pick(agent_, inherited_account, root), "default"
    applied = rule if "route" in (asrc, csrc) else None
    return Selection(kind, agent_, account_, asrc, csrc, applied)


def problem(sel, agents=None, check_login=True, root=None):
    """None when a strict selection can run now, else why not (one plain line). Unrouted ones: always None (their
    callers keep their own checks and fallback)."""
    if not sel.strict:
        return None
    # The legacy provider checks use personal for a single gateway credential.
    binding = sel.account or accounts.DEFAULT
    why = routes.support_problem(sel.kind, sel.agent, binding, provider_text(sel.agent, root))
    if why:
        return why
    if agents is not None and sel.agent not in agents:
        return f"{sel.agent} isn't available on this host"
    if check_login and not accounts.logged_in(sel.agent, binding, root or RA_ROOT):
        return f"{sel.label()} isn't logged in or ready"
    return None


def record(sel, outcome, reason=None, trace_id=None, tool="bridge", **meta):
    """The route.resolve action event (metadata only). sel None: the rules couldn't be read (reason says why)."""
    if sel is not None:
        meta.update(kind=sel.kind, agent=sel.agent, account=sel.account, agent_source=sel.agent_source,
                    account_source=sel.account_source, strict=sel.strict)
    return tracing.write_action(tool, "route.resolve", outcome, reason, trace_id, **meta)


def status_lines(agents=None, check_login=True, state=None, root=None):
    """One line per kind for /routes: the rule (strict) and whether it can run now, or "default"."""
    state = load() if state is None else state
    out = []
    for kind in KINDS:
        rule = state["rules"].get(kind)
        if not rule:
            out.append(f"{LABELS[kind]}: default")
            continue
        sel = Selection(kind, rule["agent"], rule["account"], "route", "route", rule)
        why = problem(sel, agents, check_login, root)
        out.append(f"{LABELS[kind]}: {sel.label()} · strict · " + (f"⚠️ {why}" if why else "ready"))
    return out
