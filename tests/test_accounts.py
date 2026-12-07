"""Offline tests for main/alt accounts (host/lib/accounts.py and its callers).

Env resolution per provider/account, provider.sh reading only the account dir, no hard-coded
~/.claude or ~/.codex left in host/, per-chat selection (/new [agent] [account], two chats on
two accounts), agent-dev / agent-tasks defaults, the dev-job and chat
env, the /agent and /usage labels, tg-send's refusal of work dirs. Fake CLIs in a temp HOME; no
network, no AWS.
"""

import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import support
from support import LIB, ROOT, FakeTelegram

support.stub_boto3()
import accounts  # noqa: E402
from devjobs import dev_jobs  # noqa: E402
from chat import chat_selection as cs  # noqa: E402
from chat import telegram_bridge as tb  # noqa: E402
import usage_limits as ul  # noqa: E402


class TempHome(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)


class EnvTest(TempHome):
    def test_personal_uses_the_default_dir_and_unsets_the_variable(self):
        base = {"PATH": "/bin", "CLAUDE_CONFIG_DIR": "/somewhere/else", "CODEX_HOME": "/x"}
        e = accounts.env("claude", "main", base=base, home=self.home)
        self.assertNotIn("CLAUDE_CONFIG_DIR", e, "personal must not set (or inherit) CLAUDE_CONFIG_DIR")
        self.assertEqual(e["RA_ACCOUNT"], "main")
        self.assertEqual(e["RA_ACCOUNT_DIR"], str(self.home / ".claude"))
        self.assertEqual(e["CODEX_HOME"], "/x", "only claude's own variable is touched")
        e = accounts.env("codex", "main", base=base, home=self.home)
        self.assertNotIn("CODEX_HOME", e)
        self.assertEqual(e["RA_ACCOUNT_DIR"], str(self.home / ".codex"))
        self.assertEqual(e["PATH"], "/bin")

    def test_work_sets_the_cli_variable(self):
        e = accounts.env("claude", "alt", base={}, home=self.home)
        self.assertEqual(e["CLAUDE_CONFIG_DIR"], str(self.home / ".claude-alt"))
        self.assertEqual(e["RA_ACCOUNT_DIR"], str(self.home / ".claude-alt"))
        self.assertEqual(e["RA_PERSONAL_DIR"], str(self.home / ".claude"))
        e = accounts.env("codex", "alt", base={}, home=self.home)
        self.assertEqual(e["CODEX_HOME"], str(self.home / ".codex-alt"))
        self.assertEqual(e["RA_ACCOUNT"], "alt")

    def test_bad_account_and_provider_without_accounts(self):
        with self.assertRaises(ValueError):
            accounts.env("claude", "other", base={}, home=self.home)
        root = self.home / "ra"
        support.write_provider(root, "plain", "provider_chat() { :; }\n")
        self.assertIsNone(accounts.spec("plain", root))
        self.assertEqual(accounts.accounts_of("plain", root), ("main",))
        e = accounts.env("plain", "main", base={"RA_ACCOUNT_DIR": "/stale"}, root=root)
        self.assertNotIn("RA_ACCOUNT_DIR", e)
        with self.assertRaises(ValueError):
            accounts.env("plain", "alt", base={}, root=root)

    def test_shell_env_matches(self):
        for acct in accounts.ACCOUNTS:
            script = accounts.shell_env("claude", acct, home=self.home)
            out = subprocess.run(["bash", "-c", f'{script}\necho "$RA_ACCOUNT|$RA_ACCOUNT_DIR|${{CLAUDE_CONFIG_DIR-unset}}"'],
                                 capture_output=True, text=True, env={"CLAUDE_CONFIG_DIR": "/inherited"}).stdout
            want = accounts.env("claude", acct, base={}, home=self.home)
            self.assertEqual(out.strip(), f"{acct}|{want['RA_ACCOUNT_DIR']}|{want.get('CLAUDE_CONFIG_DIR', 'unset')}")

    def test_cli(self):
        p = subprocess.run([sys.executable, "-I", str(LIB / "accounts.py"), "env", "codex", "alt"],
                           capture_output=True, text=True, env={"HOME": str(self.home)})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"export CODEX_HOME={self.home}/.codex-alt", p.stdout)
        p = subprocess.run([sys.executable, "-I", str(LIB / "accounts.py"), "env", "codex", "nope"],
                           capture_output=True, text=True, env={"HOME": str(self.home)})
        self.assertEqual(p.returncode, 1)
        self.assertIn("unknown account", p.stderr)

    def test_secret_paths_cover_both_logins(self):
        paths = accounts.secret_paths(self.home)
        for p in (".claude/.credentials.json", ".claude-alt", ".codex/auth.json", ".codex-alt"):
            self.assertIn(self.home / p, paths)


class StateTest(TempHome):
    def test_pick_and_from_env(self):
        self.assertEqual(accounts.pick("claude", "alt"), "alt")
        self.assertEqual(accounts.pick("claude", None), "main")
        self.assertEqual(accounts.pick("claude", "evil"), "main")
        with mock.patch.object(accounts, "spec", lambda provider, root=None: None):
            self.assertEqual(accounts.pick("plain", "alt"), "main", "provider without a alt account")
        self.assertEqual(accounts.from_env("codex", {"RA_ACCOUNT": "alt"}), "alt")
        self.assertEqual(accounts.from_env("codex", {}), "main")
        self.assertFalse(hasattr(accounts, "set_active"), "no host-wide active account any more")

    def test_service_account_from_config(self):
        self.assertEqual(accounts.service_account({"settings": {}}), "main")
        self.assertEqual(accounts.service_account({"settings": {"remote_control_account": "alt"}}), "alt")
        self.assertEqual(accounts.service_account({"settings": {"remote_control_account": "x"}}), "main")


class ProviderShellTest(TempHome):
    """provider.sh status/activity read only the account dir (fake claude/codex on PATH)."""

    def setUp(self):
        super().setUp()
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        for cli in ("claude", "codex"):
            f = bin_dir / cli
            f.write_text('#!/bin/bash\necho "fake ' + cli + ' ${CLAUDE_CONFIG_DIR:-${CODEX_HOME:-default}}"\n')
            f.chmod(0o755)
        patch = mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": f"{bin_dir}:/usr/bin:/bin"})
        patch.start()
        self.addCleanup(patch.stop)

    def run_fn(self, provider, account, fn):
        script = f". '{LIB}/common.sh'; . '{ROOT}/host/providers/{provider}/provider.sh'; {fn}"
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                              env=accounts.env(provider, account, home=self.home))

    def login(self, provider, account):
        d = accounts.config_dir(provider, account, self.home)
        d.mkdir(parents=True, exist_ok=True)
        (d / accounts.spec(provider)["credentials"]).write_text("{}")

    def test_status_per_account(self):
        for provider in ("claude", "codex"):
            self.login(provider, "main")
            self.assertEqual(self.run_fn(provider, "main", "provider_status").returncode, 0)
            p = self.run_fn(provider, "alt", "provider_status")
            self.assertEqual(p.returncode, 1, provider)
            self.assertIn("(alt): not logged in", p.stdout)
            self.login(provider, "alt")
            p = self.run_fn(provider, "alt", "provider_status")
            self.assertEqual(p.returncode, 0)
            self.assertIn(f"/.{provider}-alt", p.stdout, "the CLI ran with the work dir")

    def test_logged_in_helper(self):
        self.assertFalse(accounts.logged_in("claude", "alt"))
        self.login("claude", "alt")
        self.assertTrue(accounts.logged_in("claude", "alt"))
        with self.assertRaisesRegex(ValueError, "agentctl login codex --account alt"):
            accounts.require_logged_in("codex", "alt")

    def test_activity_reads_the_account_dir(self):
        d = self.home / ".codex-alt/sessions/2026"
        d.mkdir(parents=True)
        (d / "s.jsonl").write_text("{}")
        os.utime(d / "s.jsonl", (1_800_000_000, 1_800_000_000))
        self.assertEqual(self.run_fn("codex", "alt", "provider_last_activity").stdout.strip(), "1800000000")
        self.assertEqual(self.run_fn("codex", "main", "provider_last_activity").stdout.strip(), "")

    def test_status_without_the_helper_fails_loudly(self):
        script = f". '{LIB}/common.sh'; . '{ROOT}/host/providers/claude/provider.sh'; provider_status"
        p = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                           env={k: v for k, v in os.environ.items() if not k.startswith("RA_ACCOUNT")})
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("RA_ACCOUNT_DIR not set", p.stderr)

    def test_work_setup_links_shared_files_never_credentials(self):
        personal = self.home / ".claude"
        personal.mkdir()
        (personal / "settings.json").write_text('{"autoMemoryDirectory": "x"}')
        (personal / ".credentials.json").write_text("SECRET")
        (personal / "skills").mkdir()
        mem = self.home / "agent-memory/INSTRUCTIONS.md"
        mem.parent.mkdir()
        mem.write_text("rules")
        (personal / "CLAUDE.md").symlink_to(mem)
        work = self.home / ".claude-alt"
        work.mkdir(mode=0o700)
        p = self.run_fn("claude", "alt", "provider_account_setup")
        self.assertEqual(p.returncode, 0, p.stderr)
        for name in ("settings.json", "skills", "CLAUDE.md"):
            self.assertTrue((work / name).is_symlink(), name)
            self.assertEqual(os.readlink(work / name), str(personal / name))
        self.assertEqual((work / "CLAUDE.md").read_text(), "rules")
        self.assertFalse((work / ".credentials.json").exists())
        self.assertFalse((work / ".claude.json").exists())
        # Idempotent, and a no-op for personal.
        self.assertEqual(self.run_fn("claude", "alt", "provider_account_setup").returncode, 0)
        self.assertEqual(self.run_fn("claude", "main", "provider_account_setup").returncode, 0)
        self.assertFalse((personal / "settings.json").is_symlink())


class NoDirectAccessTest(unittest.TestCase):
    """No host code reads ~/.claude or ~/.codex directly: everything goes through lib/accounts.py.
    Allowed: the ACCOUNT_DIR= declaration in provider.sh, accounts.py itself (docstring), comments,
    and lib/shared-memory.sh (sets up the personal dirs the work dirs link to, and migrates them).
    host/skills/ is skipped: skills are instructions the agent reads (they may name its own paths)."""

    PATTERN = re.compile(r"(?<![\w.])\.(claude|codex)(?![\w-])")
    ALLOWED_FILES = {"host/lib/accounts.py", "host/lib/shared-memory.sh"}

    def test_grep(self):
        hits = []
        for path in sorted((ROOT / "host").rglob("*")):
            rel = str(path.relative_to(ROOT))
            if not path.is_file() or rel in self.ALLOWED_FILES or rel.startswith("host/skills/"):
                continue
            for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                code = line.strip()
                if code.startswith("#") or re.match(r"ACCOUNT_DIR=\.(claude|codex)$", code):
                    continue
                if self.PATTERN.search(line):
                    hits.append(f"{rel}:{n}: {code}")
        self.assertEqual(hits, [], "use lib/accounts.py (Python) or account_dir (provider.sh)")


class AgentctlRootSafetyTest(TempHome):
    """agentctl runs as root: Python only isolated (-I) and as the agent; the agent-controlled
    work dir is created as the agent and refused when it's a symlink."""

    TEXT = (ROOT / "host/bin/agentctl").read_text()

    def test_python_is_always_isolated(self):
        calls = re.findall(r"python3(?! -I)\b[^\n]*", self.TEXT)
        self.assertEqual([c for c in calls if not c.startswith(("python3 -I", "python3-"))], [])
        body = re.search(r"^accounts_py\(\) \{\n(.*?)^\}", self.TEXT, re.S | re.M).group(1)
        self.assertIn('sudo -u "$AGENT_USER" -H python3 -I', body)
        self.assertNotIn("HOME=", body)

    def agentctl(self, snippet):
        """Runs agentctl's functions (not its main) as the current user standing in for the agent."""
        src = self.TEXT.split('\ncase "${1:-}" in')[0]
        src = src.replace(". /etc/remote-agent/env", ":")
        src = re.sub(r"(?m)^RA_ROOT=.*$", f"RA_ROOT='{ROOT}/host'", src)
        src = re.sub(r"(?m)^AGENT_USER=.*$", 'AGENT_USER=$(id -un)', src)
        src = re.sub(r"(?m)^AGENT_HOME=.*$", f"AGENT_HOME='{self.home}'", src)
        return subprocess.run(["bash", "-c", src + "\n" + snippet], capture_output=True, text=True,
                              env={"HOME": str(self.home), "PATH": os.environ["PATH"]})

    def test_work_dir_created_as_agent_mode_700(self):
        p = self.agentctl("ensure_work_account codex")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.home / ".codex-alt"
        self.assertTrue(d.is_dir() and not d.is_symlink())
        self.assertEqual(d.stat().st_mode & 0o777, 0o700)
        d.chmod(0o755)
        self.assertEqual(self.agentctl("ensure_work_account codex").returncode, 0)
        self.assertEqual(d.stat().st_mode & 0o777, 0o700, "re-tightened")

    def test_symlinked_work_dir_is_refused(self):
        target = self.home / "elsewhere"
        target.mkdir(mode=0o755)
        (self.home / ".claude-alt").symlink_to(target)
        p = self.agentctl("ensure_work_account claude")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("is a symlink", p.stderr)
        self.assertEqual(target.stat().st_mode & 0o777, 0o755, "target untouched")
        self.assertEqual(list(target.iterdir()), [])


class ChatSelectionTest(TempHome):
    AGENTS = ["claude", "codex"]

    def test_parse_new(self):
        P = lambda t: cs.parse_new(t, self.AGENTS)  # noqa: E731
        self.assertEqual(P("/new"), (None, None, ""))
        self.assertEqual(P("/new codex work"), ("codex", "alt", ""))
        self.assertEqual(P("/new Work CODEX hello there"), ("codex", "alt", "hello there"))
        self.assertEqual(P("/new work"), (None, "alt", ""))
        self.assertEqual(P("/new claude what's up"), ("claude", None, "what's up"))
        self.assertEqual(P("/new work work stuff"), (None, "alt", "work stuff"), "each word kind once")
        self.assertEqual(P("/new personal claude codex"), ("claude", "main", "codex"))

    def test_choose_keeps_what_is_not_named(self):
        (self.home / ".claude-alt").mkdir()
        with mock.patch.object(pathlib.Path, "home", lambda: self.home):
            chat = {"agent": "claude", "account": "alt"}
            self.assertEqual(cs.choose(chat, self.AGENTS, None, None, "claude"), ("claude", "alt"))
            self.assertEqual(cs.choose(chat, self.AGENTS, None, "main", "claude"), ("claude", "main"))
            self.assertEqual(cs.choose({}, self.AGENTS, None, "alt", "claude"), ("claude", "alt"))
            with self.assertRaises(ValueError) as cm:  # no ~/.codex-alt
                cs.choose(chat, self.AGENTS, "codex", None, "claude")
            self.assertIn("sudo agentctl login codex --account alt", str(cm.exception))
            self.assertEqual(cs.choose(chat, self.AGENTS, "codex", "main", "claude"), ("codex", "main"))

    def test_agent_report(self):
        logins = {("claude", "main"), ("codex", "main"), ("claude", "alt")}
        text = cs.agent_report({"agent": "claude", "account": "alt", "session": "s"}, self.AGENTS, ["codex"],
                               {"claude": set(), "codex": set()}, lambda a, acct: (a, acct) in logins, "claude")
        self.assertTrue(text.startswith("🤖 Agents\nAgent: claude (alt)\nConversation: ongoing\nFallback: codex"), text)
        self.assertIn("claude: personal (logged in) · ▶ work (logged in)", text)
        self.assertIn("codex: main (logged in) · alt (not logged in)", text)

    def test_account_command_is_gone(self):
        self.assertNotIn("account", tb.COMMANDS)


class BridgeAccountTest(TempHome):
    def setUp(self):
        super().setUp()
        self.calls = []
        (self.home / ".claude-alt").mkdir()
        (self.home / ".codex-alt").mkdir()
        home = mock.patch.object(pathlib.Path, "home", lambda: self.home)
        home.start()
        self.addCleanup(home.stop)
        patches = {"STATE_FILE": self.home / "chats.json", "chat_agents": lambda: ["claude", "codex"],
                   "default_agent": lambda: "claude", "fallback_agents": lambda: ["codex"],
                   "logged_in": lambda agent, account=None: True, "run_agent": self.fake_agent}
        for k, v in patches.items():
            self.addCleanup(setattr, tb, k, getattr(tb, k))
            setattr(tb, k, v)
        self.tg, self.state = FakeTelegram(), {}

    def fake_agent(self, agent, session, text, chat_id=None, user_id=None, turn=None, images=(), account=None,
                   trace=None, task_kind=None, *, model=None, destination=None, ordered=False):
        self.calls.append((agent, session, account))
        return session or f"{agent}-{account}-s", f"hi from {account}", None

    def say(self, text, chat=1):
        tb.handle(self.tg, {"42"}, self.state, {"chat_id": chat, "user_id": "42", "text": text})

    def new(self, text, chat=1):
        return tb.new_conversation(self.state, str(chat), text, ["claude", "codex"])

    def test_two_chats_use_two_accounts_of_the_same_agent(self):
        self.assertEqual(self.new("/new claude work", chat=2), ("claude", "alt", ""))
        self.say("one", chat=1)
        self.say("two", chat=2)
        self.say("three", chat=1)
        self.say("four", chat=2)
        self.assertEqual(self.calls, [("claude", None, "main"), ("claude", None, "alt"),
                                      ("claude", "claude-main-s", "main"), ("claude", "claude-alt-s", "alt")])
        self.assertEqual(self.tg.texts()[-1], "[claude (alt)] hi from work")
        self.assertEqual(self.tg.texts()[-2], "hi from personal")

    def test_new_switches_account_and_keeps_it(self):
        self.say("personal secret")
        self.assertEqual(self.new("/new work"), ("claude", "alt", ""))
        self.assertNotIn("history", self.state["1"])
        self.say("q")
        self.assertEqual(self.calls[-1], ("claude", None, "alt"), "a personal session isn't resumed on work")
        self.assertEqual(self.new("/new codex"), ("codex", "alt", ""), "the account carries over")
        self.assertEqual(self.new("/new claude personal"), ("claude", "main", ""))

    def test_new_refuses_an_account_that_is_not_set_up_and_changes_nothing(self):
        (self.home / ".codex-alt").rmdir()
        self.say("hi")
        before = json.loads(json.dumps(self.state))
        with self.assertRaises(ValueError):
            self.new("/new codex work")
        self.assertEqual(self.state, before)

    def test_old_chat_state_without_account_is_personal(self):
        self.state["1"] = {"agent": "claude", "session": "old"}
        self.say("hi")
        self.assertEqual(self.calls, [("claude", "old", "main")])

    def test_handoff_keeps_the_account_and_history(self):
        self.new("/new claude work")
        self.say("work q")
        self.state["1"]["stalled"] = {"text": "q", "agent": "claude"}
        tb.switch_agent(self.tg, self.state, "1", {"chat_id": 1, "agent": "codex"}, ["claude", "codex"])
        self.assertIn("last 2 messages", self.tg.texts()[-2])
        self.assertEqual(self.calls[-1][::2], ("codex", "alt"))
        self.assertEqual(self.state["1"]["account"], "alt")

    def test_handoff_to_a_provider_without_the_account_drops_history(self):
        self.new("/new claude work")
        self.say("work secret")
        self.state["1"]["stalled"] = {"text": "q", "agent": "claude"}
        real = accounts.accounts_of
        with mock.patch.object(accounts, "accounts_of",
                               lambda p, root=accounts.RA_ROOT: ("main",) if p == "codex" else real(p, root)):
            tb.switch_agent(self.tg, self.state, "1", {"chat_id": 1, "agent": "codex"}, ["claude", "codex"])
        self.assertIn("last 0 messages", self.tg.texts()[-2])
        self.assertEqual(self.calls[-1][::2], ("codex", "main"))

    def test_fallback_offer_uses_the_chats_account(self):
        seen = []
        tb.logged_in = lambda agent, account="main": seen.append((agent, account)) or True
        self.assertEqual(tb.pick_fallback("claude", ["claude", "codex"], "alt"), ("codex", "alt"))
        self.assertEqual(seen, [("codex", "alt")])

    def test_task_uses_its_account(self):
        tb.run_task(self.tg, ["claude", "codex"], {"chat_id": 1, "user_id": "42", "text": "go"},
                    {"id": "t1", "summary": "s", "agent": "auto", "account": "alt"})
        tb.run_task(self.tg, ["claude", "codex"], {"chat_id": 1, "user_id": "42", "text": "go"},
                    {"id": "t2", "summary": "s", "agent": "auto"})
        self.assertEqual(self.calls, [("claude", None, "alt"), ("claude", None, "main")])
        self.assertIn("[claude (alt)] hi from work", self.tg.texts()[0])

    # ---- job routing (lib/job_routes.py): task / followup rules, explicit choices win field by field ----

    def routed(self, rules, logged_in=True):
        support.write_routes(rules)
        self.addCleanup(support.write_routes, {})
        p = mock.patch.object(accounts, "logged_in", lambda agent, account, root=None: logged_in)
        p.start()
        self.addCleanup(p.stop)

    def run_tasks(self, *tasks, agents=("claude", "codex")):
        for task in tasks:
            tb.run_task(self.tg, list(agents), {"chat_id": 1, "user_id": "42", "text": "go"}, task)
        return self.calls

    def test_ordered_followup_advances_only_on_safe_failures(self):
        support.write_routes({"followup": {"ref": "claude-alt"}},
                             chain=["codex-main", "claude-alt", "deepseek-pro", "codex-alt"])
        self.addCleanup(support.write_routes, {})
        task = {"id": "f239", "kind": "followup", "account_source": "inherited", "account": "alt"}
        called = []

        def run(agent, session, text, *args, **kwargs):
            called.append((agent, kwargs["account"], kwargs["model"], kwargs["task_kind"]))
            if agent == "claude":
                return None, "", {"resets": "5pm", "safe_retry": "quota"}
            return "pro-session", "Done.", None

        with mock.patch.object(accounts, "logged_in", return_value=True), mock.patch.object(tb, "run_agent", run):
            self.run_tasks(task, agents=("claude", "codex", "deepseek"))
        self.assertEqual(called, [("claude", "alt", None, "followup"),
                                  ("deepseek", None, "deepseek-pro", "followup")])
        self.assertIn("Ran on DeepSeek Pro", self.tg.texts()[-1])
        events = [e for e in support.agent_actions("route.resolve") if e["meta"].get("task_id") == "f239"]
        self.assertEqual([(e["outcome"], e["meta"]["candidate"]) for e in events],
                         [("started", "claude-alt"), ("retry", "claude-alt"),
                          ("started", "deepseek-pro"), ("ok", "deepseek-pro")])
        self.assertIsNone(events[-1]["meta"]["account"])
        self.assertEqual(events[-1]["meta"]["requested_alias"], "deepseek-pro")

    def test_ordered_task_legacy_work_skips_gateway_and_exhausts_suffix(self):
        support.write_routes({"task": {"ref": "deepseek-pro"}},
                             chain=["claude-alt", "deepseek-pro", "codex-main"])
        self.addCleanup(support.write_routes, {})
        with mock.patch.object(accounts, "logged_in", return_value=True):
            self.run_tasks({"id": "t239", "agent": "auto", "account": "alt"}, agents=("claude", "codex", "deepseek"))
        self.assertFalse(self.calls)
        text = self.tg.texts()[-1]
        self.assertIn("Global chain exhausted", text)
        self.assertIn("Skipped DeepSeek Pro · requires the alt account", text)
        self.assertNotIn("claude (alt)", text)
        self.assertEqual(support.agent_actions("route.exhausted")[-1]["meta"]["task_id"], "t239")

    def test_empty_chain_keeps_the_legacy_work_account_on_the_primary(self):
        support.write_routes({"task": {"ref": "claude-main"}}, chain=[])
        self.addCleanup(support.write_routes, {})
        with mock.patch.object(accounts, "logged_in", return_value=True), mock.patch.object(tb, "run_agent") as run:
            run.return_value = ("session", "Done.", None)
            self.run_tasks({"id": "t241", "agent": "auto", "account": "alt"})
        run.assert_called_once()
        self.assertEqual((run.call_args.args[0], run.call_args.kwargs["account"]), ("claude", "alt"))

    def test_ordered_task_stops_on_uncertain_failure_or_refusal(self):
        support.write_routes({}, chain=["claude-main", "codex-main"])
        self.addCleanup(support.write_routes, {})
        for reply in ((None, "", {"unavailable": "timed out"}),
                      (None, "The task failed", None), ("s", "I can't do that", None)):
            with mock.patch.object(accounts, "logged_in", return_value=True), \
                    mock.patch.object(tb, "run_agent", return_value=reply) as run:
                self.run_tasks({"id": "t240", "account_source": "inherited"})
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0], "claude")

    def test_task_rule_precedence_and_old_records(self):
        self.routed({"task": ("codex", "alt")})
        self.run_tasks(
            {"id": "t1", "summary": "s", "agent": "auto", "account_source": "inherited"},           # all from the rule
            {"id": "t2", "summary": "s", "agent": "claude", "account_source": "inherited"},         # explicit agent
            {"id": "t3", "summary": "s", "agent": "auto", "account_source": "explicit"},            # explicit personal
            {"id": "t4", "summary": "s", "agent": "auto"},                     # older record: personal kept
            {"id": "t5", "summary": "s", "agent": "auto", "account": "alt"},  # older record: work kept
            {"id": "t6", "summary": "s", "agent": "auto", "kind": "followup", "account_source": "inherited"})  # no rule
        self.assertEqual([c[::2] for c in self.calls], [("codex", "alt"), ("claude", "main"),
                                                        ("codex", "main"), ("codex", "main"),
                                                        ("codex", "alt"), ("claude", "main")])
        events = support.agent_actions("route.resolve")[-6:]
        self.assertEqual([(e["meta"]["agent_source"], e["meta"]["account_source"], e["meta"]["strict"]) for e in events],
                         [("route", "route", True), ("explicit", "default", False), ("route", "explicit", True),
                          ("route", "explicit", True), ("route", "explicit", True), ("default", "default", False)])

    def test_routed_task_fails_visibly_without_fallback(self):
        self.routed({"followup": ("codex", "alt")})
        tb.run_agent = lambda agent, *a, **k: self.calls.append(agent) or (None, "", {"resets": "5pm"})
        self.run_tasks({"id": "f1", "summary": "s", "agent": "auto", "kind": "followup",
                        "account_source": "inherited"})
        self.assertEqual(self.calls, ["codex"], "never claude, though it's the fallback's way out")
        text = self.tg.texts()[-1]
        self.assertIn("❌ Not run", text)
        self.assertIn("No fallback: a routing rule picked this agent and account.", text)
        self.assertIn("Routing rule: Follow-ups -> codex (alt)", text)

    def test_routed_task_on_an_unavailable_agent_runs_nothing(self):
        self.routed({"task": ("codex", "alt")})
        self.run_tasks({"id": "t1", "summary": "s", "agent": "auto", "account_source": "inherited"}, agents=("claude",))
        self.assertEqual(self.calls, [])
        self.assertIn("Reason: codex (alt) can't run it: codex isn't available on this host", self.tg.texts()[-1])
        self.routed({"task": ("codex", "alt")}, logged_in=False)
        self.run_tasks({"id": "t2", "summary": "s", "agent": "auto", "account_source": "inherited"})
        self.assertEqual(self.calls, [])
        self.assertIn("isn't logged in or ready", self.tg.texts()[-1])

    def codex_personal_only(self):
        real = accounts.accounts_of
        return mock.patch.object(accounts, "accounts_of",
                                 lambda p, root=accounts.RA_ROOT: ("main",) if p == "codex" else real(p, root))

    def limited_claude(self, agent, session, text, chat_id=None, user_id=None, turn=None, images=(), account=None, trace=None, task_kind=None):
        self.calls.append((agent, session, account))
        if agent == "claude":
            return None, "", {"resets": "5pm"}
        return f"{agent}-s", f"hi from {account}", None

    def test_task_fallback_never_leaves_the_tasks_account(self):
        tb.run_agent = self.limited_claude
        task = {"id": "t1", "summary": "s", "agent": "claude", "account": "alt"}
        msg = {"chat_id": 1, "user_id": "42", "text": "go"}
        with self.codex_personal_only():
            tb.run_task(self.tg, ["claude", "codex"], msg, task)
        self.assertEqual(self.calls, [("claude", None, "alt")], "a work task doesn't run on codex personal")
        self.assertIn("No fallback is logged in on the alt account", self.tg.texts()[-1])
        tb.run_task(self.tg, ["claude", "codex"], msg, task)  # codex has work too
        self.assertEqual(self.calls[-1], ("codex", None, "alt"))
        self.assertIn("Ran on codex", self.tg.texts()[-1])

    def test_fallback_button_names_another_account(self):
        tb.run_agent = self.limited_claude
        offers = []
        self.tg.send = lambda chat_id, text, reply_to=None, buttons=None: offers.append(buttons)
        self.new("/new claude work")
        with self.codex_personal_only():
            self.say("q")
        self.assertEqual(offers[-1][0], ("Continue with codex (main)", "chat:fallback:codex"))
        self.say("q2")
        self.assertEqual(offers[-1][0], ("Continue with codex", "chat:fallback:codex"))

    def test_handoff_to_another_account_says_so_and_how_to_go_back(self):
        self.new("/new claude work")
        self.say("work secret")
        self.state["1"]["stalled"] = {"text": "q", "agent": "claude"}
        with self.codex_personal_only():
            tb.switch_agent(self.tg, self.state, "1", {"chat_id": 1, "agent": "codex"}, ["claude", "codex"])
        note = self.tg.texts()[-2]
        self.assertIn("codex has no alt account, so this runs on personal", note)
        self.assertIn("/new claude work switches back", note)
        self.assertNotIn("work secret", self.calls[-1])

    def test_agent_tasks_account_default(self):
        agent_tasks = support.load_tool("agent-tasks")
        work = {"RA_ACCOUNT": "alt"}
        self.assertEqual(agent_tasks.task_account("auto", None, {}), "main")
        self.assertEqual(agent_tasks.task_account("auto", None, work), "alt")
        self.assertEqual(agent_tasks.task_account("auto", None, {"RA_ACCOUNT": "bogus"}), "main")
        self.assertEqual(agent_tasks.task_account("codex", None, work), "alt")
        self.assertEqual(agent_tasks.task_account("claude", "main", work), "main")
        self.assertIsNone(agent_tasks.task_account("deepseek", None, work))
        for login in ("main", "alt"):
            with self.assertRaisesRegex(ValueError, "no selectable login"):
                agent_tasks.task_account("deepseek", login, work)
        with self.codex_personal_only():
            self.assertEqual(agent_tasks.task_account("codex", None, work), "main",
                             "inherited: what the task will really use")
            with self.assertRaises(SystemExit):
                agent_tasks.task_account("codex", "alt", {})

    def test_agent_report_shows_the_chats_account(self):
        self.new("/new claude work")
        text = tb.agent_report(self.state["1"], ["claude", "codex"], {"claude": set(), "codex": set()},
                               checker=lambda a, acct: True)
        self.assertTrue(text.startswith("🤖 Agents\nAgent: claude (alt)\nConversation: new\nFallback: codex"), text)

    def test_run_agent_env(self):
        seen = {}

        class FakePopen:
            def __init__(self, *a, env=None, **k):
                if env is not None:  # the agent CLI's env; other subprocesses (none expected) inherit ours
                    seen.update(env)
                raise OSError("stop here")

        self.addCleanup(setattr, tb, "run_agent", tb.run_agent)
        tb.run_agent = self.real_run_agent
        with mock.patch.object(accounts.subprocess, "Popen", FakePopen), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/leak"}):
            kills = len(support.STRAY_KILLS)
            tb.run_agent("claude", None, "hi", account="main")
            self.assertNotIn("CLAUDE_CONFIG_DIR", seen)
            self.assertEqual(len(support.STRAY_KILLS), kills + 1, "the turn-end cleanup still runs (support's stub)")
            tb.run_agent("claude", None, "hi", account="alt")
            self.assertTrue(seen["CLAUDE_CONFIG_DIR"].endswith("/.claude-alt"))
            self.assertEqual(seen["RA_ACCOUNT"], "alt")
            self.assertNotIn("RA_TASK_KIND", seen, "chat turns aren't task runs")
            tb.run_agent("claude", None, "hi", task_kind="followup")
            self.assertEqual(seen["RA_TASK_KIND"], "followup")
            seen.clear()
            with mock.patch.dict(os.environ, {"RA_TASK_KIND": "followup", "RA_CONV_ID": "0bad0bad"}):  # never inherited
                tb.run_agent("claude", None, "hi")
            self.assertNotIn("RA_TASK_KIND", seen)
            self.assertNotIn("RA_CONV_ID", seen)
            turn = tb.Turn("1")
            turn.conv_id = "a1b2c3d4"  # chat_turn: the conversation the turn runs in
            tb.run_agent("claude", None, "hi", turn=turn)
            self.assertEqual(seen["RA_CONV_ID"], "a1b2c3d4")
            tb.run_agent("claude", "s1", "hi", task_kind="jobfail", conv_id="c0ffee01")  # a resumed investigation
            self.assertEqual((seen["RA_CONV_ID"], seen["RA_TASK_KIND"]), ("c0ffee01", "jobfail"))

    def test_agent_tasks_followup_request_and_no_chains(self):
        agent_tasks = support.load_tool("agent-tasks")
        calls = []

        class Lam:
            def invoke(self, FunctionName, Payload):
                calls.append(json.loads(Payload)["task_request"])
                return {"Payload": io.BytesIO(b'{"ok": true}')}

        cfg = {"telegram_user_ids": ["42"], "function_name": "bot"}
        argv = ["agent-tasks", "followup", "--in", "2d", "--reason", "hotel", "--prompt", "check mail"]
        with mock.patch.object(agent_tasks.host_config, "chat_config", lambda: cfg), \
                mock.patch.object(agent_tasks.host_config, "env_file_defaults", lambda: None), \
                mock.patch.object(agent_tasks.host_config, "aws_client", lambda name: Lam()), \
                mock.patch.object(sys, "argv", argv), mock.patch("sys.stdout", io.StringIO()) as out:
            with mock.patch.dict(os.environ, {"RA_CHAT_ID": "7", "RA_TASK_KIND": "task"}):
                self.assertEqual(agent_tasks.main(), 0)
            self.assertEqual({k: calls[0][k] for k in ("action", "chat_id", "in", "at", "reason", "prompt",
                                                       "origin_kind")},
                             {"action": "followup", "chat_id": "7", "in": "2d", "at": None, "reason": "hotel",
                              "prompt": "check mail", "origin_kind": None})  # root's record, not RA_TASK_KIND
            with mock.patch.dict(os.environ, {"RA_TASK_KIND": "followup"}):
                self.assertEqual(agent_tasks.main(), 1)
            self.assertEqual(len(calls), 1, "a follow-up's run never reaches the Lambda")
            self.assertIn("no chains", out.getvalue())
            with mock.patch.dict(os.environ, {"RA_TASK_KIND": "jobfail"}):  # a failed job's investigation
                self.assertEqual(agent_tasks.main(), 1)
            self.assertEqual(len(calls), 1)
            self.assertIn("investigates a failed dev job", out.getvalue())

    real_run_agent = staticmethod(tb.run_agent)


class UsageLabelTest(TempHome):
    def login(self, rel, body):
        p = self.home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(body))

    def fetch(self, url, headers):
        return 200, {"five_hour": {"utilization": 10.0, "resets_at": None}}

    def report(self, account="main"):
        return ul.report(["claude"], current="claude", tz_name="UTC", home=self.home, now=1_800_000_000,
                         fetcher=self.fetch, current_account=account)

    def creds(self, d):
        self.login(f"{d}/.credentials.json", {"claudeAiOauth": {"accessToken": "SECRET", "subscriptionType": "max"}})

    def test_single_account_has_a_canonical_label(self):
        self.creds(".claude")
        self.assertTrue(self.report().startswith("📊 Usage\n▶ claude (main) (max plan)\n"))

    def test_both_accounts_labelled_active_tagged(self):
        self.creds(".claude")
        self.creds(".claude-alt")
        text = self.report("alt")
        self.assertIn("claude (main) (max plan)\n5-hour: 10% used", text)
        self.assertIn("▶ claude (alt) (max plan)\n5-hour: 10% used", text)
        self.assertNotIn("SECRET", text)

    def test_work_dir_without_login_is_hidden(self):
        self.creds(".claude")
        (self.home / ".claude-alt").mkdir()
        text = self.report()
        self.assertNotIn("alt", text.split("Switch")[0])


class DevJobAccountTest(TempHome):
    def setUp(self):
        super().setUp()
        for k in ("JOBS_DIR", "WORKSPACE"):
            self.addCleanup(setattr, dev_jobs, k, getattr(dev_jobs, k))
        dev_jobs.JOBS_DIR = self.home / "jobs"
        dev_jobs.JOBS_DIR.mkdir()
        dev_jobs.WORKSPACE = self.home / "workspace"
        (dev_jobs.WORKSPACE / "repo/.git").mkdir(parents=True)
        self.agent_dev = support.load_tool("agent-dev")
        self.logins = {("claude", "main")}
        self.real_logged_in = accounts.logged_in
        p = mock.patch.object(accounts, "logged_in", self.logged_in)
        p.start()
        self.addCleanup(p.stop)

    def logged_in(self, agent, account, root=None, **kwargs):
        return (agent, account) in self.logins

    def start(self, *extra):
        argv = ["agent-dev", "start", "--repo", "repo", "--task", "do it", "--agent", "claude", *extra]
        before = {j["id"] for j in dev_jobs.list_jobs()}
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
            self.agent_dev.main()
        (job,) = [j for j in dev_jobs.list_jobs() if j["id"] not in before]
        return job

    def test_account_stored_default_and_override(self):
        self.assertEqual(self.start()["account"], "main")
        self.logins.add(("claude", "alt"))
        job = self.start("--account", "alt")
        self.assertEqual(job["account"], "alt")
        self.assertIn("· claude (alt)", dev_jobs.describe(job))
        self.assertIn("claude (alt)", dev_jobs.jobs_summary())
        with mock.patch.dict(os.environ, {"RA_ACCOUNT": "alt"}):
            self.assertEqual(self.start()["account"], "alt", "default: the queuing chat's account")

    def test_refused_when_not_logged_in(self):
        with self.assertRaises(SystemExit) as cm:
            self.start("--account", "alt")
        self.assertIn("agentctl login claude --account alt", str(cm.exception.code))
        self.assertEqual(dev_jobs.list_jobs(), [])

    def start_plain(self, *extra, env=None):
        argv = ["agent-dev", "start", "--repo", "repo", "--task", "do it", *extra]
        before = {j["id"] for j in dev_jobs.list_jobs()}
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print") as out, \
                mock.patch.dict(os.environ, env or {}), mock.patch("host_config.default_agent", return_value="claude"):
            self.agent_dev.main()
        (job,) = [j for j in dev_jobs.list_jobs() if j["id"] not in before]
        return job, out.call_args[0][0]

    def test_dev_rule_picks_the_job_and_explicit_flags_win(self):
        support.write_routes({"dev": ("codex", "alt")})
        self.addCleanup(support.write_routes, {})
        self.logins |= {("codex", "alt"), ("codex", "main")}
        job, said = self.start_plain()
        self.assertEqual((job["agent"], job["account"], job["selection"]), ("codex", "alt",
                                                                             {"agent": "route", "account": "route"}))
        self.assertIn("on codex (alt) (routing rule)", said)
        job, _ = self.start_plain("--agent", "claude")  # another agent: the rule's account doesn't apply either
        self.assertEqual((job["agent"], job["account"], job["selection"]), ("claude", "main",
                                                                             {"agent": "explicit", "account": "default"}))
        job, _ = self.start_plain("--account", "main")
        self.assertEqual((job["agent"], job["account"], job["selection"]), ("codex", "main",
                                                                             {"agent": "route", "account": "explicit"}))
        support.write_routes({"dev": ("claude", "main")})  # a later change never touches a queued job
        self.assertEqual(dev_jobs.load_job(job["id"])["agent"], "codex")
        from ra_common import signed  # a Retry is rebuilt from root's copy of these: the recorded pair
        self.assertLessEqual({"agent", "account"}, set(signed.RETRY_FIELDS))

    def test_routed_dev_job_is_refused_rather_than_switched(self):
        support.write_routes({"dev": ("codex", "alt")})
        self.addCleanup(support.write_routes, {})
        with self.assertRaises(SystemExit) as cm:
            self.start_plain()
        self.assertIn("agentctl login codex --account alt", str(cm.exception.code))
        self.assertIn("no other account is tried", str(cm.exception.code))
        self.assertEqual(dev_jobs.list_jobs(), [])

    def test_dev_order_only_switches_before_queue(self):
        support.write_routes({}, chain=["deepseek-pro", "codex-alt", "claude-main"])
        self.addCleanup(support.write_routes, {})
        with mock.patch.object(ul, "live_limit", return_value=False):
            job, _ = self.start_plain()
        self.assertEqual((job["agent"], job["account"]), ("claude", "main"))
        events = [e for e in support.agent_actions("route.resolve") if e.get("tool") == "agent-dev"][-3:]
        self.assertEqual([(e["meta"]["candidate"], e["reason"]) for e in events],
                         [("deepseek-pro", "unsupported"), ("codex-alt", "not_ready"), ("claude-main", None)])
        with self.assertRaisesRegex(SystemExit, "Global chain exhausted"):
            self.start_plain("--account", "alt")
        self.assertEqual(len(dev_jobs.list_jobs()), 1)

    def test_dev_live_quota_skips_before_signing(self):
        self.logins.add(("codex", "main"))
        support.write_routes({}, chain=["codex-main", "claude-main"])
        self.addCleanup(support.write_routes, {})
        with mock.patch.object(ul, "live_limit", side_effect=lambda agent, *a: agent == "codex"):
            job, _ = self.start_plain()
        self.assertEqual(job["agent"], "claude")
        self.assertEqual(len(dev_jobs.list_jobs()), 1)
        self.assertEqual(support.agent_actions("route.resolve")[-2]["reason"], "quota")

    @unittest.skipUnless(shutil.which("jq"), "jq is required for gateway status")
    def test_dev_skips_unready_gateway_alias_before_signing(self):
        support.write_routes({}, chain=["local", "codex-main"])
        self.addCleanup(support.write_routes, {})
        self.logins.add(("codex", "main"))
        codex = self.home / "codex"
        codex.write_text("#!/bin/sh\nexit 1\n")
        codex.chmod(0o700)
        client = self.home / "gateway.json"
        cfg = self.home / "config.json"
        cfg.write_text(json.dumps({"settings": {"local_model_alias": "luna"}}))
        env = {"HOME": str(self.home), "PATH": f"{self.home}:{os.environ['PATH']}", "RA_CONFIG": str(cfg),
               "RA_GATEWAY_CLIENT_FILE": str(client)}

        def status(agent, account, root=accounts.RA_ROOT, **kwargs):
            if agent == "local":
                return self.real_logged_in(agent, account, root, **kwargs)
            return self.logged_in(agent, account)

        with mock.patch.object(accounts, "logged_in", side_effect=status), \
                mock.patch.object(ul, "live_limit", return_value=False):
            for aliases, expected in (({"local-qwen": None}, "codex"),
                                      ({"luna": "key missing"}, "codex"), ({"luna": None}, "local")):
                with self.subTest(aliases=aliases):
                    client.write_text(json.dumps({"base_url": "http://127.0.0.1:9/v1", "api_key": "fake",
                                                  "aliases": aliases, "self_hosted": ["luna"]}))
                    with mock.patch.dict(os.environ, env):
                        self.assertTrue(self.real_logged_in("local", "main"))
                        tg = FakeTelegram()
                        tb.email_relay.run_routes_status(tg, {"chat_id": 42}, agents=["local", "codex"])
                        job, _ = self.start_plain()
                    readiness = "ready" if expected == "local" else "⚠️ login or gateway isn't ready"
                    self.assertIn(f"New dev jobs: local · rank 1 · Fallback: down · {readiness}",
                                  tg.texts()[-1].splitlines())
                    self.assertEqual(job["agent"], expected)
                    if expected == "codex":
                        skipped, queued = support.agent_actions("route.resolve")[-2:]
                        self.assertEqual((skipped["meta"]["candidate"], skipped["reason"]), ("local", "not_ready"))
                        self.assertEqual(queued["meta"]["candidate"], "codex-main")

    def test_deepseek_never_runs_dev_jobs(self):
        with self.assertRaises(SystemExit) as cm:
            self.start_plain("--agent", "deepseek")
        self.assertIn("doesn't run dev jobs", str(cm.exception.code))
        support.write_routes({"dev": ("deepseek", "main")})  # only a hand-made file could say this
        self.addCleanup(support.write_routes, {})
        with self.assertRaises(SystemExit) as cm:
            self.start_plain()
        self.assertIn("deepseek doesn't run dev jobs", str(cm.exception.code))
        self.assertEqual(dev_jobs.list_jobs(), [])

    def test_old_jobs_show_personal(self):
        self.assertIn("Agent: claude (main)", dev_jobs.describe({"id": "abcdef", "status": "done",
                                                                     "agent": "claude", "task": "x"}, verbose=True))

    def test_agent_turn_uses_the_job_account(self):
        seen = {}

        class FakePopen:
            def __init__(self, *a, env=None, **k):
                seen.update(env)
                self.pid = 0
                self.returncode = 0

            def communicate(self, input=None, timeout=None):
                return '{"session_id": "s", "text": "ok", "error": null}\n', ""

        runner = object.__new__(dev_jobs.Runner)
        runner.job, runner.deadline, runner.check_cancel = ({"id": "abcdef", "agent": "codex", "account": "alt"},
                                                            float("inf"), lambda: None)
        runner.phase = None
        with mock.patch.object(dev_jobs.subprocess, "Popen", FakePopen), \
                mock.patch.object(dev_jobs, "CLI_GUARD_DIR", self.home / "guard"), \
                mock.patch.dict(os.environ, {"CODEX_HOME": "/leak"}):
            out = dev_jobs.Runner.agent_turn(runner, None, "task", self.home, "rules")
        self.assertEqual(out, ("s", "ok"))
        self.assertTrue(seen["CODEX_HOME"].endswith("/.codex-alt"))
        self.assertEqual(seen["RA_ACCOUNT"], "alt")


class TgSendTest(unittest.TestCase):
    def test_work_dirs_are_secret(self):
        tg_send = support.load_tool("tg-send")
        home = pathlib.Path.home()
        for p in (home / ".claude-alt", home / ".codex-alt", home / ".claude/.credentials.json",
                  home / ".codex/auth.json"):
            self.assertIn(p, tg_send.SECRET_PATHS)


if __name__ == "__main__":
    unittest.main()
