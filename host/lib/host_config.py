"""Host config and state helpers shared by the host's Python tools (bridge, /host, dev jobs, CLIs).

- /etc/remote-agent/config.json (agentctl refresh_config, from SSM /<name>/config):
  load(), default_agent(), settings(), chat_fallback(), fallback_providers(), chat_idle_notice_minutes()
- /etc/remote-agent/instance.json: local module switches (instance_policy())
- awake(): keep-awake holds and idle settings (host/rootlib/ra_common/awake.py)
- /etc/remote-agent/env (AWS_REGION, RA_NAME; cloud-init): env_file_defaults() for tools
  started outside the bridge (e.g. from a Remote Control session), which don't inherit them;
  ra_name() for the /<name>/... SSM paths
- aws_client(), chat_config(): boto3 clients in AWS_REGION and the /<name>/chat config (SSM);
  secure_parameter(), bot_token(), chat_users(): an SSM SecureString, the bot token and the
  allowlisted Telegram user IDs from that config (bridge, dev jobs, tg-send, agent-tasks)
- write_json(): atomic JSON state-file write (temp file + rename)
- owner_tz_name(): the owner's runtime zone name (installed fallback);
  zone(): tzinfo for a zone name, UTC when unknown
- log(): one flushed line on stdout (the journal, for the systemd services)

CLI, for agentctl (bash), run as `python3 -I host_config.py fallback-providers ...`: see main().

Stdlib only (boto3 is imported lazily by aws_client). Not for ra-email/ra-mail/ra-sleep (root-owned copies in /usr/local/bin that must not
import from the agent-writable bundle) or for lib/idle_stop.py (run with `python3 -I`, which
leaves its own directory off sys.path).
"""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar

HOST_CONFIG = pathlib.Path("/etc/remote-agent/config.json")
ENV_FILE = pathlib.Path("/etc/remote-agent/env")
DEFAULT_PROVIDER = "claude"  # only when config.json is missing or has no provider
DEFAULT_NAME = "remote-agent"  # RA_NAME when the environment has none
RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
# The laptop-browser MCP package copies this module for write_json only.
_ROOTLIB = RA_ROOT / "rootlib"
if _ROOTLIB.is_dir():
    if str(_ROOTLIB) not in sys.path:
        sys.path.insert(0, str(_ROOTLIB))
    from ra_common import owner_tz
    from ra_common.owner_tz import DEFAULT_TZ as DEFAULT_TZ
# One Terraform provider cache for every init on the host (the Makefile defaults to the same path): providers
# are symlinked into .terraform instead of copied (~740 MB per AWS provider per root module, per worktree).
TF_PLUGIN_CACHE = pathlib.Path.home() / ".cache/remote-agent/terraform-plugins"


def log(msg):
    print(msg, flush=True)


def tf_plugin_cache():
    """TF_PLUGIN_CACHE as a string for TF_PLUGIN_CACHE_DIR, created if missing (Terraform needs it to exist)."""
    TF_PLUGIN_CACHE.mkdir(parents=True, exist_ok=True)
    return str(TF_PLUGIN_CACHE)


_turn_settings = ContextVar("turn_settings", default=None)


@contextmanager
def turn_settings():
    """Keep one generation of each settings source for this logical turn and its attempts."""
    if _turn_settings.get() is not None:
        yield
        return
    token = _turn_settings.set({})
    try:
        load()
        yield
    finally:
        _turn_settings.reset(token)


def turn_value(key, read):
    """Snapshot a settings source, including failures, only inside a turn."""
    snapshot = _turn_settings.get()
    if snapshot is None:
        return read()
    if key not in snapshot:
        try:
            snapshot[key] = (read(), None)
        except Exception as error:  # noqa: BLE001
            snapshot[key] = (None, error)
    value, error = snapshot[key]
    if error is not None:
        raise error
    return value


def load(path=None):
    """config.json as a dict ({} when missing or invalid)."""
    if path is None and _turn_settings.get() is not None:
        path = os.environ.get("RA_CONFIG")
    path = pathlib.Path(path or HOST_CONFIG)

    def read():
        try:
            v = json.loads(path.read_text())
            return v if isinstance(v, dict) else {}
        except (OSError, ValueError):
            return {}

    return turn_value(("host_config", path), read)


def instance_policy():
    """The shared policy loader."""
    from ra_common import instance_switches

    return instance_switches


def awake():
    """ra_common.awake (host/rootlib): keep-awake holds and the idle settings, the same code root's idle-check
    runs. Import lazily, like instance_policy()."""
    from ra_common import awake as module

    return module


def switch_command(argv):
    """Print policy for agentctl, or check a unit's switch before systemd loads its credentials."""
    policy = instance_policy()
    command = argv[0]
    guard = command in ("channel-start", "mcp-start")
    name = argv[1] if guard else None
    mcp = command == "mcp-start"
    apply_vault = command in ("apply-vault-policy", "repo-policy")
    code, reason = 0, None
    remembered = False
    try:
        configured = policy.load()
        channels = policy.channels(configured)
        allowed = policy.mcp_allowlist(configured)
        vault = policy.vault(configured)
        if apply_vault:
            if os.geteuid() != 0:
                raise policy.SwitchError("Applying vault policy requires root")
            if command == "repo-policy" and not vault["enabled"] and vault.get("repo", "").lower() == argv[1].lower():
                code, reason = 3, "vault_disabled"
                print("agentctl: refused: the personal knowledge vault is disabled on this install", file=sys.stderr)
            elif command == "apply-vault-policy":
                remembered = policy.remember_vault(vault)
        if guard:
            disabled = (allowed is not None and name not in allowed) if mcp else channels[name] is False
            if disabled:
                code, reason = 3, "mcp_disabled" if mcp else "channel_disabled"
                print(f"{name} is disabled on this install", file=sys.stderr)
        elif code == 0:
            internal = command != "instance-switches"
            if internal:
                channels["telegram_configured"] = (configured or {}).get("channels", {}).get("telegram")
            elif channels["slack"] is None:
                channels["slack"] = subprocess.run(
                    ["systemctl", "is-enabled", "--quiet", "remote-agent-slack.service"],
                    check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                ).returncode == 0
            memory = policy.memory(configured)
            print(json.dumps({"channels": channels,
                              "vault": (configured or {}).get("vault") if internal else vault,
                              "memory": memory,
                              **({"memory_backup_subdir": policy.memory_backup_subdir(memory["repo"])}
                                 if internal and "repo" in memory else {}),
                              **({"legacy_memory_backup_path": str(policy.MEMORY_BACKUP_PATH)} if internal else {}),
                              **({"memory_configured": "memory" in (configured or {})} if internal else {}),
                              **({"vault_identity_supported": True} if internal else {}),
                              **({"mcp": configured["mcp"]} if configured and "mcp" in configured else {})},
                             indent=2))
    except (OSError, policy.SwitchError) as exc:
        code, reason = 1, "invalid_switches"
        print(f"agentctl: error: {exc}", file=sys.stderr)
    if (apply_vault and (remembered or code)) or guard or command == "instance-switches":
        action = "mcp.start" if mcp else f"{name}.start" if guard else command
        if apply_vault:
            action = "vault.repo.refuse" if code == 3 else "vault.identity.retain"
        if os.geteuid() == 0:
            from ra_common import trace

            trace.trace_write("agentctl", code, action=action, reason=reason)
        else:
            sys.path.insert(0, str(RA_ROOT / "lib"))
            from tracing import tracing

            tracing.write_action("agentctl", action, {0: "ok", 1: "error", 3: "refused"}[code], reason)
    return code


def default_agent(cfg=None):
    """agent_provider: the host's main provider."""
    cfg = load() if cfg is None else cfg
    return cfg.get("provider") or DEFAULT_PROVIDER


def settings(cfg=None):
    """agent_settings from Terraform ({} when unset)."""
    cfg = load() if cfg is None else cfg
    return cfg.get("settings") or {}


def chat_fallback(cfg=None):
    """agent_settings.chat_fallback as a list of names (comma-separated; blanks dropped, order kept)."""
    raw = settings(cfg).get("chat_fallback") or ""
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def chat_idle_notice_minutes(cfg=None, default=30):
    """agent_settings.chat_idle_notice_minutes: Telegram idle-conversation notice after this many
    minutes (lib/chat/chat_idle.py). 0 = off; unset or not a number = default."""
    return nonnegative_setting("chat_idle_notice_minutes", default, cfg)


def nonnegative_setting(name, default, cfg=None):
    raw = str(settings(cfg).get(name, "")).strip()
    try:
        return max(int(raw), 0)
    except ValueError:
        return default


def fallback_providers(cfg=None, root=None, main=None, warn=None):
    """chat_fallback minus the main provider (default_agent, or `main`), duplicates and names
    without a <root>/providers/<name>/provider.sh; order kept. warn(name) is called for those."""
    main = default_agent(cfg) if main is None else main
    root = pathlib.Path(root or RA_ROOT)
    out = []
    for p in dict.fromkeys(chat_fallback(cfg)):
        if p == main:
            continue
        if (root / "providers" / p / "provider.sh").is_file():
            out.append(p)
        elif warn:
            warn(p)
    return out


def routed_fallback_providers(cfg=None):
    """Keep legacy fallback providers used by a saved profile or non-chat route."""
    import job_routes
    import named_profiles
    from ra_common import destinations

    profiles = named_profiles.load()
    registry = named_profiles.registry(profiles)
    state = job_routes.load()
    needed = {profile.agent for profile in profiles.values() if not profile.retired}
    for ref in state.get("chain", ()):
        if dest := destinations.resolve(destinations.Ref(ref), registry):
            needed.add(dest.agent)
    for kind in job_routes.KINDS:
        if (rule := state["rules"].get(kind)) and (dest := job_routes.from_rule(rule, registry=registry)):
            needed.add(dest.agent)
    return [provider for provider in fallback_providers(cfg) if provider in needed]


def env_file_defaults(path=None, environ=None):
    """Fill missing KEY=VALUE pairs from /etc/remote-agent/env into the environment."""
    environ = os.environ if environ is None else environ
    try:
        with open(path or ENV_FILE) as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k and v:
                    environ.setdefault(k, v)
    except OSError:
        pass


def ra_name(environ=None):
    """RA_NAME (the SSM prefix /<name>/...), "remote-agent" when unset or empty."""
    environ = os.environ if environ is None else environ
    return environ.get("RA_NAME") or DEFAULT_NAME


def aws_client(service, **options):
    """A boto3 client in AWS_REGION (boto3's own default lookup when that's unset). Tools started
    outside the systemd services call env_file_defaults() first."""
    import boto3
    return boto3.client(service, region_name=os.environ.get("AWS_REGION") or None, **options)


def chat_config(ssm=None, platform="telegram"):
    """The /<name>/chat config (wake-bot Terraform) as a dict. Raises what boto3 raises (e.g.
    ParameterNotFound when the wake bot isn't deployed). platform: the chat platform the caller works for, whose
    switch must be on (agent-tasks: the request's)."""
    instance_policy().require_channel(platform)
    ssm = ssm or aws_client("ssm")
    return json.loads(ssm.get_parameter(Name=f"/{ra_name()}/chat")["Parameter"]["Value"])


def secure_parameter(name, ssm=None):
    """An SSM SecureString's value. Raises what boto3 raises (ParameterNotFound, no access)."""
    ssm = ssm or aws_client("ssm")
    return ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]


def bot_token(cfg, ssm=None):
    """The Telegram bot token named by the chat config's bot_token_parameter (never log it)."""
    instance_policy().require_telegram()
    return secure_parameter(cfg["bot_token_parameter"], ssm)


def chat_users(cfg):
    """The chat config's telegram_user_ids as strings, in order (the first is the owner; in a
    private chat the chat ID is the user's ID)."""
    return [str(u) for u in (cfg or {}).get("telegram_user_ids") or []]


def owner_settings_store():
    import boto3
    from ra_common import user_settings

    env = dict(os.environ)
    env_file_defaults(environ=env)
    return user_settings.host_store(boto3, env.get("AWS_REGION"), ra_name(env))


def operational_limit(key, fallback=None):
    from ra_common import user_settings

    return user_settings.host_value(key, owner_settings_store, fallback)


def owner_settings_snapshot():
    """Share one runtime settings read across the time header, Feed and Open loops in a turn."""
    def read():
        store = owner_settings_store()
        return store, store.read()[0]

    return turn_value("owner_settings", read)


def owner_tz_name(cfg=None):
    """Read the runtime zone once per turn, with the installed zone as the offline fallback."""
    def read():
        fallback = (cfg or {}).get("timezone")
        try:
            if _turn_settings.get() is None:
                return owner_settings_store().effective("timezone")[0]
            store, state = owner_settings_snapshot()
            return store.effective("timezone", state)[0]
        except Exception:  # noqa: BLE001 (offline callers can still format local times)
            return fallback if owner_tz.valid(fallback) else owner_tz.installed()

    return turn_value("owner_timezone", read)


def zone(tz_name):
    """tzinfo for an IANA name; UTC when it's empty or unknown."""
    from datetime import timezone
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001  (ValueError, ZoneInfoNotFoundError, TypeError for None)
        return timezone.utc


def compact_time(epoch, tz_name, now):
    """"19:24" when epoch is on now's local day, else "12/01 19:24" (docs/STYLE.md section 5, lists)."""
    from datetime import datetime
    tz = zone(tz_name or "UTC")
    at = datetime.fromtimestamp(epoch or 0, tz)
    return at.strftime("%H:%M" if at.date() == datetime.fromtimestamp(now, tz).date() else "%m/%d %H:%M")


def write_json(path, obj, indent=None, *, mode=None, unique_temp=False):
    """Write JSON atomically and create its parent. Use unique_temp for concurrent writers."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, indent=indent)
    tmp = path.with_suffix(".tmp")
    if unique_temp:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
                                         delete=False) as output:
            tmp = pathlib.Path(output.name)
    try:
        tmp.write_text(data)
        if mode is not None:
            tmp.chmod(mode)
        os.replace(tmp, path)
    finally:
        if unique_temp:
            tmp.unlink(missing_ok=True)


def main(argv=None):
    """`host_config.py fallback-providers CONFIG ROOT MAIN`: agentctl's fallback_providers, one
    name per line; unknown providers are reported on stderr."""
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["install-owner-timezone"]:
        from ra_common import trace

        env_file_defaults()
        try:
            store = owner_settings_store()
            seed = store.default("timezone")
        except Exception:  # noqa: BLE001 (an older wake bot can supply the install-time seed)
            try:
                seed = chat_config().get("timezone")
            except Exception:  # noqa: BLE001 (there may be no wake bot)
                seed = None
            seed = seed if owner_tz.valid(seed) else owner_tz.installed()
            name = seed
        else:
            try:
                name = store.effective("timezone")[0]
            except Exception:  # noqa: BLE001 (keep the previous snapshot if runtime storage is offline)
                name = owner_tz.installed()
        path = owner_tz.INSTALLED_TZ
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.parent.chmod(0o755)
            write_json(path, name, mode=0o644, unique_temp=True)
        except OSError as exc:
            trace.trace_write("agentctl", 1, action="timezone.install", reason="write_failed")
            print(f"agentctl: could not install the owner time zone ({exc})", file=sys.stderr)
            return 1
        trace.trace_write("agentctl", action="timezone.install")
        # The installer uses stdout for fixed maintenance timers.
        print(seed)
        return 0
    if argv in (["instance-switches"], ["channel-policy"], ["apply-vault-policy"]) or (
        len(argv) == 2 and (argv[0] in ("mcp-start", "repo-policy")
                            or (argv[0] == "channel-start" and argv[1] in ("telegram", "slack")))
    ):
        return switch_command(argv)
    if argv == ["route-providers"] or (
        len(argv) == 4 and argv[0] in ("fallback-providers", "configured-fallback-providers")
    ):
        policy = instance_policy()
        try:
            enabled = policy.telegram_clients_enabled()
            if argv == ["route-providers"]:
                if not enabled:
                    sys.path.insert(0, str(RA_ROOT / "lib"))
                    for provider in routed_fallback_providers():
                        print(provider)
                return 0
            if enabled or argv[0] == "configured-fallback-providers":
                _, config, root, main_provider = argv
                for provider in fallback_providers(
                    load(config), root, main_provider,
                    warn=lambda name: print(f"[agentctl] chat_fallback: unknown provider '{name}'", file=sys.stderr),
                ):
                    print(provider)
            return 0
        except Exception as exc:  # noqa: BLE001 (routing and policy both report errors to agentctl)
            print(f"agentctl: error: {exc}", file=sys.stderr)
            return 1
    print("usage: host_config.py fallback-providers CONFIG ROOT MAIN | route-providers", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
