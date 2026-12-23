"""Shared scaffolding for the offline tests: `import support` before importing host code.

- no __pycache__ inside host/ or the Lambda src/: Terraform zips those directories
- host/lib on sys.path (and the wake-bot Lambda src with add_wake_bot_src())
- stub_boto3(): modules that create boto3 clients at import time stay offline
- write_provider(): a fake host/providers/<name>/provider.sh under a temporary RA_ROOT
- ra_common.sandbox_net -> host/lib/sandbox_net.py (agentctl install copies it into the installed package)
- RA_TRACES -> a temporary dir (turn/action trace events), RA_TRACE_ID and RA_CHAT_ID removed
- ra_common.activity.ACTIVITY_DIR (the activity log's host half) -> a temporary dir
- RA_CLI_GUARD (a dev job's stub dir, also taken off PATH) removed
- RA_ACCOUNT and the CLIs' config-dir variables (set when the tests run from a alt-account chat
  turn on the host) are removed, so account defaults are the same everywhere
- lib/task_alerts.py: state files -> a temporary dir; send_email/list_tasks never run the real
  `sudo ra-email` / `agent-tasks list` unless a test passes its own runner (a failed task in a
  bridge test used to email the owner from every `make validate` on the host)
- lib/chat/transcript_record.py: transcript appends stay offline, outside the real root store; lib/chat/chat_handoff.py
  reads an empty temporary store (TRANSCRIPTS), never /srv/agent/transcripts
- lib/chat/mail_turns.py: spool dir and done-state -> temporary dirs (never /srv/agent/mail-turns or ~/.local)
- host_config.TF_PLUGIN_CACHE (the shared Terraform provider cache) -> a temporary dir
- lib/model_capabilities.py: observed context windows (WINDOWS) -> a temporary file
- lib/devjobs/job_failures.py: failed-job spool and done-state -> temporary dirs (a failing job in a test never
  queues an investigation on the host's bridge)
- lib/mcp_host/mcp_runtime.py: download progress stays out of unattended stderr and is available to test captures
- lib/chat/dev_chat.py (the /devchat setting), lib/chat/chat_titles.py (group titles seen) and lib/chat/overview.py
  (the pinned overview's message id and on/off) -> a temporary dir
- ra_common.awake (keep-awake holds, root's first-seen record, the idle override and config) -> a temporary dir
- ra_common.turn.TURNS_DIR (root's turn records) -> a temporary dir; lib/tracing/turn_record.py record() never runs the real
  `sudo ra-turn` (calls go to TURN_RECORDS) unless a test passes its own runner; its sign(), check_job(),
  and verify_job() run ra_common.signed in-process with SIGN_KEY (the turn's kind from live_turn records, as root would
  read it; root's kept job copies in SIGNED_COPIES, keep_signed(); every call's trace id in ROOT_CALLS), and
  signed_task() signs a request for the Lambda tests (they patch its approval_key to SIGN_KEY); kill_strays() finds
  nothing (never asks systemd or kills a real process, e.g. `make validate` run from the bridge's own service by
  pr_validate) unless a test passes its own finder (calls in STRAY_KILLS)
- add_wake_bot_src(): the Lambda's activity events go to LAMBDA_ACTIVITY, never S3
- agentctl_function(): one function of host/bin/agentctl as bash source
- load_tool(): a host/bin tool as a module; FakeTelegram, FakeBotAPI, FakeSSM, FakeGitHub: the shared test doubles
"""

import atexit
import contextlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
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

# Use legacy channel defaults unless a test supplies a switch file or flag.
from ra_common import instance_switches  # noqa: E402

_SWITCH_DIR = tempfile.TemporaryDirectory(prefix="ra-test-switches-")
instance_switches.PATH = pathlib.Path(_SWITCH_DIR.name) / "instance.json"
instance_switches.TELEGRAM_DISABLED = pathlib.Path(_SWITCH_DIR.name) / "telegram.disabled"
instance_switches.VAULT_IDENTITY = pathlib.Path(_SWITCH_DIR.name) / "vault-identity.json"

# agentctl install copies host/lib/sandbox_net.py into the installed ra_common (ra-app's egress proxy); here the
# repo's host/lib copy stands in for it, so `from ra_common import sandbox_net` gets the same module.
import sandbox_net as _sandbox_net  # noqa: E402

sys.modules.setdefault("ra_common.sandbox_net", _sandbox_net)
ra_common.sandbox_net = _sandbox_net

for _var in ("RA_ACCOUNT", "RA_ACCOUNT_DIR", "RA_DEFAULT_ACCOUNT_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "RA_TRACE_ID",
             "RA_CHAT_ID", "RA_PLATFORM", "RA_CONV_ID", "RA_TASK_KIND", "RA_TASK_ID", "RA_AGENT"):
    os.environ.pop(_var, None)

# Run by a dev job's agent (make validate), the tests inherit its CLI guard (lib/devjobs/dev_jobs.py
# ensure_cli_guard): drop it, so provider_chat tests see the same flags everywhere and the
# `codex execpolicy` test finds the real CLI (a local policy check, not an agent turn).
_guard = os.environ.pop("RA_CLI_GUARD", None)
if _guard:
    os.environ["PATH"] = os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep) if d != _guard)

# Keep routine download progress available to explicit captures and unittest's failure buffer.
from mcp_host import mcp_runtime  # noqa: E402

_mcp_log = mcp_runtime.log


def _log_mcp(msg):
    if not msg.startswith("downloading ") or sys.stderr is not sys.__stderr__:
        _mcp_log(msg)


mcp_runtime.log = _log_mcp

# Trace events (lib/tracing/tracing.py) from code under test go to a throwaway dir, never /srv/agent/traces.
TRACES = tempfile.mkdtemp(prefix="ra-traces-")
atexit.register(shutil.rmtree, TRACES, True)
os.environ["RA_TRACES"] = TRACES
ra_common.trace.TRACE_DIR = os.path.join(TRACES, "actions")  # the root tools' action events

# The owner's activity log, host half (ra_common.activity): a throwaway dir, never /srv/agent/activity.
import ra_common.activity  # noqa: E402

ACTIVITY = tempfile.mkdtemp(prefix="ra-activity-")
atexit.register(shutil.rmtree, ACTIVITY, True)
ra_common.activity.ACTIVITY_DIR = os.path.join(ACTIVITY, "host")
ra_common.activity.ACTIVITY_OWNER = os.geteuid()  # the reader trusts files the tests write

# The mail correspondent registry (ra_common.correspondents): a dir that doesn't exist, never the host's own
# /srv/agent/mail-rules (tests that need rules point it, or a tool's RULES_DIR, at their own).
import ra_common.correspondents  # noqa: E402

RULES = tempfile.mkdtemp(prefix="ra-rules-")
atexit.register(shutil.rmtree, RULES, True)
ra_common.correspondents.RULES_DIR = os.path.join(RULES, "none")

# Keep-awake holds and idle settings (ra_common.awake): throwaway paths, never the host's own holds dir (a test's
# hold would keep the real host up), root's first-seen record, override or config.
import ra_common.awake  # noqa: E402

AWAKE = tempfile.mkdtemp(prefix="ra-awake-")
atexit.register(shutil.rmtree, AWAKE, True)
ra_common.awake.HOLDS_DIR = os.path.join(AWAKE, "holds")
ra_common.awake.SEEN_FILE = os.path.join(AWAKE, "run/awake-seen.json")
ra_common.awake.OVERRIDE_DIR = os.path.join(AWAKE, "idle")
ra_common.awake.OVERRIDE_FILE = os.path.join(AWAKE, "idle/settings.json")
ra_common.awake.CONFIG_FILE = os.path.join(AWAKE, "config.json")

# The install's login accounts (ra_common.account_list): two neutral ones, never the host's own config.json.
# A test that needs another list writes its own file and points CONFIG_FILE (or a subprocess's RA_CONFIG) at it.
import ra_common.account_list  # noqa: E402

TEST_ACCOUNTS = ("main", "alt")
ACCOUNTS_CONFIG = os.path.join(AWAKE, "accounts-config.json")
with open(ACCOUNTS_CONFIG, "w", encoding="utf-8") as _f:
    json.dump({"settings": {"accounts": ",".join(TEST_ACCOUNTS)}}, _f)
ra_common.account_list.CONFIG_FILE = ACCOUNTS_CONFIG

# Root's turn records (ra_common.turn): a throwaway dir that doesn't exist yet, so no test sees a live record of
# the host (e.g. `make validate` from inside a read-only turn). The bridge's `sudo ra-turn begin` is recorded here.
import ra_common.turn  # noqa: E402
from tracing import turn_record  # noqa: E402

TURNS = tempfile.mkdtemp(prefix="ra-turns-")
atexit.register(shutil.rmtree, TURNS, True)
ra_common.turn.TURNS_DIR = os.path.join(TURNS, "turns")
TURN_RECORDS = []  # (kind, pid) the code under test asked root to record
_real_record = turn_record.record


def _record(kind, pid, run=None, origin=None, trace_id=None):
    if run is not None:
        return _real_record(kind, pid, run, origin, trace_id)
    TURN_RECORDS.append((kind, pid) if origin is None else (kind, pid, origin))
    return None


turn_record.record = _record
STRAY_KILLS = []  # trace id of every turn-end kill_strays() the code under test ran
_real_kill_strays = turn_record.kill_strays


def _kill_strays(trace_id=None, find=None, kill=None):
    if find is not None:
        return _real_kill_strays(trace_id, find, *(() if kill is None else (kill,)))
    STRAY_KILLS.append(trace_id)
    return 0


turn_record.kill_strays = _kill_strays

# Root's signatures (ra_common.signed, `sudo ra-turn sign/check`): in-process with a test key.
import ra_common.overrides  # noqa: E402
import ra_common.signed  # noqa: E402

SIGN_KEY = bytes(range(32))
ra_common.signed.SUB_CONFIG = os.path.join(AWAKE, "subscription-config.json")
with open(ra_common.signed.SUB_CONFIG, "w", encoding="utf-8") as _f:
    json.dump({"github_webhook_repos": ["o/r"]}, _f)


def isolated_sub_root(test, path):
    """Real ra-turn locks, private records and activity writer. Substitute only identity, paths and signing key."""
    from unittest import mock
    rt = load_tool("ra-turn")
    path = pathlib.Path(path)
    rt.SECRETS_DIR, rt.SUB_DIR, rt.SUB_LOCK = map(str, (path, path / "subs", path / "subs.lock"))
    rt.KEPT_DIR = str(path / "kept")
    rt.CHECKED_LOCK, rt.CHECKED_FILE = str(path / "lock"), str(path / "checked")
    rt.OVERRIDE_DIR, rt.OVERRIDE_LOCK = str(path / "overrides"), str(path / "overrides.lock")
    rt.FACTS_LOCK, rt.FACTS_FILE = str(path / "facts.lock"), str(path / "facts.json")
    rt.load_key = lambda: SIGN_KEY
    test.enterContext(mock.patch.object(rt.activity, "ACTIVITY_DIR", str(path / "activity")))
    test.enterContext(mock.patch.object(rt.turn, "sudo_caller", return_value=101))
    test.enterContext(mock.patch.object(rt.turn, "bridge_main_pid", return_value=101))
    return rt


def root_activity(test, path):
    """Run the real turn_record wrappers (`note sub`, `end sub`, `note job`, `note fact`, `sign override`,
    `verify override`) and the real ra-turn with its activity writer (under path/activity); only the sudo subprocess is
    faked: it checks the command and hands the request to ra-turn's own command. SIGNED_SUBS / SIGNED_COPIES / SIGNED_JOBS are root's records (copied in
    before each call and back after it). Every call is kept in ROOT_RUNS as (argv after ra-turn, request).
    The dev-job worker and the chat bridge are both process 101. -> ra-turn's module."""
    import io
    import subprocess
    import time
    from contextlib import redirect_stderr, redirect_stdout
    from unittest import mock
    from devjobs import loop_facts
    rt = isolated_sub_root(test, path)
    test.enterContext(mock.patch.object(rt.turn, "unit_main_pid", return_value=101))
    test.enterContext(mock.patch.object(rt.files, "is_root", return_value=True))
    test.enterContext(mock.patch.object(loop_facts, "BASE", str(pathlib.Path(path) / "activity")))
    ROOT_RUNS.clear()

    def prepare_sub(req):
        sid = req.get("id")
        if sid in SIGNED_SUBS:
            rt.write_sub(SIGNED_SUBS[sid])
        return sid

    def prepare_job(jid):
        rt.files.ensure_dir(rt.SECRETS_DIR)
        rt.files.ensure_dir(rt.KEPT_DIR)
        if jid in SIGNED_COPIES and not rt.kept_job_file(jid)[0]:
            rt.files.write_private(os.path.join(rt.KEPT_DIR, f"{jid}.json"), json.dumps(dict(SIGNED_COPIES[jid])))
        rt.files.write_private(rt.CHECKED_FILE, json.dumps({k: int(time.time()) for k in SIGNED_JOBS}))

    real_run = subprocess.run

    def sudo(argv, *args, input=None, env=None, **kw):
        if list(argv[:3]) != ["sudo", "-n", turn_record.RA_TURN]:
            return real_run(argv, *args, input=input, env=env, **kw)  # anything else (git) runs as it is
        verb, req = tuple(argv[3:]), json.loads(input)
        ROOT_RUNS.append((verb, req))
        sid = None
        if verb[1:] == ("sub",):
            sid = prepare_sub(req)
            if verb[0] == "note":
                ROOT_NOTES.append({"action": "pr_event", "sub": sid, "event": req.get("event"),
                                   "step": req.get("step"), "trace_id": req.get("trace_id"),
                                   **{k: v for k, v in req.items()
                                      if k not in ("id", "event", "step", "trace_id") and v is not None}})
        elif verb == ("note", "job"):
            prepare_job(req.get("id"))
        elif verb == ("note", "fact"):
            prepare_job(req.get("job"))
        trace_env = {"RA_TRACE_ID": (env or {}).get("RA_TRACE_ID")} if (env or {}).get("RA_TRACE_ID") else {}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, trace_env), redirect_stdout(out), redirect_stderr(err):
            code = rt.main(list(argv[3:]), io.BytesIO(input.encode()), int(time.time()))
        if sid in SIGNED_SUBS:
            SIGNED_SUBS[sid] = rt.read_sub(sid)
        return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())

    test.enterContext(mock.patch.object(turn_record.subprocess, "run", sudo))
    for name, real in (("note_sub", _real_note_sub), ("end_sub", _real_end_sub), ("note_job", _real_note_job),
                       ("note_fact", _real_note_fact), ("verify_override", _real_verify_override)):
        test.enterContext(mock.patch.object(turn_record, name, real))
    test.enterContext(mock.patch.object(turn_record, "sign", lambda what, *a, **k: (
        _real_sign if what == "override" else _sign)(what, *a, **k)))
    return rt


ROOT_RUNS = []  # root_activity: (ra-turn argv after the tool name, the request) of every sudo call


SIGNED_JOBS = {}  # job id -> when root's check let it run (the root-only dev-jobs-checked.json)
SIGNED_COPIES = {}  # job id -> root's kept copy of what it signed (the root-only dev-jobs-signed/<id>.json)
SIGNED_OVERRIDES = {}  # (clone, PR) -> root's record of its owner overrides (the root-only pr-overrides/)
SIGNED_SUBS = {}  # subscription id -> root's kept copy (the root-only pr-subscriptions/<id>.json)
ROOT_NOTES = []  # the activity lines root writes for PR subscriptions (ra-turn note sub, sign_granted)
ROOT_CALLS = []  # (verb, RA_TRACE_ID) of every sign/check/verify the code under test asked root for
_real_sign, _real_check_job, _real_verify_job = turn_record.sign, turn_record.check_job, turn_record.verify_job


def keep_signed(job, iat=0):
    """Root's kept copy of `job`, as `ra-turn sign job` leaves it (for a job a test saves straight to the queue)."""
    SIGNED_COPIES[job["id"]] = ra_common.signed.kept_copy(job, iat)


def _sign(what, obj, run=None, trace_id=None):
    if run is not None:
        return _real_sign(what, obj, run, trace_id)
    import time
    ROOT_CALLS.append((f"sign_{what}", trace_id))
    try:
        kind = ra_common.turn.kind_of(quiet=what == "sub")  # as ra-turn cmd_sign
        if what == "task":
            return (ra_common.signed.sign_task(SIGN_KEY, obj, kind, time.time(), task=ra_common.turn.task_of()),
                    None, False)
        if what == "sub":
            out = ra_common.signed.sign_sub(lambda: SIGN_KEY, obj, kind, time.time(), turn_record.in_bridge_turn(),
                                            lambda: _quota_approval.quota_values(None, "dev_review_rounds")[0])
            SIGNED_SUBS[out["id"]] = dict(out)
            return out, None, False
        if what == "override":
            where = obj["repo"], obj["pr"]
            out = ra_common.overrides.sign(SIGN_KEY, SIGNED_OVERRIDES.get(where), obj, time.time())
            SIGNED_OVERRIDES[where] = out
            return dict(out), None, False
        sub = None
        if kind == "prsub":  # ra-turn sign_granted: the grant checked and its use recorded under one lock
            rec = ra_common.turn.sub_of() or {}
            kept = SIGNED_SUBS.get(rec.get("id"))
            sub = dict(rec, kept=kept if kept and not kept.get("ended") else None)
            if "owner_continue" in obj:  # a loop extension: root's kept file of the job it continues
                sub.update(source=SIGNED_COPIES.get(obj["owner_continue"]), controlled=False)
        stamp = ra_common.signed.sign_job(SIGN_KEY, obj, kind, time.time(), sub)
        if sub and "owner_continue" in obj:
            SIGNED_SUBS[rec["id"]]["extended"] = {"job": obj["id"], "source": obj["owner_continue"],
                                                  "rounds": obj["max_rounds"]}
            SIGNED_SUBS[rec["id"]].setdefault("extend_decided", []).append(rec["head"])
            SIGNED_SUBS[rec["id"]].pop("eligible", None)
            ROOT_NOTES.append({"action": "loop_extend", "job": obj["id"], "sub": rec["id"], "pr": rec["pr"]})
        elif sub:
            SIGNED_SUBS[rec["id"]]["reviewed"] = SIGNED_SUBS[rec["id"]].get("reviewed", []) + [rec["head"]]
            ROOT_NOTES.append({"action": "pr_review", "job": obj["id"], "sub": rec["id"], "pr": rec["pr"]})
        keep_signed(obj, stamp["iat"])
        return stamp, None, False
    except ra_common.Refused as e:
        return None, str(e), True
    except ra_common.Failed as e:
        return None, str(e), False


def _check_job(job, run=None, trace_id=None, *, inspect_only=False):
    if run is not None:
        return _real_check_job(job, run, trace_id, inspect_only=inspect_only)
    import time
    ROOT_CALLS.append(("inspect_job" if inspect_only else "check_job", trace_id))
    try:
        jid = ra_common.signed.check_job(SIGN_KEY, job, int(time.time()), SIGNED_JOBS)
    except ra_common.Refused as e:
        return None, str(e), True
    if not inspect_only:
        SIGNED_JOBS[jid] = int(time.time())
    return True, None, False


def _verify_job(job, run=None, trace_id=None):
    if run is not None:
        return _real_verify_job(job, run, trace_id)
    ROOT_CALLS.append(("verify_job", trace_id))
    try:
        return ra_common.signed.check_retry(SIGNED_COPIES.get(job.get("id")), job), None, False
    except ra_common.Refused as e:
        return None, str(e), True


turn_record.sign, turn_record.check_job, turn_record.verify_job = _sign, _check_job, _verify_job


def _verify_sub(sub_id, run=None, trace_id=None, *, ended=False):
    ROOT_CALLS.append(("verify_sub", trace_id))
    try:
        kept = SIGNED_SUBS.get(sub_id)
        if not kept:
            raise ra_common.Refused("root has no copy of this subscription")
        if ended:
            if not kept.get("ended"):
                raise ra_common.Refused("the subscription has no confirmed ending")
            return {"id": sub_id, "chat_id": kept["origin"]["chat_id"], "ended": kept["ended"]}, None, False
        return dict(ra_common.signed.check_sub(SIGN_KEY, kept)), None, False
    except ra_common.Refused as e:
        return None, str(e), True


def _end_sub(sub_id, reason, run=None, trace_id=None):
    import time
    ROOT_CALLS.append(("end_sub", trace_id))
    if sub_id not in SIGNED_SUBS:
        return None, "root has no copy of this subscription", True
    already = "ended" in SIGNED_SUBS[sub_id]
    ended = SIGNED_SUBS[sub_id].setdefault("ended", {"at": int(time.time()), "reason": reason})
    return {"ok": True, "already": already, "ended": ended}, None, False


def _pin_sub(sub_id, pr, branch, run=None, trace_id=None, observation=None):
    ROOT_CALLS.append(("pin_sub", trace_id))
    try:
        kept = SIGNED_SUBS.get(sub_id)
        if not kept:
            raise ra_common.Refused("root has no copy of this subscription")
        ra_common.signed.check_sub(SIGN_KEY, kept)
        job = (SIGNED_COPIES.get((kept.get("bind") or {}).get("job")) or {}).get("job")
        kept["pin"] = ra_common.signed.pin_sub(kept, pr, branch, job)
        if observation:
            ra_common.signed.observe_sub(kept, observation, trace_id)
        return dict(kept), None, False
    except ra_common.Refused as e:
        return None, str(e), True


def _note_sub(sub_id, event, step, run=None, trace_id=None, **meta):
    ROOT_CALLS.append(("note_sub", trace_id))
    if sub_id not in SIGNED_SUBS:
        return None, "root has no copy of this subscription", True
    ROOT_NOTES.append({"action": "pr_event", "sub": sub_id, "event": event, "step": step, "trace_id": trace_id,
                       **{k: v for k, v in meta.items() if v is not None}})
    kept = SIGNED_SUBS[sub_id]  # as ra-turn cmd_note_sub: activation and loop.extend eligibility
    if event == "subscribed" or step == "delivered":
        kept["active"] = True
    claim = kept.get("eligible") or {}
    if step != "matched" and trace_id and claim.get("event") == "job" and claim.get("trace_id") == trace_id:
        kept.pop("eligible")
        if step in ("delivered", "silent") and claim["head"] not in kept.setdefault("extend_decided", []):
            kept["extend_decided"].append(claim["head"])  # a decline, recorded for that head
    elif step == "matched" and event == "job" and meta.get("job") and "loop.extend" in (kept.get("grants") or []):
        claim = ra_common.signed.eligible_job(kept, SIGNED_COPIES.get(meta["job"]), meta["job"], trace_id)
        if claim:
            kept["eligible"] = claim
    return {"ok": True}, None, False


JOB_NOTES = []  # the activity lines root writes for dev jobs (ra-turn note job): {"job", "event", "trace_id", ...}


def _note_job(job_id, event, run=None, trace_id=None, **meta):
    ROOT_CALLS.append(("note_job", trace_id))
    if job_id not in SIGNED_COPIES and event == "queued":
        return None, "root has no signed copy of this job", True
    JOB_NOTES.append({"job": job_id, "event": event, "trace_id": trace_id,
                      **{k: v for k, v in meta.items() if v is not None}})
    if event in ("done", "failed") and job_id in SIGNED_COPIES:  # root keeps the worker's finish snapshot
        import time
        finish = {k: meta[k] for k in ("phase", "head", "verdict", "pr") if meta.get(k) is not None}
        SIGNED_COPIES[job_id] = dict(SIGNED_COPIES[job_id], finished=True,
                                     # a second later than anything this fake root signed in the same second
                                     finish=dict(finish, event=event, at=int(time.time()) + 1))
    if event in ("done", "failed"):  # the `job finish` line Subscriptions read (root's, from its kept copy)
        from ra_common import activity as ra_activity
        from ra_common import activity_event, loop_events
        kept = (SIGNED_COPIES.get(job_id) or {}).get("job")
        if not kept:  # a test's job saved straight to the queue: its record stands in for root's copy
            from devjobs import job_failures
            kept = job_failures.load(job_id) or {}
        checked, _ = loop_events.checked_meta(meta)
        details = loop_events.job_details(kept, checked or {}, trace_id)
        action, outcome = loop_events.JOB_EVENTS[event]
        ra_activity.write_local(activity_event.make("job", action, outcome, job_id, "system", "", details),
                                str(FACT_LOG))
    return {"ok": True}, None, False


def _note_fact(kind, run=None, trace_id=None, **fields):
    """Root's `note fact` in-process: the same checks and details (ra_common/loop_events.py), written once per id
    to FACT_LOG. Job facts need root's kept copy (SIGNED_COPIES)."""
    from ra_common import activity as ra_activity
    from ra_common import activity_event, loop_events
    ROOT_CALLS.append(("note_fact", trace_id))
    req = dict(fields, kind=kind, trace_id=trace_id)
    kept = None
    if kind in loop_events.JOB_FACTS or (kind == loop_events.OVERRIDE_APPLIED and fields.get("job")):
        kept = (SIGNED_COPIES.get(fields.get("job")) or {}).get("job")
        if not kept:  # a test's job saved straight to the queue: its record stands in for root's copy
            from devjobs import job_failures
            kept = job_failures.load(fields.get("job"))
        if not kept:
            return None, "root has no signed copy of this job", True
    checked, bad = loop_events.checked_fact(req)
    if bad:
        return None, f"not a fact note ({bad})", True
    record = None
    if kept:
        checked.update(repo=kept["repo"], job=fields["job"])
    if kind in loop_events.OVERRIDE_FACTS:
        record = SIGNED_OVERRIDES.get((checked["repo"], checked["pr"]))
        if not record:
            return None, "root has no such owner override", True
        checked["decisions"] = len(record["findings"])
    fid = loop_events.fact_id(kind, checked["repo"], checked["pr"], checked.get("head"), checked.get("job"),
                              checked.get("round"), checked.get("override"))
    if fid in FACT_IDS:
        return {"ok": True, "fact": fid, "duplicate": True}, None, False
    source = "github" if kind in loop_events.GITHUB_FACTS else "job"
    ev = activity_event.make(source, kind, "done", checked.get("job") if source == "job" else None, "system",
                             f"{checked['repo']} #{checked['pr']}",
                             loop_events.fact_details(checked, fid, kept, trace_id, record))
    ra_activity.write_local(ev, str(FACT_LOG))
    FACT_IDS.add(fid)
    return {"ok": True, "fact": fid, "duplicate": False}, None, False


_real_note_sub, _real_end_sub, _real_note_job = turn_record.note_sub, turn_record.end_sub, turn_record.note_job
_real_note_fact = turn_record.note_fact
turn_record.verify_sub, turn_record.end_sub = _verify_sub, _end_sub
turn_record.pin_sub, turn_record.note_sub, turn_record.note_job = _pin_sub, _note_sub, _note_job
turn_record.note_fact = _note_fact


def _migrate_job(checkpoint, trace_id=None):
    """Handle worker startup cleanup locally. Migration tests supply their own checkpoint verifier."""
    return "no test migration configured" if checkpoint else None


turn_record.migrate_job = _migrate_job


def _verify_override(repo, pr, run=None, trace_id=None):
    return dict(SIGNED_OVERRIDES.get((repo, pr)) or {}), None, False


_real_verify_override = turn_record.verify_override
turn_record.verify_override = _verify_override


# Worker commands normally use sudo. Keep their state in memory for offline runner tests.
_real_root = turn_record._root
JOB_CONTROLS, JOB_REVIEWS, JOB_BOUNDARIES = {}, {}, {}


def _worker_root(argv, data, run=None, trace_id=None):
    if argv == ["boundary", "job"]:
        key, stage = (data["id"], data["trace_id"]), data["stage"]
        digest, reports = JOB_BOUNDARIES.get(key, (None, None))
        if ((stage in ("take", "verify", "repair") and reports != data["reports"])
                or (stage == "take" and digest != data["digest"])):
            return None, "no matching boundary", True
        if stage not in ("verify", "prepare"):
            JOB_BOUNDARIES[key] = (data["digest"] if stage == "arm" else None, data["reports"])
        return "", None, False
    if argv == ["review", "job"]:
        key = data["pr_key"]
        if data["record"]:
            JOB_REVIEWS[key] = data["digest"]
        elif JOB_REVIEWS.get(key) != data["digest"]:
            return None, "no matching review", True
        return "", None, False
    if argv in (["take", "job"], ["control", "job"]):
        key = data["id"], data["trace_id"]
        if argv[0] == "control":
            rounds = JOB_CONTROLS[key] = data["rounds"]
        elif data.get("now_only"):
            rounds = "now" if JOB_CONTROLS.get(key) == "now" else None
        elif data.get("stop_only") and JOB_CONTROLS.get(key) not in ("stop", "now"):
            rounds = None
        else:
            rounds = JOB_CONTROLS.pop(key, None)
        return json.dumps({"rounds": rounds}), None, False
    return _real_root(argv, data, run, trace_id)


turn_record._root = _worker_root


def agent_actions(action=None):
    """The action events named `action` the code under test wrote as the agent (TRACES/turns), oldest first."""
    out = []
    for f in sorted(pathlib.Path(TRACES, "turns").glob("*.jsonl")):
        out += [ev for ev in map(json.loads, f.read_text().splitlines()) if ev.get("action")
                and (action is None or ev["action"] == action)]
    return out


def signed_task(req, kind=None, now=None, task=None):
    """A task request as root would sign it for a turn of `kind` at `now` (for the Lambda's tests); task: a scheduled
    run's recorded task id (origin_task)."""
    import time
    return ra_common.signed.sign_task(SIGN_KEY, req, kind, time.time() if now is None else now, task=task)


@contextlib.contextmanager
def live_turn(kind, pid=None, cgroup=None, task=None):
    """A root record (ra_common.turn) of a live `kind` turn whose provider_chat is process `pid` (default: this test
    process, so everything it runs is part of that turn), as ra-turn would write it (task: a scheduled run's
    firing task id). Files owned by the test user count as root's meanwhile."""
    t = ra_common.turn
    pid = pid or os.getpid()
    start = t.proc_stat(pid)[1]
    os.makedirs(t.TURNS_DIR, 0o755, exist_ok=True)
    os.chmod(t.TURNS_DIR, 0o755)
    p = os.path.join(t.TURNS_DIR, f"{pid}-{start}.json")
    with open(p, "w") as f:
        ppid = t.proc_stat(pid)[0]
        json.dump({"v": 1, "kind": kind, "pid": pid, "start": start, "cgroup": cgroup, "parent": ppid,
                   "parent_start": t.proc_stat(ppid)[1], "at": 0, **({"task": task} if task else {})}, f)
    os.chmod(p, 0o644)
    old, t.ROOT_UID = t.ROOT_UID, os.geteuid()
    try:
        yield p
    finally:
        t.ROOT_UID = old
        os.unlink(p)
        if not os.listdir(t.TURNS_DIR):
            os.rmdir(t.TURNS_DIR)  # back to "no records" (the dir isn't root's)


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

    def send_email(subject, body, runner=None, *, trace_id=None):
        if runner is None:
            return TASK_EMAILS.append((subject, body))
        return real_send(subject, body, runner=runner, trace_id=trace_id)

    def list_tasks(runner=None):
        return [] if runner is None else real_list(runner=runner)

    task_alerts.send_email, task_alerts.list_tasks = send_email, list_tasks


_isolate_task_alerts()

# The shared Terraform provider cache (host_config.tf_plugin_cache, created on use by dev-job turns, the job
# runner's check and pr_validate): a throwaway dir, never ~/.cache/remote-agent/terraform-plugins.
import host_config as _host_config  # noqa: E402

TF_PLUGIN_CACHE = pathlib.Path(tempfile.mkdtemp(prefix="ra-tf-cache-"))
atexit.register(shutil.rmtree, TF_PLUGIN_CACHE, True)
_host_config.TF_PLUGIN_CACHE = TF_PLUGIN_CACHE

from chat import chat_handoff, transcript_record  # noqa: E402

transcript_record._append = lambda _payload, _trace_id: 0
TRANSCRIPTS = pathlib.Path(tempfile.mkdtemp(prefix="ra-transcripts-"))
atexit.register(shutil.rmtree, TRANSCRIPTS, True)
chat_handoff.STORE = TRANSCRIPTS  # empty: a profile switch carries nothing unless a test writes day files


def file_transcripts(test, root):
    """The protected transcript store as a plain directory under root, for one test: the bridge's records
    (transcript_record) land in today's day file and chat_handoff reads it, so a profile switch's next turn quotes
    the turns before it. -> that day file (the tests run within one day). A test may take the store away."""
    import time
    from unittest import mock

    store = pathlib.Path(root) / "transcripts"
    store.mkdir()
    day = store / (time.strftime("%Y-%m-%d", time.gmtime()) + ".jsonl")

    def append(payload, trace_id):
        if not store.exists():
            return 0
        with day.open("ab") as f:
            f.write(payload + b"\n")
        return 0

    test.enterContext(mock.patch.object(transcript_record, "_append", append))
    test.enterContext(mock.patch.object(chat_handoff, "STORE", store))
    return day


MAIL_TURNS = pathlib.Path(tempfile.mkdtemp(prefix="ra-mail-turns-"))
atexit.register(shutil.rmtree, MAIL_TURNS, True)


def _isolate_mail_turns():
    from chat import mail_turns  # host/lib

    mail_turns.CHAT = MAIL_TURNS / "mail-chat.json"
    mail_turns.SPOOL = MAIL_TURNS / "spool"
    mail_turns.DONE = MAIL_TURNS / "mail-turns.json"


_isolate_mail_turns()

JOB_FAILURES = pathlib.Path(tempfile.mkdtemp(prefix="ra-job-failures-"))
atexit.register(shutil.rmtree, JOB_FAILURES, True)


def _isolate_job_failures():
    from devjobs import job_failures  # host/lib

    job_failures.SPOOL = JOB_FAILURES / "spool"
    job_failures.DONE = JOB_FAILURES / "job-failures.json"
    from devjobs import loop_facts, pr_subscriptions
    pr_subscriptions.STATE = JOB_FAILURES / "pr-subscriptions.json"
    loop_facts.STATE = JOB_FAILURES / "loop-facts.json"
    loop_facts.BASE, loop_facts.OWNER = str(FACT_LOG), os.getuid()


FACT_LOG = JOB_FAILURES / "activity"  # the loop facts the in-process root writes (and pr_sub_feed reads)
FACT_IDS = set()  # root's ledger: each fact id once


def reset_facts():
    """A test's own fact log: the facts, root's ledger, the producer's PR state and its waiting job facts."""
    from devjobs import loop_facts
    shutil.rmtree(FACT_LOG, ignore_errors=True)
    FACT_IDS.clear()
    SIGNED_OVERRIDES.clear()
    loop_facts.STATE.unlink(missing_ok=True)
    loop_facts._pending.clear()
    loop_facts._cache.clear()


_isolate_job_failures()

CHAT_FILES = pathlib.Path(tempfile.mkdtemp(prefix="ra-chat-files-"))
atexit.register(shutil.rmtree, CHAT_FILES, True)


def _isolate_chat_files():
    """lib/chat/dev_chat.py's setting, lib/chat/chat_titles.py's cache and the open-loops board (lib/board/store.py):
    never the host's (a dev chat the owner set would send test jobs' messages elsewhere; the owner's board would
    put a block in front of every test turn's prompt)."""
    from chat import chat_titles  # host/lib
    from chat import chat_delivery  # host/lib
    from chat import dev_chat  # host/lib
    from chat import overview  # host/lib

    dev_chat.STATE = CHAT_FILES / "dev-chat.json"
    overview.STATE = CHAT_FILES / "overview.json"
    chat_titles.STATE = CHAT_FILES / "chat-titles.json"
    chat_delivery.REPORT_STATE = CHAT_FILES / "chat-fallback-reports.json"
    chat_titles.set_client(None)
    from board import store as board_store  # host/lib: every chat turn reads the open-loops board

    board_store.STORE = CHAT_FILES / "open-loops.json"


_isolate_chat_files()


def _isolate_chat_decisions():
    from chat import chat_decisions  # host/lib: any Bridge with an owner reads decisions after each poll

    from chat import chat_elsewhere  # the "[Feed …]" line reads the decision state's digest

    chat_decisions.DONE = JOB_FAILURES / "decisions.json"
    # Other tests' activity events end up in the shared digest: a chat turn's prompt gets no "[Feed …]"
    # line unless a test puts the real reader back (ELSEWHERE_STORED, tests/test_chat_elsewhere.py).
    global ELSEWHERE_STORED
    ELSEWHERE_STORED = chat_elsewhere.stored
    chat_elsewhere.stored = lambda path: []


_isolate_chat_decisions()

JOB_ROUTES = pathlib.Path(tempfile.mkdtemp(prefix="ra-routing-"))
atexit.register(shutil.rmtree, JOB_ROUTES, True)


def _isolate_job_routes():
    """lib/job_routes.py reads its rules from a throwaway dir this user owns, never /srv/agent/routing: no test runs
    on a routing rule unless it writes one (write_routes)."""
    import job_routes  # host/lib

    job_routes.ROUTES_FILE = str(JOB_ROUTES / "routing" / "routes.json")
    job_routes.OWNER_UID = os.getuid()


def write_routes(rules, changed=1, *, chain=None):
    """Isolated defaults and optional chain for the background router."""

    import job_routes
    from ra_common import routes

    p = pathlib.Path(job_routes.ROUTES_FILE)
    if not rules and chain is None:
        p.unlink(missing_ok=True)
        return
    p.parent.mkdir(mode=0o755, exist_ok=True)
    state = {"changed": changed, "rules": {
        k: dict(r, changed=changed) if isinstance(r, dict) else {"agent": r[0], "account": r[1], "changed": changed}
        for k, r in rules.items()
    }}
    if chain is not None:
        state["chain"] = chain
    p.write_text(routes.dump(state))
    p.chmod(0o644)


_isolate_job_routes()

CONTEXT_WINDOWS = pathlib.Path(tempfile.mkdtemp(prefix="ra-context-windows-"))
atexit.register(shutil.rmtree, CONTEXT_WINDOWS, True)


def _isolate_context_windows():
    """lib/model_capabilities.py keeps observed context windows per profile in a throwaway file, never the host's
    ~/.local/state/remote-agent/context-windows.json."""
    import model_capabilities  # host/lib

    model_capabilities.WINDOWS = CONTEXT_WINDOWS / "context-windows.json"


_isolate_context_windows()


def point_traces(mod):
    """A loaded root tool writes its action events under TRACES (ra_common.trace.TRACE_DIR, set above)."""
    assert ra_common.trace.TRACE_DIR == os.path.join(TRACES, "actions")
    return mod


def agentctl_function(name):
    """One function of host/bin/agentctl, as bash source (one-liner or `name() {` ... `}`)."""
    text = (ROOT / "host/bin/agentctl").read_text()
    m = re.search(rf"^{name}\(\) \{{.*?\}}$", text, re.M) or re.search(rf"^{name}\(\) \{{\n.*?\n\}}\n", text, re.M | re.S)
    if not m:
        raise AssertionError(f"{name} not found in agentctl")
    return m.group(0)


# Host-side quota readers use installed defaults in offline tests. Settings-specific tests
# exercise the real readers with local state and signed requests.
from ra_common import approval as _quota_approval, user_settings as _quota_settings  # noqa: E402

_quota_approval.quota_admission = lambda scope, *_: tuple(
    _quota_settings.REGISTRY[f"{scope}_{key}"].default for key in ("pending", "proposals")
)
_quota_approval.quota_values = lambda _env, *keys: tuple(_quota_settings.REGISTRY[key].default for key in keys)
real_operational_limit = _host_config.operational_limit
_host_config.operational_limit = lambda key, fallback=None: _quota_settings.REGISTRY[key].default


def load_tool(name):
    """host/bin/<name> (no .py suffix) as a fresh module, its action events under TRACES. A root tool's loader
    finds ra_common already imported from host/rootlib (above)."""
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(ROOT / "host/bin" / name))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return point_traces(mod)


# Import the repo's ra_common before the tool can load the host's copy, and isolate the instance policy.
TOOL_BOOT = """
import pathlib
import runpy
import sys

sys.path.insert(0, sys.argv.pop(1))
from ra_common import instance_switches

switch_dir = pathlib.Path(sys.argv.pop(1))
instance_switches.PATH = switch_dir / "instance.json"
instance_switches.TELEGRAM_DISABLED = switch_dir / "telegram.disabled"
instance_switches.VAULT_IDENTITY = switch_dir / "vault-identity.json"
runpy.run_path(sys.argv.pop(1), run_name="__main__")
"""


def tool_argv(script, *args):
    """Run a host or root tool in isolated mode with the test suite's local policy paths."""
    return [sys.executable, "-I", "-c", TOOL_BOOT, str(ROOTLIB), _SWITCH_DIR.name, str(script), *args]


LAMBDA_ACTIVITY = []  # events the wake-bot Lambda's activity.record() stored (never S3 in a test)


def add_wake_bot_src():
    """Put the wake-bot Lambda's src/ first on sys.path; its activity log goes to LAMBDA_ACTIVITY."""
    from ra_common import destinations
    from ra_common import grants
    sys.modules.setdefault("destinations", destinations)  # Terraform includes this source in the zip
    sys.modules.setdefault("grants", grants)  # likewise (ra_common/grants.py, zipped as grants.py)
    os.environ.setdefault("ACCOUNTS", ",".join(TEST_ACCOUNTS))  # Terraform passes agent_settings.accounts
    if str(WAKE_BOT_SRC) not in sys.path[:1]:
        sys.path.insert(0, str(WAKE_BOT_SRC))
    import activity  # the Lambda's (src/activity.py)

    activity.write = LAMBDA_ACTIVITY.append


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


# These offline shell pipelines use only the standard library. Avoid site
# initialization on every helper launch and keep the AWS SDK out of settings reads.
STDLIB_PYTHON = 'python3() { command python3 -S "$@"; }; '


def write_provider(ra_root, name, body=""):
    """Write <ra_root>/providers/<name>/provider.sh and return its path."""
    path = pathlib.Path(ra_root) / "providers" / name / "provider.sh"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


def release_job(job_id, kind, trace_id):
    """Tap the current /job release card."""
    from devjobs import dev_job_gates
    client = FakeTelegram(ids=True)
    dev_job_gates.send_release_card(notice_sender(client), 42, job_id)
    card = client.sent[0] if client.sent else {}
    return dev_job_gates.request_release({"token": job_id, "release_kind": kind, "trace_id": trace_id,
                                          "chat_id": 42, "message_id": card.get("ids", [None])[0],
                                          "card_text": card.get("text"), "card_label": "Release"})


def notice_sender(client):
    from chat.telegram_notices import TelegramNotices

    return TelegramNotices(client) if client is not None else None


class FakeTelegram:
    """telegram_api.Telegram: every send() recorded in .sent as a dict of its arguments. With ids=True it
    answers with message ids like the real one (.parts per send: a split reply), so the bridge indexes its
    replies as conversations; by default None (nothing indexed). download() serves `files`
    (file_id -> bytes; a missing id fails like getFile). refuse: {chat id (str): Telegram's refusal answer}, e.g.
    GONE: a send there records "ids": [], appends the answer to `errors` and returns []."""

    GONE = {"ok": False, "error_code": 403, "description": "Forbidden: bot was kicked from the group chat"}

    def __init__(self, files=None, ids=False, refuse=None):
        self.files, self.ids, self.refuse = files or {}, ids, refuse or {}
        self.sent = []  # {"chat_id", "text", "reply_to", "buttons", "markdown", "silent", "title", "ids"}
        self.next_id = 1000
        self.parts = 1

    def send(self, chat_id, text, reply_to=None, buttons=None, markdown=False, silent=False, title=None,
             errors=None, sent=None):
        refused = self.refuse.get(str(chat_id))
        ids = [] if refused else list(range(self.next_id, self.next_id + self.parts))
        self.next_id += len(ids)
        if sent is not None and self.ids:
            sent.extend({"id": i, "text": text, "html": markdown} for i in ids)
        self.sent.append({"chat_id": chat_id, "text": text, "reply_to": reply_to, "buttons": buttons,
                          "markdown": markdown, "silent": silent, "title": title, "ids": ids})
        if refused:
            if errors is not None:
                from chat.telegram_failures import decide
                errors.append(decide("create", refused))
            return []
        return ids if self.ids else None

    def texts(self):
        return [s["text"] for s in self.sent]

    def call(self, method, **params):
        """telegram_api.Telegram.call: recorded in .calls (created on first use) as (method, params). Answers from
        .answers (method -> a Bot API answer, or a callable(params) -> one); sendMessage: a new message id."""
        self.__dict__.setdefault("calls", []).append((method, params))
        answer = self.__dict__.get("answers", {}).get(method)
        if callable(answer):
            return answer(params)
        if answer is not None:
            return answer
        if method == "sendMessage":
            self.next_id += 1
            return {"ok": True, "result": {"message_id": self.next_id}}
        return {"ok": True, "result": True}

    def edit(self, chat_id, message_id, text):
        """telegram_api.Telegram.edit: recorded in .edits (created on first use) as (chat_id, message_id, text)."""
        self.__dict__.setdefault("edits", []).append((chat_id, message_id, text))
        return True

    def edit_text(self, chat_id, message_id, text, html=False, buttons=None, *, entities=None):
        """telegram_api.Telegram.edit_text: recorded in .text_edits (created on first use) as a dict of its
        arguments; refused (False) while .edit_ok is False."""
        self.__dict__.setdefault("text_edits", []).append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, "html": html, "buttons": buttons,
             **({"entities": entities} if entities is not None else {})})
        return self.__dict__.get("edit_ok", True)

    def edit_buttons(self, chat_id, message_id, buttons=None):
        """telegram_api.Telegram.edit_buttons: recorded in .button_edits as (chat_id, message_id, buttons)."""
        self.__dict__.setdefault("button_edits", []).append((chat_id, message_id, buttons))
        return True

    def last(self):
        """(text, buttons) of the newest message."""
        return self.sent[-1]["text"], self.sent[-1]["buttons"]

    def typing_while(self, chat_id, stop):
        stop.wait()

    def download(self, file_id, out, limit):
        if file_id not in self.files:
            raise ValueError("getFile failed: Bad Request: file not found")
        out.write(self.files[file_id])
        return len(self.files[file_id])


class SQSDeletes:
    """The bridge's SQS client for tests that call Bridge.dispatch directly: only deletes, recorded in .deleted."""

    def __init__(self):
        self.deleted = []

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)


class FakeBotAPI:
    """The wake-bot Lambda's telegram_bot.telegram_api(method, **params): every call recorded in .calls as
    (method, params); sendMessage answers with message ids 1, 2, ... (the call count). Group chats for the
    approval routing (email_approval.approval_chat): groups = {chat_id: [member user ids]} (the bot is one more
    member); getChatMember / getChatMemberCount on any other chat fail like Telegram's "chat not found"."""

    def __init__(self, groups=None):
        self.groups = groups or {}
        self.calls = []

    def __call__(self, method, **params):
        self.calls.append((method, params))
        chat = params.get("chat_id")
        if method in ("getChatMember", "getChatMemberCount"):
            if chat not in self.groups:
                return {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
            members = [str(u) for u in self.groups[chat]]
            if method == "getChatMemberCount":
                return {"ok": True, "result": len(members) + 1}
            status = "member" if str(params.get("user_id")) in members else "left"
            return {"ok": True, "result": {"status": status, "user": {"id": params.get("user_id")}}}
        if method == "answerCallbackQuery":
            return {"ok": True, "result": True}
        return {"ok": True, "result": {"message_id": len(self.calls)}}

    def sent(self, method="sendMessage"):
        """(chat_id, text) of every `method` call, in order."""
        return [(p.get("chat_id"), p.get("text")) for m, p in self.calls if m == method]


class ParameterNotFound(Exception):
    pass


class ParameterAlreadyExists(Exception):
    pass


class FakeSSM:
    """A boto3 SSM client over a dict of parameters. get_parameter calls are recorded in .calls as
    (Name, kwargs); a missing name raises ssm.exceptions.ParameterNotFound, as boto3 does."""

    ParameterNotFound = ParameterNotFound
    exceptions = types.SimpleNamespace(ParameterNotFound=ParameterNotFound,
                                       ParameterAlreadyExists=ParameterAlreadyExists)

    def __init__(self, params=None):
        self.params, self.calls = dict(params or {}), []

    def get_parameter(self, Name, **kw):
        self.calls.append((Name, kw))
        if Name not in self.params:
            raise ParameterNotFound(Name)
        return {"Parameter": {"Name": Name, "Value": self.params[Name]}}

    def put_parameter(self, Name, Value, Type, Overwrite=False):
        if Name in self.params and not Overwrite:
            raise ParameterAlreadyExists(Name)
        self.params[Name] = Value

    def delete_parameter(self, Name):
        if Name not in self.params:
            raise ParameterNotFound(Name)
        del self.params[Name]

    def get_parameters_by_path(self, Path, MaxResults=10, NextToken=None):
        names = sorted(n for n in self.params if n.startswith(Path + "/"))
        start = int(NextToken or 0)
        page = names[start:start + MaxResults]
        out = {"Parameters": [{"Name": n, "Value": self.params[n]} for n in page]}
        if start + MaxResults < len(names):
            out["NextToken"] = str(start + MaxResults)
        return out


class FakeGitHub:
    """github_auth.GitHub, the dev jobs' PR client: records every call in .calls, the newest instance in
    FakeGitHub.last. get_pr / open_pr_for / last_comment / open_prs answer from the class attributes (patch them per
    test); fail_comments makes the salvage comment fail, fail_body (an exception) every update_pr_body."""

    prs = {}  # number -> PR json
    by_head = {}  # branch -> PR json
    comment_text = None
    fail_comments = False
    open_list = []  # open_prs() (lib/devjobs/pr_sync.py)
    ready_times = {}  # PR number -> ready_for_review_times() (lib/devjobs/pr_sync.py)
    reviews = {}  # GitHub's review id -> get_review()
    head_sha = None  # optional lookup of the current remote branch tip
    last = None

    def __init__(self, auth=None, repo="owner/repo", fail_body=None):
        self.repo, self.calls, self.fail_body = repo, [], fail_body
        self.created_prs = {}
        FakeGitHub.last = self

    def open_pr(self, head, base, title, body):
        self.calls.append(("open_pr", head, base, title, body))
        pr = {"number": 7, "html_url": f"https://github.com/{self.repo}/pull/7", "body": body, "state": "open",
              "head": {"ref": head, "repo": {"full_name": self.repo}}, "base": {"ref": base}}
        self.created_prs[7] = pr
        return pr

    def update_pr_body(self, number, body):
        if self.fail_body:
            raise self.fail_body
        self.calls.append(("update_pr_body", number, body))

    def comment(self, number, body, *, commit_id=None):
        if self.fail_comments and body.startswith("**Dev job"):  # the salvage comment, not the reviews
            raise RuntimeError("GitHub POST /pulls/7/reviews: 502")
        self.calls.append(("comment", number, body, commit_id))

    def get_pr(self, number):
        self.calls.append(("get_pr", number))
        pr = (self.prs | self.created_prs)[number]
        if self.head_sha and pr.get("state") == "open":
            return {**pr, "head": {**pr["head"], "sha": self.head_sha(pr["head"]["ref"])}}
        return pr

    def get_review(self, number, review_id):
        return self.reviews[review_id]

    def open_pr_for(self, branch):
        self.calls.append(("open_pr_for", branch))
        return self.by_head.get(branch)

    def last_comment(self, number, skip=None):
        return self.comment_text

    def open_prs(self):
        self.calls.append(("open_prs",))
        return list(self.open_list)

    def ready_for_review_times(self, number):
        self.calls.append(("ready_for_review_times", number))
        return list(self.ready_times.get(number, []))

    def comments(self):
        return [c[2] for c in self.calls if c[0] == "comment"]

    def bodies(self):
        """(number, body) of every PR description update."""
        return [c[1:] for c in self.calls if c[0] == "update_pr_body"]
