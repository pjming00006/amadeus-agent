"""Which agent and account a Telegram chat talks to (used by lib/telegram_bridge.py).

Each chat has its own selection, kept in the bridge's chat state ({"agent", "account", ...}), so
two chats can run claude/personal and claude/work (or codex/work, ...) side by side. Nothing
here is host-wide: there is no "active account" any more.

  /new [agent] [account] [message]   the first one or two words pick the agent and/or account,
                                     in either order (/new codex work, /new work, /new claude);
                                     what isn't named is kept from the chat (account: when the
                                     new agent has it, else personal)
  /agent                             this chat's agent and account, the fallback, and every chat
                                     agent's accounts (logged in or not) and features

Any provider with provider_chat is an agent; its accounts come from lib/accounts.py
(accounts_of), so a new provider needs no change here.
"""

import concurrent.futures

import accounts  # same directory
import host_config  # same directory
import telegram_files  # same directory

NEW_USAGE = "Usage: /new [agent] [main|alt] [message], e.g. /new claude work"


def chat_agent(chat, default=None):
    return (chat or {}).get("agent") or default or host_config.default_agent()


def chat_account(chat, default=None):
    """The chat's account for its agent (main for chats from before accounts were per chat)."""
    return accounts.pick(chat_agent(chat, default), (chat or {}).get("account"))


def parse_new(text, agents):
    """'/new [agent] [account] [message]' -> (agent or None, account or None, message).
    Up to two leading words are taken when they name an agent / an account (each once)."""
    parts = text.split(None, 1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    agent = account = None
    for _ in range(2):
        first = rest.split(None, 1)[0] if rest else ""
        word = first.lower()
        if agent is None and word in agents:
            agent = word
        elif account is None and word in accounts.ACCOUNTS:
            account = word
        else:
            break
        rest = rest[len(first):].strip()
    return agent, account, rest


def choose(chat, agents, want_agent, want_account, default=None, root=None):
    """The (agent, account) a /new picks, given the chat's current selection. Raises
    ValueError (with what to do) when the account can't be used; never runs provider.sh, so
    it's quick enough for the bridge's main thread (a stale login shows on the first turn)."""
    root = root or accounts.RA_ROOT
    default = default or host_config.default_agent()
    current = chat_agent(chat, default)
    agent = want_agent or (current if current in agents else default)
    if want_account:
        if want_account not in accounts.accounts_of(agent, root):
            raise ValueError(f"{agent} has only the main account.")
        account = want_account
    else:
        account = accounts.pick(agent, (chat or {}).get("account"), root)
    if account != accounts.DEFAULT:
        d = accounts.config_dir(agent, account, root=root)
        if d is None or not d.is_dir():
            raise ValueError(f"{accounts.label(agent, account)} isn't set up. "
                             f"{accounts.login_hint(agent, account)}")
    return agent, account


def logged_in_checker(agent, account):
    return accounts.logged_in(agent, account)


def agent_report(chat, agents, fallbacks, features, checker=None, default=None):
    """/agent. features: {agent: set}. checker(agent, account) -> logged in (seconds each:
    run in parallel, and the bridge answers /agent on its own thread)."""
    checker = checker or logged_in_checker
    agent, account = chat_agent(chat, default), chat_account(chat, default)
    pairs = [(a, acct) for a in agents for acct in accounts.accounts_of(a)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(len(pairs), 1)) as pool:
        state = dict(zip(pairs, pool.map(lambda pa: checker(*pa), pairs)))
    lines = ["🤖 Agents", f"Agent: {accounts.label(agent, account)}",
             f"Conversation: {'ongoing' if (chat or {}).get('session') else 'new'}",
             f"Fallback: {', '.join(fallbacks) or 'none'} (same account when it has one)", "",
             "Accounts (▶ = this chat):"]
    for a in agents:
        parts = [f"{'▶ ' if (a, acct) == (agent, account) else ''}{acct} "
                 f"({'logged in' if state[(a, acct)] else 'not logged in'})"
                 for acct in accounts.accounts_of(a)]
        lines.append(f"{a}: " + " · ".join(parts))
    lines += ["", telegram_files.feature_table(agents, agent, features), "",
              "Switch: /new <agent> <main|alt> (either, or both)."]
    return "\n".join(lines)
