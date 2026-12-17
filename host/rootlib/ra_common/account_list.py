"""The install's login accounts (agent_settings.accounts in config.json), for host code and root tools alike.

An ordered list of names; the first is the default account (the CLI's own config dir), every other name N
gets ~/<ACCOUNT_DIR>-N (lib/accounts.py). Unset: one account, destinations.FALLBACK_ACCOUNTS. The built-in
profile IDs follow from it (destinations.builtins). Read from RA_CONFIG when set (like common.sh `setting`;
never as root), else CONFIG_FILE. Stdlib only; config.json is world-readable, no secrets.
"""

import json
import os

from ra_common import destinations

CONFIG_FILE = "/etc/remote-agent/config.json"
_cache = {}


def names():
    """The configured account names (a tuple, default first). Re-read when config.json changes."""
    path = (os.geteuid() != 0 and os.environ.get("RA_CONFIG")) or CONFIG_FILE
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return destinations.FALLBACK_ACCOUNTS
    if key not in _cache:
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
            settings = cfg.get("settings") if isinstance(cfg, dict) else None
            value = settings.get("accounts") if isinstance(settings, dict) else None
        except (OSError, ValueError):
            value = None
        if len(_cache) > 8:
            _cache.clear()
        _cache[key] = destinations.parse_accounts(value)
    return _cache[key]


def default():
    """The default account: the first configured one."""
    return names()[0]


def builtins():
    """destinations.builtins() for this install's accounts."""
    return destinations.builtins(names())
