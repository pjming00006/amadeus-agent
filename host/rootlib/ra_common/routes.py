"""Job routing rules: which provider and account runs each kind of background work (docs/architecture/routing.md).

One root-owned file, ROUTES_FILE (root:root 0644 in the root 0755 dir ROUTES_DIR, on the data volume so it survives
restarts, deploys and rebuilds). Only root's ra-routes writes it (atomic replace), and only for a Lambda-signed
owner command (/routes set|reset) or the owner's Approve tap under an agent's proposal. Everyone reads it: the chat
bridge (fresh email turns, scheduled tasks, follow-ups), agent-dev (new dev jobs) and ra-routes itself.

  {"v": 1, "changed": epoch, "rules": {KIND: {"agent", "account", "changed", "by", "via"}}}

A kind without a rule is unconfigured: that work keeps its existing behaviour (default agent, its account
rules, the usage-limit fallback). A configured rule is strict: it runs on exactly that provider and account,
or fails visibly; it never switches provider or account.

Support rules (support_problem) come from the provider's own provider.sh lines: ACCOUNT_ENV (has a work
account, lib/accounts.py), DEV_JOBS=no (no dev jobs, e.g. deepseek), provider_chat (can run headless at all).

Stdlib only: ra-routes imports it from /usr/local/lib/remote-agent, host/lib/job_routes.py from host/rootlib.
"""

import json
import os
import re
import stat

from ra_common import Failed

ROUTES_DIR = "/srv/agent/routing"
ROUTES_FILE = os.path.join(ROUTES_DIR, "routes.json")
KINDS = ("email", "task", "followup", "dev")
LABELS = {"email": "Fresh email turns", "task": "Scheduled tasks", "followup": "Follow-ups",
          "dev": "New dev jobs"}
ACCOUNTS = ("main", "alt")  # lib/accounts.py ACCOUNTS
DEFAULT_ACCOUNT = "main"
AGENT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
BY = re.compile(r"telegram:[0-9]{1,20}")
VIA = re.compile(r"command|proposal:[0-9a-f]{12}")
MAX_FILE = 16 * 1024
ACCOUNT_ENV = re.compile(r"^ACCOUNT_ENV=[A-Za-z0-9_]+\s*$", re.M)
NO_DEV_JOBS = re.compile(r"^DEV_JOBS=no\s*$", re.M)
CHAT = re.compile(r"^provider_chat\(\)", re.M)


def clean_rule(r):
    """A stored rule, well-formed, or None."""
    if not (isinstance(r, dict) and AGENT.fullmatch(str(r.get("agent"))) and r.get("account") in ACCOUNTS
            and type(r.get("changed")) is int):
        return None
    out = {"agent": r["agent"], "account": r["account"], "changed": r["changed"]}
    if BY.fullmatch(str(r.get("by"))):
        out["by"] = r["by"]
    if VIA.fullmatch(str(r.get("via"))):
        out["via"] = r["via"]
    return out


def parse(text):
    """The file's rules -> {"changed": int, "rules": {kind: rule}}. ValueError when it isn't a routes file (a damaged
    file is never read as "no rules": callers fail visibly instead)."""
    v = json.loads(text)
    if not isinstance(v, dict) or v.get("v") != 1 or not isinstance(v.get("rules"), dict) \
            or type(v.get("changed", 0)) is not int:
        raise ValueError("not a routes file")
    rules = {}
    for kind, r in v["rules"].items():
        rule = clean_rule(r)
        if kind not in KINDS or rule is None:
            raise ValueError(f"bad rule for {kind!r}")
        rules[kind] = rule
    return {"changed": v.get("changed", 0), "rules": rules}


def dump(state):
    return json.dumps({"v": 1, "changed": int(state.get("changed") or 0),
                       "rules": {k: state["rules"][k] for k in KINDS if k in state["rules"]}},
                      ensure_ascii=True, sort_keys=True)


def _check(p, kind, owner):
    """p is `owner`'s (root's) dir/file, not a symlink, not group/other-writable. Failed otherwise: anyone else could
    have put it there."""
    st = os.lstat(p)
    ok = stat.S_ISDIR(st.st_mode) if kind == "dir" else stat.S_ISREG(st.st_mode)
    if not ok or st.st_uid != owner or st.st_mode & 0o022:
        raise Failed(f"{p}: must be a {kind} owned by root and not writable by others; routing rules not used")


def load(path=None, owner=0):
    """The current rules ({"changed", "rules"}). No file (or no dir): no rules. Untrusted or damaged: Failed."""
    p = path or ROUTES_FILE
    d = os.path.dirname(p)
    try:
        _check(d, "dir", owner)
        _check(p, "file", owner)
        with open(p, encoding="utf-8") as f:
            text = f.read(MAX_FILE + 1)
    except FileNotFoundError:
        return {"changed": 0, "rules": {}}
    except OSError as e:
        raise Failed(f"can't read the routing rules ({e.strerror or e})") from None
    if len(text) > MAX_FILE:
        raise Failed("the routing rules file is too large; routing rules not used")
    try:
        return parse(text)
    except ValueError as e:
        raise Failed(f"the routing rules file is damaged ({e}); routing rules not used") from None


def provider_facts(provider_text):
    """What a provider.sh says about itself: {"chat", "alt", "dev"}; None when there is no provider.sh."""
    if provider_text is None:
        return None
    return {"chat": bool(CHAT.search(provider_text)), "alt": bool(ACCOUNT_ENV.search(provider_text)),
            "dev": not NO_DEV_JOBS.search(provider_text)}


def support_problem(kind, agent, account, provider_text):
    """None when (agent, account) may be routed `kind` work, else why not (one plain line). provider_text: the agent's
    provider.sh, None when it has none."""
    if kind not in KINDS:
        return f"unknown kind {kind!r} (use {', '.join(KINDS)})"
    if not AGENT.fullmatch(str(agent)):
        return "not an agent name"
    if account not in ACCOUNTS:
        return f"unknown account {account!r} (use {' or '.join(ACCOUNTS)})"
    facts = provider_facts(provider_text)
    if facts is None:
        return f"no agent named {agent} on this host"
    if not facts["chat"]:
        return f"{agent} can't run headless (no provider_chat)"
    if account != DEFAULT_ACCOUNT and not facts["alt"]:
        return f"{agent} has only the main account"
    if kind == "dev" and not facts["dev"]:
        return f"{agent} doesn't run dev jobs"
    return None


def label(agent, account):
    """`deepseek (main)`: lib/accounts.py label()."""
    return f"{agent} ({account or DEFAULT_ACCOUNT})"
