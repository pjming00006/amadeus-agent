"""Which agent and account a Telegram chat talks to (used by lib/chat/telegram_bridge.py).

Each chat has its own selection, kept in the bridge's chat state ({"agent", "account", ...}), so
two chats can run claude/personal and claude/work (or codex/work, ...) side by side. Nothing
here is host-wide: there is no "active account" any more.

  /new [agent [model]] [account] [message]
                                     the first words pick the agent and/or account, in either
                                     order (/new codex work, /new work, /new claude); a model word
                                     right after the agent picks one of its models for this
                                     conversation (/new deepseek pro); what isn't named is kept
                                     from the chat (account: when the new agent has it, else
                                     personal; model: only while the agent isn't named either)
  /agent                             this chat's agent, model and account, the fallback, and every
                                     chat agent's accounts (logged in or not) and features

Any provider with provider_chat is an agent; its accounts come from lib/accounts.py
(accounts_of), so a new provider needs no change here.

Models: a provider.sh may offer per-conversation models with two plain lines (providers/deepseek):

    CHAT_MODELS="flash=deepseek-flash pro=deepseek-pro"   # word=alias pairs; the first is the default
    CHAT_MODEL_SETTING=deepseek_model_alias               # agent_settings key of the default

The chat keeps the picked alias as "model" in its conversation (lib/chat/conversations.py CONV_KEYS),
so it comes back with the conversation; no model means the provider's default (the setting, so a
bare /new deepseek and scheduled tasks follow it). The bridge hands it to provider_chat and
provider_features as RA_MODEL (model_env). Nothing host-wide changes, so chats pick independently.
"""

import concurrent.futures
import re

import accounts  # same directory
import host_config  # same directory
import job_routes
from chat import capability_card, telegram_files
from ra_common.destinations import chat_models

NEW_USAGE = "Usage: /new [agent [model]] [main|alt] [message], e.g. /new claude work, /new deepseek pro"
MODEL_SETTING_RE = re.compile(r"^CHAT_MODEL_SETTING=([A-Za-z0-9_]+)\s*$", re.M)


class UnsupportedAccount(ValueError):
    def __init__(self, reason, command):
        super().__init__(reason)
        self.command = command


def pick_fallback(current, agents, ordered, logged_in, account):
    """Pick a ready provider from the chat's configured fallback list."""
    for agent in ordered:
        if agent != current and agent in agents:
            binding = accounts.pick(agent, account)
            if logged_in(agent, binding):
                return agent, binding
    return None, None


def models_of(agent, root=None):
    """{word: alias} the agent offers per conversation (its CHAT_MODELS line, in order; {} without one)."""
    return chat_models(accounts.provider_text(agent, root or accounts.RA_ROOT))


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


def model_word(agent, alias, root=None):
    """The /new word for an alias of the agent (None when it isn't one of its models)."""
    return next((w for w, a in models_of(agent, root).items() if a == alias), None)


def chat_model(chat, agent=None, root=None):
    """The conversation's own model (an alias of its agent), or None (the agent's default). A stored value that
    isn't one of the agent's models (any more) counts as none."""
    chat = chat or {}
    agent = agent or chat.get("agent")
    return model_env(agent, chat.get("model"), root)


def model_env(agent, model, root=None):
    """RA_MODEL for a turn or a feature check: the alias when it's one of the agent's models, else None (unset:
    never inherited)."""
    return model if model and model in models_of(agent, root).values() else None


def model_label(agent, model, root=None, cfg=None):
    """"deepseek-pro" or "deepseek-flash (default)" for an agent with models; None for one without."""
    own = model_env(agent, model, root)
    if own:
        return own
    default = default_model(agent, root, cfg)
    if default is None:
        return None
    if model_env(agent, default, root):
        return f"{default} (default)"
    return f"Invalid default alias {default[:80]!r}"


def destination_label(agent, account, model=None):
    return job_routes.destination(agent, account, model or default_model(agent)).label


def new_text(agent, account, model=None, root=None):
    """The /new command that starts a conversation like this one (agent, its model, account)."""
    word = model_word(agent, model, root) if model else None
    binding = job_routes.binding(agent, account, root)
    return " ".join(filter(None, ("/new", agent, word, binding)))


def chat_agent(chat, default=None):
    return (chat or {}).get("agent") or default or host_config.default_agent()


def chat_account(chat, default=None):
    """The chat's account for its agent (main for chats from before accounts were per chat)."""
    return accounts.pick(chat_agent(chat, default), (chat or {}).get("account"))


def resume_account(chat, default=None):
    agent = chat_agent(chat, default)
    if accounts.saved_gateway_work(agent, chat.get("account"), chat.get("session")):
        return "alt"
    return chat_account(chat, default)


def check_work_dir(agent, account, root):
    d = accounts.config_dir(agent, account, root=root)
    if d is None or not d.is_dir():
        hint = ("" if accounts.single_binding(agent, root) else f" {accounts.login_hint(agent, account)}")
        raise ValueError(f"{accounts.label(agent, account)} isn't set up.{hint}")


def check_resume(target):
    agent = target["agent"]
    account = target.get("account") or accounts.DEFAULT
    root = accounts.RA_ROOT
    if account not in accounts.accounts_of(agent, root) and not accounts.saved_gateway_work(
        agent, account, target.get("session"), root
    ):
        raise ValueError(f"{agent} has only the main account.")
    if account != accounts.DEFAULT:
        check_work_dir(agent, account, root)


def parse_selection(text, agents, root=None):
    """'/new [agent [model]] [account] [message]' -> (agent or None, account or None, model alias or None,
    message). Leading words are taken when they name an agent / an account (each once); a word right after the
    agent that names one of its models (models_of) is the model. Anything else starts the message."""
    parts = text.split(None, 1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    agent = account = model = None
    last = None
    for _ in range(3):
        first = rest.split(None, 1)[0] if rest else ""
        word = first.lower()
        if agent is None and word in agents:
            agent, last = word, "agent"
        elif last == "agent" and model is None and word in models_of(agent, root):
            model, last = models_of(agent, root)[word], "model"
        elif account is None and word in accounts.ACCOUNTS:
            account, last = word, "account"
        else:
            break
        rest = rest[len(first):].strip()
    return agent, account, model, rest


def parse_new(text, agents, root=None):
    """'/new [agent [model]] [account] [message]' -> (agent or None, account or None, message): parse_selection
    without the model."""
    agent, account, _model, rest = parse_selection(text, agents, root)
    return agent, account, rest


def choose(chat, agents, want_agent, want_account, default=None, root=None, *, want_model=None):
    """The (agent, account) a /new picks, given the chat's current selection. Raises
    ValueError (with what to do) when the account can't be used; never runs provider.sh, so
    it's quick enough for the bridge's main thread (a stale login shows on the first turn)."""
    root = root or accounts.RA_ROOT
    default = default or host_config.default_agent()
    current = chat_agent(chat, default)
    agent = want_agent or (current if current in agents else default)
    if want_account:
        if accounts.single_binding(agent, root) and want_account != accounts.DEFAULT:
            model = want_model or choose_model(chat, agent, want_agent, None, root)
            raise UnsupportedAccount(f"{agent} has no selectable account.", new_text(agent, None, model, root))
        if want_account not in accounts.accounts_of(agent, root):
            raise ValueError(f"{agent} has only the main account.")
        account = want_account
    else:
        account = accounts.pick(agent, (chat or {}).get("account"), root)
    if account != accounts.DEFAULT:
        check_work_dir(agent, account, root)
    return agent, account


def choose_model(chat, agent, want_agent, want_model, root=None):
    """The model a /new picks for the new conversation with `agent` (choose's): the named one (raises
    ValueError when the agent doesn't offer it); else the chat's own one while the agent isn't named and stays
    the same (a bare /new, /new work), so only a named agent goes back to its default; else None (the
    agent's default)."""
    models = models_of(agent, root)
    if want_model:
        if want_model not in models.values():
            raise ValueError(f"{agent} has no model {want_model}"
                             + (f" (one of: {', '.join(models)})." if models else "."))
        return want_model
    if want_agent is None and (chat or {}).get("agent") == agent:
        return chat_model(chat, agent, root)
    return None


def pick_new(chat, agents, text, default=None, picked=None, model=None, root=None):
    """/new's (agent, account, model or None, message): parse_selection, then choose and choose_model; or
    picked = (agent, account) with `model` as given, from a caller that checked them already. Raises
    ValueError (nothing changed) when the account or model can't be used."""
    want, want_account, want_model, rest = parse_selection(text, agents, root)
    if picked:
        agent, account = picked
    else:
        agent, account = choose(chat, agents, want, want_account, default, root, want_model=want_model)
        model = choose_model(chat, agent, want, want_model, root)
    return agent, account, model_env(agent, model, root), rest


def logged_in_checker(agent, account, model=None):
    return accounts.logged_in(agent, account, model=model) if model else accounts.logged_in(agent, account)


def agent_report(chat, agents, fallbacks, features, checker=None, default=None):
    """/agent. features: {agent: set}. checker(agent, account) -> logged in (seconds each:
    run in parallel, and the bridge answers /agent on its own thread)."""
    from model_capabilities import PROVIDERS, selected

    agent, account = chat_agent(chat, default), chat_account(chat, default)
    cfg = host_config.load()
    chain = job_routes.ui_chain()
    entries = job_routes.ui_destinations(agents)
    stored_account = (chat or {}).get("account")
    session = (chat or {}).get("session")
    own_model = chat_model(chat, agent)
    gateways = {a for a in agents if a in PROVIDERS and accounts.single_binding(a)}
    report = selected(agent, stored_account, own_model, cfg, session=session) if agent in PROVIDERS else None
    alias = model_env(agent, default_model(agent, cfg=cfg))
    alias = own_model or alias
    current = job_routes.destination(agent, account, alias)
    if report and report.binding in ("saved_gateway", "unsupported"):
        current = None

    def ready(dest):
        if checker:
            return checker(dest.agent, dest.binding)
        return logged_in_checker(dest.agent, dest.binding, dest.alias)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(len(entries), 1)) as pool:
        state = dict(zip((d.ref for d in entries), pool.map(ready, entries)))

    if report and not report.selectable_logins:
        model = report.observed_model_alias or "Unknown"
        if report.observed_model_alias and report.alias_source != "conversation":
            model += " (default)"
    elif agent == "codex":
        model = capability_card.model_value(report)
    else:
        model = model_label(agent, own_model, cfg=cfg)
    label = current.label if chain is not None and current else accounts.label(agent, account)
    lines = ["🤖 Agents", f"Agent: {label}", *([f"Model: {model}"] if model else []),
             f"Conversation: {'ongoing' if (chat or {}).get('session') else 'new'}",
             ("Fallback: global chain (/routes)" if chain is not None else
              f"Fallback: {', '.join(fallbacks) or 'none'} (same account when it has one)"), "",
             "Availability (▶ = this chat):" if chain is None else "Destinations (▶ = this chat):"]
    if chain is None:
        for a in agents:
            if a in gateways:
                gateway = report if a == agent else selected(a, None, None, cfg)
                marker = "▶ " if a == agent and not (current and current.alias) else ""
                setup = capability_card.setup_value(gateway).lower()
                if gateway.binding in ("saved_gateway", "unsupported"):
                    setup = f"{setup} · {capability_card.gateway_binding(gateway)}"
                rows = []
                for dest in entries:
                    if dest.agent != a:
                        continue
                    status = "ready" if state[dest.ref] else "unavailable"
                    if dest.alias:
                        mark = "▶ " if dest == current else ""
                        rows.append(f"  {mark}{dest.label} · {status}")
                    else:
                        setup = f"{setup} · {status}"
                lines.append(f"{a}: {marker}{setup}")
                lines.extend(rows)
                continue
            parts = [f"{'▶ ' if dest == current else ''}{dest.account or dest.binding} "
                     f"({'logged in' if state[dest.ref] else 'not logged in'})"
                     for dest in entries if dest.agent == a]
            lines.append(f"{a}: " + " · ".join(parts))
    else:
        if chain == []:
            lines.append("Global chain: empty")
        for dest, rank in job_routes.ordered(entries, chain):
            mark = "▶ " if current and dest.ref == current.ref else ""
            ready_label = "ready" if dest.account is None else "logged in"
            unavailable = "unavailable" if dest.account is None else "not logged in"
            login = ready_label if state[dest.ref] else unavailable
            lines.append(f"{mark}{job_routes.display_order(rank, chain)}{dest.label} · {login}")
        if report and report.binding in ("saved_gateway", "unsupported"):
            lines.append(f"{agent}: ▶ {capability_card.gateway_binding(report)}")
    lines += ["", telegram_files.feature_table(agents, agent, features), "",
              "Switch: /new <agent> <main|alt> (either, or both)."]
    lines += [f"Models: /new {a} {' | '.join(models_of(a))}" for a in agents if models_of(a)]
    return "\n".join(lines)
