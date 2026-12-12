#!/usr/bin/env python3
"""The model gateway: LiteLLM proxy on 127.0.0.1 in front of the model backends. docs/architecture/model-gateway.md.

  model_gateway.py install              root, from `agentctl install`: with agent_settings.model_gateway = "on",
                                        the pinned LiteLLM venv, config, secrets env, client file and the two
                                        units (ra-gateway, ra-gateway-egress), restarted when something changed;
                                        "off" (the default): both units stopped and disabled, the venv deleted
  model_gateway.py status               unit states, health probe, aliases (secrets: names only, as root)
  model_gateway.py brief                one line for `agentctl status` and Telegram /host
  model_gateway.py transfer-key         root: this host's Diffie-Hellman public value (make gateway-secret)
  model_gateway.py secret NAME PEER BLOB  root: store one sealed provider key (make gateway-secret)
  model_gateway.py client-env           the harness side (PR 5): RA_GATEWAY_BASE_URL / RA_GATEWAY_API_KEY lines

Three layers: harness (provider.sh) -> this gateway (aliases) -> backend (vLLM on the GPU box, OpenAI, ...). The
harness only ever gets the gateway's client key (CLIENT_FILE, root:agent 0640); the backends' real keys live
root-only in SECRETS and reach LiteLLM through systemd's EnvironmentFile (read by systemd as root).

Aliases: host/gateway/models.json; backends: BACKENDS below. Adding one is a models.json entry (plus a BACKENDS
entry for a new kind of backend), a `make gateway-secret` for its key and a deploy.

Stdlib only (runs with python3 -I as root). The LiteLLM side (auth + metadata-only trace events) is
gateway_hooks.py, loaded inside LiteLLM's own venv.
"""

import hashlib
import ipaddress
import json
import math
import os
import pathlib
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.dont_write_bytecode = True  # no __pycache__ in the deployed bundle (root runs install)
LIB = pathlib.Path(__file__).resolve().parent.parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))
import host_config  # noqa: E402
from gateway.gateway_pricing import DISCOUNT_SCHEDULES  # noqa: E402
from tracing import tracing  # noqa: E402

RA_ROOT = LIB.parent
MODELS = pathlib.Path("gateway/models.json")  # under RA_ROOT
REQUIREMENTS = pathlib.Path("gateway/requirements.txt")
HOME = pathlib.Path(os.environ.get("RA_GATEWAY_HOME", "/opt/ra-gateway"))  # builds: HOME/<hash>/venv
CONF_DIR = pathlib.Path("/etc/ra-gateway")  # root:ra-gateway 0750: config.yaml, aliases.json, egress.json
SECRETS = pathlib.Path("/srv/agent/secrets/model-gateway")  # root 0700: one file per key + gateway.env
CLIENT_FILE = pathlib.Path("/etc/remote-agent/model-gateway.json")  # root:agent 0640: what harnesses get
TRACE_DIR = tracing.BASE / "models"  # the gateway's events (root:ra-gateway 2775)
SYSTEMD = pathlib.Path("/etc/systemd/system")
UNIT = "ra-gateway.service"
EGRESS_UNIT = "ra-gateway-egress.service"
LIMITS_SOCKET = "ra-gateway-limits.socket"
LIMITS_SERVICE = "ra-gateway-limits@.service"
USER = "ra-gateway"  # runs LiteLLM
EGRESS_USER = "ra-gateway-egress"  # runs the egress proxy (in USER's group: reads egress.json, writes traces)
AGENT_GROUP = "agent"
DEFAULT_DAILY_USD = 2.0
PORT = 39200  # LiteLLM on 127.0.0.1 (MCP servers use 39100-39199)
EGRESS_PORT = 39201  # the egress proxy on 127.0.0.1
BASE_URL = f"http://127.0.0.1:{PORT}/v1"
UNSET_BASE = "http://127.0.0.1:9/v1"  # an alias that isn't set up: never reached (gateway_hooks refuses first)
TRANSFER = "transfer.json"
INSTALL_PENDING = ".install-pending"
UPDATE_LOCK = ".update.lock"
SEAL_DOMAIN = b"ra-gateway-secret/v1"
MASTER = "master_key"  # LiteLLM's admin key: generated, never leaves SECRETS (custom auth refuses it anyway)
CLIENT = "client_key"  # the harnesses' key: generated, published in CLIENT_FILE
GENERATED = (MASTER, CLIENT)
PIN = pathlib.Path("gateway/litellm.json")  # under RA_ROOT: the LiteLLM requirement + what the lock omits

# Kinds of backend. prefix: LiteLLM's provider prefix; hosts: what the egress proxy lets through for it;
# self_hosted: reached directly at the alias's base URL (a private VPC address, never through the proxy);
# params: fixed LiteLLM params on every call. deepseek: thinking is on server-side by default, but LiteLLM
# 1.112.1 only puts back the reasoning_content DeepSeek requires on earlier assistant turns ("must be passed
# back to the API") when the request enables thinking itself (DeepSeekChatConfig._thinking_mode_active).
# LiteLLM's default api_base for deepseek/ is https://api.deepseek.com/beta (in hosts).
BACKENDS = {
    "openai": {"prefix": "openai", "hosts": ["api.openai.com"]},
    "anthropic": {"prefix": "anthropic", "hosts": ["api.anthropic.com"]},
    "deepseek": {"prefix": "deepseek", "hosts": ["api.deepseek.com"], "params": {"thinking": {"type": "enabled"}}},
    "vllm": {"prefix": "hosted_vllm", "hosts": [], "self_hosted": True},
}
ALIAS_RE = re.compile(r"[a-z][a-z0-9-]{0,39}")
SECRET_RE = re.compile(r"[a-z][a-z0-9_]{2,39}")
SETTING_RE = re.compile(r"[a-z][a-z0-9_]{2,63}")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
VALUE_RE = re.compile(r"[A-Za-z0-9._~+/=:-]{8,1024}")  # a key as systemd's EnvironmentFile takes it unquoted


class GatewayError(Exception):
    pass


def log(msg):
    print(f"[gateway] {msg}", file=sys.stderr, flush=True)


def deploy_note(what, unit_name):
    """One line of agentctl install's restart summary on stdout (agentctl deploy_note)."""
    print(f"RA_DEPLOY {what} {unit_name}", flush=True)


# --- settings and aliases (pure; tests/test_model_gateway.py) -------------------------------------

def enabled(settings):
    return str(settings.get("model_gateway", "")).strip().lower() in ("on", "true", "1", "yes")


def env_name(secret):
    return secret.upper()


def valid_rate(value):
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def load_models(root=RA_ROOT):
    """host/gateway/models.json's aliases, checked: {alias: spec}. GatewayError when it's broken."""
    try:
        raw = json.loads((root / MODELS).read_text())
    except (OSError, ValueError) as e:
        raise GatewayError(f"{MODELS}: {e}") from None
    aliases = raw.get("aliases") if isinstance(raw, dict) else None
    if not isinstance(aliases, dict) or not aliases:
        raise GatewayError(f"{MODELS}: no aliases")
    out = {}
    for alias, spec in aliases.items():
        where = f"{MODELS} {alias!r}"
        if not ALIAS_RE.fullmatch(alias) or not isinstance(spec, dict):
            raise GatewayError(f"{where}: bad alias name or entry")
        backend = BACKENDS.get(spec.get("backend"))
        if backend is None:
            raise GatewayError(f"{where}: backend must be one of {', '.join(BACKENDS)}")
        if not isinstance(spec.get("model"), str) or not MODEL_RE.fullmatch(spec["model"]):
            raise GatewayError(f"{where}: bad model id")
        if not isinstance(spec.get("key"), str) or not SECRET_RE.fullmatch(spec["key"]) or spec["key"] in GENERATED:
            raise GatewayError(f"{where}: bad key name")
        for k in ("model_setting", "base_url_setting"):
            if k in spec and (not isinstance(spec[k], str) or not SETTING_RE.fullmatch(spec[k])):
                raise GatewayError(f"{where}: bad {k}")
        if bool(backend.get("self_hosted")) != ("base_url_setting" in spec):
            raise GatewayError(f"{where}: base_url_setting is for self-hosted backends only, and they need it")
        cost = spec.get("cost_per_mtok", [0, 0])
        if not isinstance(cost, list) or len(cost) != 2 or not all(map(valid_rate, cost)):
            raise GatewayError(f"{where}: cost_per_mtok must contain two finite, non-negative rates [input, output]")
        if "cost_per_mtok_cache_hit" in spec and not valid_rate(spec["cost_per_mtok_cache_hit"]):
            raise GatewayError(f"{where}: cost_per_mtok_cache_hit must be a finite, non-negative rate")
        if "discount_schedule" in spec:
            schedule = spec["discount_schedule"]
            if not isinstance(schedule, str) or schedule not in DISCOUNT_SCHEDULES:
                raise GatewayError(f"{where}: discount_schedule must be one of {', '.join(DISCOUNT_SCHEDULES)}")
        window = spec.get("context_window")
        if window is not None and (not isinstance(window, int) or isinstance(window, bool) or window < 1024):
            raise GatewayError(f"{where}: context_window must be a whole number of tokens (>= 1024)")
        if not isinstance(spec.get("vision", True), bool):
            raise GatewayError(f"{where}: vision must be true or false")
        out[alias] = dict(spec, cost_per_mtok=[float(c) for c in cost])
    return out


def secret_names(models):
    """The provider keys the aliases need (what `make gateway-secret NAME=` accepts)."""
    return sorted({spec["key"] for spec in models.values()})


def private_base_url(value):
    """(url, ip) for a self-hosted backend's base URL: http(s), an IP literal in a private range (the GPU box's
    VPC address; it's what the gateway unit's IPAddressAllow= lets through), no credentials or query.
    ValueError with the reason otherwise."""
    u = urllib.parse.urlsplit(value)
    if u.scheme not in ("http", "https") or u.username or u.password or u.query or u.fragment:
        raise ValueError("must be http(s)://<private IP>:<port>/v1, without credentials or a query")
    try:
        ip = ipaddress.ip_address(u.hostname or "")
    except ValueError:
        raise ValueError("the host must be an IP address (the GPU box's private address)") from None
    if not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
        raise ValueError("the host must be a private VPC address")
    try:
        u.port
    except ValueError:
        raise ValueError("bad port") from None
    return value.rstrip("/"), str(ip)


def resolve(models, settings, have):
    """Each alias as LiteLLM and the hooks need it: {alias: {"backend", "model", "api_base", "ip", "key", "pricing",
    "error"}}. have: the secret names that are set. error: why the alias can't be used yet (None = ready);
    such an alias stays listed but gateway_hooks refuses its requests with that reason."""
    out = {}
    for alias, spec in models.items():
        model = spec["model"]
        override = str(settings.get(spec.get("model_setting") or "", "")).strip()
        error = None
        if override:
            if MODEL_RE.fullmatch(override):
                model = override
            else:
                error = f"agent_settings.{spec['model_setting']} isn't a valid model id"
        api_base, ip = None, None
        if spec.get("base_url_setting"):
            raw = str(settings.get(spec["base_url_setting"], "")).strip()
            if not raw:
                error = error or (f"agent_settings.{spec['base_url_setting']} isn't set "
                                  "(the self-hosted model's address)")
            else:
                try:
                    api_base, ip = private_base_url(raw)
                except ValueError as e:
                    error = error or f"agent_settings.{spec['base_url_setting']} {e}"
        if spec["key"] not in have:
            error = error or f"its key isn't set (make gateway-secret NAME={spec['key']})"
        limit = daily_budget(spec["backend"], alias, settings)
        if limit is not None and not any(spec["cost_per_mtok"]):
            error = error or "hosted token rates aren't configured"
        # ip: the base URL's address alone, even while the alias waits for its key: the gateway unit's drop-in
        # (NO_PROXY, IPAddressAllow=) must already let the box through when the key arrives later.
        pricing = {k: spec[k] for k in ("cost_per_mtok", "cost_per_mtok_cache_hit", "discount_schedule") if k in spec}
        out[alias] = {"backend": spec["backend"], "model": model, "api_base": None if error else api_base,
                      "ip": ip, "key": spec["key"], "pricing": pricing, "error": error,
                      "context_window": spec.get("context_window"),
                      "vision": spec.get("vision", True),
                      "daily_budget_usd": limit}
    return out


def daily_budget(backend, alias, settings):
    if BACKENDS[backend].get("self_hosted"):
        return None
    try:
        value = float(settings.get(f"model_gateway_daily_usd_{alias}", DEFAULT_DAILY_USD))
    except (TypeError, ValueError):
        return DEFAULT_DAILY_USD
    return value if 0 <= value < math.inf else DEFAULT_DAILY_USD


def litellm_config(resolved):
    """LiteLLM's config.yaml (JSON is YAML). No secrets: keys are os.environ/ references (gateway.env)."""
    model_list = []
    for alias, a in resolved.items():
        b = BACKENDS[a["backend"]]
        params = {"model": f"{b['prefix']}/{a['model']}", "api_key": f"os.environ/{env_name(a['key'])}"}
        if a["error"]:
            params = {"model": f"{b['prefix']}/{a['model']}", "api_key": "unset", "api_base": UNSET_BASE}
        else:
            if b.get("self_hosted"):
                params["api_base"] = a["api_base"]
            params.update(b.get("params") or {})
        model_list.append({"model_name": alias, "litellm_params": params, "model_info": {"id": alias}})
    return {
        "model_list": model_list,
        "litellm_settings": {
            "callbacks": ["gateway_hooks.logger"],
            # Client logging options must not bypass budget settlement or model-call traces.
            "global_disable_no_log_param": True,
            # Never keep prompt or completion text in LiteLLM's own logging paths or error messages.
            "turn_off_message_logging": True,
            "redact_messages_in_exceptions": True,
            "redact_user_api_key_info": True,
            "num_retries": 0,
            "request_timeout": 600,
        },
        "general_settings": {
            "master_key": "os.environ/LITELLM_MASTER_KEY",
            "custom_auth": "gateway_hooks.auth",
            "disable_spend_logs": True,
            "disable_error_logs": True,
            "store_prompts_in_spend_logs": False,
            "store_model_in_db": False,
        },
        # One deployment per alias: a failure must not put the alias in "cooldown" (429s for the next calls).
        "router_settings": {"num_retries": 0, "disable_cooldowns": True},
    }


def hooks_config(resolved):
    """CONF_DIR/aliases.json, read by gateway_hooks.py: what each alias costs and why it can't be used."""
    return {"runtime_limits": True, "aliases": {alias: {"backend": a["backend"], **a["pricing"], "error": a["error"],
                                "daily_budget_usd": a["daily_budget_usd"]}
                        for alias, a in resolved.items()}}


def egress_hosts(resolved):
    """The hostnames the egress proxy lets through: those of the backends of usable aliases."""
    return sorted({h for a in resolved.values() if not a["error"] for h in BACKENDS[a["backend"]]["hosts"]})


def direct_ips(resolved):
    """Self-hosted backends' addresses: the gateway unit reaches these directly (IPAddressAllow=, NO_PROXY)."""
    return sorted({a["ip"] for a in resolved.values() if a["ip"]})


def env_file(values):
    """gateway.env (root 0600, systemd's EnvironmentFile): KEY=value lines. values: {secret name: value}."""
    lines = ["# Written by host/lib/gateway/model_gateway.py; changes are overwritten."]
    for name in sorted(values):
        if not VALUE_RE.fullmatch(values[name]):
            raise GatewayError(f"secret {name} has characters systemd can't take unquoted")
        lines.append(f"{'LITELLM_MASTER_KEY' if name == MASTER else 'RA_GATEWAY_CLIENT_KEY' if name == CLIENT else env_name(name)}"
                     f"={values[name]}")
    return "\n".join(lines) + "\n"


def client_doc(resolved, key):
    """CLIENT_FILE: everything a harness needs (and may have). self_hosted: the aliases served by the GPU box
    (a self-hosted backend), so a harness knows when to wake it first (providers/local/provider.sh).
    context_windows: {alias: tokens} for the aliases models.json gives a context_window (the harness's
    compaction threshold comes from it). text_only: the aliases whose model can't read images ("vision": false;
    the harness doesn't advertise images for them)."""
    return {"v": 1, "base_url": BASE_URL, "api_key": key,
            "aliases": {alias: a["error"] for alias, a in resolved.items()},
            "self_hosted": sorted(alias for alias, a in resolved.items()
                                  if BACKENDS.get(a["backend"], {}).get("self_hosted")),
            "context_windows": {alias: a["context_window"] for alias, a in resolved.items()
                                if a.get("context_window")},
            "text_only": sorted(alias for alias, a in resolved.items() if a.get("vision") is False),
            "trace_header": "x-ra-trace-id"}


# The code each unit runs from the bundle: a change restarts the unit (its drop-in carries the hash).
GATEWAY_CODE = ("lib/gateway/gateway_hooks.py", "lib/gateway/gateway_budget.py", "lib/gateway/gateway_pricing.py",
                "lib/tracing/tracing.py")
EGRESS_CODE = ("lib/gateway/egress.py", "lib/sandbox_net.py", "lib/tracing/tracing.py")


def code_hash(files, root=RA_ROOT):
    h = hashlib.sha256()
    for f in files:
        h.update(f.encode() + b"\0" + (root / f).read_bytes())
    return h.hexdigest()[:16]


def dropin_text(build, ips, root=RA_ROOT):
    lines = ["# Written by host/lib/gateway/model_gateway.py install; changes are overwritten.", "[Service]",
             f"Environment=RA_GATEWAY_BUILD={build.name} RA_GATEWAY_CODE={code_hash(GATEWAY_CODE, root)}",
             "ExecStart=",
             f"ExecStart={build}/venv/bin/litellm --config {CONF_DIR}/config.yaml --host 127.0.0.1 --port {PORT}"
             " --num_workers 1",
             "Environment=NO_PROXY=" + ",".join(["127.0.0.1", "localhost", *ips])]
    lines += [f"IPAddressAllow={ip}/{32 if ':' not in ip else 128}" for ip in ips]
    return "\n".join(lines) + "\n"


def write_dropin(build, resolved, root=RA_ROOT):
    """The gateway unit's drop-in (build, code hash, the GPU box's address in NO_PROXY/IPAddressAllow=).
    Returns True when it changed (then daemon-reload + restart)."""
    ensure_dir(SYSTEMD / f"{UNIT}.d", 0o755)
    return write_file(SYSTEMD / f"{UNIT}.d" / "50-gateway.conf", dropin_text(build, direct_ips(resolved), root), 0o644)


def unit_text(name, root=RA_ROOT):
    return (root / "systemd" / name).read_text().replace("@RA_ROOT@", str(root))


def build_hash(root=RA_ROOT):
    h = hashlib.sha256((root / REQUIREMENTS).read_bytes())
    h.update(os.path.realpath("/usr/bin/python3").encode())
    return h.hexdigest()[:16]


# --- root: files, secrets, units ----------------------------------------------------------------

def need_root(what):
    if os.geteuid() != 0:
        raise SystemExit(f"run as root (sudo agentctl gateway {what})")


def ids(user, group):
    import grp
    import pwd
    return pwd.getpwnam(user).pw_uid, grp.getgrnam(group).gr_gid


def write_file(path, text, mode, owner=("root", "root")):
    """Atomic write with mode and owner set before the rename. True when the content changed."""
    try:
        if path.read_text() == text and (path.stat().st_mode & 0o7777) == mode:
            return False
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, text.encode())
        if os.geteuid() == 0:
            os.fchown(fd, *ids(*owner))
        os.fchmod(fd, mode)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return True


def ensure_dir(path, mode, owner="root", group="root"):
    path.mkdir(parents=True, exist_ok=True)
    if os.geteuid() == 0:
        os.chown(path, *ids(owner, group))
    os.chmod(path, mode)


def read_secrets(base=None):
    """{name: value} of the files in the secrets dir (generated and owner-set)."""
    base = base or SECRETS
    out = {}
    try:
        for p in base.iterdir():
            if p.is_file() and not p.is_symlink() and SECRET_RE.fullmatch(p.name):
                value = p.read_text().strip()
                if value:
                    out[p.name] = value
    except OSError:
        pass
    return out


def write_secret(name, value, base=None):
    write_file((base or SECRETS) / name, value + "\n", 0o600)


def ensure_generated(base=None):
    base = base or SECRETS
    for name in GENERATED:
        if not (base / name).is_file():
            write_secret(name, secrets.token_urlsafe(32), base)
            log(f"generated the gateway's {name.replace('_', ' ')}")


def systemctl(*args):
    return subprocess.run(["systemctl", *args], capture_output=True, text=True)


def active(unit_name):
    return systemctl("is-active", "--quiet", unit_name).returncode == 0


def ensure_users():
    from mcp_host import mcp_runtime
    mcp_runtime.ensure_user(USER, "remote-agent model gateway (LiteLLM)")
    mcp_runtime.ensure_user(EGRESS_USER, "remote-agent model gateway egress proxy")
    subprocess.run(["usermod", "-a", "-G", USER, EGRESS_USER], check=True, capture_output=True)


def ensure_build(root=RA_ROOT, home=HOME):
    """The pinned LiteLLM venv at HOME/<hash>/venv, built as the ra-mcp build user (pip --require-hashes,
    wheels only, never as root), then sealed root-owned. Returns (dir, built now)."""
    from mcp_host import mcp_runtime
    d = home / build_hash(root)
    if mcp_runtime.complete(d):
        return d, False
    ensure_dir(home, 0o755)
    mcp_runtime.ensure_user()  # the build user
    log("installing LiteLLM (pinned, hash-checked; a few minutes)")
    mcp_runtime.fresh_build_dir(d)
    mcp_runtime.pip_install(d, root / REQUIREMENTS)
    mcp_runtime.seal(d)
    return d, True


def gc(keep, home=HOME):
    import shutil
    for d in home.glob("*") if home.is_dir() else []:
        if d != keep:
            shutil.rmtree(d, ignore_errors=True)


def write_runtime(settings, root=RA_ROOT):
    """Config, hooks' aliases, egress allowlist, env file and client file from the settings and secrets.
    Returns (resolved, changed: did anything the gateway reads change)."""
    models = load_models(root)
    ensure_dir(SECRETS, 0o700)
    ensure_generated()
    values = read_secrets()
    resolved = resolve(models, settings, set(values))
    ensure_dir(CONF_DIR, 0o750, "root", USER)
    group = ("root", USER)
    changed = False
    changed |= write_file(CONF_DIR / "config.yaml", json.dumps(litellm_config(resolved), indent=2) + "\n", 0o640, group)
    changed |= write_file(CONF_DIR / "aliases.json", json.dumps(hooks_config(resolved), indent=2) + "\n", 0o640, group)
    egress = {"port": EGRESS_PORT, "hosts": egress_hosts(resolved)}
    changed |= write_file(CONF_DIR / "egress.json", json.dumps(egress, indent=2) + "\n", 0o640, group)
    wanted = {k: v for k, v in values.items() if k in GENERATED or k in secret_names(models)}
    changed |= write_file(SECRETS / "gateway.env", env_file(wanted), 0o600)
    write_file(CLIENT_FILE, json.dumps(client_doc(resolved, values[CLIENT]), indent=2) + "\n", 0o640,
               ("root", AGENT_GROUP))
    return resolved, changed


def disable():
    """agent_settings.model_gateway off: units stopped and removed, venv deleted; secrets and traces kept."""
    import shutil
    removed = False
    for u in (UNIT, EGRESS_UNIT, LIMITS_SOCKET, LIMITS_SERVICE):
        if (SYSTEMD / u).exists():
            if u != LIMITS_SERVICE:
                systemctl("disable", "--now", u)
            (SYSTEMD / u).unlink(missing_ok=True)
            shutil.rmtree(SYSTEMD / f"{u}.d", ignore_errors=True)
            deploy_note("stopped", u)
            log(f"stopped and removed {u} (agent_settings.model_gateway is off)")
            removed = True
    if removed:
        systemctl("daemon-reload")
    CLIENT_FILE.unlink(missing_ok=True)
    if HOME.is_dir():
        shutil.rmtree(HOME, ignore_errors=True)


def cmd_install(root=RA_ROOT):
    need_root("install")
    try:
        with update_lock():
            return _install_locked(root)
    except (GatewayError, OSError, KeyError, subprocess.CalledProcessError) as e:
        log(f"error: model gateway install failed: {e}")
        return 1


def _install_locked(root):
    settings = host_config.settings()
    if not enabled(settings):
        disable()
        return 0
    pending = SECRETS / INSTALL_PENDING
    ensure_users()
    ensure_dir(TRACE_DIR, 0o2775, "root", USER)
    interrupted = pending.exists()
    # Record the attempt before any writes that can leave disk ahead of the running units.
    write_file(pending, "pending\n", 0o600)
    resolved, changed = write_runtime(settings, root)
    build, built = ensure_build(root)
    limits_changed = write_file(SYSTEMD / LIMITS_SOCKET, unit_text(LIMITS_SOCKET, root), 0o644)
    write_file(SYSTEMD / LIMITS_SERVICE, unit_text(LIMITS_SERVICE, root), 0o644)
    units_changed = write_file(SYSTEMD / UNIT, unit_text(UNIT, root), 0o644)
    egress_changed = write_file(SYSTEMD / EGRESS_UNIT, unit_text(EGRESS_UNIT, root), 0o644)
    units_changed |= write_dropin(build, resolved, root)
    ensure_dir(SYSTEMD / f"{EGRESS_UNIT}.d", 0o755)
    egress_changed |= write_file(SYSTEMD / f"{EGRESS_UNIT}.d" / "50-gateway.conf",
                                 "# Written by host/lib/gateway/model_gateway.py install.\n[Service]\n"
                                 f"Environment=RA_GATEWAY_CODE={code_hash(EGRESS_CODE, root)}\n", 0o644)
    if systemctl("daemon-reload").returncode:
        raise GatewayError("couldn't reload systemd")
    failed = False
    for u, restart in ((LIMITS_SOCKET, limits_changed), (EGRESS_UNIT, egress_changed or changed),
                       (UNIT, built or units_changed or changed)):
        systemctl("enable", u)
        was = active(u)
        if interrupted or restart or not was:
            r = systemctl("restart", u)
            log(f"{'re' if was else ''}started {u}" + (f": {r.stderr.strip()}" if r.returncode else ""))
            if r.returncode:
                failed = True
            else:
                deploy_note("restarted", u)
        else:
            deploy_note("unchanged", u)
    # Once both units have picked up their new umask, no old writer can create another 0644 daily file.
    try:
        tracing.repair_model_files(TRACE_DIR)
    except OSError as e:
        log(f"error: couldn't repair model trace permissions: {e}")
        failed = True
    gc(build)
    for alias, a in resolved.items():
        if a["error"]:
            log(f"alias {alias} not usable yet: {a['error']}")
    if not failed:
        pending.unlink()
    return 1 if failed else 0


# --- secrets from the laptop (make gateway-secret) ---------------------------------------------

def rootlib():
    """ra_common (sealed, activity, trace) from this bundle: root runs this file from the root-owned bundle."""
    p = str(RA_ROOT / "rootlib")
    if p not in sys.path:
        sys.path.insert(0, p)


def update_lock():
    """Serialize deploy and key upload through activation and pending-marker cleanup."""
    rootlib()
    from ra_common.approval import Lock
    ensure_dir(SECRETS, 0o700)
    return Lock(SECRETS / UPDATE_LOCK)


def transfer_private(base=None):
    base = base or SECRETS
    rootlib()
    from ra_common import sealed
    p = base / TRANSFER
    if not p.is_file():
        ensure_dir(base, 0o700)
        x, pub = sealed.keypair()
        write_file(p, json.dumps({"private": format(x, "x"), "public": pub}), 0o600)
    k = json.loads(p.read_text())
    return int(k["private"], 16), k["public"]


def cmd_transfer_key():
    need_root("transfer-key")
    print(transfer_private()[1])
    return 0


def store_secret(name, peer, blob, root=None, base=None):
    """Open the sealed value, check it, store it root-only. Returns the stored name; GatewayError/Refused."""
    rootlib()
    from ra_common import sealed
    root, base = root or RA_ROOT, base or SECRETS
    names = secret_names(load_models(root))
    if name not in names:
        raise GatewayError(f"NAME must be one of: {', '.join(names)}")
    private, _ = transfer_private(base)
    key = sealed.shared(private, peer, SEAL_DOMAIN)
    value = sealed.open_sealed(key, SEAL_DOMAIN, name, blob).decode("utf-8", "replace").strip()
    if not VALUE_RE.fullmatch(value):
        raise GatewayError("that doesn't look like an API key (8-1024 characters, no spaces or quotes)")
    write_secret(name, value, base)
    (base / TRANSFER).unlink(missing_ok=True)  # one key per upload
    return name


def refresh(settings, root=None, home=None):
    """After a new key: the runtime files and, when install already built the gateway, its drop-in (the key can
    make an alias usable whose address the last install didn't know yet). Reload systemd even on retry."""
    from mcp_host import mcp_runtime
    root, home = root or RA_ROOT, home or HOME
    resolved, _ = write_runtime(settings, root)
    build = home / build_hash(root)
    if (SYSTEMD / UNIT).exists() and mcp_runtime.complete(build):
        write_dropin(build, resolved, root)
        if systemctl("daemon-reload").returncode:
            raise GatewayError("couldn't reload systemd")
    return resolved


def _activate_uploaded_secret(settings):
    pending = SECRETS / INSTALL_PENDING
    interrupted = pending.exists()
    write_file(pending, "pending\n", 0o600)
    refresh(settings)
    # The proxy reads the allowlist only at startup. Restart even if the file already matches,
    # so retrying a key upload also retries activation of a previously written allowlist.
    for unit in (EGRESS_UNIT, UNIT):
        if systemctl("restart", unit).returncode:
            raise GatewayError(f"couldn't restart {unit}")
        print(f"restarted {unit}")
    if not interrupted:
        pending.unlink()


def cmd_secret(name, peer, blob):
    need_root("secret")
    rootlib()
    from ra_common import Refused, activity, trace
    code, err = 0, None
    trace.trace("gateway.secret", name=name if SECRET_RE.fullmatch(name or "") else None)
    try:
        with update_lock():
            try:
                store_secret(name, peer, blob)
            except (GatewayError, Refused) as e:
                code, err = 3, e
                print(f"error: {e}", file=sys.stderr)
                activity.record("gateway", "secret", "refused", actor="owner",
                                subject="model gateway key not stored",
                                details={"name": name if SECRET_RE.fullmatch(name or "") else None}, tool="agentctl")
            else:
                activity.record("gateway", "secret", "done", actor="owner",
                                subject=f"model gateway key {name} set", details={"name": name}, tool="agentctl")
                print(f"stored {name} (root-only, {SECRETS}/{name})")
                settings = host_config.settings()
                if enabled(settings):
                    try:
                        _activate_uploaded_secret(settings)
                    except (GatewayError, OSError, KeyError) as e:
                        code, err = 1, e
                        print(f"agentctl gateway secret: key stored but activation failed ({e})", file=sys.stderr)
                else:
                    print("the gateway is off (agent_settings.model_gateway); the key is used once it's on")
    except OSError as e:
        code, err = 1, e
        print(f"agentctl gateway secret: {e}", file=sys.stderr)
    trace.trace_write("model-gateway", code, err)
    return code


# --- status ------------------------------------------------------------------------------------

def client(path=None):
    """CLIENT_FILE as a dict, or None (gateway off, or not readable by this user)."""
    try:
        v = json.loads(pathlib.Path(path or CLIENT_FILE).read_text())
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def cmd_client_env():
    """For provider.sh (PR 5): `eval "$(model_gateway.py client-env)"`. Exit 1 when the gateway is off."""
    c = client()
    if not c:
        print("model gateway is off or not set up (agent_settings.model_gateway)", file=sys.stderr)
        return 1
    print(f"RA_GATEWAY_BASE_URL={c['base_url']}")
    print(f"RA_GATEWAY_API_KEY={c['api_key']}")
    return 0


def probe(timeout=3):
    """None when LiteLLM answers its liveness check, else the reason."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health/liveliness", timeout=timeout) as r:
            return None if r.status == 200 else f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except (OSError, ValueError) as e:
        return type(e).__name__


def brief(settings=None, client_path=None):
    """One line for `agentctl status` and /host (no HTTP: /host must stay fast); None when off."""
    settings = host_config.settings() if settings is None else settings
    if not enabled(settings):
        return None
    state = systemctl("is-active", UNIT).stdout.strip() or "unknown"
    c = client(client_path) or {}
    aliases = c.get("aliases") if isinstance(c.get("aliases"), dict) else {}
    parts = [f"{a}" + (" (not set up)" if err else "") for a, err in aliases.items()]
    return f"Model gateway: {state}" + (f", {', '.join(parts)}" if parts else "")


def memory_mb(unit_name):
    v = systemctl("show", "-P", "MemoryCurrent", unit_name).stdout.strip()
    return int(v) // (1 << 20) if v.isdigit() else None


def cmd_status():
    settings = host_config.settings()
    if not enabled(settings):
        print("model gateway: off (agent_settings.model_gateway = \"on\" + deploy turns it on)")
        return 0
    for u in (UNIT, EGRESS_UNIT, LIMITS_SOCKET):
        mb = memory_mb(u)
        print(f"{u}: {systemctl('is-active', u).stdout.strip() or 'unknown'}" + (f", {mb} MB" if mb is not None else ""))
    err = probe()
    print(f"health: {'ok' if err is None else 'FAILED (' + err + ')'} (http://127.0.0.1:{PORT}/health/liveliness)")
    c = client()
    if c:
        for alias, error in (c.get("aliases") or {}).items():
            print(f"  {alias}: {'ready' if not error else 'not usable: ' + error}")
    else:
        print("  aliases: unknown (client file not readable by this user)")
    if os.geteuid() == 0:
        try:
            names = secret_names(load_models())
        except GatewayError as e:
            print(f"aliases file broken: {e}")
            return 1
        have = read_secrets()
        print("keys: " + ", ".join(f"{n} {'set' if n in have else 'not set'}" for n in names))
    return 0 if err is None else 1


def main(argv):
    cmds = {("install", 0): cmd_install, ("status", 0): cmd_status, ("transfer-key", 0): cmd_transfer_key,
            ("secret", 3): cmd_secret, ("client-env", 0): cmd_client_env}
    if argv == ["lock-input"]:  # scripts/mcp-lock.sh gateway: the requirement to lock
        print(json.loads((RA_ROOT / PIN).read_text())["requirement"])
        return 0
    if argv[:1] == ["lock-omit"] and len(argv) == 2:  # scripts/mcp-lock.sh gateway: drop PIN's "omit"
        from mcp_host import mcp_registry
        pin = json.loads((RA_ROOT / PIN).read_text())
        path = pathlib.Path(argv[1])
        text = mcp_registry.omit_requirements(path.read_text(), pin["omit"], pin["requirement"])
        path.write_text(text.replace('(server.json "omit")', "(gateway/litellm.json \"omit\")")
                        .replace(" (server.json notes)", ""))
        return 0
    if argv == ["brief"]:
        line = brief()
        print(line or "Model gateway: off")
        return 0
    fn = cmds.get((argv[0], len(argv) - 1)) if argv else None
    if fn is None:
        print("usage: model_gateway.py install | status | brief | transfer-key | secret NAME PEER BLOB | client-env",
              file=sys.stderr)
        return 2
    return fn(*argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
