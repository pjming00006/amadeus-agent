"""The wake-bot Lambda's real package imports on its own.

Terraform zips terraform/modules/wake-bot/src/** plus a hand-written map of host files
(terraform/modules/wake-bot/main.tf, data "archive_file" "bot"). The other tests put all of host/lib on
sys.path, so a shipped module importing a host module the zip leaves out (PR #244: chat.owner_notice) passes
them and crashes the live Lambda. This test rebuilds the zip layout in a temp dir and imports every shipped
module in a `python3 -I` subprocess that sees only that dir and the interpreter's site-packages (with stub
boto3/botocore behind them, which the Lambda runtime provides when the test env doesn't have them).
"""

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE = ROOT / "terraform" / "modules" / "wake-bot"
MAIN_TF = MODULE / "main.tf"
SRC = MODULE / "src"

# Lambda modules every import path goes through; the package must contain at least these.
REQUIRED = ("handler", "email_approval", "tasks", "deploy", "chat.telegram_failures")

# "zip/path.py" = "${path.module}/relative/source.py" inside the archive_file's merge({...}).
MAP_ENTRY = re.compile(r'^\s*"([^"]+)"\s*=\s*"\$\{path\.module\}/([^"]+)"\s*$', re.MULTILINE)
ENV_ENTRY = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*=\s*(.+?)\s*$", re.MULTILINE)

STUBS = {
    "boto3/__init__.py": '''
class _Client:
    """Offline stand-in: any API call fails (the import must not make one)."""

    def __init__(self, service):
        self._service = service

    def __getattr__(self, name):
        def call(*args, **kwargs):
            raise RuntimeError(f"stub boto3 {self._service}.{name} called at import")
        return call


def client(service, *args, **kwargs):
    return _Client(service)
''',
    "botocore/__init__.py": "",
    "botocore/exceptions.py": '''
class BotoCoreError(Exception):
    pass


class ClientError(Exception):
    def __init__(self, error_response=None, operation_name=""):
        super().__init__(operation_name)
        self.response = error_response or {}
        self.operation_name = operation_name
''',
}

# Runs in the child: import each module, report {module: [error type, missing name, message, file:line]}.
CHILD = r"""
import importlib, json, sys, traceback
errors = {}
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
    except BaseException as exc:
        tb = traceback.extract_tb(exc.__traceback__)
        where = f"{tb[-1].filename}:{tb[-1].lineno}" if tb else ""
        errors[name] = [type(exc).__name__, getattr(exc, "name", None), str(exc), where]
print(json.dumps(errors))
"""


def archive_block(text):
    start = text.index('data "archive_file" "bot"')
    end = text.index("\n}\n", start)
    return text[start:end]


def mapped_files(text):
    """{zip path: source path} from the explicit host-file map in the archive_file's merge()."""
    return {zip_path: (MODULE / rel).resolve() for zip_path, rel in MAP_ENTRY.findall(archive_block(text))}


def lambda_environment(text):
    """{name: terraform expression} from aws_lambda_function.bot's environment { variables = {...} }."""
    start = text.index('resource "aws_lambda_function" "bot"')
    block = text[text.index("environment {", start):]
    block = block[block.index("variables = {") + len("variables = {"):]
    return dict(ENV_ENTRY.findall(block[:block.index("\n    }")]))


def dummy_env(variables):
    """Offline values that parse like the real ones (tostring(number) -> a number, TIMEZONE -> a zone)."""
    env = {}
    for name, expr in variables.items():
        if expr.startswith("tostring("):
            env[name] = "1"
        elif name == "TIMEZONE":
            env[name] = "UTC"
        else:
            env[name] = f"dummy-{name.lower()}"
    return env


def build_package(dest):
    """Copy the Lambda's files into dest with the zip layout; return the package's module names."""
    text = MAIN_TF.read_text()
    mapped = mapped_files(text)
    if not mapped:
        raise AssertionError(f"parsed no mapped host files from {MAIN_TF}: did the archive_file format change?")
    files = {path.relative_to(SRC).as_posix(): path for path in SRC.rglob("*")
             if path.is_file() and "__pycache__" not in path.relative_to(SRC).parts}
    files.update(mapped)
    for zip_path, source in files.items():
        if not source.is_file():
            raise AssertionError(f"main.tf maps {zip_path} to {source}, which doesn't exist")
        target = dest / zip_path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    modules = []
    for zip_path in sorted(files):
        if not zip_path.endswith(".py"):
            continue
        parts = zip_path[:-3].split("/")
        if parts[-1] == "__init__":
            parts = parts[:-1]
        modules.append(".".join(parts))
    return modules


class LambdaPackageTest(unittest.TestCase):
    def test_parses_the_explicit_file_map(self):
        mapped = mapped_files(MAIN_TF.read_text())
        self.assertIn("chat/chat_delivery.py", mapped)
        self.assertTrue(all(path.is_file() for path in mapped.values()), mapped)

    def test_parses_the_lambda_environment(self):
        env = lambda_environment(MAIN_TF.read_text())
        self.assertIn("INSTANCE_ID", env)
        self.assertIn("SECRETS_PREFIX", env)

    def test_every_shipped_module_imports_from_the_package_alone(self):
        variables = lambda_environment(MAIN_TF.read_text())
        self.assertTrue(variables, "parsed no Lambda environment variables from main.tf")
        with tempfile.TemporaryDirectory() as tmp:
            package, stubs = pathlib.Path(tmp, "package"), pathlib.Path(tmp, "stubs")
            modules = build_package(package)
            for name in REQUIRED:
                self.assertIn(name, modules)
            for rel, body in STUBS.items():
                path = stubs / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body)
            # Only the package first and the stubs last: real boto3/botocore in site-packages win over the stubs.
            boot = (f"import sys; sys.path[:0] = [{str(package)!r}]; sys.path.append({str(stubs)!r}); "
                    f"sys.argv[1:] = {modules!r}; exec({CHILD!r})")
            env = {"PATH": "/usr/bin:/bin", "AWS_DEFAULT_REGION": "us-east-1", **dummy_env(variables)}
            result = subprocess.run([sys.executable, "-I", "-B", "-c", boot], check=False, cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        errors = json.loads(result.stdout.strip().splitlines()[-1])
        report = "\n".join(
            f"{module}: {kind} ({'missing ' + repr(missing) + ', ' if missing else ''}{message}) at {where}"
            for module, (kind, missing, message, where) in sorted(errors.items()))
        self.assertEqual(errors, {}, "Lambda package modules fail to import on their own "
                                     "(add the file to main.tf's archive_file map or import it lazily):\n" + report)


if __name__ == "__main__":
    unittest.main()
