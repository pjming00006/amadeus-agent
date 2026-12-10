"""host/lib/host_config.py: the shared config.json / env-file / state-file helpers, and the tools that use them."""

import datetime
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import support  # noqa: F401  (host/lib on sys.path, no __pycache__)

support.stub_boto3()
from devjobs import dev_jobs  # noqa: E402
import host_config  # noqa: E402
import host_status  # noqa: E402
from chat import telegram_bridge as tb  # noqa: E402
from ra_common import trace  # noqa: E402
from tracing import tracing  # noqa: E402


class HostConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        self.cfg = self.dir / "config.json"
        self._orig = host_config.HOST_CONFIG
        host_config.HOST_CONFIG = self.cfg

    def tearDown(self):
        host_config.HOST_CONFIG = self._orig
        self.tmp.cleanup()

    def write(self, obj):
        self.cfg.write_text(obj if isinstance(obj, str) else json.dumps(obj))

    def test_missing_or_bad_config_falls_back(self):
        self.assertEqual(host_config.load(), {})
        self.assertEqual(host_config.default_agent(), "claude")
        self.assertEqual(host_config.settings(), {})
        self.assertEqual(host_config.chat_fallback(), [])
        for bad in ("not json", "[1, 2]", "null"):
            self.write(bad)
            self.assertEqual(host_config.load(), {}, bad)
            self.assertEqual(host_config.default_agent(), "claude", bad)

    def test_values(self):
        self.write({"provider": "codex", "settings": {"chat_fallback": " claude, ,gemini ,claude", "name": "box"}})
        self.assertEqual(host_config.default_agent(), "codex")
        self.assertEqual(host_config.settings()["name"], "box")
        self.assertEqual(host_config.chat_fallback(), ["claude", "gemini", "claude"])
        # An explicit cfg skips the file.
        self.assertEqual(host_config.default_agent({"provider": "x"}), "x")
        self.assertEqual(host_config.default_agent({}), "claude")
        self.assertEqual(host_config.chat_fallback({"settings": {"chat_fallback": "a,b"}}), ["a", "b"])

    def test_bridge_and_host_status_read_it(self):
        self.write({"provider": "codex", "settings": {"chat_fallback": "claude,codex,nope"}})
        self.assertEqual(tb.default_agent(), "codex")
        self.assertEqual(tb.fallback_agents(), ["claude", "codex", "nope"])
        self.assertEqual(host_status.config()["provider"], "codex")
        root = self.dir / "root"
        support.write_provider(root, "claude")
        support.write_provider(root, "codex")
        orig = host_status.RA_ROOT
        host_status.RA_ROOT = root
        try:
            # Main first, duplicates and providers without provider.sh dropped (agentctl fallback_providers).
            self.assertEqual(host_status.activity_providers(host_status.config()), ["codex", "claude"])
            self.assertEqual(host_status.activity_providers({"settings": {"chat_fallback": "codex, claude ,claude"}}),
                             ["claude", "codex"])
        finally:
            host_status.RA_ROOT = orig

    def test_env_file_defaults_never_override(self):
        env_file = self.dir / "env"
        env_file.write_text("AWS_REGION=eu-west-1\nRA_NAME=box\nEMPTY=\n# comment\nA=b=c\n")
        env = {"RA_NAME": "already"}
        host_config.env_file_defaults(env_file, env)
        self.assertEqual(env, {"RA_NAME": "already", "AWS_REGION": "eu-west-1", "A": "b=c"})
        host_config.env_file_defaults(self.dir / "missing", env)  # no error

    def test_write_json_is_atomic_and_creates_parent(self):
        p = self.dir / "a/b/state.json"
        host_config.write_json(p, {"x": 1}, indent=1)
        self.assertEqual(p.read_text(), json.dumps({"x": 1}, indent=1))
        host_config.write_json(p, {"x": 2})
        self.assertEqual(json.loads(p.read_text()), {"x": 2})
        self.assertEqual(sorted(x.name for x in p.parent.iterdir()), ["state.json"])  # no .tmp left

    def test_write_json_uses_distinct_temps_for_concurrent_writes(self):
        path = self.dir / "state.json"
        ready = threading.Barrier(2)
        replace = os.replace

        def replace_when_both_ready(source, target):
            ready.wait(timeout=5)
            replace(source, target)

        with mock.patch.object(host_config.os, "replace", side_effect=replace_when_both_ready):
            with ThreadPoolExecutor(max_workers=2) as pool:
                writes = [
                    pool.submit(host_config.write_json, path, {"x": value}, mode=0o640, unique_temp=True)
                    for value in (1, 2)
                ]
                for write in writes:
                    write.result()

        self.assertIn(json.loads(path.read_text()), ({"x": 1}, {"x": 2}))
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.dir.iterdir()), [path])

    def test_bridge_state_and_jobs_use_it(self):
        orig = tb.STATE_FILE, dev_jobs.JOBS_DIR
        tb.STATE_FILE = self.dir / "s/chats.json"
        dev_jobs.JOBS_DIR = self.dir / "jobs"
        try:
            tb.save_state({"1": {"agent": "fake"}})
            self.assertEqual(tb.load_state(), {"1": {"profile_id": "legacy:fake:main"}})
            self.assertEqual(tb.STATE_FILE.read_text(), json.dumps({"1": {"agent": "fake"}}, indent=1))
            dev_jobs.save_job({"id": "abc123", "status": "queued", "created": "t"})
            self.assertEqual(dev_jobs.load_job("abc123")["status"], "queued")
            self.assertEqual([j["id"] for j in dev_jobs.list_jobs()], ["abc123"])
            with self.assertRaises(ValueError):
                dev_jobs.save_job({"id": "../x"})
        finally:
            tb.STATE_FILE, dev_jobs.JOBS_DIR = orig


    def test_fallback_providers(self):
        root = self.dir / "root"
        for name in ("claude", "codex", "gemini"):
            support.write_provider(root, name)
        warned = []
        cfg = {"provider": "claude", "settings": {"chat_fallback": " codex, claude,nope,codex , gemini,"}}
        self.assertEqual(host_config.fallback_providers(cfg, root, warn=warned.append), ["codex", "gemini"])
        self.assertEqual(warned, ["nope"])
        # agentctl passes its own main provider (it dies earlier when config.json has none).
        self.assertEqual(host_config.fallback_providers(cfg, root, main="codex"), ["claude", "gemini"])
        self.assertEqual(host_config.fallback_providers({}, root), [])

    def test_ra_name_zone_and_aws_client(self):
        self.assertEqual(host_config.ra_name({}), "remote-agent")
        self.assertEqual(host_config.ra_name({"RA_NAME": ""}), "remote-agent")
        self.assertEqual(host_config.ra_name({"RA_NAME": "box"}), "box")
        self.assertEqual(host_config.zone("Europe/Berlin").key, "Europe/Berlin")
        for bad in ("", None, "Not/AZone", "../etc"):
            self.assertEqual(host_config.zone(bad).utcoffset(None).total_seconds(), 0, bad)
        seen = []

        class FakeSSM:
            def get_parameter(self, Name):
                seen.append(Name)
                return {"Parameter": {"Value": '{"telegram_user_ids": [1]}'}}

        fake = types.SimpleNamespace(client=lambda service, region_name=None: seen.append((service, region_name))
                                     or FakeSSM())
        with mock.patch.dict(sys.modules, {"boto3": fake}), \
                mock.patch.dict(os.environ, {"AWS_REGION": "eu-west-1", "RA_NAME": "box"}):
            self.assertEqual(host_config.chat_config(), {"telegram_user_ids": [1]})
        self.assertEqual(seen, [("ssm", "eu-west-1"), "/box/chat"])
        with mock.patch.dict(sys.modules, {"boto3": fake}), mock.patch.dict(os.environ, {"AWS_REGION": ""}):
            host_config.aws_client("logs")
        self.assertEqual(seen[-1], ("logs", None))  # boto3's own region lookup

    def test_install_publishes_zone_for_offline_trace_writers(self):
        tz = host_config.owner_tz
        path = self.dir / "public/timezone.json"
        with (mock.patch.object(tz, "INSTALLED_TZ", path),
              mock.patch.object(host_config, "env_file_defaults"),
              mock.patch.object(host_config, "chat_config", return_value={"timezone": "Asia/Tokyo"}) as chat,
              mock.patch.object(trace, "trace_write") as record,
              mock.patch.dict(os.environ, {"RA_TRACES": str(self.dir / "traces")})):
            self.assertEqual(host_config.main(["install-owner-timezone"]), 0)
            record.assert_called_once_with("agentctl", action="timezone.install")
            self.assertEqual(json.loads(path.read_text()), "Asia/Tokyo")
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o755)
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)

            class Clock(datetime.datetime):
                @classmethod
                def now(cls, tz=None):
                    return cls(2026, 12, 10, 20, tzinfo=datetime.timezone.utc).astimezone(tz)

            with mock.patch.object(tracing.datetime, "datetime", Clock):
                event = {"ts": tracing.stamp()}
                self.assertTrue(tracing.append("turns", event))
            trace_file = self.dir / "traces/turns/2026-12-11.jsonl"
            self.assertEqual(json.loads(trace_file.read_text())["ts"], "2026-12-11T05:00:00.000+09:00")
            chat.assert_called_once()
            chat.side_effect = OSError("offline")
            self.assertEqual(host_config.main(["install-owner-timezone"]), 0)
            self.assertEqual(tz.installed(), "Asia/Tokyo")
            with mock.patch.object(host_config, "write_json", side_effect=OSError("unwritable")):
                self.assertEqual(host_config.main(["install-owner-timezone"]), 1)
            record.assert_called_with("agentctl", 1, action="timezone.install", reason="write_failed")

    def test_install_renders_and_restarts_report_timer(self):
        ctl = support.ROOT / "host/bin/agentctl"
        source = ctl.read_text().split("install_report_timer() {", 1)[1].split("\n}\n", 1)[0]
        shell = "set -eu\n" + """
RA_ROOT=$1 SYSTEMD_DIR=$2 AGENT_USER=agent OWNER_TIMEZONE=Asia/Tokyo
REPORT_UNITS=(remote-agent-task-report.service remote-agent-task-report.timer)
systemctl() { printf '%s\\n' "$*" >&2; }
install_report_timer() {""" + source + """
}
install_report_timer
"""
        result = subprocess.run(["bash", "-c", shell, "bash", str(ctl.parents[1]), str(self.dir)],
                                check=True, text=True, capture_output=True)
        timer = (self.dir / "remote-agent-task-report.timer").read_text()
        self.assertIn("OnCalendar=Mon *-*-* 08:00:00 Asia/Tokyo", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("restart remote-agent-task-report.timer", result.stderr)

    def test_one_log_helper(self):
        from chat import email_relay
        from chat import telegram_api
        for mod in (tb, dev_jobs, email_relay, telegram_api):
            self.assertIs(mod.log, host_config.log, mod.__name__)


class AgentctlFallbackTest(unittest.TestCase):
    """agentctl's fallback_providers (bash) is host_config.fallback_providers, run with python3 -I."""

    def run_fallback(self, cfg, main="claude"):
        agentctl = (support.ROOT / "host/bin/agentctl").read_text()
        body = agentctl[agentctl.index("fallback_providers() {"):]
        body = body[:body.index("\n}\n") + 3]
        original = 'python3 -I "$RA_ROOT/lib/host_config.py"'
        self.assertIn(original, body)
        body = body.replace(original, shlex.join(support.tool_argv(support.LIB / "host_config.py")))
        with tempfile.TemporaryDirectory() as tmp:
            config = pathlib.Path(tmp) / "config.json"
            config.write_text(json.dumps(cfg))
            script = (f"set -euo pipefail; provider_name() {{ printf %s {main}; }}\n{body}\n"
                      f"RA_ROOT='{support.ROOT / 'host'}' CONFIG='{config}'; fallback_providers")
            return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                  env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))

    def test_trims_dedups_and_drops_main_and_unknown(self):
        r = self.run_fallback({"provider": "claude", "settings": {"chat_fallback": " codex ,claude, nope,codex,"}})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["codex"])
        self.assertIn("[agentctl] chat_fallback: unknown provider 'nope'", r.stderr)
        r = self.run_fallback({"provider": "codex", "settings": {"chat_fallback": "codex, claude"}}, main="codex")
        self.assertEqual(r.stdout.split(), ["claude"])
        self.assertEqual(self.run_fallback({"provider": "claude"}).stdout, "")

    def test_root_tools_list_is_the_one_install_skips(self):
        agentctl = (support.ROOT / "host/bin/agentctl").read_text()
        self.assertIn('case " agentctl ${ROOT_TOOLS[*]} ${SERVICE_TOOLS[*]} " in', agentctl)
        self.assertEqual(agentctl.count("ra-sleep ra-email ra-mail ra-drive ra-calendar ra-repo ra-app"), 1)


class CliImportTest(unittest.TestCase):
    """agent-tasks, deploy-logs and agent-dev find host/lib through their (symlinked) path."""

    def test_help_runs_through_a_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A boto3 stub on PYTHONPATH: --help must not need AWS (or real boto3).
            (pathlib.Path(tmp) / "boto3.py").write_text("def client(*a, **k):\n    raise SystemExit('no AWS in tests')\n")
            env = dict(os.environ, PYTHONPATH=tmp, PYTHONDONTWRITEBYTECODE="1")
            for tool in ("agent-tasks", "deploy-logs", "agent-dev"):
                link = pathlib.Path(tmp) / tool
                link.symlink_to(support.ROOT / "host/bin" / tool)
                r = subprocess.run([sys.executable, str(link), "--help"], capture_output=True, text=True, env=env)
                self.assertEqual(r.returncode, 0, f"{tool}: {r.stderr}")
                self.assertIn(f"usage: {tool}", r.stdout)


if __name__ == "__main__":
    unittest.main()
