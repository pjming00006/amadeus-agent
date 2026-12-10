"""The owner's runtime time zone, with an installed fallback for offline tools."""

import json
from pathlib import Path
import re
import zoneinfo

DEFAULT_TZ = "America/Los_Angeles"
INSTALLED_TZ = Path("/var/lib/remote-agent/timezone.json")
ENV_FILE = "/etc/remote-agent/env"
_known = {}  # {"name": the resolved zone name} once name() ran (or a test called remember())


def valid(tz_name):
    try:
        if not re.fullmatch(r"[A-Za-z0-9_+/-]+", tz_name):
            return False
        zoneinfo.ZoneInfo(tz_name)
        return True
    except Exception:  # noqa: BLE001  (ValueError, ZoneInfoNotFoundError, TypeError for None)
        return False


def fetch(env_file=ENV_FILE):
    """Read runtime settings as a root tool; raises on trouble."""
    from ra_common import user_settings
    from ra_common.approval import aws

    return user_settings.host_store(*aws(env_file)).snapshot()["timezone"][0]


def installed():
    """The public zone snapshot written by agentctl install, or the fallback."""
    try:
        name = json.loads(INSTALLED_TZ.read_text())
        if valid(name):
            return name
    except (OSError, ValueError):
        pass
    return DEFAULT_TZ


def remember(tz_name):
    _known["name"] = tz_name if valid(tz_name) else installed()
    return _known["name"]


def name(env_file=ENV_FILE):
    """The owner's IANA zone name: the runtime setting, else the installed zone. Never raises."""
    if "name" not in _known:
        try:
            got = fetch(env_file)
        except Exception:  # noqa: BLE001  (output in the default zone beats no output)
            got = None
        remember(got)
    return _known["name"]


def cached():
    """name() if it already ran in this process, else the installed zone (no SSM lookup)."""
    return _known.get("name") or installed()


def zone(tz_name=None):
    """tzinfo for tz_name (default: name())."""
    tz_name = tz_name or name()
    return zoneinfo.ZoneInfo(tz_name if valid(tz_name) else DEFAULT_TZ)
