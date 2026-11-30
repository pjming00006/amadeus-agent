"""Shared scaffolding for the offline tests: `import support` before importing host code.

- no __pycache__ inside host/ or the Lambda src/: Terraform zips those directories
- host/lib on sys.path (and the wake-bot Lambda src with add_wake_bot_src())
- stub_boto3(): modules that create boto3 clients at import time stay offline
- write_provider(): a fake host/providers/<name>/provider.sh under a temporary RA_ROOT
- RA_TRACES -> a temporary dir (turn/action trace events), RA_TRACE_ID removed
- RA_CLI_GUARD (a dev job's stub dir, also taken off PATH) removed
- RA_ACCOUNT and the CLIs' config-dir variables (set when the tests run from a alt-account chat
  turn on the host) are removed, so account defaults are the same everywhere
- lib/task_alerts.py: state files -> a temporary dir; send_email/list_tasks never run the real
  `sudo ra-email` / `agent-tasks list` unless a test passes its own runner (a failed task in a
  bridge test used to email the owner from every `make validate` on the host)
- lib/mail_turns.py: spool dir and done-state -> temporary dirs (never /srv/agent/mail-turns or ~/.local)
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

# The root ra-* tools' shared code (host/rootlib/ra_common), imported from the repo before any tool is loaded:
# a tool's loader then uses it as it is instead of checking and importing /usr/local/lib/remote-agent.
ROOTLIB = ROOT / "host/rootlib"
if str(ROOTLIB) not in sys.path:
    sys.path.insert(0, str(ROOTLIB))
import ra_common.trace  # noqa: E402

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
ra_common.trace.TRACE_DIR = os.path.join(TRACES, "actions")  # the root tools' action events


# Scheduled-task failure alerts (lib/task_alerts.py): any test that runs a failing task through the
# bridge (run_task) reaches Run.failed(). Without this it wrote the real
# ~/.local/state/remote-agent/task-alerts.json and emailed the owner via the real ra-email.
TASK_STATE = pathlib.Path(tempfile.mkdtemp(prefix="ra-task-state-"))
atexit.register(shutil.rmtree, TASK_STATE, True)
TASK_EMAILS = []  # (subject, body) of failure emails code under test tried to send


def _isolate_task_alerts():
    import task_alerts  # host/lib, stdlib + host_config only

    task_alerts.STATE_DIR = TASK_STATE
    task_alerts.ALERTS = TASK_STATE / "task-alerts.json"
    task_alerts.REGISTRY = TASK_STATE / "tasks-seen.json"
    real_send, real_list = task_alerts.send_email, task_alerts.list_tasks

    def send_email(subject, body, runner=None):
        if runner is None:
            return TASK_EMAILS.append((subject, body))
        return real_send(subject, body, runner=runner)

    def list_tasks(runner=None):
        return [] if runner is None else real_list(runner=runner)

    task_alerts.send_email, task_alerts.list_tasks = send_email, list_tasks


_isolate_task_alerts()

MAIL_TURNS = pathlib.Path(tempfile.mkdtemp(prefix="ra-mail-turns-"))
atexit.register(shutil.rmtree, MAIL_TURNS, True)


def _isolate_mail_turns():
    import mail_turns  # host/lib

    mail_turns.SPOOL = MAIL_TURNS / "spool"
    mail_turns.DONE = MAIL_TURNS / "mail-turns.json"


_isolate_mail_turns()


def point_traces(mod):
    """A loaded root tool writes its action events under TRACES (ra_common.trace.TRACE_DIR, set above)."""
    assert ra_common.trace.TRACE_DIR == os.path.join(TRACES, "actions")
    return mod


# Runs a root tool's file as `python3 -I <tool> ARGS...` would, with host/rootlib's ra_common imported first
# (the loader then skips /usr/local/lib/remote-agent, which a dev machine or CI doesn't have).
TOOL_BOOT = ("import runpy, sys; sys.path.insert(0, sys.argv[1]); import ra_common; sys.argv = sys.argv[2:]; "
             "runpy.run_path(sys.argv[0], run_name='__main__')")


def tool_argv(script, *args):
    """argv for subprocess: the root tool `script` with `args`, isolated (-I) like under sudo."""
    return [sys.executable, "-I", "-c", TOOL_BOOT, str(ROOTLIB), str(script), *args]


def add_wake_bot_src():
    """Put the wake-bot Lambda's src/ first on sys.path."""
    sys.path.insert(0, str(WAKE_BOT_SRC))


def approval_markup(data, label=None):
    """The reply_markup a tapped email/drive/app approval message carries: one button with `data`, labelled
    as the Lambda's handle_proposal labels that action (or `label`)."""
    import email_approval
    kind, letter = data.split(":")[:2]
    if label is None:
        label = email_approval.KINDS[kind]["labels"].get(letter, "?")
    return {"inline_keyboard": [[{"text": label, "callback_data": data}]]}


def stub_boto3():
    """A boto3 whose client() returns None, unless a real or fake one is already imported."""
    sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda *a, **k: None))


def write_provider(ra_root, name, body=""):
    """Write <ra_root>/providers/<name>/provider.sh and return its path."""
    path = pathlib.Path(ra_root) / "providers" / name / "provider.sh"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path
