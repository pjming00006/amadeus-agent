"""The fallback invariant (host/lib/route_dispatch.py): every unattended entry point that runs an agent turn walks its
candidate chain through the one dispatcher. When candidate 1 refuses with safe_retry=quota, candidate 2 runs and its
reply is delivered. A new entry point (a routing kind, or a new caller of the dispatcher or its chain builders) fails
here until it is listed. Fake Telegram, fake provider_chat, no network, no AWS.
"""

import ast
import json
import pathlib
import shutil
import tempfile
import unittest
from unittest import mock

from support import notice_sender
import support
from support import ROOT, FakeTelegram

support.stub_boto3()
import job_routes  # noqa: E402
import route_dispatch  # noqa: E402
from chat import mail_turns, turn_core as tb  # noqa: E402
from devjobs import dev_job_routing, dev_jobs, job_failures  # noqa: E402
from ra_common import signed  # noqa: E402

OWNER = "42"
AGENTS = ["claude", "codex"]
CHAIN = ["claude-main", "codex-main"]
SECOND = "Reply from the second profile."
TRACE = "t_0123456789abcdef"


def run_agent(calls):
    """provider_chat as the bridge sees it: Claude refuses with a replay-safe quota, Codex answers."""
    def run(agent, session, text, chat_id=None, user_id=None, account=None, trace=None, **_):
        calls.append((agent, account))
        if agent == "claude":
            if trace is not None:
                trace.update(outcome="limited")
            return None, "claude error: quota", {"resets": None, "safe_retry": "quota"}
        if trace is not None:
            trace.update(outcome="ok")
        return "s-codex", SECOND, None
    return run


def unattended(entry):
    """Run one bridge entry point with the global chain CHAIN. -> (provider calls, Telegram texts)."""
    calls, tg = [], FakeTelegram(ids=True)
    tmp = pathlib.Path(tempfile.mkdtemp())
    try:
        with mock.patch.object(job_routes, "load", return_value={"chain": CHAIN, "rules": {}}), \
                mock.patch.object(job_routes.accounts, "logged_in", return_value=True), \
                mock.patch.object(tb, "run_agent", side_effect=run_agent(calls)), \
                mock.patch.object(tb, "default_agent", return_value="claude"), \
                mock.patch.object(tb.chat_decisions, "task_cancelled", return_value=False), \
                mock.patch.object(dev_jobs, "JOBS_DIR", tmp / "jobs"):
            (tmp / "jobs").mkdir()
            entry(tg)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return calls, tg.texts()


def task_entry(kind):
    def entry(tg):
        task = {"id": "t1234", "summary": "Check the news"} | ({"kind": kind} if kind != "task" else {})
        tb.run_task(notice_sender(tg), AGENTS, {"chat_id": OWNER, "user_id": OWNER, "text": "Check it.", "trace_id": TRACE}, task)
    return entry


def email_entry(tg):
    batch = mail_turns.parse(json.dumps({"v": 1, "id": "1795000000-0a1b2c3d", "forwards": [
        {"id": "m1", "received": "2026-11-23T10:00:00-08:00", "note": "Add this flight",
         "path": "/srv/agent/home/mail/archive/2026-11/m1"}]}))
    mail_turns.run(tb, notice_sender(tg), AGENTS, {"chat_id": OWNER, "user_id": OWNER, "mail": batch})


def jobfail_entry(tg, *, decide=False):
    job = {"id": "abc123", "repo": "r", "task": "Fix the loop.", "title": "Fix the loop", "agent": "claude",
           "account": "main", "chat_id": OWNER, "status": "failed", "created": dev_jobs.now_iso(),
           "finished": dev_jobs.now_iso(), "error": "usage limit", "route_id": CHAIN[0], "route_mode": "down",
           "route_remaining": CHAIN[1:]}
    if decide:
        findings = ["The loop ends too early."]
        job.update(status="done", verdict="needs_decision", decision={
            "kind": "final", "state": "waiting", "round": 3, "since": job["finished"],
            "findings": findings, "history": [{"round": rnd, "findings": findings} for rnd in (1, 2, 3)],
        })
    dev_jobs.save_job(job)
    job_failures.run(tb, notice_sender(tg), AGENTS,
                     {"chat_id": OWNER, "user_id": OWNER, "jobfail": {"job": job["id"], "decide": decide}})


def dev_entry(test, *, subscription=False):
    """A dev job uses its signed chain. A subscription review gets a fresh dev route."""
    tmp = pathlib.Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, tmp, True)
    job = {"id": "abcdef", "trace_id": TRACE, "repo": "r"}
    if subscription:
        job.update(signed.review_request(7, "a" * 40, "owner/repo"))
    else:
        job.update(agent="claude", account="main", route_id=CHAIN[0], route_mode="down",
                   route_remaining=CHAIN[1:], task="Change")
    for name in ("JOBS_DIR", "CLI_GUARD_DIR"):
        patch = mock.patch.object(dev_jobs, name, tmp / name.lower())
        patch.start()
        test.addCleanup(patch.stop)
    (tmp / "jobs_dir").mkdir()
    runner = dev_jobs.Runner(job, None, None)
    test.addCleanup(runner.logf.close)
    runner.dev_rules = "rules"
    calls = []

    def provider(agent, account, session, extra, root):
        calls.append((agent, account))
        proc = mock.Mock(returncode=1 if agent == "claude" else 0)
        reply = ({"error": "quota", "limited": True, "safe_retry": "quota"} if agent == "claude"
                 else {"session_id": "s", "text": SECOND})
        proc.communicate.return_value = json.dumps(reply), ""
        return proc

    with mock.patch.object(dev_jobs.accounts, "start_chat", side_effect=provider), \
            mock.patch.object(dev_job_routing, "route_problem", return_value=(None, None)):
        _, text = runner.agent_turn(None, job["task"], tmp, "rules", readonly=subscription)
    return calls, [text]


# Every unattended entry point: kind -> how to run it. Keys must cover job_routes.KINDS and CHAIN_ONLY.
ENTRIES = {
    "task": lambda test: unattended(task_entry("task")),
    "followup": lambda test: unattended(task_entry("followup")),
    "checkin": lambda test: unattended(task_entry("checkin")),
    "email": lambda test: unattended(email_entry),
    "jobfail": lambda test: unattended(jobfail_entry),
    "decision": lambda test: unattended(lambda tg: jobfail_entry(tg, decide=True)),
    "dev": dev_entry,
}

# Every call of the dispatcher or its chain builders in host/: (file, enclosing function, call) -> entry.
# "chat" runs only the chat's chosen profile and offers the next one (the owner taps Continue), by design.
CALL_SITES = {
    ("lib/chat/unattended_turn.py", "dispatch", "route_dispatch.dispatch"): (
        "task", "followup", "checkin", "email", "jobfail", "decision",
    ),
    ("lib/chat/unattended_turn.py", "run_task", "route_dispatch.plan"): ("task", "followup", "checkin"),
    ("lib/chat/mail_turns.py", "run", "route_dispatch.plan"): ("email",),
    ("lib/devjobs/job_failures.py", "run_decision", "route_dispatch.plan"): ("decision",),
    ("lib/devjobs/job_failures.py", "run", "route_dispatch.saved"): ("jobfail",),
    ("lib/devjobs/dev_job_routing.py", "first_turn", "route_dispatch.plan"): ("dev",),
    ("lib/devjobs/dev_job_routing.py", "first_turn", "route_dispatch.saved"): ("dev",),
    ("lib/devjobs/dev_job_routing.py", "first_turn", "route_dispatch.dispatch"): ("dev",),
    ("bin/agent-dev", "cmd_start", "route_dispatch.plan"): ("dev",),
    ("lib/chat/chat_turn.py", "dispatch", "route_dispatch.dispatch"): ("chat",),
}
# Callers of unattended_turn.run: each must be one of the listed entries.
UNATTENDED_RUN = {("lib/chat/mail_turns.py", "run"), ("lib/devjobs/job_failures.py", "run")}


def calls_in(path, names):
    """(enclosing function, "module.attr") for each call of module.attr in names."""
    tree = ast.parse(path.read_text())
    found = set()

    def walk(node, func):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, child.name)
                continue
            if (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                    and isinstance(child.func.value, ast.Name)):
                name = f"{child.func.value.id}.{child.func.attr}"
                if name in names:
                    found.add((func, name))
            walk(child, func)
    walk(tree, None)
    return found


def host_sources():
    host = ROOT / "host"
    for path in sorted([*host.glob("lib/**/*.py"), *host.glob("bin/*")]):
        if path.is_file() and (path.suffix == ".py" or path.read_text(errors="replace").startswith("#!/usr/bin/env python")):
            yield path.relative_to(host).as_posix(), path


class FallbackInvariantTest(unittest.TestCase):
    def test_every_entry_point_falls_back_after_a_safe_quota_refusal(self):
        for kind, run in ENTRIES.items():
            with self.subTest(kind=kind):
                calls, delivered = run(self)
                self.assertEqual(calls, [("claude", "main"), ("codex", "main")])
                self.assertTrue(any(SECOND in text for text in delivered), delivered)

    def test_subscription_review_falls_back_on_the_configured_dev_chain(self):
        with mock.patch.object(job_routes, "load", return_value={"chain": CHAIN, "rules": {}}), \
                mock.patch.object(dev_job_routing.host_config, "default_agent", return_value="claude"):
            calls, delivered = dev_entry(self, subscription=True)
        self.assertEqual(calls, [("claude", "main"), ("codex", "main")])
        self.assertEqual(delivered, [SECOND])

    def test_every_routing_kind_is_listed(self):
        self.assertEqual(set(ENTRIES), {*job_routes.KINDS, *job_routes.CHAIN_ONLY})

    def test_every_dispatcher_caller_is_listed(self):
        names = {"route_dispatch.dispatch", "route_dispatch.plan", "route_dispatch.saved"}
        found = {(rel, func, name) for rel, path in host_sources() for func, name in calls_in(path, names)}
        self.assertEqual(found, set(CALL_SITES), "list the new entry point in ENTRIES and CALL_SITES")
        covered = {kind for kinds in CALL_SITES.values() for kind in kinds}
        self.assertEqual(covered - {"chat"}, set(ENTRIES))

    def test_every_unattended_run_caller_is_listed(self):
        found = {(rel, func) for rel, path in host_sources()
                 for func, _ in calls_in(path, {"unattended_turn.run"})}
        self.assertEqual(found, UNATTENDED_RUN)


class DispatchTest(unittest.TestCase):
    """The dispatcher itself: skip, start, retry, terminal outcome, exhaustion and offer mode."""

    def candidates(self):
        return tuple(job_routes.ordered_candidates("task", job_routes.chain_candidates(CHAIN), job_routes.RA_ROOT,
                                                   None, mode="down"))

    def run_walk(self, outcomes, *, skip=(), **kw):
        attempts = []

        def check(sel):
            return route_dispatch.Skip("down", "not_ready") if sel.candidate.id in skip else {"id": sel.candidate.id}

        def attempt(sel, prepared, step):
            attempts.append(prepared["id"])
            step.started()
            return outcomes[sel.candidate.id]

        with mock.patch.object(job_routes.tracing, "write_action") as events, \
                mock.patch.object(route_dispatch.tracing, "write_action", events):
            result = route_dispatch.dispatch(self.candidates(), attempt, trace_id=TRACE, check=check, **kw)
        return result, attempts, [(c.args[1], c.args[2], c.args[3]) for c in events.call_args_list]

    def test_advances_only_on_a_safe_retry_reason(self):
        for retry, advances in (("quota", True), ("auth", True), ("capacity", True), ("timeout", False), (None, False)):
            with self.subTest(retry=retry):
                first = route_dispatch.Attempt("one", "error", "provider_error", retry=retry)
                result, attempts, _ = self.run_walk({CHAIN[0]: first, CHAIN[1]: route_dispatch.Attempt("two")})
                self.assertEqual(attempts, CHAIN if advances else CHAIN[:1])
                self.assertEqual(result.value, "two" if advances else "one")

    def test_skip_retry_and_exhaustion_events(self):
        quota = route_dispatch.Attempt(retry="quota", note="claude hit its usage limit")
        result, attempts, events = self.run_walk({CHAIN[1]: quota}, skip=(CHAIN[0],))
        self.assertIsNone(result.selection)
        self.assertEqual(attempts, CHAIN[1:])
        self.assertEqual(result.reasons, ["Skipped claude (main) · down", "claude hit its usage limit"])
        self.assertEqual(events, [("route.resolve", "skipped", "not_ready"), ("route.resolve", "started", None),
                                  ("route.resolve", "retry", "quota"),
                                  ("route.exhausted", "refused", "no_eligible_candidate")])

    def test_offer_mode_runs_only_the_first_and_returns_the_next(self):
        quota = route_dispatch.Attempt("one", retry="quota")
        result, attempts, events = self.run_walk({CHAIN[0]: quota}, offer=True)
        self.assertEqual(attempts, CHAIN[:1])
        self.assertEqual((result.next.candidate.id, result.next_index, result.attempt.value), (CHAIN[1], 1, "one"))
        self.assertNotIn("route.exhausted", [e[0] for e in events])

    def test_saved_chain_and_fresh_fallback(self):
        job = {"route_id": CHAIN[0], "route_remaining": CHAIN[1:], "route_mode": "top"}
        with mock.patch.object(route_dispatch.named_profiles, "load", return_value={}):
            saved = route_dispatch.saved(job, "jobfail")
            self.assertEqual([(s.kind, s.candidate.id, s.mode) for s in saved],
                             [("jobfail", CHAIN[0], "top"), ("jobfail", CHAIN[1], "top")])
            with mock.patch.object(job_routes, "load", return_value={"chain": CHAIN[::-1], "rules": {}}):
                for broken in ({}, {"route_id": "../x"}, {"route_id": CHAIN[0], "route_remaining": "codex"}):
                    fresh = route_dispatch.saved(broken, "jobfail", "claude")
                    self.assertEqual([s.candidate.id for s in fresh], CHAIN[::-1])


if __name__ == "__main__":
    unittest.main()
