"""Offline checks for laptop bootstrap, direct scripts and the CI runner."""
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from support import ROOT


class DevPythonTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.bin = self.root / ".venv/bin"
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.cache = self.root / "terraform cache"
        self.env = dict(os.environ, HOME=str(self.root), PATH=f"{self.tools}:/usr/bin:/bin",
                        TF_PLUGIN_CACHE_DIR=str(self.cache), PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
        for key in ("MAKEFLAGS", "MAKELEVEL", "MFLAGS", "MAKEOVERRIDES"):
            self.env.pop(key, None)
        for name in ("Makefile", ".python-version", "scripts/dev-python.sh", "scripts/dev-setup.sh"):
            self.copy(name)
        self.pin = (self.root / ".python-version").read_text().strip()
        self.helper = self.root / "scripts/dev-python.sh"

    def copy(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, path)
        return path

    def script(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nset -e\n" + body + "\n")
        path.chmod(0o755)

    def command(self, *args, cwd=None):
        return subprocess.run(args, check=False, cwd=cwd or self.root, env=self.env, stdin=subprocess.DEVNULL,
                              text=True, capture_output=True, timeout=20)

    def test_validate_checks_runner_even_with_a_matching_venv(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/validate.yml").read_text())
        steps = workflow["jobs"]["validate"]["steps"]
        check = next(i for i, step in enumerate(steps) if "dev-python.sh --check-runner" in step.get("run", ""))
        self.assertLess(check, next(i for i, step in enumerate(steps) if "actions/cache@" in step.get("uses", "")))
        self.bin.mkdir(parents=True)
        (self.bin / "python").symlink_to(sys.executable)
        self.assertEqual(self.command(self.helper).stdout.strip(), str(self.bin / "python"))
        self.script(self.tools / "python3", "echo 3.9")
        result = self.command(self.helper, "--check-runner")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("3.9", result.stderr)
        self.assertIn(self.pin, result.stderr)
        (self.tools / "python3").unlink()
        (self.tools / "python3").symlink_to(sys.executable)
        self.assertEqual(self.command(self.helper, "--check-runner").returncode, 0)

    def test_direct_scripts_check_before_arguments_or_side_effects(self):
        for name in ("scripts/app-secret.sh", "scripts/apply-prod.sh", "scripts/chromium-pin.sh",
                     "scripts/deploy-setup.sh", "scripts/email-approval-key.sh", "scripts/gateway-secret.sh",
                     "scripts/gpu-key.sh", "scripts/gpu-model/push.sh", "scripts/home-line-setup.sh",
                     "scripts/mcp-lock.sh", "scripts/ssm-exec.sh", "scripts/wake-setup.sh",
                     "scripts/cli-pin.py", "scripts/chrome-pin-check.py", "scripts/gpu-model/pins.py",
                     "laptop/agent-browser/agent-browser.sh", "laptop/agent-browser/agent_browser.py",
                     "laptop/home-proxy/home-proxy.sh", "laptop/home-proxy/home_proxy.py"):
            with self.subTest(name=name):
                script = self.copy(name)
                result = self.command(script, "status", cwd=self.tools)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn("make dev-code", result.stderr)

    def test_mac_agents_check_python_on_every_launch(self):
        self.script(self.tools / "uname", "echo Darwin")
        self.script(self.tools / "launchctl", "exit 0")
        self.bin.mkdir(parents=True)
        python = self.bin / "python"
        (self.root / "host").symlink_to(ROOT / "host")
        self.copy("laptop/home-proxy/home_proxy.py")
        self.copy("laptop/agent-browser/agent_browser.py")
        for name in ("home-proxy", "agent-browser"):
            with self.subTest(name=name):
                self.copy("scripts/dev-python.sh")
                self.copy(".python-version")
                python.unlink(missing_ok=True)
                python.symlink_to(sys.executable)
                app = self.root / "Library/Application Support" / f"remote-agent-{name}"
                app.mkdir(parents=True)
                (app / "config.json").write_text("{}")
                installer = self.copy(f"laptop/{name}/{name}.sh")
                result = self.command(installer, "install")
                self.assertEqual(result.returncode, 0, result.stderr)
                plist = self.root / "Library/LaunchAgents" / f"com.remote-agent.{name}.plist"
                args = plistlib.loads(plist.read_bytes())["ProgramArguments"]
                # Changing branches must not replace the code launchd runs at login.
                self.script(self.helper, "exit 97")
                self.assertEqual(Path(args[0]), app / "dev-python.sh")
                result = self.command(*args[:-1], "--help", cwd=self.tools)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout)
                # Run exactly what launchd will run, without starting a real service.
                daemon = app / (name.replace("-", "_") + ".py")
                daemon.write_text("import sys\nprint(sys.flags.isolated, sys.flags.no_site, *sys.argv[1:])\n")
                result = self.command(*args, cwd=self.tools)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "1 1 serve\n")
                (self.root / ".python-version").write_text("3.99\n")
                result = self.command(*args, cwd=self.tools)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("3.99", result.stderr)
                self.copy(".python-version")
                python.unlink()
                for state in ("missing", "old"):
                    with self.subTest(state=state):
                        if state == "old":
                            self.script(python, "echo 3.9")
                        result = self.command(*args, cwd=self.tools)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                        self.assertIn("make dev-code", result.stderr)
                python.unlink(missing_ok=True)
                result = self.command(installer, "uninstall")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((app / "dev-python.sh").exists())

    def test_invalid_venv_stops_before_cache_terraform_or_file_check(self):
        self.script(self.bin / "terraform", "touch called")
        script = self.copy("scripts/app-secret.sh")
        for state in ("missing", "old"):
            if state == "old":
                self.script(self.bin / "python", "echo 3.9")
            for command in (("make", "app-secret"), ("make", "-j2", "gpu-key"), (script,)):
                with self.subTest(state=state, command=command):
                    result = self.command(*command)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("make dev-code", result.stderr)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertFalse(self.cache.exists())
                    self.assertFalse((self.root / "called").exists())

    def test_missing_mac_python_leaves_old_venv_intact(self):
        (self.root / ".python-version").write_text("3.99\n")
        self.script(self.tools / "uname", "echo Darwin")
        self.script(self.bin / "python", "echo 3.9")
        result = self.command("scripts/dev-setup.sh", "--code-only")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("brew install python@3.99", result.stderr)
        self.assertTrue((self.bin / "python").exists())

    def test_dev_code_rebuild_and_app_secret_import(self):
        # Create a real venv. Stand in for pip and its installed tools to keep this offline.
        (self.root / "requirements-dev.txt").touch()
        self.script(self.tools / "python3", "exit 99")
        self.env["REAL_PYTHON"] = sys.executable
        self.script(self.tools / f"python{self.pin}", """
if [ "$3" = venv ]; then
    "$REAL_PYTHON" "$@" --without-pip
    site=$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
    cat >"$site/pip.py" <<'EOF'
import os, sys
if "install" in sys.argv:
    for tool in ("ruff", "shellcheck"):
        os.symlink("/usr/bin/true", ".venv/bin/" + tool)
EOF
else
    exec "$REAL_PYTHON" "$@"
fi""")
        self.script(self.bin / "python", "echo 3.9")
        self.script(self.bin / f"python{self.pin}", "echo 3.9")
        self.script(self.bin / "terraform", "echo test")
        self.script(self.bin / "session-manager-plugin", "exit 0")
        self.script(self.root / ".venv/aws-cli/aws", "exit 99")
        (self.bin / "aws").symlink_to("../aws-cli/aws")
        result = self.command("make", "dev-code")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.cache.exists())
        self.assertTrue((self.bin / "session-manager-plugin").exists())
        self.assertTrue((self.bin / "aws").exists())
        self.assertEqual(self.command(self.helper).returncode, 0)

        # A synthetic oversized file stops after ra-app loads, before any SSM call.
        self.copy("scripts/app-secret.sh")
        (self.root / "host").symlink_to(ROOT / "host")
        with (self.root / "large").open("wb") as file:
            file.truncate(2_000_000)
        result = self.command("make", "app-secret", "APP=demo", "NAME=example", "FILE=large")
        self.assertIn("file is too large for an app secret", result.stderr, result.stderr)
        self.assertTrue(self.cache.is_dir())
