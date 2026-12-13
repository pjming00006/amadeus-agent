"""Root-owned per-install module policy shared by host services and root tools."""

import json
import os
from pathlib import Path
import re
import stat
import tempfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


from ra_common import owner_tz


PATH = Path("/etc/remote-agent/instance.json")
VAULT_IDENTITY = Path("/srv/agent/vault-identity.json")
MEMORY_BACKUP_PATH = Path("/srv/agent/home/workspace/remote-agent-memory")
MEMORY_PATH = Path("/srv/agent/home/agent-memory")
TELEGRAM_DISABLED = Path("/etc/remote-agent/telegram.disabled")
SCHEMA = {
    "channels": {"telegram": bool, "slack": bool},
    "mcp": {"enabled": list},
    "vault": {"enabled": bool, "repo": str, "clone_path": str},
    "memory": {"enabled": bool, "backup": bool, "repo": str, "timezone": str},
}
_SOURCE_ROOT = Path(__file__).resolve().parents[2]
HOST_ROOT = _SOURCE_ROOT if (_SOURCE_ROOT / "mcp/servers").is_dir() else Path("/opt/remote-agent")


class SwitchError(ValueError):
    """Invalid or inaccessible instance policy."""


def _validate(value, schema, key=""):
    if not isinstance(value, dict):
        raise SwitchError(f"{key.rstrip('.') or 'Instance switches'} must be a JSON object")
    for name, item in value.items():
        field = key + name
        if name not in schema:
            raise SwitchError(f"Unknown switch {field!r}")
        expected = schema[name]
        if isinstance(expected, dict):
            _validate(item, expected, field + ".")
        elif type(item) is not expected:
            raise SwitchError(f"{field} must be a JSON {expected.__name__.replace('bool', 'boolean')}")


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise SwitchError("Duplicate JSON key")
    return obj


def _protected(info):
    return info.st_uid == 0 and not info.st_mode & 0o022


def _read(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SwitchError(f"Cannot inspect {path} ({exc.strerror})") from None
    _check_directory(path.parent)
    if not stat.S_ISREG(info.st_mode) or not _protected(info):
        raise SwitchError(f"{path} must be a root-owned regular file with no group or other write access")
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(data, dict):
        raise SwitchError(f"{path} must contain a JSON object")
    return data


def _check_directory(path):
    try:
        info = path.lstat()
    except OSError as exc:
        raise SwitchError(f"Cannot inspect {path} ({exc.strerror})") from None
    if not stat.S_ISDIR(info.st_mode) or not _protected(info):
        raise SwitchError(f"{path} must be a root-owned directory with no group or other write access")


def _load_config():
    try:
        data = _read(PATH)
        _validate(data or {}, SCHEMA)
    except (OSError, ValueError, RuntimeError) as exc:
        raise SwitchError(f"{PATH}: {exc}") from None
    return data


def load(root=HOST_ROOT):
    """Return effective policy, including any previously applied vault identity."""
    data = _load_config()
    try:
        if data is not None and "vault" in data:
            _validate_vault(data["vault"])
        if data is not None and "memory" in data:
            _validate_memory(data["memory"])
        if data is not None and "mcp" in data:
            if "enabled" not in data["mcp"]:
                raise SwitchError("mcp.enabled is required when mcp is present")
            names = data["mcp"]["enabled"]
            if any(not isinstance(name, str) for name in names):
                raise SwitchError("mcp.enabled must contain server names")
            if len(set(names)) != len(names):
                raise SwitchError("mcp.enabled contains duplicate server names")
            unknown = set(names) - mcp_server_names(root)
            if unknown:
                raise SwitchError(f"Unknown MCP servers in mcp.enabled: {', '.join(sorted(unknown))}")
    except (OSError, ValueError, RuntimeError) as exc:
        raise SwitchError(f"{PATH}: {exc}") from None
    saved = _vault_identity()
    config = vault(data)
    if saved is not None:
        if "repo" in config and _identity(config) != saved:
            raise SwitchError(f"vault.repo and vault.clone_path must match the identity retained in {VAULT_IDENTITY}")
        data = {**(data or {}), "vault": {**saved, "enabled": config["enabled"]}}
    backup_repo = memory(data).get("repo")
    if backup_repo and backup_repo.lower() == config.get("repo", "").lower():
        raise SwitchError("memory.repo must be separate from the personal knowledge vault")
    if backup_repo and "clone_path" in config:
        backup_path = MEMORY_PATH.parent / memory_backup_subdir(backup_repo)
        if paths_overlap(backup_path, config["clone_path"]):
            raise SwitchError("vault.clone_path overlaps the configured memory backup checkout")
    return data


def _github_repo(repo):
    return re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) and not {".", ".."} & set(repo.split("/"))


def _validate_memory(config):
    if "enabled" not in config:
        raise SwitchError("memory.enabled is required when memory is present")
    if config.get("backup"):
        if not config["enabled"]:
            raise SwitchError("memory.backup requires memory.enabled")
        if not _github_repo(config.get("repo", "")):
            raise SwitchError("memory.repo must be a GitHub owner/name when memory.backup is true")
    if "timezone" in config:
        name = config["timezone"]
        try:
            if not re.fullmatch(r"[A-Za-z0-9_+/-]+", name):
                raise ValueError
            ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            raise SwitchError("memory.timezone must be an IANA time zone") from None


def memory(policy):
    """Omitted memory keeps the legacy backup and schedule. Explicit memory opts into backup."""
    configured = (policy or {}).get("memory")
    if configured is None:
        return {"enabled": True, "backup": True, "timezone": owner_tz.installed()}
    effective = {"backup": False, **configured}
    if not effective["backup"]:
        effective.pop("repo", None)
    return effective


def memory_backup_subdir(repo):
    """Dedicated checkout under the agent home, keyed by GitHub's case-insensitive owner/name."""
    return f".local/state/remote-agent/memory-backups/{repo.lower()}"


def _validate_vault(config, *, check_backup=True):
    if "enabled" not in config:
        raise SwitchError("vault.enabled is required when vault is present")
    if not config["enabled"] and config.keys() == {"enabled"}:
        return
    repo = config.get("repo", "")
    if not _github_repo(repo):
        raise SwitchError("vault.repo must be a GitHub owner/name")
    path = config.get("clone_path", "")
    if (not re.fullmatch(r"/[A-Za-z0-9_. /-]+", path) or path != str(Path(path)) or path.startswith("//")
            or ".." in Path(path).parts):
        raise SwitchError("vault.clone_path must be an absolute, normalized clone path")
    if check_backup and config["enabled"] and paths_overlap(path, MEMORY_BACKUP_PATH):
        raise SwitchError("vault.clone_path overlaps the reserved memory backup checkout")
    if check_backup and config["enabled"] and paths_overlap(path, MEMORY_PATH):
        raise SwitchError("vault.clone_path overlaps the shared agent memory folder")


def paths_overlap(first, second):
    first, second = Path(first).resolve(), Path(second).resolve()
    return first.is_relative_to(second) or second.is_relative_to(first)


def _identity(config):
    return {"repo": config["repo"].lower(), "clone_path": config["clone_path"]}


def _vault_identity():
    try:
        saved = _read(VAULT_IDENTITY)
        if saved is not None:
            _validate(saved, {"repo": str, "clone_path": str})
            _validate_vault({**saved, "enabled": True}, check_backup=False)
            return _identity(saved)
    except (OSError, ValueError, RuntimeError) as exc:
        raise SwitchError(f"{VAULT_IDENTITY}: {exc}") from None
    return None


def remember_vault(config):
    """Save the checked identity during install or before vault provisioning."""
    if "repo" not in config or _vault_identity() == _identity(config):
        return False
    _check_directory(VAULT_IDENTITY.parent)
    with tempfile.NamedTemporaryFile(mode="w", dir=VAULT_IDENTITY.parent, encoding="utf-8") as tmp:
        json.dump(_identity(config), tmp)
        tmp.flush()
        os.fchmod(tmp.fileno(), 0o644)
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, VAULT_IDENTITY)
        except FileExistsError:
            if _vault_identity() != _identity(config):
                raise SwitchError(f"Vault identity changed in {VAULT_IDENTITY}")
            return False
    return True


def vault(policy):
    """An omitted section disconnects the personal knowledge vault."""
    return (policy or {}).get("vault", {"enabled": False})


def disconnected_vault():
    """Return the retained identity of a disconnected clone, if known."""
    config = vault(load())
    return config if not config["enabled"] and "repo" in config else None


def matches_github_repo(url, repo):
    """Match the GitHub SSH and HTTP URL forms used by managed clones."""
    return re.fullmatch(
        rf"(?:git@github\.com:|ssh://git@(?:ssh\.)?github\.com(?::\d+)?/|"
        rf"https?://(?:[^/@]+@)?github\.com(?::\d+)?/){re.escape(repo)}(?:\.git)?/?",
        url, re.I,
    ) is not None


def mcp_allowlist(policy):
    """None keeps legacy MCP behavior. An empty set disconnects every shared server."""
    if policy is None or "mcp" not in policy:
        return None
    return set(policy["mcp"]["enabled"])


def mcp_server_names(root):
    return {p.parent.name for p in (Path(root) / "mcp/servers").glob("*/server.json") if p.is_file()}


def channels(policy):
    """Telegram defaults on unless the legacy flag exists. None leaves Slack under manual control."""
    configured = (policy or {}).get("channels", {})
    telegram = configured.get("telegram", True) and not TELEGRAM_DISABLED.exists()
    return {"telegram": telegram, "slack": configured.get("slack")}


def load_channels():
    """Read channel switches without resolving vault paths or reading the retained identity."""
    return channels(_load_config())


CHANNEL_LABELS = {"telegram": "Telegram", "slack": "Slack"}  # a platform's name in the refusal


def require_channel(platform):
    """Block host-side clients of a chat platform on that platform's explicit opt-out (channels.<platform>: false).
    The legacy Telegram flag only stops the bridge."""
    if not channel_clients_enabled(platform):
        label = CHANNEL_LABELS.get(platform) or str(platform)[:40]
        raise SwitchError(f"{label} is disabled on this install")


def channel_clients_enabled(platform):
    return (load() or {}).get("channels", {}).get(platform) is not False


def require_telegram():
    require_channel("telegram")


def telegram_clients_enabled():
    return channel_clients_enabled("telegram")
