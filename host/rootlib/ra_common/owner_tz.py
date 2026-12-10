"""The owner's time zone for the root tools' output: the chat config's "timezone" (SSM /<name>/chat, the wake
bot's var.timezone), the same source host/lib uses (host_config.owner_tz_name()). DEFAULT_TZ is only the last
resort, when the config can't be read (no region in /etc/remote-agent/env, no SSM access, no wake bot).

name() asks SSM at most once per run (python3-boto3, imported lazily, the instance role only, short timeouts),
then remembers the answer. agentctl install publishes the zone alone for offline and sandboxed callers.
cached() uses the remembered or installed zone without calling SSM.
"""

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
    """The chat config's "timezone" from SSM; raises on any trouble."""
    from ra_common.approval import read_env_file, root_aws_environment
    from ra_common import instance_switches

    instance_switches.require_telegram()
    env = read_env_file(env_file)
    if not env.get("AWS_REGION"):
        raise LookupError(f"no AWS_REGION in {env_file}")
    root_aws_environment()
    import boto3
    from botocore.config import Config
    ssm = boto3.client("ssm", region_name=env["AWS_REGION"],
                       config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 2}))
    cfg = json.loads(ssm.get_parameter(Name=f"/{env.get('RA_NAME', 'remote-agent')}/chat")["Parameter"]["Value"])
    return cfg.get("timezone")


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
    """The owner's IANA zone name: the chat config's, else DEFAULT_TZ. Never raises."""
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
