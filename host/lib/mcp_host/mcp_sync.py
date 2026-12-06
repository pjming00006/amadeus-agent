#!/usr/bin/env python3
"""Register the registry's MCP servers (lib/mcp_host/mcp_registry.py) in every provider account.

Run by `agentctl install` (and `agentctl mcp sync`) AS THE AGENT USER; idempotent, like
lib/shared-memory.sh. For each provider with a providers/<name>/mcp.py and each of its accounts
that has a config dir (lib/accounts.py: main always, work once `login --account alt` made it):
  - every enabled server meant for (provider, account) is written into the CLI's user-level MCP
    config, with its tools auto-approved (only the managed servers' tools, honouring allow/deny);
  - servers this script added earlier and that are now disabled or gone are removed again;
  - anything the owner added by hand (another server, a same-named one, other keys) stays as it is.
Headless runs (Telegram chats, scheduled tasks, dev jobs) and Remote Control sessions all read
those user-level configs, so nothing else needs to pass MCP flags.

providers/<name>/mcp.py contract (provider-specific file formats stay in the provider's dir):
  sync(ctx, servers, state) -> state   write the config; return the new state to keep
  registered(ctx) -> set of names      MCP server names the account's config has (any origin)
  SHARED (optional)                    files the alt account links from the main one; linked
                                       first when missing (lib/common.sh share_into does the same)
  config_file(ctx) (optional)          the one file sync writes: accounts where it is the same real
                                       file (the default alt-account symlink) are synced ONCE, with
                                       the union of their servers (per-account filters can't apply
                                       to a shared file); the state is kept for each of them
ctx: account, account_dir, personal_dir, home (pathlib.Path), log(msg), write_text(path, text)
     (atomic, keeps the mode and follows a symlink to its target), read_text(path) -> str or None.
servers: [{"name", "runtime", "url", "allow", "deny", "startup_timeout_sec", "headers", "trace_header"}], the wanted ones.
state: what this provider's sync returned last time for this account (JSON; {} at first), kept
in ~/.local/state/remote-agent/mcp-sync.json, so it can tell its own entries from the owner's.

  mcp_sync.py sync PROVIDER...     register (agentctl passes the main + chat_fallback providers)
  mcp_sync.py status PROVIDER...   "name: claude personal, codex personal" lines

Stdlib only.
"""

import json
import os
import pathlib
import sys
import tempfile
import types
from functools import partial

sys.dont_write_bytecode = True  # no __pycache__ in the deployed bundle (root runs install)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import accounts  # noqa: E402  (same directory)
from browser_trace import TRACE_HEADER  # noqa: E402
import laptop_mcp_auth as laptop_auth  # noqa: E402
from mcp_host import mcp_registry as reg  # noqa: E402

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent


def log(msg):
    print(f"[mcp-sync] {msg}", file=sys.stderr, flush=True)


def state_path(home):
    return pathlib.Path(home) / ".local/state/remote-agent/mcp-sync.json"


def read_text(path):
    try:
        return pathlib.Path(path).read_text()
    except OSError:
        return None


def write_text(path, text, *, private=False):
    """Atomic write to path's real file (a alt account's settings may be a symlink to the
    personal one: write through it, never replace the link), keeping the file's mode."""
    real = pathlib.Path(os.path.realpath(path))
    real.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=real.parent, delete=False) as tmp:
        try:
            tmp.write(text)
            tmp.flush()
            if not private and real.exists():
                os.fchmod(tmp.fileno(), real.stat().st_mode & 0o7777)
            os.replace(tmp.name, real)
        finally:
            pathlib.Path(tmp.name).unlink(missing_ok=True)


def share(ctx, name):
    """For a alt account without its own NAME: link the main account's NAME into it first
    (what lib/common.sh share_into does at `login --account alt`), so a setting written here
    stays shared instead of becoming a separate file that share_into then warns about."""
    if ctx.account == accounts.DEFAULT:
        return
    dst, src = ctx.account_dir / name, ctx.personal_dir / name
    if not dst.exists() and not dst.is_symlink() and src.is_file():
        dst.symlink_to(src)
        log(f"linked {dst} -> {src}")


def load_provider(name, root=RA_ROOT):
    """providers/<name>/mcp.py as a module, or None. exec'd from source (no __pycache__ in the bundle)."""
    path = pathlib.Path(root) / "providers" / name / "mcp.py"
    if not path.is_file():
        return None
    mod = types.ModuleType(f"ra_mcp_{name}")
    mod.__file__ = str(path)
    exec(compile(path.read_text(), str(path), "exec"), mod.__dict__)  # noqa: S102 (our own code)
    return mod


def contexts(provider, home=None, root=RA_ROOT):
    """(account, ctx) for each account of the provider whose config dir exists."""
    home = pathlib.Path.home() if home is None else pathlib.Path(home)
    personal = accounts.config_dir(provider, accounts.DEFAULT, home, root)
    for account in accounts.accounts_of(provider, root):
        d = accounts.config_dir(provider, account, home, root)
        if d is None or not d.is_dir() or (account != accounts.DEFAULT and d.is_symlink()):
            continue
        ctx = types.SimpleNamespace(account=account, account_dir=d, personal_dir=personal, home=home,
                                    log=log, write_text=write_text, read_text=read_text)
        yield account, ctx


def groups(mod, provider, home=None, root=RA_ROOT):
    """The provider's accounts as [[(account, ctx), ...]]: one group per config file. With
    mod.config_file(ctx) (codex), accounts whose file is the same real file (a alt account links
    the personal one, lib/common.sh share_into) form one group and are synced once. mod.SHARED
    names are linked into a alt account that has none first, as share_into would."""
    out, by_file = [], {}
    for account, ctx in contexts(provider, home, root):
        for name in getattr(mod, "SHARED", ()):
            share(ctx, name)
        key = os.path.realpath(mod.config_file(ctx)) if hasattr(mod, "config_file") else None
        if key is not None and key in by_file:
            by_file[key].append((account, ctx))
            continue
        group = [(account, ctx)]
        out.append(group)
        if key is not None:
            by_file[key] = group
    return out


def desired(servers, provider, account):
    return [{"name": s["name"], "runtime": s["runtime"], "url": reg.url(s),
             "allow": s["tools"]["allow"], "deny": s["tools"]["deny"],
             "startup_timeout_sec": s.get("startup_timeout_sec"), "headers": s.get("headers", {}),
             "trace_header": TRACE_HEADER if s["runtime"] != "remote" and s.get("transport") == "http"
             and s["name"] in ("browser", "laptop-browser") else None}
            for s in servers if reg.wanted(s, provider, account)]


def sync(providers, home=None, root=RA_ROOT):
    """Register in every account of the given providers. Returns the number of failures."""
    home = pathlib.Path.home() if home is None else pathlib.Path(home)
    servers = reg.load(root)  # RegistryError: leave every config alone
    sp = state_path(home)
    try:
        all_state = json.loads(sp.read_text())
    except (OSError, ValueError):
        all_state = {}
    failures = 0
    for p in dict.fromkeys(providers):
        mod = load_provider(p, root)
        if mod is None:
            log(f"{p}: no providers/{p}/mcp.py; its agents get no MCP servers")
            continue
        for group in groups(mod, p, home, root):
            keys = [f"{p}/{a}" for a, _ in group]
            ctx = group[0][1]
            prev = {}
            for k in keys:
                for field, v in all_state.get(k, {}).items():
                    prev[field] = sorted(set(prev.get(field, [])) | set(v)) if isinstance(v, list) else v
            try:
                wanted = {}
                for a, _ in group:  # accounts sharing one config file get the union of their servers
                    wanted.update({s["name"]: s for s in desired(servers, p, a)})
                clients = [dict(s, headers=laptop_auth.client_headers(s)) for s in wanted.values()]
                if any("Authorization" in s["headers"] for s in clients):
                    ctx.write_text = partial(write_text, private=True)
                new = mod.sync(ctx, clients, prev if len(keys) > 1 else all_state.get(keys[0], {}))
                for k in keys:
                    all_state[k] = new
            except Exception as e:  # noqa: BLE001 (one broken account mustn't stop the others)
                failures += 1
                log(f"warning: {'+'.join(keys)}: {type(e).__name__}: {e}; left as it was")
    sp.parent.mkdir(parents=True, exist_ok=True)
    write_text(sp, json.dumps(all_state, indent=2, sort_keys=True) + "\n", private=True)
    return failures


def registrations(providers, home=None, root=RA_ROOT):
    """{server name: ["claude personal", ...]} for every registry server."""
    out = {s["name"]: [] for s in reg.load(root)}
    for p in dict.fromkeys(providers):
        mod = load_provider(p, root)
        if mod is None:
            continue
        for account, ctx in contexts(p, home, root):
            try:
                names = mod.registered(ctx)
            except Exception:  # noqa: BLE001
                continue
            for n in names:
                if n in out:
                    out[n].append(f"{p} {account}")
    return out


def main(argv):
    if len(argv) >= 2 and argv[0] in ("sync", "status"):
        try:
            if argv[0] == "sync":
                return 1 if sync(argv[1:]) else 0
            for name, where in registrations(argv[1:]).items():
                print(f"{name}: registered in {', '.join(where) if where else 'no account'}")
            return 0
        except reg.RegistryError as e:
            log(f"error: registry invalid, no config changed: {e}")
            return 1
    print("usage: mcp_sync.py sync|status PROVIDER...", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
