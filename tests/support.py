"""Shared scaffolding for the offline tests: `import support` before importing host code.

- no __pycache__ inside host/ or the Lambda src/: Terraform zips those directories
- host/lib on sys.path (and the wake-bot Lambda src with add_wake_bot_src())
- stub_boto3(): modules that create boto3 clients at import time stay offline
- write_provider(): a fake host/providers/<name>/provider.sh under a temporary RA_ROOT
- RA_TRACES -> a temporary dir (turn/action trace events), RA_TRACE_ID removed
- RA_CLI_GUARD (a dev job's stub dir, also taken off PATH) removed
- RA_ACCOUNT and the CLIs' config-dir variables (set when the tests run from a alt-account chat
  turn on the host) are removed, so account defaults are the same everywhere
"""

import atexit
import os
import pathlib
import shutil
import sys
import tempfile
import types

sys.dont_write_bytecode = True

ROOT = pathlib.Path(__file__).resolve().parent.parent
LIB = ROOT / "host/lib"
WAKE_BOT_SRC = ROOT / "terraform/modules/wake-bot/src"

if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

for _var in ("RA_ACCOUNT", "RA_ACCOUNT_DIR", "RA_PERSONAL_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "RA_TRACE_ID"):
    os.environ.pop(_var, None)

# Run by a dev job's agent (make validate), the tests inherit its CLI guard (lib/dev_jobs.py
# ensure_cli_guard): drop it, so provider_chat tests see the same flags everywhere and the
# `codex execpolicy` test finds the real CLI (a local policy check, not an agent turn).
_guard = os.environ.pop("RA_CLI_GUARD", None)
if _guard:
    os.environ["PATH"] = os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep) if d != _guard)

# Trace events (lib/tracing.py) from code under test go to a throwaway dir, never /srv/agent/traces.
TRACES = tempfile.mkdtemp(prefix="ra-traces-")
atexit.register(shutil.rmtree, TRACES, True)
os.environ["RA_TRACES"] = TRACES


def point_traces(mod):
    """A loaded root tool (ra-email, ra-mail, ra-drive) writes its action events under TRACES."""
    if hasattr(mod, "TRACE_DIR"):
        mod.TRACE_DIR = os.path.join(TRACES, "actions")
    return mod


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
