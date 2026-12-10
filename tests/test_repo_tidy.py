"""Check settings documentation, code-map coverage for host tools and modules, and module size.

Pure file reads, no host code runs.
"""

import ast
import re
import unittest

from support import LIB, ROOT

MAX_LIB_LINES = 800
# Already over the limit when the check was added: capped at that size, so they can only shrink.
# Drop the entry once the file is split below MAX_LIB_LINES.
GRANDFATHERED = {"chat/telegram_bridge.py": 904}
TELEGRAM_ADAPTERS = {
    "telegram_api.py",
    "telegram_bridge.py",
    "telegram_files.py",
    "telegram_format.py",
    "telegram_groups.py",
    "telegram_notices.py",
    "telegram_reply.py",
}
BOT_API = re.compile(
    r"api\.telegram\.org|"
    r"""['"](?:sendMessage|sendDocument|sendPhoto|sendChatAction|editMessage\w+|"""
    r"""getChat\w*|getMe|getFile|pinChatMessage|unpinChatMessage|deleteMessage|answerCallbackQuery)['"]"""
)
CLIENT_METHODS = {"send", "call", "edit", "edit_text", "edit_buttons", "upload", "download", "typing_while", "_message"}


def telegram_client_uses(source):
    """Find raw client imports and calls, including access through adapter modules."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in node.names]
            if isinstance(node, ast.ImportFrom):
                names.append(node.module or "")
            if any(part.lstrip("_") in ("telegram_api", "Telegram") for name in names for part in name.split(".")):
                yield node.lineno
        if isinstance(node, ast.Attribute):
            receiver = getattr(node.value, "id", None) or getattr(node.value, "attr", None)
            if (node.attr.lstrip("_") in ("Telegram", "telegram_api")
                    or (receiver in ("tg", "TG", "Telegram", "telegram_client") and node.attr in CLIENT_METHODS)):
                yield node.lineno


class RepoTidyTest(unittest.TestCase):
    def test_host_telegram_calls_stay_in_the_adapter(self):
        allowed = {LIB / "chat" / name for name in TELEGRAM_ADAPTERS}
        for path in sorted((ROOT / "host").rglob("*")):
            if path in allowed or not path.is_file() or path.suffix not in ("", ".py", ".sh", ".js", ".mjs", ".cjs"):
                continue
            source = path.read_text()
            with self.subTest(file=path.relative_to(ROOT)):
                self.assertNotRegex(source, BOT_API, "use chat.owner_notice for host chat delivery")
                shebang = source.partition("\n")[0]
                if path.suffix == ".py" or (shebang.startswith("#!") and "python" in shebang):
                    self.assertEqual(list(telegram_client_uses(source)), [],
                                     "use chat.owner_notice for host chat delivery")

    def test_rejects_client_imports_and_aliases_from_adapters(self):
        for source in (
            "from chat.telegram_bridge import Telegram\nTelegram(token).send(chat, text)",
            "from chat.telegram_bridge import Telegram as Client\nClient(token).send(chat, text)",
            "from chat.telegram_bridge import _telegram_api as api\napi.Telegram(token).send(chat, text)",
            "from chat import telegram_bridge as bridge\nbridge.Telegram(token).send(chat, text)",
        ):
            with self.subTest(source=source):
                self.assertTrue(list(telegram_client_uses(source)))

    def test_provider_settings_are_documented(self):
        example = (ROOT / "terraform/envs/prod/terraform.tfvars.example").read_text()
        scripts = sorted(ROOT.glob("host/providers/*/provider.sh")) + [LIB / "common.sh"]
        self.assertGreater(len(scripts), 1)
        for script in scripts:
            for key in sorted(set(re.findall(r"\$\(setting ([A-Za-z0-9_]+)", script.read_text()))):
                with self.subTest(script=str(script.relative_to(ROOT)), key=key):
                    self.assertRegex(example, rf"\b{key}\b",
                                     f"document agent_settings key {key!r} in terraform.tfvars.example")

    def test_host_tools_and_modules_listed_in_code_map(self):
        code_map = "docs/architecture/code-map.md"
        text = (ROOT / code_map).read_text()
        tools = {path for path in (ROOT / "host/bin").iterdir() if path.is_file()}
        self.assertIn(ROOT / "host/bin/agentctl", tools)
        modules = {path for path in LIB.rglob("*.py") if path.is_file()}
        self.assertIn(LIB / "host_config.py", modules)
        for path in sorted(tools | modules):
            name = path.relative_to(ROOT).as_posix()
            with self.subTest(file=name):
                self.assertRegex(text, rf"(?m)^{re.escape(name)}[ \t]", f"add {name} to {code_map}")

    def test_host_lib_modules_are_small(self):
        for path in sorted(LIB.glob("**/*.py")):
            name = path.relative_to(LIB).as_posix()
            limit = GRANDFATHERED.get(name, MAX_LIB_LINES)
            with self.subTest(file=name):
                lines = len(path.read_text().splitlines())
                self.assertLessEqual(lines, limit, f"host/lib/{name} has {lines} lines (limit {limit}): "
                                     "split the file before adding features")

    def test_grandfathered_files_exist(self):
        for name in GRANDFATHERED:
            self.assertTrue((LIB / name).is_file(), f"remove {name} from GRANDFATHERED")


if __name__ == "__main__":
    unittest.main()
