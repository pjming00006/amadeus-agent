"""Root-owned job routing state and provider capability checks."""

import json
import os
import re
import stat

from ra_common import Failed, destinations

ROUTES_DIR = "/srv/agent/routing"
ROUTES_FILE = os.path.join(ROUTES_DIR, "routes.json")
KINDS = ("email", "task", "followup", "checkin", "dev", "decision")
RULE_KINDS = (*KINDS, destinations.CHAT)
LABELS = {"email": "Fresh email turns", "task": "Scheduled tasks", "followup": "Follow-ups",
          "checkin": "Check-ins", "dev": "New dev jobs", "decision": "Dev job decisions",
          "chain": "Global chain", "chat": "Telegram chats"}
ACCOUNTS = ("main", "alt")  # lib/accounts.py ACCOUNTS
DEFAULT_ACCOUNT = "main"
AGENT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
BY = re.compile(r"telegram:[0-9]{1,20}")
VIA = re.compile(r"command|proposal:[0-9a-f]{12}")
MAX_FILE = 16 * 1024
ACCOUNT_ENV = re.compile(r"^ACCOUNT_ENV=[A-Za-z0-9_]+\s*$", re.M)
NO_DEV_JOBS = re.compile(r"^DEV_JOBS=no\s*$", re.M)
CHAT = re.compile(r"^provider_chat\(\)", re.M)


def effective_rule(state, kind):
    """Read an override or the built-in rule for this kind."""
    rule = state["rules"].get(kind)
    if rule is None and kind == "decision":
        return {"ref": "deepseek-flash", "mode": "down"}
    return rule


def clean_rule(r, kind=None):
    """A stored rule, well-formed, or None."""
    if not isinstance(r, dict) or type(r.get("changed")) is not int:
        return None
    mode = r.get("mode")
    if "mode" in r and mode not in destinations.FALLBACK_MODES:
        return None
    if kind == destinations.CHAT:
        if not mode or any(key in r for key in ("ref", "agent", "account")):
            return None
        out = {}
    elif "ref" in r:
        if not isinstance(r["ref"], str) or not destinations.ID.fullmatch(r["ref"]):
            return None
        out = {"ref": r["ref"]}
    elif AGENT.fullmatch(str(r.get("agent"))) and r.get("account") in ACCOUNTS:
        out = {"agent": r["agent"], "account": r["account"]}
    else:
        return None
    out["changed"] = r["changed"]
    if mode:
        out["mode"] = mode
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
        rule = clean_rule(r, kind)
        if kind not in RULE_KINDS or rule is None:
            raise ValueError(f"bad rule for {kind!r}")
        rules[kind] = rule
    state = {"changed": v.get("changed", 0), "rules": rules}
    if "chain" in v:
        state["chain"] = destinations.chain_ids(v["chain"])
    return state


def dump(state):
    data = {"v": 1, "changed": int(state.get("changed") or 0),
            "rules": {k: state["rules"][k] for k in RULE_KINDS if k in state["rules"]}}
    if "chain" in state:
        data["chain"] = destinations.chain_ids(state["chain"])
    return json.dumps(data, ensure_ascii=True, sort_keys=True)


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
    binding = destinations.binding_kind(provider_text)
    return {"chat": bool(CHAT.search(provider_text)),
            "alt": bool(binding == "multi" and ACCOUNT_ENV.search(provider_text)),
            "single": binding == "single",
            "dev": not NO_DEV_JOBS.search(provider_text)}


def support_problem(kind, agent, account, provider_text):
    """None when (agent, account) may be routed `kind` work, else why not (one plain line). provider_text: the agent's
    provider.sh, None when it has none."""
    if kind not in RULE_KINDS:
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
    if account == "alt" and facts["single"]:
        return f"{agent} has no selectable account"
    if account != DEFAULT_ACCOUNT and not facts["alt"]:
        return f"{agent} has only the main account"
    if kind == "dev" and not facts["dev"]:
        return f"{agent} doesn't run dev jobs"
    return None


def label(agent, account):
    return agent if agent in ("deepseek", "local") and account in (None, DEFAULT_ACCOUNT) else (
        f"{agent} ({account or DEFAULT_ACCOUNT})")


def ref_label(id_, registry=None):
    dest = destinations.resolve(destinations.Ref(id_), registry)
    return dest.label if dest else id_


def chain_text(ids, registry=None, *, legacy_preview=False):
    if not ids:
        if legacy_preview:
            return "unset (legacy routing)" if ids is None else "empty"
        return "unset (default profile)" if ids is None else "empty (default profile)"
    return " → ".join(f"{rank}. {ref_label(id_, registry)}" for rank, id_ in enumerate(ids, 1))


def rule_text(rule, registry=None):
    if rule is None:
        return "default"
    if "ref" in rule:
        return ref_label(rule["ref"], registry)
    dest = destinations.find(rule["agent"], rule["account"])
    return ref_label(dest.ref.id, registry) if dest else label(rule["agent"], rule["account"])


def chat_fallback_text(state):
    """Show the configured mode, with effective behavior on an explicitly empty chain."""
    mode = state["rules"].get(destinations.CHAT, {}).get("mode", "down")
    if state.get("chain") == []:
        return "none" if mode == "none" else f"none ({mode} when chain has profiles)"
    return mode
