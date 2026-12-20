"""Offline tests for login accounts (host/lib/accounts.py and its callers).

Env resolution per provider/account, provider.sh reading only the account dir, no hard-coded
~/.claude or ~/.codex left in host/, per-chat selection (/new [agent] [account], two chats on
two accounts), agent-dev / agent-tasks defaults, the dev-job and chat
env, the /agent and /usage labels, tg-send's refusal of alt dirs. Fake CLIs in a temp HOME; no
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

from support import notice_sender
import support
from support import LIB, ROOT, FakeTelegram

support.stub_boto3()
import accounts  # noqa: E402
from ra_common import account_list, destinations  # noqa: E402
from devjobs import dev_jobs  # noqa: E402
from devjobs import pr_sync  # noqa: E402
from chat import chat_selection as cs  # noqa: E402
from chat import email_relay, turn_core as tb  # noqa: E402
import usage_limits as ul  # noqa: E402


class TempHome(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)


class AccountListTest(TempHome):
    """agent_settings.accounts: the install's account names (ra_common/account_list.py), default first."""

    def use(self, settings):
        cfg = self.home / "config.json"
        cfg.write_text(json.dumps({"settings": settings}))
        self.enterContext(mock.patch.object(account_list, "CONFIG_FILE", str(cfg)))
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("RA_CONFIG", None)

    def test_parse(self):
        parse = destinations.parse_accounts
        self.assertEqual(parse("first, second"), ("first", "second"))
        self.assertEqual(parse(["first", "second"]), ("first", "second"), "a JSON list works too")
        self.assertEqual(parse("b,a,b"), ("b", "a"), "order kept, repeats dropped")
        self.assertEqual(parse("Bad,../x,a-b,1x,ok,toolongtoolongtool"), ("ok",), "invalid names dropped")
        for empty in (None, "", " , ", [], 3, ["../x"]):
            self.assertEqual(parse(empty), ("main",), empty)

    def test_unset_means_one_main_account(self):
        self.use({})
        self.assertEqual((accounts.names(), accounts.default()), (("main",), "main"))
        self.assertEqual(accounts.accounts_of("claude"), ("main",))
        self.assertEqual(accounts.config_dir("claude", "main", self.home), self.home / ".claude")
        with self.assertRaises(ValueError):
            accounts.check("alt")
        self.assertEqual([ref.id for ref in destinations.install_builtins()],
                         ["claude-main", "codex-main", "deepseek-flash", "deepseek-pro", "local"])
        self.assertEqual(accounts.service_account({"settings": {"remote_control_account": "alt"}}), "main")
        self.assertIn(self.home / ".claude/.credentials.json", accounts.secret_paths(self.home))
        self.assertEqual([p for p in accounts.secret_paths(self.home) if p.parent == self.home], [],
                         "only default login files: no other account dir to refuse")

    def test_a_listed_pair_keeps_the_pre_list_ids_dirs_and_env(self):
        """Before the list, the code had exactly two names, the first the default. Any install that lists the same two
        names gets the same built-in profiles (IDs, order, bindings), dirs and environment that code produced."""
        for first, second in (("main", "alt"), ("own", "team"), ("p1", "w2")):
            with self.subTest(first=first, second=second):
                self.use({"accounts": f"{first},{second}"})
                self.assertEqual((accounts.names(), accounts.default()), ((first, second), first))
                self.assertEqual(accounts.accounts_of("claude"), (first, second))
                self.assertEqual(accounts.accounts_of("deepseek"), (first,), "gateway: the default is the sentinel")
                # The two-name registry as it was hard-coded, with the names filled in.
                old = [(f"claude-{first}", "claude", first, None), (f"claude-{second}", "claude", second, None),
                       (f"codex-{first}", "codex", first, None), (f"codex-{second}", "codex", second, None),
                       ("deepseek-flash", "deepseek", None, "deepseek-flash"),
                       ("deepseek-pro", "deepseek", None, "deepseek-pro"), ("local", "local", None, None)]
                self.assertEqual([(r.id, d.agent, d.account, d.alias) for r, d in destinations.install_builtins().items()],
                                 old)
                for cli, var in (("claude", "CLAUDE_CONFIG_DIR"), ("codex", "CODEX_HOME")):
                    default_dir, other_dir = self.home / f".{cli}", self.home / f".{cli}-{second}"
                    self.assertEqual(accounts.config_dir(cli, first, self.home), default_dir)
                    self.assertEqual(accounts.config_dir(cli, second, self.home), other_dir)
                    e = accounts.env(cli, first, base={var: "/inherited"}, home=self.home)
                    self.assertEqual((e["RA_ACCOUNT"], e["RA_ACCOUNT_DIR"], var in e), (first, str(default_dir), False))
                    e = accounts.env(cli, second, base={}, home=self.home)
                    self.assertEqual((e["RA_ACCOUNT"], e["RA_ACCOUNT_DIR"], e[var]), (second, str(other_dir), str(other_dir)))
                self.assertEqual(accounts.service_account({}), first)
                self.assertEqual(accounts.service_account({"settings": {"remote_control_account": second}}), second)
                self.assertIn(self.home / f".claude-{second}", accounts.secret_paths(self.home))
                self.assertEqual(destinations.legacy_task_pin({"agent": "codex", "account_source": "explicit"},
                                                              accounts.names()), f"codex-{first}")

    def test_more_accounts_and_the_cli(self):
        self.use({"accounts": "main,alt,third"})
        self.assertEqual(accounts.config_dir("codex", "third", self.home), self.home / ".codex-third")
        self.assertIn("claude-third", [ref.id for ref in destinations.install_builtins()])
        cfg = self.home / "config.json"
        p = subprocess.run([sys.executable, "-I", str(LIB / "accounts.py"), "names"], capture_output=True, text=True,
                           env={"HOME": str(self.home), "RA_CONFIG": str(cfg)})
        self.assertEqual(p.stdout.split(), ["main", "alt", "third"], p.stderr)

    def test_root_ignores_ra_config(self):
        """Root tools read only the install's config.json, never a caller-chosen RA_CONFIG."""
        self.use({"accounts": "main,alt"})
        other = self.home / "other.json"
        other.write_text(json.dumps({"settings": {"accounts": "x"}}))
        with mock.patch.dict(os.environ, {"RA_CONFIG": str(other)}):
            self.assertEqual(account_list.names(), ("x",))
            with mock.patch.object(account_list.os, "geteuid", return_value=0):
                self.assertEqual(account_list.names(), ("main", "alt"))


class EnvTest(TempHome):
    def test_main_uses_the_default_dir_and_unsets_the_variable(self):
        base = {"PATH": "/bin", "CLAUDE_CONFIG_DIR": "/somewhere/else", "CODEX_HOME": "/x"}
        e = accounts.env("claude", "main", base=base, home=self.home)
        self.assertNotIn("CLAUDE_CONFIG_DIR", e, "main must not set (or inherit) CLAUDE_CONFIG_DIR")
        self.assertEqual(e["RA_ACCOUNT"], "main")
        self.assertEqual(e["RA_ACCOUNT_DIR"], str(self.home / ".claude"))
        self.assertEqual(e["CODEX_HOME"], "/x", "only claude's own variable is touched")
        e = accounts.env("codex", "main", base=base, home=self.home)
        self.assertNotIn("CODEX_HOME", e)
        self.assertEqual(e["RA_ACCOUNT_DIR"], str(self.home / ".codex"))
        self.assertEqual(e["PATH"], "/bin")

    def test_alt_sets_the_cli_variable(self):
        e = accounts.env("claude", "alt", base={}, home=self.home)
        self.assertEqual(e["CLAUDE_CONFIG_DIR"], str(self.home / ".claude-alt"))
        self.assertEqual(e["RA_ACCOUNT_DIR"], str(self.home / ".claude-alt"))
        self.assertEqual(e["RA_DEFAULT_ACCOUNT_DIR"], str(self.home / ".claude"))
        e = accounts.env("codex", "alt", base={}, home=self.home)
        self.assertEqual(e["CODEX_HOME"], str(self.home / ".codex-alt"))
        self.assertEqual(e["RA_ACCOUNT"], "alt")

    def test_bad_account_and_provider_without_accounts(self):
        with self.assertRaises(ValueError):
            accounts.env("claude", "nope", base={}, home=self.home)
        root = self.home / "ra"
        support.write_provider(root, "plain", "provider_chat() { :; }\n")
        self.assertIsNone(accounts.spec("plain", root))
        self.assertEqual(accounts.accounts_of("plain", root), ("main",))
        e = accounts.env("plain", "main", base={"RA_ACCOUNT_DIR": "/stale"}, root=root)
        self.assertNotIn("RA_ACCOUNT_DIR", e)
        with self.assertRaises(ValueError):
            accounts.env("plain", "alt", base={}, root=root)

    def test_shell_env_matches(self):
        for acct in accounts.names():
            script = accounts.shell_env("claude", acct, home=self.home)
            out = subprocess.run(["bash", "-c", f'{script}\necho "$RA_ACCOUNT|$RA_ACCOUNT_DIR|${{CLAUDE_CONFIG_DIR-unset}}"'],
                                 capture_output=True, text=True, env={"CLAUDE_CONFIG_DIR": "/inherited"}).stdout
            want = accounts.env("claude", acct, base={}, home=self.home)
            self.assertEqual(out.strip(), f"{acct}|{want['RA_ACCOUNT_DIR']}|{want.get('CLAUDE_CONFIG_DIR', 'unset')}")

    def test_cli(self):
        p = subprocess.run([sys.executable, "-I", str(LIB / "accounts.py"), "env", "codex", "alt"],
                           capture_output=True, text=True, env={"HOME": str(self.home), "RA_CONFIG": support.ACCOUNTS_CONFIG})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"export CODEX_HOME={self.home}/.codex-alt", p.stdout)
        p = subprocess.run([sys.executable, "-I", str(LIB / "accounts.py"), "env", "codex", "nope"],
                           capture_output=True, text=True, env={"HOME": str(self.home), "RA_CONFIG": support.ACCOUNTS_CONFIG})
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
            self.assertEqual(accounts.pick("plain", "alt"), "main", "provider without an alt account")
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
            self.assertIn(f"/.{provider}-alt", p.stdout, "the CLI ran with the alt dir")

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

    def test_alt_setup_links_shared_files_never_credentials(self):
        main = self.home / ".claude"
        main.mkdir()
        (main / "settings.json").write_text('{"autoMemoryDirectory": "x"}')
        (main / ".credentials.json").write_text("SECRET")
        (main / "skills").mkdir()
        mem = self.home / "agent-memory/INSTRUCTIONS.md"
        mem.parent.mkdir()
        mem.write_text("rules")
        (main / "CLAUDE.md").symlink_to(mem)
        alt = self.home / ".claude-alt"
        alt.mkdir(mode=0o700)
        p = self.run_fn("claude", "alt", "provider_account_setup")
        self.assertEqual(p.returncode, 0, p.stderr)
        for name in ("settings.json", "skills", "CLAUDE.md"):
            self.assertTrue((alt / name).is_symlink(), name)
            self.assertEqual(os.readlink(alt / name), str(main / name))
        self.assertEqual((alt / "CLAUDE.md").read_text(), "rules")
        self.assertFalse((alt / ".credentials.json").exists())
        self.assertFalse((alt / ".claude.json").exists())
        # Idempotent, and a no-op for main.
        self.assertEqual(self.run_fn("claude", "alt", "provider_account_setup").returncode, 0)
        self.assertEqual(self.run_fn("claude", "main", "provider_account_setup").returncode, 0)
        self.assertFalse((main / "settings.json").is_symlink())


class NoDirectAccessTest(unittest.TestCase):
    """No host code reads ~/.claude or ~/.codex directly: everything goes through lib/accounts.py.
    Allowed: the ACCOUNT_DIR= declaration in provider.sh, accounts.py itself (docstring), comments,
    and lib/shared-memory.sh (sets up the default dirs the alt dirs link to, and migrates them).
    host/skills/ is skipped: skills are instructions the agent reads (they may name its own paths)."""

    PATTERN = re.compile(r"(?<![\w.])\.(claude|codex)(?![\w-])")
    ALLOWED_FILES = {"host/lib/accounts.py", "host/lib/shared-memory.sh"}

    def test_grep(self):
        hits = []
        for path in sorted((ROOT / "host").rglob("*")):
            rel = str(path.relative_to(ROOT))
            if (not path.is_file() or rel in self.ALLOWED_FILES or rel.startswith("host/skills/")
                    or "__pycache__" in path.parts):  # compiled caches, not source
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
    alt dir is created as the agent and refused when it's a symlink."""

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
                              env={"HOME": str(self.home), "PATH": os.environ["PATH"],
                                   "RA_CONFIG": support.ACCOUNTS_CONFIG})

    def test_alt_dir_created_as_agent_mode_700(self):
        p = self.agentctl("ensure_extra_account codex alt")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.home / ".codex-alt"
        self.assertTrue(d.is_dir() and not d.is_symlink())
        self.assertEqual(d.stat().st_mode & 0o777, 0o700)
        d.chmod(0o755)
        self.assertEqual(self.agentctl("ensure_extra_account codex alt").returncode, 0)
        self.assertEqual(d.stat().st_mode & 0o777, 0o700, "re-tightened")

    def test_symlinked_alt_dir_is_refused(self):
        target = self.home / "elsewhere"
        target.mkdir(mode=0o755)
        (self.home / ".claude-alt").symlink_to(target)
        p = self.agentctl("ensure_extra_account claude alt")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("is a symlink", p.stderr)
        self.assertEqual(target.stat().st_mode & 0o777, 0o755, "target untouched")
        self.assertEqual(list(target.iterdir()), [])


class ChatSelectionTest(TempHome):
    AGENTS = ["claude", "codex"]

    def test_parse_new(self):
        self.assertEqual(cs.parse_new("/new"), ("", ""))
        self.assertEqual(cs.parse_new("/new PRO -- hello there"), ("PRO", "hello there"))
        self.assertEqual(cs.parse_new("/new -- hello there"), ("", "hello there"))

    def test_pick_profile_by_name_and_keep_on_bare_new(self):
        from ra_common import Refused, agent_profiles, destinations
        builtins = cs.named_profiles.registry({})
        profile = agent_profiles.new_profile("Quick", builtins[destinations.Ref("claude-main")], {}, {})
        registry = cs.named_profiles.registry({profile.id: profile})
        with mock.patch.object(accounts, "logged_in", return_value=True):
            picked = cs.pick_new({}, self.AGENTS, "QUICK", "claude", registry)
            self.assertEqual(picked.ref.id, profile.id)
            self.assertEqual(cs.pick_new({"profile_id": picked.ref.id}, self.AGENTS, "", "codex", registry), picked)
        with self.assertRaises(Refused):
            cs.pick_new({}, self.AGENTS, "claude alt", "claude", registry)

    def test_agent_report(self):
        chat = {"agent": "claude", "account": "alt", "session": "s"}
        logins = {("claude", "main"), ("codex", "main"), ("claude", "alt")}
        with mock.patch.object(cs.job_routes, "load", return_value={"rules": {}, "chain": ["claude-alt", "codex-alt"]}):
            text = cs.agent_report(chat, self.AGENTS, "claude", lambda a, acct: (a, acct) in logins)
        self.assertIn("Profile: claude-alt\nID: claude-alt\nProvider: claude\nLogin: alt", text)
        self.assertIn("Chat fallback (down): codex-alt", text)
        self.assertIn("▶ claude-alt · Ready", text)
        self.assertIn("codex-alt · Login unavailable", text)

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
                   trace=None, task_kind=None, *, model=None, destination=None, ordered=False, reply_texts=False):
        self.calls.append((agent, session, account))
        return session or f"{agent}-{account}-s", f"hi from {account}", None

    def say(self, text, chat=1):
        tb.handle(notice_sender(self.tg), {"42"}, self.state, {"chat_id": chat, "user_id": "42", "text": text})

    def new(self, text, chat=1):
        _, registry = cs.catalog()
        selector, rest = cs.parse_new(text)
        target = cs.pick_new(self.state.get(str(chat)), ["claude", "codex"], selector, "claude", registry)
        tb.new_conversation(self.state, str(chat), target.ref.id)
        return target.agent, target.account, rest

    def test_two_chats_use_two_accounts_of_the_same_agent(self):
        self.assertEqual(self.new("/new claude-alt", chat=2), ("claude", "alt", ""))
        self.say("one", chat=1)
        self.say("two", chat=2)
        self.say("three", chat=1)
        self.say("four", chat=2)
        self.assertEqual(self.calls, [("claude", None, "main"), ("claude", None, "alt"),
                                      ("claude", "claude-main-s", "main"), ("claude", "claude-alt-s", "alt")])
        self.assertEqual(self.tg.texts()[-1], "[claude-alt] hi from alt")
        self.assertEqual(self.tg.texts()[-2], "[claude-main] hi from main")

    def test_new_switches_account_and_keeps_it(self):
        self.say("main secret")
        self.assertEqual(self.new("/new claude-alt"), ("claude", "alt", ""))
        self.assertNotIn("history", self.state["1"])
        self.say("q")
        self.assertEqual(self.calls[-1], ("claude", None, "alt"), "a main session isn't resumed on alt")
        self.assertEqual(self.new("/new codex-main"), ("codex", "main", ""), "each profile has its own binding")
        self.assertEqual(self.new("/new claude-main"), ("claude", "main", ""))

    def test_new_refuses_an_account_that_is_not_set_up_and_changes_nothing(self):
        (self.home / ".codex-alt").rmdir()
        self.say("hi")
        before = json.loads(json.dumps(self.state))
        with self.assertRaises(ValueError):
            self.new("/new codex-alt")
        self.assertEqual(self.state, before)

    def test_old_chat_state_without_account_is_main(self):
        self.state["1"] = {"agent": "claude", "session": "old"}
        self.say("hi")
        self.assertEqual(self.calls, [("claude", "old", "main")])

    def routed(self, rules, logged_in=True):
        support.write_routes(rules)
        self.addCleanup(support.write_routes, {})
        p = mock.patch.object(accounts, "logged_in", lambda agent, account, root=None: logged_in)
        p.start()
        self.addCleanup(p.stop)

    def run_tasks(self, *tasks, agents=("claude", "codex")):
        for task in tasks:
            tb.run_task(notice_sender(self.tg), list(agents), {"chat_id": 1, "user_id": "42", "text": "go"}, task)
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
        self.assertIn("Ran on deepseek\\-pro", self.tg.texts()[-1])
        events = [e for e in support.agent_actions("route.resolve") if e["meta"].get("task_id") == "f239"]
        self.assertEqual([(e["outcome"], e["meta"]["candidate"]) for e in events],
                         [("started", "claude-alt"), ("retry", "claude-alt"),
                          ("started", "deepseek-pro"), ("ok", "deepseek-pro")])
        self.assertIsNone(events[-1]["meta"]["account"])
        self.assertEqual(events[-1]["meta"]["requested_alias"], "deepseek-pro")

    def test_empty_chain_uses_the_default_profile(self):
        self.routed({})
        support.write_routes({}, chain=[])
        self.run_tasks({"id": "t241", "agent": "auto", "account": "alt"})
        self.assertEqual(self.calls, [("claude", None, "main")])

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

    def test_routed_task_fails_visibly_without_fallback(self):
        self.routed({"followup": {"ref": "codex-alt", "mode": "none"}})
        tb.run_agent = lambda agent, *a, **k: self.calls.append(agent) or (None, "", {"resets": "5pm", "safe_retry": "quota"})
        self.run_tasks({"id": "f1", "summary": "s", "agent": "auto", "kind": "followup",
                        "account_source": "inherited"})
        self.assertEqual(self.calls, ["codex"], "never claude, though it's the fallback's way out")
        text = self.tg.texts()[-1]
        self.assertIn("❌ Not run", text)
        self.assertIn("Fallback is disabled.", text)
        self.assertIn("codex-alt hit its usage limit", text)

    def test_routed_task_on_an_unavailable_agent_runs_nothing(self):
        self.routed({"task": {"ref": "codex-alt", "mode": "none"}})
        self.run_tasks({"id": "t1", "summary": "s", "agent": "auto", "account_source": "inherited"}, agents=("claude",))
        self.assertEqual(self.calls, [])
        self.assertIn("Skipped codex-alt · codex isn't available on this host", self.tg.texts()[-1])
        self.routed({"task": {"ref": "codex-alt", "mode": "none"}}, logged_in=False)
        self.run_tasks({"id": "t2", "summary": "s", "agent": "auto", "account_source": "inherited"})
        self.assertEqual(self.calls, [])
        self.assertIn("isn't logged in or ready", self.tg.texts()[-1])

    def codex_main_only(self):
        real = accounts.accounts_of
        return mock.patch.object(accounts, "accounts_of",
                                 lambda p, root=accounts.RA_ROOT: ("main",) if p == "codex" else real(p, root))

    def test_agent_tasks_profile_flags_and_no_chat_inheritance(self):
        tool = support.load_tool("agent-tasks")
        calls = []

        class Lam:
            def invoke(self, FunctionName, Payload):
                calls.append(json.loads(Payload)["task_request"])
                return {"Payload": io.BytesIO(b'{"ok": true}')}

        cfg = {"telegram_user_ids": ["42"], "function_name": "bot"}
        from ra_common import agent_profiles, destinations
        target = destinations.resolve(destinations.Ref("codex-alt"))
        saved = agent_profiles.new_profile("default", target, {}, {})
        env = {"RA_CHAT_ID": "-1007", "RA_USER_ID": "42", "RA_AGENT": "claude", "RA_ACCOUNT": "alt"}
        commands = (
            ["create", "--at", "2026-12-12 09:00", "--summary", "Weekly", "--prompt", "Check"],
            ["followup", "--in", "2d", "--reason", "hotel", "--prompt", "Check"],
            ["edit", "t1234"],
        )
        with mock.patch.object(tool.host_config, "chat_config", return_value=cfg), \
                mock.patch.object(tool.host_config, "aws_client", return_value=Lam()), \
                mock.patch.object(tool.named_profiles, "load", return_value={saved.id: saved}), \
                mock.patch.dict(os.environ, env), mock.patch("sys.stdout", io.StringIO()):
            with mock.patch.object(sys, "argv", ["agent-tasks", *commands[0]]):
                self.assertEqual(tool.main(), 0)
            self.assertTrue({"agent", "account", "account_source", "profile_id"}.isdisjoint(calls[-1]))
            for command in commands:
                with mock.patch.object(sys, "argv", ["agent-tasks", *command, "--profile", saved.name]):
                    self.assertEqual(tool.main(), 0)
                self.assertEqual(calls[-1]["profile_id"], saved.id)
                for flag in ("--agent", "--account"):
                    with mock.patch.object(sys, "argv", ["agent-tasks", *command, flag, "alt"]), \
                            mock.patch("sys.stderr", io.StringIO()) as err, self.assertRaises(SystemExit):
                        tool.main()
                    self.assertIn("Use --profile NAME_OR_ID", err.getvalue())
            with mock.patch.object(sys, "argv", ["agent-tasks", *commands[2], "--clear-profile"]):
                self.assertEqual(tool.main(), 0)
            self.assertIn("profile_id", calls[-1])
            self.assertIsNone(calls[-1]["profile_id"])
            with mock.patch.object(sys, "argv", ["agent-tasks", *commands[2], "--clear-profile",
                                                 "--profile", "default"]), \
                    mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                tool.main()

    def test_run_agent_env(self):
        seen = {}

        class FakePopen:
            def __init__(self, *a, env=None, **k):
                if env is not None and 'provider_chat "$1"' in a[0][2]:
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
            self.assertNotIn("RA_TASK_ID", seen)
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
        with mock.patch.object(agent_tasks.host_config, "chat_config", lambda **k: cfg), \
                mock.patch.object(agent_tasks.host_config, "env_file_defaults", lambda: None), \
                mock.patch.object(agent_tasks.host_config, "aws_client", lambda name, **kw: Lam()), \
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

    def test_alt_dir_without_login_is_hidden(self):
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

    def test_dev_pin_and_no_chat_inheritance(self):
        pinned, _ = self.start_plain("--profile", "CLAUDE-MAIN")
        self.assertEqual((pinned["profile_id"], pinned["route_id"]), ("claude-main", "claude-main"))
        auto, _ = self.start_plain(env={"RA_ACCOUNT": "alt", "RA_AGENT": "codex"})
        self.assertEqual((auto["agent"], auto["account"]), ("claude", "main"))
        self.assertNotIn("profile_id", auto)
        for flag in ("--agent", "--account"):
            with mock.patch("sys.stderr", io.StringIO()) as err, self.assertRaises(SystemExit):
                self.start_plain(flag, "alt")
            self.assertIn("Use --profile NAME_OR_ID", err.getvalue())

    def start_plain(self, *extra, env=None):
        argv = ["agent-dev", "start", "--repo", "repo", "--task", "do it", *extra]
        before = {j["id"] for j in dev_jobs.list_jobs()}
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print") as out, \
                mock.patch.dict(os.environ, env or {}), mock.patch("host_config.default_agent", return_value="claude"):
            self.agent_dev.main()
        (job,) = [j for j in dev_jobs.list_jobs() if j["id"] not in before]
        return job, out.call_args[0][0]

    def test_dev_rule_and_pin_follow_the_kind_mode(self):
        chain = ["claude-alt", "codex-alt", "claude-main"]
        support.write_routes({"dev": {"ref": "codex-alt", "mode": "top"}}, chain=chain)
        self.addCleanup(support.write_routes, {})
        self.logins |= {("codex", "alt"), ("claude", "alt")}
        job, said = self.start_plain()
        self.assertEqual(job["route_id"], "codex-alt")
        self.assertEqual(job["route_remaining"], ["claude-alt", "claude-main"])
        self.assertIn("First profile: codex-alt", said)
        job, _ = self.start_plain("--profile", "claude-main")
        self.assertEqual(job["profile_id"], "claude-main")
        self.assertEqual(job["route_remaining"], chain[:-1])

    def launch(self, job):
        runner = dev_jobs.Runner(job, None, None)
        self.addCleanup(runner.logf.close)
        runner.dev_rules = "rules"
        with mock.patch.object(runner, "attempt", return_value=("s", "done")):
            runner.agent_turn(None, "task", self.home, "rules")
        return job["run_profile_id"]

    def test_dev_none_reports_start_failure_at_launch(self):
        support.write_routes({"dev": {"ref": "codex-alt", "mode": "none"}}, chain=["claude-main"])
        self.addCleanup(support.write_routes, {})
        job, _ = self.start_plain()
        with self.assertRaisesRegex(dev_jobs.JobError, "Fallback is disabled"):
            self.launch(job)
        self.assertNotIn("run_profile_id", job)

    def test_dev_order_skips_unavailable_profiles_at_launch(self):
        support.write_routes({}, chain=["deepseek-pro", "codex-alt", "claude-main"])
        self.addCleanup(support.write_routes, {})
        with mock.patch.object(ul, "live_limit", return_value=False):
            job, _ = self.start_plain("--profile", "codex-alt")
            self.assertEqual(self.launch(job), "claude-main")
        self.assertEqual((job["profile_id"], job["route_id"]), ("codex-alt", "codex-alt"))
        self.assertEqual(job["route_remaining"], ["claude-main"])
        events = [e for e in support.agent_actions("route.resolve") if e["meta"].get("job_id") == job["id"]]
        self.assertEqual([(e["meta"]["candidate"], e["outcome"], e["reason"]) for e in events],
                         [("codex-alt", "skipped", "not_ready"), ("claude-main", "started", None),
                          ("claude-main", "ok", "completed")])

    def test_dev_pin_recovers_while_waiting_for_dependency(self):
        self.logins.add(("codex", "main"))
        support.write_routes({}, chain=["codex-main", "claude-main"])
        self.addCleanup(support.write_routes, {})
        dependency, _ = self.start_plain()
        limited = True
        with mock.patch.object(ul, "live_limit", side_effect=lambda agent, *a: limited and agent == "codex") as quota, \
                mock.patch.object(pr_sync, "refresh_dependencies"):
            job, _ = self.start_plain("--after", dependency["id"], "--profile", "codex-main")
            self.assertEqual((job["route_id"], job["route_remaining"]), ("codex-main", ["claude-main"]))
            self.assertTrue(job["signed"])
            self.assertEqual(job["after"], [dependency["id"]])
            quota.assert_not_called()
            limited = False
            self.assertEqual(self.launch(job), "codex-main")
            quota.assert_called_once()

    def test_dev_worker_skips_a_retired_starting_profile(self):
        from dataclasses import replace
        from ra_common import agent_profiles, destinations

        target = destinations.resolve(destinations.Ref("codex-main"))
        saved = agent_profiles.new_profile("Dev alternate", target, {}, {})
        support.write_routes({}, chain=["claude-main"])
        self.addCleanup(support.write_routes, {})
        with mock.patch.object(self.agent_dev.named_profiles, "load", return_value={saved.id: saved}):
            job, _ = self.start_plain("--profile", saved.name)
        with mock.patch.object(self.agent_dev.named_profiles, "load", return_value={saved.id: replace(saved, retired=True)}):
            self.assertEqual(self.launch(job), "claude-main")
        events = [e for e in support.agent_actions("route.resolve") if e["meta"].get("job_id") == job["id"]]
        self.assertEqual((events[0]["meta"]["candidate"], events[0]["reason"]), (saved.id, "unregistered"))

    @unittest.skipUnless(shutil.which("jq"), "jq is required for gateway status")
    def test_dev_skips_unready_gateway_alias_at_launch(self):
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
                        email_relay.run_routes_status(notice_sender(tg), {"chat_id": 42}, agents=["local", "codex"])
                        job, _ = self.start_plain()
                        selected = self.launch(job)
                    readiness = "ready" if expected == "local" else "⚠️ login or gateway isn't ready"
                    self.assertIn(f"New dev jobs: local · rank 1 · Sandbox: workspace-write · Fallback: down · {readiness}",
                                  tg.texts()[-1].splitlines())
                    self.assertEqual(selected, "local" if expected == "local" else "codex-main")
                    if expected == "codex":
                        skipped, queued, _ = support.agent_actions("route.resolve")[-3:]
                        self.assertEqual((skipped["meta"]["candidate"], skipped["reason"]), ("local", "not_ready"))
                        self.assertEqual(queued["meta"]["candidate"], "codex-main")

    def test_deepseek_never_runs_dev_jobs(self):
        support.write_routes({"dev": {"ref": "deepseek-pro", "mode": "none"}})
        self.addCleanup(support.write_routes, {})
        job, _ = self.start_plain("--profile", "deepseek-pro")
        with self.assertRaisesRegex(dev_jobs.JobError, "doesn't run dev jobs"):
            self.launch(job)
        support.write_routes({"dev": {"agent": "deepseek", "account": "main", "mode": "none"}})
        job, _ = self.start_plain()
        with self.assertRaisesRegex(dev_jobs.JobError, "doesn't run dev jobs"):
            self.launch(job)

    def test_old_jobs_show_main(self):
        self.assertIn("Selected profile: claude-main", dev_jobs.describe({"id": "abcdef", "status": "done",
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

        runner = dev_jobs.Runner({"id": "abcdef", "agent": "codex", "account": "alt"}, None, None)
        self.addCleanup(runner.logf.close)
        runner.check_cancel = lambda: None
        with mock.patch.object(dev_jobs.subprocess, "Popen", FakePopen), \
                mock.patch.object(dev_jobs, "CLI_GUARD_DIR", self.home / "guard"), \
                mock.patch.dict(os.environ, {"CODEX_HOME": "/leak"}):
            out = dev_jobs.Runner.agent_turn(runner, None, "task", self.home, "rules")
        self.assertEqual(out, ("s", "ok"))
        self.assertTrue(seen["CODEX_HOME"].endswith("/.codex-alt"))
        self.assertEqual(seen["RA_ACCOUNT"], "alt")


class TgSendTest(unittest.TestCase):
    def test_alt_dirs_are_secret(self):
        tg_send = support.load_tool("tg-send")
        home = pathlib.Path.home()
        for p in (home / ".claude-alt", home / ".codex-alt", home / ".claude/.credentials.json",
                  home / ".codex/auth.json"):
            self.assertIn(p, tg_send.SECRET_PATHS)


if __name__ == "__main__":
    unittest.main()
