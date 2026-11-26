"""host/lib/host_config.py: the shared config.json / env-file / state-file helpers, and the tools that use them."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

import support  # noqa: F401  (host/lib on sys.path, no __pycache__)

support.stub_boto3()
import dev_jobs  # noqa: E402
import host_config  # noqa: E402
import host_status  # noqa: E402
import telegram_bridge as tb  # noqa: E402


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

    def test_bridge_state_and_jobs_use_it(self):
        orig = tb.STATE_FILE, dev_jobs.JOBS_DIR
        tb.STATE_FILE = self.dir / "s/chats.json"
        dev_jobs.JOBS_DIR = self.dir / "jobs"
        try:
            tb.save_state({"1": {"agent": "fake"}})
            self.assertEqual(tb.load_state(), {"1": {"agent": "fake"}})
            self.assertEqual(tb.STATE_FILE.read_text(), json.dumps({"1": {"agent": "fake"}}, indent=1))
            dev_jobs.save_job({"id": "abc123", "status": "queued", "created": "t"})
            self.assertEqual(dev_jobs.load_job("abc123")["status"], "queued")
            self.assertEqual([j["id"] for j in dev_jobs.list_jobs()], ["abc123"])
            with self.assertRaises(ValueError):
                dev_jobs.save_job({"id": "../x"})
        finally:
            tb.STATE_FILE, dev_jobs.JOBS_DIR = orig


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
