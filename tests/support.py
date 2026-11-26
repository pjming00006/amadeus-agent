"""Shared scaffolding for the offline tests: `import support` before importing host code.

- no __pycache__ inside host/ or the Lambda src/: Terraform zips those directories
- host/lib on sys.path (and the wake-bot Lambda src with add_wake_bot_src())
- stub_boto3(): modules that create boto3 clients at import time stay offline
- write_provider(): a fake host/providers/<name>/provider.sh under a temporary RA_ROOT
- RA_ACCOUNT and the CLIs' config-dir variables (set when the tests run from a alt-account chat
  turn on the host) are removed, so account defaults are the same everywhere
"""

import os
import pathlib
import sys
import types

sys.dont_write_bytecode = True

ROOT = pathlib.Path(__file__).resolve().parent.parent
LIB = ROOT / "host/lib"
WAKE_BOT_SRC = ROOT / "terraform/modules/wake-bot/src"

if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

for _var in ("RA_ACCOUNT", "RA_ACCOUNT_DIR", "RA_PERSONAL_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
    os.environ.pop(_var, None)


def add_wake_bot_src():
    """Put the wake-bot Lambda's src/ first on sys.path."""
    sys.path.insert(0, str(WAKE_BOT_SRC))


def stub_boto3():
    """A boto3 whose client() returns None, unless a real or fake one is already imported."""
    sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda *a, **k: None))


def write_provider(ra_root, name, body=""):
    """Write <ra_root>/providers/<name>/provider.sh and return its path."""
    path = pathlib.Path(ra_root) / "providers" / name / "provider.sh"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path
