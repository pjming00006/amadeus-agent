"""Telegram /account (answered by the chat bridge on a short-lived thread, lib/telegram_bridge.py).

  /account                           each chat agent's accounts: active one (▶), logged in or not
  /account <agent> <main|alt>   switch the agent's active account (either word order);
                                     refused, with how to log in, when that account isn't logged in

The active account (lib/accounts.py state) is what new chat turns, scheduled tasks and dev jobs
queued from then on use; a running turn or job keeps its own. Remote Control's account comes
from config (agent_settings.remote_control_account), never from here.
"""

import concurrent.futures

import accounts  # same directory
import host_config  # same directory


def log(msg):
    print(msg, flush=True)


def active_account(agent):
    """The agent's active account, personal if unknown or the state file is broken."""
    try:
        return accounts.active(agent)
    except Exception as e:  # noqa: BLE001  a broken state file must not stop chat
        log(f"account state unreadable: {e!r}")
        return accounts.DEFAULT


def logged_in_checker(agent, account):
    return accounts.logged_in(agent, account)


ACCOUNT_USAGE = "Usage: /account [<agent> <main|alt>], e.g. /account claude alt"


def parse_account(text, agents):
    """'/account [agent account]' (either order) -> (agent, account), or (None, None) for the
    report. Raises ValueError with the reason for anything else."""
    words = [w.lower() for w in text.split()[1:]]
    if not words:
        return None, None
    if len(words) != 2:
        raise ValueError(ACCOUNT_USAGE)
    agent = next((w for w in words if w in agents), None)
    account = next((w for w in words if w in accounts.ACCOUNTS), None)
    if not agent:
        raise ValueError(f"No chat agent in '{' '.join(words)}' (agents: {', '.join(agents)}).\n{ACCOUNT_USAGE}")
    if not account:
        raise ValueError(f"Account must be {' or '.join(accounts.ACCOUNTS)}.\n{ACCOUNT_USAGE}")
    return agent, account


def accounts_report(agents, checker=None):
    """/account: each agent's accounts, which is active and whether each is logged in."""
    checker = checker or logged_in_checker
    pairs = [(a, acct) for a in agents for acct in accounts.accounts_of(a)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(len(pairs), 1)) as pool:
        state = dict(zip(pairs, pool.map(lambda pa: checker(*pa), pairs)))
    lines = ["Accounts (▶ = used by new chat turns, scheduled tasks and dev jobs):"]
    for a in agents:
        cur = active_account(a)
        parts = [f"{'▶ ' if acct == cur else ''}{acct} ({'logged in' if state[(a, acct)] else 'not logged in'})"
                 for acct in accounts.accounts_of(a)]
        lines.append(f"{a}: " + " · ".join(parts))
    lines.append(f"Remote Control ({host_config.default_agent()}): {accounts.service_account()} "
                 "(agent_settings.remote_control_account, not /account)")
    lines.append("")
    lines.append("Switch: /account <agent> <main|alt>")
    return "\n".join(lines)


def account_command(text, agents, checker=None):
    """/account report, or /account <agent> <account>: switch, refused when not logged in."""
    checker = checker or logged_in_checker
    try:
        agent, account = parse_account(text, agents)
        if not agent:
            return accounts_report(agents, checker)
        if account not in accounts.accounts_of(agent):
            return f"{agent} has only the main account."
        if not checker(agent, account):
            return (f"Not switched: {accounts.label(agent, account)} isn't logged in.\n"
                    f"{accounts.login_hint(agent, account)}")
    except ValueError as e:
        return str(e)
    before = active_account(agent)
    accounts.set_active(agent, account)
    log(f"/account: {agent} {before} -> {account}")
    if before == account:
        return f"{agent} already uses the {account} account."
    return (f"{agent} now uses the {account} account for new chat turns, scheduled tasks and dev jobs "
            f"(a running turn or job keeps its account; chats with {agent} start a new conversation). "
            f"Remote Control is unchanged.")
