"""Settings and paths shared by the GPU model box's Python scripts (stdlib only, runs on the box).

Settings are KEY=value lines (settings.env): the installed defaults, then the owner's local overrides,
then a temporary override the benchmark writes while it tries another setting. Later files win.
"""

import math
import pathlib
import re
import shlex

ROOT = pathlib.Path("/opt/gpu-model")
ETC = pathlib.Path("/etc/gpu-model")
STATE = pathlib.Path("/var/lib/gpu-model")
SETTINGS_FILES = (ETC / "settings.env", ETC / "settings.local.env", pathlib.Path("/run/gpu-model/override.env"))
API_KEY_FILE = ETC / "api-key"
KEY = re.compile(r"^[A-Z][A-Z0-9_]*$")


def parse(text):
    """KEY=value lines -> dict. Comments, blank lines and malformed lines are skipped."""
    out = {}
    for line in text.splitlines():
        try:
            parts = shlex.split(line, comments=True)
        except ValueError:
            continue
        if len(parts) != 1 or "=" not in parts[0]:
            continue
        key, value = parts[0].split("=", 1)
        if KEY.match(key):
            out[key] = value
    return out


def load(files=SETTINGS_FILES):
    settings = {}
    for path in files:
        try:
            settings.update(parse(pathlib.Path(path).read_text()))
        except OSError:
            pass
    return settings


def number(settings, key, default):
    """A non-negative number setting; a missing or bad value falls back to the default (never "off")."""
    try:
        value = float(settings.get(key, default))
    except (TypeError, ValueError):
        return float(default)
    return value if math.isfinite(value) and value >= 0 else float(default)


def runtime_install_cap(path=None):
    """Canonical SSM value for the site's idle timer override."""
    local = load((path or ETC / "settings.local.env",))
    cap = number(local, "DAILY_CAP_HOURS", -1)
    return str(cap) if cap >= 0 else "default"


def model_dir(model):
    """/opt/gpu-model/models/<org>--<name> for MODEL=<org>/<name>."""
    return ROOT / "models" / model_slug(model)


def model_slug(model):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*", model or ""):
        raise ValueError(f"bad MODEL {model!r}: expected <org>/<name>")
    return model.replace("/", "--")
