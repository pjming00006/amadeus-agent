"""Host config and state helpers shared by the host's Python tools (bridge, /host, dev jobs, CLIs).

- /etc/remote-agent/config.json (agentctl refresh_config, from SSM /<name>/config):
  load(), default_agent(), settings(), chat_fallback()
- /etc/remote-agent/env (AWS_REGION, RA_NAME; cloud-init): env_file_defaults() for tools
  started outside the bridge (e.g. from a Remote Control session), which don't inherit them
- write_json(): atomic JSON state-file write (temp file + rename)

Stdlib only. Not for ra-email/ra-mail/ra-sleep (root-owned copies in /usr/local/bin that must not
import from the agent-writable bundle) or for lib/idle_stop.py (run with `python3 -I`, which
leaves its own directory off sys.path).
"""

import json
import os
import pathlib

HOST_CONFIG = pathlib.Path("/etc/remote-agent/config.json")
ENV_FILE = pathlib.Path("/etc/remote-agent/env")
DEFAULT_PROVIDER = "claude"  # only when config.json is missing or has no provider


def load(path=None):
    """config.json as a dict ({} when missing or invalid)."""
    try:
        v = json.loads(pathlib.Path(path or HOST_CONFIG).read_text())
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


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


def write_json(path, obj, indent=None):
    """Write obj as JSON to path atomically (sibling .tmp file, then rename); creates the parent."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=indent))
    os.replace(tmp, path)
