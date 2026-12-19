#!/usr/bin/env python3
"""Accounts: one login per (provider, account), and which one each caller uses.

The account names come from the install's config (agent_settings.accounts, an ordered comma-separated
list; ra_common/account_list.py). The first is the default account; unset, the install has one account
named `main`. Isolation is by each CLI's config-dir env var, declared in its provider.sh (plain lines,
the only place that knows the CLI's directory):

    ACCOUNT_ENV=CLAUDE_CONFIG_DIR       # env var that moves the CLI's whole config dir
    ACCOUNT_DIR=.claude                 # its default dir under $HOME (= the default account)
    ACCOUNT_CREDENTIALS=.credentials.json   # login file inside it (tg-send refuses it)
    ACCOUNT_BINDINGS=multi              # the provider allows a distinct login per configured account

Gateway providers use ACCOUNT_BINDINGS=single. Their dedicated directory is for the CLI, and the
default account is only the adapter sentinel.

default:  the default dir, and the env var is REMOVED (not set to the default: CLAUDE_CONFIG_DIR
          also moves ~/.claude.json, so setting it to ~/.claude would lose the default state);
other N:  ~/<ACCOUNT_DIR>-N (mode 700), env var set to it.

Every caller gets its environment from env() (Python) or `accounts.py env` (shell: agentctl):
RA_ACCOUNT, RA_ACCOUNT_DIR (provider.sh reads it through common.sh account_dir), RA_DEFAULT_ACCOUNT_DIR
(where another account's dir links its shared, non-secret setup from) and the CLI's own variable.

Chat profiles select the login for each conversation. Background routing resolves its own profile.
Remote Control (agentctl serve) uses
agent_settings.remote_control_account (default: the default account).

Stdlib only; never reads or prints credentials (logged_in() asks provider_status).
"""

import json
import os
import pathlib
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import host_config  # noqa: E402  (same directory)

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
_ROOTLIB = str(RA_ROOT / "rootlib")
if _ROOTLIB not in sys.path:
    sys.path.append(_ROOTLIB)
from ra_common import account_list, agent_profiles, destinations  # noqa: E402

names = account_list.names  # () -> the configured account names, default first
default = account_list.default  # () -> the default account
SPEC_RE = re.compile(r"^(ACCOUNT_ENV|ACCOUNT_DIR|ACCOUNT_CREDENTIALS)=([A-Za-z0-9_.-]+)\s*$", re.M)


def provider_text(provider, root=RA_ROOT):
    """Read provider.sh for metadata without sourcing it."""
    if not re.fullmatch(r"[a-z0-9_-]+", provider or ""):
        return ""
    path = root / "providers" / provider / "provider.sh"

    def read():
        try:
            return path.read_text(errors="replace")
        except OSError:
            return ""

    return host_config.turn_value(("provider_metadata", path), read)


def load_provider_module(provider, name, root=RA_ROOT):
    """Read a bundled Python adapter without writing bytecode next to deployed code."""
    path = pathlib.Path(root) / "providers" / provider / f"{name}.py"
    if not path.is_file():
        return None
    module = types.ModuleType(f"ra_{name}_{provider}")
    module.__file__ = str(path)
    exec(compile(path.read_text(), str(path), "exec"), module.__dict__)  # noqa: S102 (our own code)
    return module


def spec(provider, root=RA_ROOT):
    """{"env", "dir", "credentials"} from providers/<name>/provider.sh, or None (no accounts)."""
    found = dict(SPEC_RE.findall(provider_text(provider, root)))
    if not found.get("ACCOUNT_ENV") or not found.get("ACCOUNT_DIR"):
        return None
    return {"env": found["ACCOUNT_ENV"], "dir": found["ACCOUNT_DIR"],
            "credentials": found.get("ACCOUNT_CREDENTIALS")}


def check(account):
    if account not in names():
        raise ValueError(f"unknown account '{account}' (use {' or '.join(names())})")
    return account


def binding_kind(provider, root=RA_ROOT):
    """A config directory can exist independently of selectable logins."""
    return destinations.binding_kind(provider_text(provider, root))


def single_binding(provider, root=RA_ROOT):
    return binding_kind(provider, root) == "single"


def saved_gateway_session(provider, account, session, root=RA_ROOT):
    """Before single bindings, gateway sessions of another account lived in that account's directory."""
    return bool(session) and account in names() and account != default() and single_binding(provider, root)


def accounts_of(provider, root=RA_ROOT):
    """Adapter bindings supported by this provider."""
    return names() if binding_kind(provider, root) == "multi" and spec(provider, root) else (default(),)


def config_dir(provider, account, home=None, root=RA_ROOT):
    """The account's config dir (pathlib.Path), or None for a provider without accounts."""
    s = spec(provider, root)
    if not s:
        return None
    home = pathlib.Path.home() if home is None else pathlib.Path(home)
    return home / (s["dir"] if check(account) == default() else f"{s['dir']}-{account}")


def env(provider, account, base=None, home=None, root=RA_ROOT):
    """A copy of base (default os.environ) set up for (provider, account)."""
    check(account)
    if account not in accounts_of(provider, root):
        if single_binding(provider, root):
            raise ValueError(f"{provider} has no selectable account")
        raise ValueError(f"{provider} has only the default account")
    return _binding_env(provider, account, base, home, root)


def _binding_env(provider, account, base, home, root):
    out = dict(os.environ if base is None else base)
    out["RA_ACCOUNT"] = account
    s = spec(provider, root)
    if not s:
        if account != default():
            raise ValueError(f"{provider} has only the default account")
        out.pop("RA_ACCOUNT_DIR", None)
        out.pop("RA_DEFAULT_ACCOUNT_DIR", None)
        return out
    d = config_dir(provider, account, home, root)
    out["RA_ACCOUNT_DIR"] = str(d)
    out["RA_DEFAULT_ACCOUNT_DIR"] = str(config_dir(provider, default(), home, root))
    if account == default():
        out.pop(s["env"], None)  # never inherit another account's dir from the caller (e.g. its session)
    else:
        out[s["env"]] = str(d)
    return out


def shell_env(provider, account, home=None, root=RA_ROOT):
    """env() as shell lines for `eval` (only the variables env() manages)."""
    s = spec(provider, root)
    managed = ["RA_ACCOUNT", "RA_ACCOUNT_DIR", "RA_DEFAULT_ACCOUNT_DIR"] + ([s["env"]] if s else [])
    e = env(provider, account, base={}, home=home, root=root)
    return "\n".join(f"export {n}={shlex.quote(e[n])}" if n in e else f"unset {n}" for n in managed)


def secret_paths(home=None, root=RA_ROOT):
    """Paths nothing may send, upload or copy (tg-send refuses them): every provider's default-account
    login file and the whole dir of each other configured account (its login, plus state naming it)."""
    out = []
    for p in sorted((root / "providers").glob("*/provider.sh")):
        s = spec(p.parent.name, root)
        if not s:
            continue
        if s.get("credentials"):
            out.append(config_dir(p.parent.name, default(), home, root) / s["credentials"])
        out.extend(config_dir(p.parent.name, a, home, root) for a in names()[1:])
    return out


# --- Selection -----------------------------------------------------------------

def pick(provider, wanted=None, root=RA_ROOT):
    """wanted if the provider has that account, else the default. For defaults that come from
    elsewhere (the chat's account, RA_ACCOUNT): a codex chat on a second account hands that account
    to a provider that may have only the default one."""
    return wanted if wanted in accounts_of(provider, root) else default()


def from_env(provider, environ=None, root=RA_ROOT):
    """The account of the chat turn this runs in (RA_ACCOUNT), for the provider; else the default."""
    return pick(provider, (os.environ if environ is None else environ).get("RA_ACCOUNT"), root)


def service_account(cfg=None):
    """Remote Control's account: agent_settings.remote_control_account, else the default account."""
    a = str(host_config.settings(cfg).get("remote_control_account") or default()).strip()
    return a if a in names() else default()


def label(provider, account):
    if single_binding(provider) and account in (None, default()):
        return provider
    return f"{provider} ({account or default()})"


def login_hint(provider, account):
    return (f"Log in once from an SSM shell (make shell): sudo agentctl login {provider}"
            + ("" if account == default() else f" --account {account}"))


# --- Login state -----------------------------------------------------------------

def provider_script(provider, call, root=RA_ROOT, strict=False, cd_home=True, optional=False):
    """The `bash -c` script that runs `call` with lib/common.sh and providers/<provider>/provider.sh
    loaded: the one way the Python side calls a provider function (provider_chat, provider_status,
    provider_features, provider_last_activity; agentctl has its own). strict: `set -euo pipefail`
    first. cd_home: `cd ~` before the call. optional: `call` is the name of a function provider.sh
    may leave out (then the script just exits non-zero)."""
    if optional:
        call = f"declare -F {call} >/dev/null && {call}"
    return (("set -euo pipefail; " if strict else "")
            + f". '{root}/lib/common.sh'; . '{root}/providers/{provider}/provider.sh'; "
            + ("cd ~; " if cd_home else "") + call)


def sandbox_settings():
    return host_config.settings(host_config.load(os.environ.get("RA_CONFIG")))


def read_only(readonly=False):
    return readonly or os.environ.get("RA_READONLY") == "1"


def codex_sandbox(provider, sandbox=None, *, readonly=False):
    readonly = read_only(readonly)
    settings = sandbox_settings() if provider in agent_profiles.CODEX_AGENTS and not (sandbox or readonly) else {}
    return agent_profiles.effective_sandbox(provider, sandbox, settings, readonly=readonly)


def with_launch_settings(environ):
    """Pass the host settings already used by this turn to provider shell functions."""
    environ["RA_LAUNCH_SETTINGS"] = json.dumps(host_config.settings(host_config.load(environ.get("RA_CONFIG"))))
    return environ


def start_chat(provider, account, session, extra_env, root=RA_ROOT, *, legacy_gateway_resume=False, **popen_kw):
    """provider_chat [session] for (provider, account) in its own process group (so the caller can
    kill all of it), stdin/stdout/stderr piped as text -> the Popen. extra_env goes on top of
    env() (a None value unsets that variable). Raises ValueError (the provider lacks the account) or OSError (couldn't start).
    Shared by the chat bridge's turns and dev jobs. A jobfail or followup turn (RA_TASK_KIND) is recorded by root
    before the caller writes the prompt (lib/tracing/turn_record.py); OSError when a read-only one couldn't be.
    The bridge may opt in to a saved gateway session's account directory when it has a session ID to resume."""
    if legacy_gateway_resume and saved_gateway_session(provider, account, session, root):
        d = config_dir(provider, account, root=root)
        if d is None or not d.is_dir():
            raise ValueError("the saved gateway session's account directory is missing")
        e = _binding_env(provider, account, None, None, root)
    else:
        e = env(provider, account, root=root)
    for k, v in extra_env.items():
        if v is None:
            e.pop(k, None)
        else:
            e[k] = v
    switches = host_config.instance_policy()
    e["RA_SHARED_MEMORY_ENABLED"] = "1" if switches.memory(switches.load())["enabled"] else "0"
    from tracing import turn_record  # lazily (it imports ra_common from host/rootlib)
    call = 'provider_chat "$1"'
    if e.get("RA_TASK_KIND") in turn_record.SUB_KINDS:
        # A missing adapter function must never fall back to ordinary chat permissions.
        e["RA_READONLY"] = "1"
        e.pop("RA_TASK_ID", None)  # Only the bridge's separate review request gets the grant.
        call = 'declare -F provider_chat_no_tools >/dev/null && provider_chat_no_tools "$1"'
    p = subprocess.Popen(["bash", "-c", provider_script(provider, call, root, strict=True),
                          "_", session or ""], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, env=with_launch_settings(e), start_new_session=True, **popen_kw)
    problem = turn_record.started(p, e.get("RA_TASK_KIND"), env=e)
    if problem:
        raise OSError(problem)
    return p


def logged_in(provider, account, root=RA_ROOT, timeout=30, *, model=None, require_ready=False):
    """Check provider_status. Ordered dev routing also asks gateway providers to verify alias readiness."""
    d = config_dir(provider, account, root=root)
    if account != default() and (d is None or not d.is_dir()):
        return False
    try:
        environ = env(provider, account, root=root)
        environ.pop("RA_MODEL", None)
        environ.pop("RA_REQUIRE_READY", None)
        if model:
            environ["RA_MODEL"] = model
        if require_ready:
            environ["RA_REQUIRE_READY"] = "1"
        return subprocess.run(["bash", "-c", provider_script(provider, "provider_status", root)], capture_output=True, timeout=timeout,
                              env=with_launch_settings(environ)).returncode == 0
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False


def require_logged_in(provider, account, root=RA_ROOT):
    """Raises ValueError with how to log in when (provider, account) can't be used."""
    check(account)
    if account not in accounts_of(provider, root):
        raise ValueError(f"{provider} has only the default account.")
    if not logged_in(provider, account, root):
        raise ValueError(f"{label(provider, account)} isn't logged in. {login_hint(provider, account)}")


@host_config.turn_settings()
def probe_model(provider, account, model, root=RA_ROOT):
    """Check a proposed model with its login. -> 0, 3 (model refused), 4 (skipped: managed login) or 1."""
    from ra_common.agent_profiles import MODEL, NATIVE_MODEL_AGENTS
    from tracing import tracing

    if provider not in NATIVE_MODEL_AGENTS or account not in names() or not MODEL.fullmatch(model):
        return 1
    started = time.monotonic()
    code, reason = 1, "start_failed"
    try:
        if account != default():
            directory = config_dir(provider, account, root=root)
            if directory is None or not directory.is_dir():
                return 1
        with tempfile.TemporaryDirectory(prefix="ra-model-") as cwd:
            cmd = provider_script(provider, 'provider_probe_model "$1"', root, cd_home=False)
            with subprocess.Popen(["bash", "-c", cmd, "_", model], env=with_launch_settings(env(provider, account, root=root)),
                                  cwd=cwd, start_new_session=True, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as p:
                try:
                    code = p.wait(timeout=20)
                    reason = {0: None, 3: "model_refused", 4: "probe_skipped_managed"}.get(code, "provider_error")
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(p.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    reason = "timeout"
    except (OSError, ValueError):
        pass
    finally:
        tracing.write_turn(tracing.current_trace_id() or tracing.new_trace_id(), "profile_probe", provider,
                           "ok" if code == 0 else "error", account=account, requested_model=model, reason=reason,
                           wall_ms=int((time.monotonic() - started) * 1000))
    return code if code in (0, 3, 4) else 1


def main(argv):
    """accounts.py env PROVIDER ACCOUNT | names | service | dir PROVIDER ACCOUNT | probe PROVIDER ACCOUNT MODEL"""
    try:
        if len(argv) == 1 and argv[0] == "names":
            print("\n".join(names()))
        elif len(argv) == 3 and argv[0] == "env":
            print(shell_env(argv[1], argv[2]))
        elif len(argv) == 1 and argv[0] == "service":
            print(service_account())
        elif len(argv) == 3 and argv[0] == "dir":
            provider, account = argv[1], check(argv[2])
            print(config_dir(provider, account) if account in accounts_of(provider) and spec(provider) else "")
        elif len(argv) == 4 and argv[0] == "probe":
            return probe_model(*argv[1:])
        else:
            print(main.__doc__, file=sys.stderr)
            return 2
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
