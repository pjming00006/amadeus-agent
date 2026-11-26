#!/usr/bin/env python3
"""Accounts: one login per (provider, account), and which one each caller uses.

Two accounts per provider: "main" (the original logins) and "alt" (the owner's second
accounts, mainly for simple dev jobs). Isolation is by each CLI's config-dir env var, declared
in its provider.sh (three plain lines, the only place that knows the CLI's directory):

    ACCOUNT_ENV=CLAUDE_CONFIG_DIR       # env var that moves the CLI's whole config dir
    ACCOUNT_DIR=.claude                 # its default dir under $HOME (= the main account)
    ACCOUNT_CREDENTIALS=.credentials.json   # login file inside it (tg-send refuses it)

personal: the default dir, and the env var is REMOVED (not set to the default: CLAUDE_CONFIG_DIR
          also moves ~/.claude.json, so setting it to ~/.claude would lose the personal state);
work:     ~/<ACCOUNT_DIR>-work (mode 700), env var set to it.

Every caller gets its environment from env() (Python) or `accounts.py env` (shell: agentctl):
RA_ACCOUNT, RA_ACCOUNT_DIR (provider.sh reads it through common.sh account_dir), RA_PERSONAL_DIR
(where a work dir links its shared, non-secret setup from) and the CLI's own variable.

Selection (STATE_FILE, written by Telegram /account): the active account per provider, default
personal. Chat turns, scheduled tasks and dev jobs (fixed when queued; agent-dev --account
overrides) use it. Remote Control (agentctl serve) uses agent_settings.remote_control_account
(default main) instead, so /account never touches a running Remote Control session.

Stdlib only; never reads or prints credentials (logged_in() asks provider_status).
"""

import os
import pathlib
import re
import shlex
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import host_config  # noqa: E402  (same directory)

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
ACCOUNTS = ("main", "alt")
DEFAULT = "main"
STATE_FILE = pathlib.Path.home() / ".local/state/remote-agent/accounts.json"
SPEC_RE = re.compile(r"^(ACCOUNT_ENV|ACCOUNT_DIR|ACCOUNT_CREDENTIALS)=([A-Za-z0-9_.-]+)\s*$", re.M)


def spec(provider, root=RA_ROOT):
    """{"env", "dir", "credentials"} from providers/<name>/provider.sh, or None (no accounts)."""
    if not re.fullmatch(r"[a-z0-9_-]+", provider or ""):
        return None
    try:
        text = (root / "providers" / provider / "provider.sh").read_text()
    except OSError:
        return None
    found = dict(SPEC_RE.findall(text))
    if not found.get("ACCOUNT_ENV") or not found.get("ACCOUNT_DIR"):
        return None
    return {"env": found["ACCOUNT_ENV"], "dir": found["ACCOUNT_DIR"],
            "credentials": found.get("ACCOUNT_CREDENTIALS")}


def check(account):
    if account not in ACCOUNTS:
        raise ValueError(f"unknown account '{account}' (use {' or '.join(ACCOUNTS)})")
    return account


def accounts_of(provider, root=RA_ROOT):
    """Accounts a provider supports: both with a spec, else only personal."""
    return ACCOUNTS if spec(provider, root) else (DEFAULT,)


def config_dir(provider, account, home=None, root=RA_ROOT):
    """The account's config dir (pathlib.Path), or None for a provider without accounts."""
    s = spec(provider, root)
    if not s:
        return None
    home = pathlib.Path.home() if home is None else pathlib.Path(home)
    return home / (s["dir"] if check(account) == DEFAULT else f"{s['dir']}-alt")


def env(provider, account, base=None, home=None, root=RA_ROOT):
    """A copy of base (default os.environ) set up for (provider, account)."""
    check(account)
    out = dict(os.environ if base is None else base)
    out["RA_ACCOUNT"] = account
    s = spec(provider, root)
    if not s:
        if account != DEFAULT:
            raise ValueError(f"{provider} has only the main account")
        out.pop("RA_ACCOUNT_DIR", None)
        out.pop("RA_PERSONAL_DIR", None)
        return out
    d = config_dir(provider, account, home, root)
    out["RA_ACCOUNT_DIR"] = str(d)
    out["RA_PERSONAL_DIR"] = str(config_dir(provider, DEFAULT, home, root))
    if account == DEFAULT:
        out.pop(s["env"], None)  # never inherit a work dir from the caller (e.g. a work session)
    else:
        out[s["env"]] = str(d)
    return out


def shell_env(provider, account, home=None, root=RA_ROOT):
    """env() as shell lines for `eval` (only the variables env() manages)."""
    s = spec(provider, root)
    names = ["RA_ACCOUNT", "RA_ACCOUNT_DIR", "RA_PERSONAL_DIR"] + ([s["env"]] if s else [])
    e = env(provider, account, base={}, home=home, root=root)
    return "\n".join(f"export {n}={shlex.quote(e[n])}" if n in e else f"unset {n}" for n in names)


def secret_paths(home=None, root=RA_ROOT):
    """Paths nothing may send, upload or copy (tg-send refuses them): every provider's personal
    login file and its whole work dir (the alt login, plus state naming the alt account)."""
    out = []
    for p in sorted((root / "providers").glob("*/provider.sh")):
        s = spec(p.parent.name, root)
        if not s:
            continue
        if s.get("credentials"):
            out.append(config_dir(p.parent.name, DEFAULT, home, root) / s["credentials"])
        out.append(config_dir(p.parent.name, "alt", home, root))
    return out


# --- Selection -----------------------------------------------------------------

def load_state(path=None):
    v = host_config.load(path or STATE_FILE)
    return v if isinstance(v.get("active"), dict) else {"active": {}}


def active(provider, path=None):
    """The provider's active account (Telegram /account), default main."""
    a = load_state(path)["active"].get(provider)
    return a if a in ACCOUNTS else DEFAULT


def set_active(provider, account, path=None):
    state = load_state(path)
    state["active"][provider] = check(account)
    host_config.write_json(path or STATE_FILE, state, indent=1)


def service_account(cfg=None):
    """Remote Control's account: agent_settings.remote_control_account, default main."""
    a = str(host_config.settings(cfg).get("remote_control_account") or DEFAULT).strip()
    return a if a in ACCOUNTS else DEFAULT


def label(provider, account):
    return f"{provider} ({account or DEFAULT})"


def login_hint(provider, account):
    return (f"Log in once from an SSM shell (make shell): sudo agentctl login {provider}"
            + ("" if account == DEFAULT else f" --account {account}"))


# --- Login state -----------------------------------------------------------------

def logged_in(provider, account, root=RA_ROOT, timeout=30):
    """provider_status exits 0 for this account. A alt account whose dir doesn't exist isn't."""
    d = config_dir(provider, account, root=root)
    if account != DEFAULT and (d is None or not d.is_dir()):
        return False
    script = (f". '{root}/lib/common.sh'; . '{root}/providers/{provider}/provider.sh'; "
              "cd ~; provider_status")
    try:
        return subprocess.run(["bash", "-c", script], capture_output=True, timeout=timeout,
                              env=env(provider, account, root=root)).returncode == 0
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False


def require_logged_in(provider, account, root=RA_ROOT):
    """Raises ValueError with how to log in when (provider, account) can't be used."""
    check(account)
    if account not in accounts_of(provider, root):
        raise ValueError(f"{provider} has only the main account.")
    if not logged_in(provider, account, root):
        raise ValueError(f"{label(provider, account)} isn't logged in. {login_hint(provider, account)}")


def main(argv):
    """accounts.py env PROVIDER ACCOUNT | active PROVIDER | service | dir PROVIDER ACCOUNT"""
    try:
        if len(argv) == 3 and argv[0] == "env":
            print(shell_env(argv[1], argv[2]))
        elif len(argv) == 2 and argv[0] == "active":
            print(active(argv[1]))
        elif len(argv) == 1 and argv[0] == "service":
            print(service_account())
        elif len(argv) == 3 and argv[0] == "dir":
            print(config_dir(argv[1], check(argv[2])) or "")
        else:
            print(main.__doc__, file=sys.stderr)
            return 2
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
