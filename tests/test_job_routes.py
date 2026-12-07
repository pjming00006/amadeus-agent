"""Offline tests for job routing (docs/architecture/routing.md): the root-owned rules file (ra_common/routes.py), root's
ra-routes (the owner's signed /routes set|reset, agent proposals approved by tap, turn provenance), the wake-bot's
/routes and its Approve / Discard kind, the bridge relay and /routes status, and lib/job_routes.py's resolution.
The bridge's email turns, scheduled tasks and agent-dev are tested with their own harnesses (test_mail_turns,
test_accounts). Fake Telegram and Lambda, no network, no AWS.
"""

import io
import json
import os
import pathlib
import shutil
import stat
import sys
import tempfile
import unittest
import zoneinfo
from dataclasses import replace
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import support
from support import ROOT, load_tool

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
import ra_common.activity  # noqa: E402
from ra_common import Failed, destinations, routes, turn  # noqa: E402

import job_routes  # noqa: E402
import named_profiles  # noqa: E402
from chat import email_relay  # noqa: E402
from ra_common import agent_profiles  # noqa: E402

KEY = support.SIGN_KEY
TZ = zoneinfo.ZoneInfo("America/Los_Angeles")
OWNER = "42"
PROVIDERS = ROOT / "host/providers"


def provider(name):
    return (PROVIDERS / name / "provider.sh").read_text()


def routes_activity():
    return [e for e in ra_common.activity.read_local(ra_common.activity.parse_since("1d")) if e["source"] == "routes"]


def root_actions():
    import glob
    out = []
    for f in sorted(glob.glob(os.path.join(support.TRACES, "actions", "*.jsonl"))):
        out += [json.loads(line) for line in pathlib.Path(f).read_text().splitlines()]
    return [e for e in out if e.get("tool") == "ra-routes"]


class RulesFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.file = self.tmp / "routing" / "routes.json"

    def write(self, text, mode=0o644):
        self.file.parent.mkdir(mode=0o755, exist_ok=True)
        self.file.write_text(text)
        self.file.chmod(mode)

    def test_missing_is_no_rules_and_a_round_trip_keeps_them(self):
        self.assertEqual(routes.load(str(self.file), os.getuid()), {"changed": 0, "rules": {}})
        state = {"changed": 5, "rules": {"email": {"agent": "deepseek", "account": "main", "changed": 5,
                                                   "by": "telegram:42", "via": "command"}}}
        self.write(routes.dump(state))
        self.assertEqual(routes.load(str(self.file), os.getuid()), state)

    def test_damaged_or_foreign_files_are_never_read_as_no_rules(self):
        for text in ("{not json", json.dumps({"v": 2, "rules": {}}),
                     json.dumps({"v": 1, "rules": {"chat": {"agent": "x", "account": "main", "changed": 1}}}),
                     json.dumps({"v": 1, "rules": {"email": {"agent": "Bad!", "account": "main", "changed": 1}}})):
            self.write(text)
            with self.assertRaises(Failed, msg=text):
                routes.load(str(self.file), os.getuid())
        self.write(routes.dump({"changed": 1, "rules": {}}), mode=0o666)
        with self.assertRaisesRegex(Failed, "not writable by others"):
            routes.load(str(self.file), os.getuid())
        self.write(routes.dump({"changed": 1, "rules": {}}))
        with self.assertRaisesRegex(Failed, "owned by root"):
            routes.load(str(self.file), os.getuid() + 1)  # someone else's file
        with self.assertRaises(job_routes.RouteError):
            job_routes.load(str(self.file), owner=os.getuid() + 1)

    def test_support_rules_come_from_provider_sh(self):
        P = routes.support_problem
        self.assertIsNone(P("email", "deepseek", "main", provider("deepseek")))
        self.assertEqual(P("dev", "deepseek", "main", provider("deepseek")), "deepseek doesn't run dev jobs")
        solo = "provider_chat() {\n  :\n}\n"  # no ACCOUNT_ENV line: personal only
        self.assertEqual(P("email", "solo", "alt", solo), "solo has only the main account")
        self.assertEqual(P("email", "mute", "main", "provider_status() { :; }\n"),
                         "mute can't run headless (no provider_chat)")
        self.assertIsNone(P("dev", "codex", "alt", provider("codex")))
        self.assertEqual(P("email", "nope", "main", None), "no agent named nope on this host")
        self.assertIsNone(P("chat", "claude", "main", provider("claude")))
        self.assertIn("unknown account", P("task", "claude", "team", provider("claude")))
        self.assertTrue(job_routes.dev_capable("claude"))
        self.assertFalse(job_routes.dev_capable("deepseek"))


class ResolveTest(unittest.TestCase):
    """Each field on its own: explicit > the rule (the account only with the rule's agent) > the default."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        self.root = pathlib.Path(tmp)
        support.write_provider(self.root, "solo", "provider_chat() {\n  :\n}\n")
        for name in ("claude", "codex", "deepseek"):
            support.write_provider(self.root, name, provider(name))
        p = mock.patch.object(job_routes, "RA_ROOT", self.root)
        p.start()
        self.addCleanup(p.stop)

    def state(self, **rules):
        return {"changed": 1, "rules": {k: {"agent": a, "account": c, "changed": 1} for k, (a, c) in rules.items()}}

    def test_no_rule_keeps_the_default(self):
        sel = job_routes.resolve("email", "claude", state=self.state())
        self.assertEqual((sel.agent, sel.account, sel.strict), ("claude", "main", False))
        sel = job_routes.resolve("task", "claude", account="alt", state=self.state())
        self.assertEqual((sel.agent, sel.account, sel.account_source), ("claude", "alt", "explicit"))
        sel = job_routes.resolve("task", "claude", agent="solo", account="alt", state=self.state())
        self.assertEqual(sel.account, "main", "unrouted: as before, a provider without the account uses main")

    def test_rule_and_explicit_overrides(self):
        st = self.state(task=("codex", "alt"))
        sel = job_routes.resolve("task", "claude", inherited_account="main", state=st)
        self.assertEqual((sel.agent, sel.account, sel.agent_source, sel.account_source, sel.strict),
                         ("codex", "alt", "route", "route", True))
        sel = job_routes.resolve("task", "claude", agent="claude", inherited_account="alt", state=st)
        self.assertEqual((sel.agent, sel.account, sel.strict), ("claude", "alt", False))
        sel = job_routes.resolve("task", "claude", account="main", state=st)
        self.assertEqual((sel.agent, sel.account, sel.agent_source, sel.account_source), ("codex", "main", "route",
                                                                                          "explicit"))
        sel = job_routes.resolve("task", "claude", agent="codex", state=st)
        self.assertEqual((sel.account, sel.account_source, sel.strict), ("alt", "route", True))
        sel = job_routes.resolve("followup", "claude", state=st)
        self.assertFalse(sel.strict, "a rule is for its own kind only")

    def test_routed_mismatch_is_kept_so_it_fails_visibly(self):
        sel = job_routes.resolve("email", "claude", account="alt", state=self.state(email=("solo", "main")))
        self.assertEqual((sel.agent, sel.account), ("solo", "alt"))
        self.assertEqual(job_routes.problem(sel, ["claude", "solo"], check_login=False),
                         "solo has only the main account")
        ok = job_routes.resolve("email", "claude", state=self.state(email=("deepseek", "main")))
        self.assertIsNone(job_routes.problem(ok, ["claude", "deepseek"], check_login=False))
        self.assertEqual(job_routes.problem(ok, ["claude"], check_login=False), "deepseek isn't available on this host")
        with mock.patch.object(job_routes.accounts, "logged_in", lambda *a, **k: False):
            self.assertEqual(job_routes.problem(ok, ["deepseek"]), "DeepSeek Flash isn't logged in or ready")
        self.assertIsNone(job_routes.problem(job_routes.resolve("email", "claude", state=self.state()), []),
                          "unrouted: the caller's own checks and fallback")


    def test_ordered_suffix_off_list_empty_and_unset(self):
        chain = ["claude-alt", "deepseek-pro", "codex-main"]
        state = self.state()
        state["chain"] = chain
        ids = lambda: [s.candidate.id for s in job_routes.plan("email", "claude", state=state)]
        self.assertEqual(ids(), chain)
        state["rules"]["email"] = {"ref": "deepseek-pro"}
        self.assertEqual(ids(), chain[1:])
        state["rules"]["email"] = {"ref": "codex-main"}
        self.assertEqual(ids(), chain[2:])
        state["rules"]["email"] = {"ref": "deepseek-flash"}
        self.assertEqual(ids(), ["deepseek-flash", *chain])
        state["chain"] = []
        self.assertEqual(ids(), ["deepseek-flash"])
        state["rules"].clear()
        self.assertTrue(job_routes.plan("email", "claude", state=state)[0].ordered)
        self.assertEqual(ids(), ["claude-main"])
        del state["chain"]
        self.assertFalse(job_routes.plan("email", "claude", state=state)[0].strict)

    def test_profiles_rank_by_id_across_rename_and_shared_tuple(self):
        builtin = destinations.resolve(destinations.Ref("codex-main"))
        first, second = destinations.Ref("profile-a"), destinations.Ref("profile-b")
        registry = {**destinations.BUILTINS, first: replace(builtin, ref=first, name="First"),
                    second: replace(builtin, ref=second, name="Second")}
        state = {"chain": [first.id, second.id, "codex-main"], "rules": {"task": {"ref": second.id}}}
        for name in ("Second", "Renamed"):
            registry[second] = replace(registry[second], name=name)
            plan = job_routes.plan("task", "claude", state=state, registry=registry)
            self.assertEqual([(s.candidate.id, s.label()) for s in plan],
                             [(second.id, name), ("codex-main", "codex (main)")])
            ordered = job_routes.ordered([registry[second], registry[first], builtin], state["chain"])
            self.assertEqual([(d.ref.id, rank) for d, rank in ordered], list(zip(state["chain"], (1, 2, 3))))

    def test_modes_for_ranked_and_off_list_defaults(self):
        chain = ["claude-alt", "deepseek-pro", "codex-main"]
        for start, mode, expected in (
            ("deepseek-pro", "down", chain[1:]),
            ("deepseek-pro", "top", ["deepseek-pro", chain[0], chain[2]]),
            ("deepseek-pro", "none", ["deepseek-pro"]),
            ("codex-main", "down", ["codex-main"]),
            ("deepseek-flash", "down", ["deepseek-flash"]),
            ("deepseek-flash", "top", ["deepseek-flash", *chain]),
            ("deepseek-flash", "none", ["deepseek-flash"]),
        ):
            with self.subTest(start=start, mode=mode):
                state = {"chain": chain, "rules": {"email": {"ref": start, "mode": mode}}}
                plan = job_routes.plan("email", "claude", state=state)
                self.assertEqual([s.candidate.id for s in plan], expected)
                self.assertEqual({s.mode for s in plan}, {mode})
        state = {"chain": chain, "rules": {"task": {"ref": "claude-alt", "mode": "top"}}}
        plan = job_routes.plan("task", "claude", account="alt", state=state)
        self.assertEqual([s.candidate.id for s in plan if not s.blocked], ["claude-alt"])

    def test_binding_constraints_are_independent_of_inherited_work(self):
        chain = ["claude-alt", "deepseek-pro", "codex-alt", "codex-main"]
        state = {"chain": chain, "rules": {}}
        plan = job_routes.plan("task", "claude", inherited_account="alt", state=state)
        self.assertEqual([s.destination.account for s in plan], ["alt", None, "alt", "main"])
        self.assertEqual((plan[1].settings.effective_alias, plan[1].account), ("deepseek-pro", "main"))
        plan = job_routes.plan("task", "claude", account="alt", state=state)
        self.assertEqual([s.candidate.id for s in plan if not s.blocked], ["claude-alt", "codex-alt"])
        plan = job_routes.plan("task", "claude", agent="deepseek", account="alt", state=state)
        self.assertTrue(all(s.blocked for s in plan))
        self.assertIn("no selectable account", job_routes.problem(plan[0]))
        plan = job_routes.plan("task", "claude", agent="deepseek", account="main", state=state)
        self.assertEqual([s.candidate.id for s in plan if not s.blocked], ["deepseek-pro"])
        state["rules"]["task"] = {"ref": "codex-main"}
        plan = job_routes.plan("task", "claude", agent="codex", account="alt", state=state)
        self.assertEqual([s.candidate.id for s in plan if not s.blocked], ["codex-alt"])

    def test_unqualified_default_uses_configured_alias_for_rank(self):
        state = self.state(email=("deepseek", "main"))
        state["chain"] = ["deepseek-flash", "deepseek-pro", "codex-main"]
        with mock.patch("host_config.settings", return_value={"deepseek_model_alias": "deepseek-pro"}):
            plan = job_routes.plan("email", "claude", state=state)
        self.assertEqual([s.candidate.id for s in plan], ["deepseek-pro", "codex-main"])

    def test_explicit_off_list_deepseek_uses_the_exact_host_alias(self):
        state = {"chain": ["claude-main", "codex-main"], "rules": {}}
        with mock.patch("host_config.settings", return_value={"deepseek_model_alias": "deepseek-pro"}):
            plan = job_routes.plan("task", "claude", agent="deepseek", inherited_account="alt", state=state)
        self.assertEqual([s.candidate.id for s in plan], ["deepseek-pro", *state["chain"]])
        self.assertEqual(plan[0].settings.effective_alias, "deepseek-pro")
        self.assertIsNone(plan[0].destination.account)
        self.assertTrue(all(s.blocked for s in plan[1:]))


class RaRoutesBase(unittest.TestCase):
    """ra-routes as root (is_root patched), its files in a temp dir, the Lambda in-process."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.rt = self.point(load_tool("ra-routes"))
        self.kind, self.detached, self.shown = None, False, []
        import email_approval
        import handler
        import routes as lambda_routes
        self.ea, self.h, self.lr = email_approval, handler, lambda_routes
        self.patch_tool()

    def point(self, rt):
        routing = os.path.join(self.tmp, "routing")
        for k, v in {"SECRETS_DIR": self.tmp, "STATE_DIR": os.path.join(self.tmp, "routes"), "ROUTES_DIR": routing,
                     "ROUTES_FILE": os.path.join(routing, "routes.json"), "PROVIDERS_DIR": str(PROVIDERS)}.items():
            setattr(rt, k, v)
        return rt

    def patch_tool(self):
        email_approval, handler, lambda_routes = self.ea, self.h, self.lr

        def invoke(payload):
            with mock.patch.object(handler, "telegram_send", self.capture_send), redirect_stdout(io.StringIO()):
                r = email_approval.handle_proposal(payload["routes_proposal"], "routes")
            if not r.get("ok"):
                raise self.rt.Refused(f"the Telegram bot didn't take it: {r.get('error')}")
            return r

        patches = [mock.patch.object(self.rt.files, "is_root", lambda: True),
                   mock.patch.object(self.rt.approval, "load_approval_key", lambda *a, **k: KEY),
                   mock.patch.object(self.rt, "invoke_bot", invoke),
                   mock.patch.object(self.rt.turn, "kind_of", lambda *a, **k: self.kind),
                   mock.patch.object(self.rt.turn, "detached", lambda *a, **k: self.detached),
                   mock.patch.object(self.rt.owner_tz, "zone", lambda *a: TZ),
                   mock.patch.object(email_approval, "approval_key", lambda: KEY),
                   mock.patch.object(lambda_routes, "approval_key", lambda: KEY),
                   mock.patch.dict(os.environ, {"SUDO_USER": "agent"})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def capture_send(self, chat_id, text, **extra):
        self.shown.append({"chat_id": chat_id, "text": text, **extra})
        return {"ok": True, "result": {"message_id": 5}}

    def run_it(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        # Each CLI call normally has its own process-local trace context.
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(sys, "stdin", io.StringIO(stdin or "")), \
                mock.patch.dict(ra_common.trace.TRACE, clear=True):
            code = self.rt.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def rules(self):
        return routes.load(self.rt.ROUTES_FILE, os.getuid())["rules"]

    def command(self, text, user=OWNER):
        """/routes ... typed in Telegram -> what the Lambda queued (or its reply)."""
        queued, replies = [], []
        h = self.h
        with mock.patch.object(h, "CHAT_QUEUE_URL", "https://sqs/q"), \
                mock.patch.object(h, "queue_for_bridge", lambda body: queued.append(body)), \
                mock.patch.object(h, "telegram_reply", lambda chat, text, **k: replies.append(text) or {"ok": 1}), \
                mock.patch.object(h, "send_to_bridge", lambda body: queued.append(body)), \
                mock.patch.object(h, "instance", lambda: {"State": {"Name": "running"}}), \
                redirect_stdout(io.StringIO()):
            self.lr.cmd_routes(text, int(user), user)
        return queued, replies

    def apply(self, token):
        code, out, err = self.run_it("--approval", stdin=json.dumps(token))
        return code, json.loads(out.strip().splitlines()[-1])


class OwnerCommandTest(RaRoutesBase):
    def test_set_list_reset_persist_and_are_atomic(self):
        (body,), _ = self.command("/routes set email deepseek")
        code, res = self.apply(body["routes_approval"])
        self.assertEqual(code, 0, res)
        self.assertEqual(res["text"].splitlines()[:3], ["🧭 Routing set", "Work: Fresh email turns",
                                                        "Runs on: deepseek"])
        st = os.stat(self.rt.ROUTES_FILE)
        self.assertEqual(oct(stat.S_IMODE(st.st_mode)), "0o644")
        self.assertEqual(oct(stat.S_IMODE(os.stat(self.rt.ROUTES_DIR).st_mode)), "0o755")
        self.assertEqual([n for n in os.listdir(self.rt.ROUTES_DIR)], ["routes.json"], "no temp file left")
        rule = self.rules()["email"]
        self.assertEqual((rule["agent"], rule["account"], rule["by"], rule["via"]),
                         ("deepseek", "main", "telegram:42", "command"))
        # A "restart" or deploy: a fresh copy of the tool and the host's reader see the same file.
        self.rt = self.point(load_tool("ra-routes"))
        self.patch_tool()
        self.assertEqual(self.rules()["email"]["agent"], "deepseek")
        sel = job_routes.resolve("email", "claude", state=job_routes.load(self.rt.ROUTES_FILE, owner=os.getuid()))
        self.assertEqual((sel.agent, sel.strict), ("deepseek", True))
        (body,), _ = self.command("/routes set task codex work")
        self.assertEqual(self.apply(body["routes_approval"])[0], 0)
        (body,), _ = self.command("/routes reset all")
        code, res = self.apply(body["routes_approval"])
        self.assertEqual((code, self.rules()), (0, {}))
        self.assertTrue(res["text"].startswith("🧭 Routing reset\nWork: All work"))
        events = [(e["action"], e["outcome"], e["actor"]) for e in routes_activity()]
        self.assertIn(("set", "done", "owner"), events)
        self.assertIn(("reset", "done", "owner"), events)
        self.assertEqual(root_actions()[-1]["action"], "routes.reset")

    def test_chain_and_exact_alias_commands(self):
        self.assertFalse(self.command("/routes set chain deepseek-pro deepseek-pro")[0])
        self.assertFalse(self.command("/routes set chain deepseek-pro", user="99")[0])
        for command in ("/routes set chain claude-alt deepseek-pro codex-main", "/routes set email deepseek pro"):
            (body,), _ = self.command(command)
            code, res = self.apply(body["routes_approval"])
            self.assertEqual(code, 0, res)
        state = self.rt.load_rules()
        self.assertEqual(state["chain"], ["claude-alt", "deepseek-pro", "codex-main"])
        self.assertEqual(state["rules"]["email"]["ref"], "deepseek-pro")
        self.assertIn("Fresh email turns: DeepSeek Pro · rank 2 · Fallback: down · ready",
                      job_routes.status_lines(state=state, check_login=False))
        for command, value in (("/routes set chain empty", []), ("/routes reset chain", None)):
            (body,), _ = self.command(command)
            self.assertEqual(self.apply(body["routes_approval"])[0], 0)
            self.assertEqual(self.rt.load_rules().get("chain"), value)
        (body,), _ = self.command("/routes set task deepseek work")
        code, res = self.apply(body["routes_approval"])
        self.assertEqual(code, 3)
        self.assertIn("no selectable account", res["text"])

    def test_signed_fallback_mode_and_chat_reset(self):
        (body,), _ = self.command("/routes set email deepseek pro top")
        token = body["routes_approval"]
        self.assertIn("signature is wrong", self.apply(dict(token, mode="none"))[1]["text"])
        self.assertIn("signature is wrong", self.apply({k: v for k, v in token.items() if k != "mode"})[1]["text"])
        self.assertEqual(self.apply(token)[0], 0)
        self.assertEqual((self.rules()["email"]["ref"], self.rules()["email"]["mode"]), ("deepseek-pro", "top"))
        (body,), _ = self.command("/routes set chat none")
        self.assertEqual(self.apply(body["routes_approval"])[0], 0)
        self.assertEqual(self.rules()["chat"]["mode"], "none")
        self.assertEqual(root_actions()[-1]["meta"]["mode"], "none")
        (body,), _ = self.command("/routes reset chat")
        self.assertEqual(self.apply(body["routes_approval"])[0], 0)
        self.assertNotIn("chat", self.rules())
        self.assertFalse(self.command("/routes set chat claude-alt top")[0])
        self.assertFalse(self.command("/routes set dev codex sideways")[0])

    def test_signed_local_alias_route_dispatches_fresh_mail(self):
        from chat import mail_turns, telegram_bridge as bridge
        from tracing import tracing

        for command in ("/routes set chain claude-alt local-luna", "/routes set email local-luna"):
            (body,), _ = self.command(command)
            code, result = self.apply(body["routes_approval"])
            self.assertEqual(code, 0, result)
        self.assertIn("Runs on: local · luna", result["text"])
        self.assertEqual(self.rules()["email"]["ref"], "local-luna")

        events = []
        batch = {"id": "mail-1", "forwards": [{"id": "m1", "kind": "direct", "subject": "Notes", "note": "test"}]}
        with mock.patch.object(job_routes, "ROUTES_FILE", self.rt.ROUTES_FILE), \
                mock.patch.object(job_routes, "OWNER_UID", os.getuid()), \
                mock.patch.object(mail_turns, "prompt", return_value="Handle the email"), \
                mock.patch.object(bridge.accounts, "logged_in", return_value=True), \
                mock.patch.object(bridge.accounts, "start_chat", return_value=mock.Mock(returncode=0)) as start, \
                mock.patch.object(bridge.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(bridge, "collect", return_value=('{"text":"NO_UPDATE","error":null}', "", False)), \
                mock.patch.object(bridge, "instructions", return_value=""), \
                mock.patch.object(tracing, "append", side_effect=lambda _, event: events.append(event)):
            mail_turns.run(bridge, support.FakeTelegram(), ["local", "claude"],
                           {"chat_id": 42, "user_id": 42, "mail": batch})
        start.assert_called_once()
        agent, binding, _, env, _ = start.call_args.args
        self.assertEqual((agent, binding, env["RA_MODEL"]), ("local", "main", "luna"))
        attempt, = [e for e in events if e["type"] == "turn"]
        self.assertEqual((attempt["destination_id"], attempt["account"]), ("local-luna", None))
        self.assertEqual(attempt["attempt_id"], env["RA_ATTEMPT_ID"])

    def test_replay_order_signature_and_support_are_checked(self):
        (old,), _ = self.command("/routes set email deepseek")
        (new,), _ = self.command("/routes set email claude")
        new["routes_approval"]["iat"] += 1  # a later command (re-signed below)
        new["routes_approval"]["exp"] += 1
        new["routes_approval"]["sig"] = self.lr.sign(KEY, new["routes_approval"])
        self.assertEqual(self.apply(new["routes_approval"])[0], 0)
        code, res = self.apply(old["routes_approval"])
        self.assertEqual(code, 3)
        self.assertIn("a newer routing change was made", res["text"])
        code, res = self.apply(new["routes_approval"])
        self.assertIn("used already", res["text"])
        forged = dict(new["routes_approval"], agent="codex")
        self.assertIn("signature is wrong", self.apply(forged)[1]["text"])
        (dev,), _ = self.command("/routes set dev deepseek")
        dev["routes_approval"]["iat"] += 5
        dev["routes_approval"]["exp"] += 5
        dev["routes_approval"]["sig"] = self.lr.sign(KEY, dev["routes_approval"])
        code, res = self.apply(dev["routes_approval"])
        self.assertEqual(code, 3)
        self.assertIn("deepseek doesn't run dev jobs", res["text"])
        self.assertEqual(self.rules()["email"]["ref"], "claude-main")
        self.assertNotIn("dev", self.rules())

    def test_lambda_only_the_owner_and_valid_commands(self):
        queued, replies = self.command("/routes set email deepseek", user="77")
        self.assertEqual(queued, [])
        self.assertIn("⛔ Not allowed", replies[0])
        self.assertEqual(self.h.who("77"), "system")
        for bad in ("/routes set chat deepseek", "/routes set email Deep!", "/routes set email deepseek team",
                    "/routes reset", "/routes frobnicate"):
            queued, replies = self.command(bad)
            self.assertEqual(queued, [], bad)
            self.assertTrue(replies[0].startswith("❓ Unknown /routes option"), bad)
        queued, replies = self.command("/routes")
        self.assertEqual(queued[0]["routes_status"], True)
        with mock.patch.object(self.h, "instance", lambda: {"State": {"Name": "stopped"}}):
            q, r = [], []
            with mock.patch.object(self.h, "CHAT_QUEUE_URL", "https://sqs/q"), \
                    mock.patch.object(self.h, "send_to_bridge", q.append), \
                    mock.patch.object(self.h, "telegram_reply", lambda chat, text, **k: r.append(text)):
                self.lr.cmd_routes("/routes status", 42, OWNER)
        self.assertEqual(q, [], "a stopped host isn't woken for a look")
        self.assertIn("unknown", r[0])

    def test_routes_is_in_the_menu_and_routed_here(self):
        import commands
        self.assertIn("routes", dict(commands.MENU))
        self.assertEqual(self.h.COMMANDS["routes"][0], self.h.LAMBDA)
        self.assertIn("routes", self.h.CALLBACKS)


class ProposalTest(RaRoutesBase):
    def tap(self, letter="a", text=None, label=None):
        shown = self.shown[-1]
        data = shown["reply_markup"]["inline_keyboard"][0][0 if letter == "a" else 1]["callback_data"]
        data = f"routes:{letter}:" + data.split(":", 2)[2]
        cq = {"id": "cq", "from": {"id": 42}, "data": data,
              "message": {"chat": {"id": 42}, "message_id": 5, "text": text or shown["text"],
                          "reply_markup": support.approval_markup(data, label)}}
        queued = []
        h = self.h
        with mock.patch.object(h, "CHAT_QUEUE_URL", "https://sqs/q"), \
                mock.patch.object(self.ea, "webhook_secret_now", lambda: "s"), \
                mock.patch.object(h, "queue_for_bridge", lambda body: queued.append(body)), \
                mock.patch.object(h, "answer_callback", lambda *a, **k: None), \
                mock.patch.object(h, "webhook_call", lambda *a, **k: {"ok": True}), \
                redirect_stdout(io.StringIO()):
            self.ea.handle_routes_callback(cq, {"x-telegram-bot-api-secret-token": "s"})
        return queued

    def test_approve_applies_exactly_the_shown_proposal_once(self):
        code, out, err = self.run_it("propose", "email", "deepseek")
        self.assertEqual(code, 0, err)
        self.assertIn("NOT changed yet: request", out)
        self.assertEqual(self.rules(), {}, "nothing changes before the tap")
        text = self.shown[-1]["text"]
        self.assertTrue(text.startswith("🧭 Change job routing? (request "), text)
        self.assertIn("Work: Fresh email turns\nNow: default\nNew: deepseek", text)
        self.assertTrue(text.endswith("Nothing changes until you tap Approve."))
        self.assertEqual([b["text"] for b in self.shown[-1]["reply_markup"]["inline_keyboard"][0]],
                         ["Approve", "Discard"])
        [edited] = self.tap(text=text.replace("deepseek", "codex"))  # signed, but not what root showed
        code, res = self.apply(edited["routes_approval"])
        self.assertEqual(code, 3)
        self.assertIn("isn't request", res["text"])
        self.assertEqual(self.rules(), {})
        [body] = self.tap()
        code, res = self.apply(body["routes_approval"])
        self.assertEqual(code, 0, res)
        self.assertEqual(self.rules()["email"]["via"][:9], "proposal:")
        code, res = self.apply(body["routes_approval"])
        self.assertEqual(code, 3)
        self.assertIn("already approved or discarded", res["text"])
        acts = [(e["action"], e["outcome"], e["actor"]) for e in routes_activity()]
        for want in (("request", "proposed", "agent"), ("set", "approved", "owner"), ("set", "done", "owner")):
            self.assertIn(want, acts)

    def test_discard_and_reset_proposals(self):
        self.run_it("propose", "task", "codex", "alt")
        [body] = self.tap("d")
        code, res = self.apply(body["routes_approval"])
        self.assertEqual(code, 0)
        self.assertTrue(res["text"].startswith("🗑 Routing proposal discarded"))
        self.assertEqual(self.rules(), {})
        os.makedirs(self.rt.ROUTES_DIR, mode=0o755, exist_ok=True)
        self.rt.save_rules({"changed": 1, "rules": {"task": {"agent": "codex", "account": "alt", "changed": 1}}})
        self.run_it("propose", "task", "--reset")
        self.assertIn("Now: codex (alt)\nNew: default", self.shown[-1]["text"])
        [body] = self.tap()
        self.assertEqual(self.apply(body["routes_approval"])[0], 0)
        self.assertEqual(self.rules(), {})

    def test_mode_is_part_of_the_proposal_preview_and_approved_change(self):
        code, _, err = self.run_it("propose", "task", "codex", "alt", "none")
        self.assertEqual(code, 0, err)
        text = self.shown[-1]["text"]
        self.assertIn("New: codex (alt)\nFallback: none", text)
        [body] = self.tap(text=text.replace("Fallback: none", "Fallback: top"))
        self.assertEqual(self.apply(body["routes_approval"])[0], 3)
        [body] = self.tap()
        self.assertEqual(self.apply(body["routes_approval"])[0], 0)
        self.assertEqual(self.rules()["task"]["mode"], "none")
        self.assertEqual(self.run_it("propose", "chat", "top")[0], 0)
        self.assertIn("Now: down\nNew: top", self.shown[-1]["text"])
        [body] = self.tap()
        self.assertEqual(self.apply(body["routes_approval"])[0], 0)
        self.assertEqual(self.rules()["chat"]["mode"], "top")

    def test_exact_local_alias_proposal(self):
        code, _, err = self.run_it("propose", "task", "local-luna")
        self.assertEqual(code, 0, err)
        self.assertIn("New: local · luna", self.shown[-1]["text"])
        [body] = self.tap()
        code, result = self.apply(body["routes_approval"])
        self.assertEqual(code, 0, result)
        self.assertEqual(self.rules()["task"]["ref"], "local-luna")

    def test_chain_preview_approve_and_stale_before_order(self):
        self.rt.save_rules({"changed": 0, "rules": {}, "chain": ["codex-alt", "claude-main"]})
        code, _, _ = self.run_it("propose", "chain", "deepseek-pro", "codex-alt")
        self.assertEqual(code, 0)
        self.assertIn("Now: 1. codex (alt) → 2. claude (main)\nNew: 1. DeepSeek Pro → 2. codex (alt)",
                      self.shown[-1]["text"])
        self.assertEqual(self.rt.load_rules()["chain"], ["codex-alt", "claude-main"])
        [body] = self.tap()
        self.assertEqual(self.apply(body["routes_approval"])[0], 0)
        self.assertEqual(self.rt.load_rules()["chain"], ["deepseek-pro", "codex-alt"])

        self.assertEqual(self.run_it("propose", "chain", "--reset")[0], 0)
        self.rt.save_rules({"changed": 1, "rules": {}, "chain": []})
        [body] = self.tap()
        code, res = self.apply(body["routes_approval"])
        self.assertEqual(code, 3)
        self.assertIn("chain changed", res["text"])
        self.assertEqual(self.rt.load_rules()["chain"], [])
        self.kind = "mail"
        self.assertEqual(self.run_it("propose", "chain", "deepseek-pro")[0], 3)

    def test_untrusted_turns_cant_even_propose(self):
        for kind in ("mail", "peer_mail", "task", "followup", "jobfail"):
            self.kind = kind
            code, out, err = self.run_it("propose", "email", "deepseek")
            self.assertEqual(code, 3, kind)
            self.assertIn("can't be proposed from a turn started by", err)
            self.assertIn("/routes", err)
        self.kind, self.detached = None, True
        code, out, err = self.run_it("propose", "email", "deepseek")
        self.assertEqual(code, 3)
        self.assertIn("detached", err)
        self.assertEqual(self.shown, [], "no card reached the owner")
        self.assertEqual(root_actions()[-2]["reason"], "untrusted_turn")

    def test_unsupported_proposals_and_limits(self):
        code, _, err = self.run_it("propose", "dev", "deepseek")
        self.assertEqual(code, 3)
        self.assertIn("doesn't run dev jobs", err)
        self.assertEqual(self.run_it("propose", "email", "nope")[0], 3)
        self.assertEqual(self.run_it("propose", "all", "--reset")[0], 3)
        for _ in range(self.rt.MAX_PENDING):
            self.assertEqual(self.run_it("propose", "email", "deepseek")[0], 0)
        code, _, err = self.run_it("propose", "email", "deepseek")
        self.assertEqual(code, 3)
        self.assertIn("already waiting", err)

    def test_list(self):
        code, out, _ = self.run_it("list")
        self.assertEqual(code, 0)
        self.assertIn("Global chain: unset (legacy routing)", out)
        self.assertIn("Fresh email turns: default · Fallback: legacy", out)
        self.assertIn("Telegram chats: selected conversation · Fallback: legacy", out)

    def test_saved_modes_show_effective_fallback_when_chain_is_unset(self):
        state = {"changed": 0, "rules": {"email": {"ref": "claude-main", "mode": "top", "changed": 0},
                                         "chat": {"mode": "none", "changed": 0}}}
        self.rt.save_rules(state)
        code, out, err = self.run_it("list")
        self.assertEqual(code, 0, err)
        email = "Fallback: none (top when chain has destinations)"
        chat = "Fallback: legacy (none when chain has destinations)"
        self.assertIn(f"Fresh email turns: claude (main) · {email}", out)
        self.assertIn(f"Telegram chats: selected conversation · {chat}", out)
        lines = job_routes.status_lines(state=state, check_login=False)
        self.assertIn(f"Fresh email turns: claude (main) · strict · {email} · ready", lines)
        self.assertIn(f"Telegram chats: selected conversation · {chat}", lines)

    def test_empty_chain_disables_chat_fallback_in_both_displays(self):
        for mode in (None, "top", "down"):
            with self.subTest(mode=mode):
                rules = {"chat": {"mode": mode, "changed": 0}} if mode else {}
                state = {"changed": 0, "chain": [], "rules": rules}
                self.rt.save_rules(state)
                code, out, err = self.run_it("list")
                self.assertEqual(code, 0, err)
                line = "Telegram chats: selected conversation · Fallback: none"
                if mode:
                    line += f" ({mode} when chain has destinations)"
                self.assertIn(line, out.splitlines())
                self.assertIn(line, job_routes.status_lines(state=state, check_login=False))


class RelayTest(unittest.TestCase):
    def test_routes_bodies_run_at_once(self):
        self.assertTrue(email_relay.wanted({"routes_approval": {}, "chat_id": 1}))
        self.assertTrue(email_relay.wanted({"routes_status": True, "chat_id": 1}))
        calls = []

        def runner(argv, **kw):
            calls.append((argv, kw["input"]))
            return mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "text": "🧭 Routing set"}).encode(),
                             stderr=b"")

        tg = support.FakeTelegram()
        email_relay.run_routes_approval(tg, {"routes_approval": {"act": "routes"}, "chat_id": 42}, runner)
        self.assertEqual(calls[0][0], ["sudo", "-n", "/usr/local/bin/ra-routes", "--approval"])
        self.assertEqual(tg.texts()[-1], "🧭 Routing set")
        self.assertEqual(support.agent_actions("bridge.approval_relay")[-1]["meta"]["kind"], "routes_approval")

    def test_status_shows_rules_and_readiness(self):
        support.write_routes({"email": ("deepseek", "main"), "dev": ("codex", "alt")})
        self.addCleanup(support.write_routes, {})
        tg = support.FakeTelegram()
        with mock.patch.object(job_routes.accounts, "logged_in", lambda agent, account, root=None: agent == "deepseek"):
            email_relay.run_routes_status(tg, {"routes_status": True, "chat_id": 42}, agents=["claude", "deepseek"])
        lines = tg.texts()[-1].splitlines()
        self.assertEqual(lines[:5], ["🧭 Job routing", "Fresh email turns: DeepSeek Flash · strict · Fallback: none · ready",
                                     "Scheduled tasks: default · Fallback: legacy", "Follow-ups: default · Fallback: legacy",
                                     "New dev jobs: codex (alt) · strict · Fallback: none · ⚠️ codex isn't available on this host"])
        pathlib.Path(job_routes.ROUTES_FILE).write_text("junk")
        email_relay.run_routes_status(tg, {"routes_status": True, "chat_id": 42}, agents=[])
        self.assertTrue(tg.texts()[-1].startswith("❌ Routing rules unreadable"))
        self.assertEqual(support.agent_actions("route.status")[-1]["reason"], "unreadable")

    def test_status_resolves_active_profiles_and_local_aliases_and_shows_retired_references(self):
        target = destinations.BUILTINS[destinations.Ref("claude-main")]
        active = agent_profiles.new_profile("Research", target, {}, {})
        retired = replace(agent_profiles.new_profile("Old", target, {}, {active.id: active}), retired=True)
        profiles = {p.id: p for p in (active, retired)}
        state = {"rules": {"email": {"ref": active.id}, "task": {"ref": "local-luna"},
                           "followup": {"ref": retired.id}},
                 "chain": [active.id, "local-luna", retired.id, "claude-main"]}
        tg = support.FakeTelegram()
        with mock.patch.object(job_routes, "load", return_value=state), \
                mock.patch.object(named_profiles, "load", return_value=profiles) as load, \
                mock.patch.object(job_routes.accounts, "logged_in", return_value=True):
            email_relay.run_routes_status(tg, {"routes_status": True, "chat_id": 42}, agents=["claude", "local"])
        load.assert_called_once()
        lines = tg.texts()[-1].splitlines()
        self.assertIn("Fresh email turns: Research · rank 1 · Fallback: down · ready", lines)
        self.assertIn("Scheduled tasks: local · luna · rank 2 · Fallback: down · ready", lines)
        self.assertIn(f"Follow-ups: {retired.id} · rank 3 · Fallback: down · ⚠️ destination isn't registered", lines)
        self.assertIn(f"Global chain: 1. Research → 2. local · luna → 3. {retired.id} → 4. claude (main)", lines)
        self.assertIn("⚠️ Research: unavailable for dev jobs", lines)
        self.assertIn("⚠️ local · luna: unavailable for dev jobs", lines)
        self.assertIn(f"⚠️ Retired profile {retired.id}: Follow-ups, Global chain rank 3", lines)


class TurnKindTest(unittest.TestCase):
    """"mail" and "task" turns are recorded (no routing proposals from them) but never outrank the older kinds."""

    def test_new_kinds_never_outrank_followup_or_jobfail(self):
        recs = {"followup": {"kind": "followup", "pid": 10, "start": 1}, "task": {"kind": "task", "pid": 11, "start": 1}}
        with mock.patch.object(turn, "_matching", lambda *a: ([recs["task"]], [recs["followup"]])):
            self.assertEqual(turn.kind_of(1), "followup")
        with mock.patch.object(turn, "_matching", lambda *a: ([recs["task"]], [])):
            self.assertEqual(turn.kind_of(1), "task")
        self.assertIn("mail", turn.KINDS)
        self.assertNotIn("mail", turn.READ_ONLY)


if __name__ == "__main__":
    unittest.main()
