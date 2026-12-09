"""Root-owned per-install module policy shared by host services and root tools."""

import json
from pathlib import Path
import stat


PATH = Path("/etc/remote-agent/instance.json")
TELEGRAM_DISABLED = Path("/etc/remote-agent/telegram.disabled")
SCHEMA = {"channels": {"telegram": bool, "slack": bool}}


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


def load():
    """Return the validated switch file, or None for a legacy install."""
    try:
        info = PATH.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SwitchError(f"Cannot inspect {PATH} ({exc.strerror})") from None
    try:
        parent = PATH.parent.lstat()
    except OSError as exc:
        raise SwitchError(f"Cannot inspect {PATH.parent} ({exc.strerror})") from None
    if not stat.S_ISDIR(parent.st_mode) or not _protected(parent):
        raise SwitchError(f"{PATH.parent} must be a root-owned directory with no group or other write access")
    if not stat.S_ISREG(info.st_mode) or not _protected(info):
        raise SwitchError(f"{PATH} must be a root-owned regular file with no group or other write access")
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
        _validate(data, SCHEMA)
    except (OSError, ValueError, RecursionError) as exc:
        raise SwitchError(f"{PATH}: {exc}") from None
    return data


def channels(policy):
    """Telegram defaults on unless the legacy flag exists. None leaves Slack under manual control."""
    configured = (policy or {}).get("channels", {})
    telegram = configured.get("telegram", True) and not TELEGRAM_DISABLED.exists()
    return {"telegram": telegram, "slack": configured.get("slack")}


def require_telegram():
    """Block host-side Telegram clients on switched installs. The legacy flag only stops the bridge."""
    policy = load()
    if policy is not None and (
        not policy.get("channels", {}).get("telegram", True) or TELEGRAM_DISABLED.exists()
    ):
        raise SwitchError("Telegram is disabled on this install")
