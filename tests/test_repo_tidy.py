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
GRANDFATHERED = {}
TELEGRAM_ADAPTERS = {
    "telegram_api.py",
    "telegram_bridge.py",
    "telegram_format.py",
    "telegram_failures.py",
    "telegram_groups.py",
    "telegram_notices.py",
    "telegram_preview.py",
}
# The code that runs an agent turn talks to a turn_channel.TurnChannel. telegram_bridge.main() makes the Telegram one.
TURN_MODULES = {"bridge_workers.py", "chat_bridge.py", "chat_files.py", "chat_quotes.py", "chat_turn.py",
                "telegram_bridge.py", "turn_core.py",
                "turn_channel.py", "unattended_turn.py"}
RAW_CLIENT = {"tg", "Telegram", "TelegramNotices", "telegram_api", "telegram_client", "telegram_notices"}
BOT_API = re.compile(
    r"api\.telegram\.org|"
    r"""['"](?:sendMessage(?:Draft)?|sendDocument|sendPhoto|sendChatAction|editMessage\w+|"""
    r"""getChat\w*|getMe|getFile|pinChatMessage|unpinChatMessage|deleteMessage|answerCallbackQuery)['"]"""
)
WAKE_BOT = ROOT / "terraform/modules/wake-bot/src"
# Wake-bot files that may call the Bot API by method name: the Telegram adapters for the webhook entry (and its Bot API
# client), for owner cards and for chat lookups. handler.py has no Telegram code at all
# (test_wake_bot_handler_has_no_telegram_code).
WAKE_BOT_TELEGRAM = {"telegram_bot.py", "telegram_cards.py", "telegram_chats.py"}
WAKE_BOT_HANDLER_TELEGRAM = ("api.telegram.org", "urllib", "callback_query", "webhook_call")
# Task rules use the neutral chat port (chats.py), never the Bot API client or Telegram's group-migration fields.
WAKE_BOT_CHAT_RULES = {"chats.py", "tasks.py"}
CHAT_FIELDS = re.compile(r"telegram_(?:answer|api|send)\b|migrate_(?:to|from)_chat_id")
# Command answers and notices go out through the send port (cards.py). telegram_bot.py defines webhook_call (its
# append_result is telegram_cards.append_result's, for the bridge's own buttons).
WAKE_BOT_SENDS = re.compile(r"\b(?:telegram_(?:reply|reply_parts|send)|webhook_call)\b")
# Incoming events and their rules: Telegram's update fields and chat types stay in telegram_inbound.py. The queue
# message's own fields (update_id, media_group_id, ...) may be written, never read from an update.
WAKE_BOT_EVENT_RULES = {"inbound.py", "inbound_rules.py"}
UPDATE_FIELDS = re.compile(
    r"callback_query|message_reaction|chat_member|(?:actor|sender)_chat|(?:new|old)_reaction|custom_emoji|"
    r"reply_to_message|external_reply|forward_origin|forum_topic_created|is_(?:bot|manual|member)|can_pin_messages|"
    r"migrate_(?:to|from)_chat_id|supergroup|first_name|file_(?:name|size)|mime_type|\bcaption\b|"
    r"""(?:\.get\(|\[)['"](?:message|chat|from|text|quote|photo|document|user|type|date|update_id|message_id|"""
    r"""media_group_id)['"](?!\] = )""")
# Owner card producers: they use the neutral port (cards.py), never Telegram's card fields or methods.
WAKE_BOT_CARD_PRODUCERS = {"deploy.py", "email_approval.py", "repo_create.py", "task_settings.py",
                           "tasks.py", "telegram_settings.py"}
CARD_FIELDS = re.compile(r"inline_keyboard|callback_data|reply_markup|\bentities\b")
# The bridge's own buttons (chat, joblease, jobdecision, gcard, todo) are handled on the neutral cards.Tap: never the
# platform's own tap (tap.raw), its update or card fields, the Telegram adapters or Telegram calls through handler.py.
WAKE_BOT_TAP_HANDLERS = {"bridge_taps.py"}
TAP_RAW = re.compile(r"\.raw\b")
HANDLER_TELEGRAM_HELPERS = re.compile(
    r"telegram_\w+|webhook_call|answer_callback|answer_ok|append_result|callback_parts|chat_body")
# Wake-bot files that may import boto3: those that did before adapters were the rule (known debt), plus the schedule
# store's adapter. New code calls cloud services through an adapter module.
WAKE_BOT_BOTO3 = {"activity.py", "bill.py", "deploy.py", "eventbridge_schedules.py", "handler.py"}
# Task rules use the neutral port (schedule_store.py), never EventBridge Scheduler's names.
WAKE_BOT_SCHEDULE_RULES = {"schedule_store.py", "task_settings.py", "tasks.py"}
SCHEDULER_NAMES = re.compile(r"ScheduleExpression|EndDate|CreationDate|LastModificationDate|ActionAfterCompletion|"
                             r"GroupName|ResourceNotFoundException|ValidationException|\b(?:ENABLED|DISABLED)\b|\bsched\b|"
                             r"\b(?:create|update|delete|get|list)_schedules?\b")
# Group or private chat: neutral host code asks chat.chat_kind; only the Telegram adapters know its id rule (a group's
# id starts with "-"). These files parse command-line flags, not chat ids.
# A group check by hand: startswith("-"), or a regex that starts "-" then digits ("-[0-9]", "-\d"; not "-?[0-9]").
CHAT_ID_RULE = re.compile(r"""\.startswith\(\s*['"]-['"]|['"]\^?-(\[0-9\]|\\\\?d)""")
CHAT_ID_RULE_OK = {"mcp_host/mcp_registry.py", "tracing/tracing.py"}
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


def raw_client_names(tree):
    """Every way to name the raw client or its wrapper in tree: names, parameters, attributes and imports."""
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, ast.alias):
            names = [*node.name.split("."), node.asname]
        elif isinstance(node, ast.ImportFrom):
            names = (node.module or "").split(".")
        yield from (name for name in names if name in RAW_CLIENT)


def imports(source, module):
    """Whether source imports module (or from it), at any level."""
    for node in ast.walk(ast.parse(source)):
        names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                 else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
        if any(name.split(".")[0] == module for name in names):
            return True
    return False


# The neutral turn core and queue loop: a second chat platform reuses them. They import no Telegram adapter module;
# the Telegram-named helpers they still share with the Telegram code are listed in TELEGRAM_SHARED (chat_idle.py's
# size(); notices and buttons come from notice_format).
NEUTRAL_BRIDGE = {"chat_bridge.py", "turn_core.py"}
TELEGRAM_SHARED = {"telegram_format"}
# The chat id rule: only the chat_kind port imports it; everything else, Telegram's own modules too, asks the port.
CHAT_ID_RULE_MODULE = "telegram_chat_ids"
CHAT_ID_PORT = "chat/chat_kind.py"
# The two pinned cards build neutral text (Markdown, notice()) and send it through the notice port
# (owner_notice.NoticeChannel.send_card/edit_card); the Telegram adapter draws it.
NEUTRAL_CARDS = {"overview.py", "group_cards.py"}
CARD_ADAPTER_MODULES = {"telegram_format", "telegram_groups", "html"}


def imported_modules(source):
    """The last part of every module source imports, at any level (from chat import x -> x; from . import x -> x)."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name.rsplit(".", 1)[-1] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield (node.module or "").rsplit(".", 1)[-1]
            if node.module in ("chat", None):
                yield from (alias.name for alias in node.names)


def code_only(source):
    """The source without comments and docstrings."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(node) is not None:
            node.body = node.body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def tap_handler_violations(source):
    """Find access to platform fields, direct adapter imports, and handler.py's transport helpers."""
    code = code_only(source)
    for pattern in (TAP_RAW, CARD_FIELDS, UPDATE_FIELDS):
        yield from (match.group() for match in pattern.finditer(code))
    yield from (module for module in imported_modules(source) if module.startswith("telegram_"))

    nodes = list(ast.walk(ast.parse(source)))
    handler_aliases = {alias.asname or alias.name for node in nodes if isinstance(node, ast.Import)
                       for alias in node.names if alias.name == "handler"}
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module == "handler":
            yield from (alias.name for alias in node.names
                        if alias.name == "*" or HANDLER_TELEGRAM_HELPERS.fullmatch(alias.name))
        elif (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
              and node.value.id in handler_aliases and HANDLER_TELEGRAM_HELPERS.fullmatch(node.attr)):
            yield node.attr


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

    def test_turns_use_a_channel_not_the_client(self):
        for name in sorted(TURN_MODULES):
            tree = ast.parse((LIB / "chat" / name).read_text())
            if name == "telegram_bridge.py":
                main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
                tree.body.remove(main)
                made = [node.func.id for node in ast.walk(main) if isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name) and node.func.id in RAW_CLIENT]
                self.assertEqual(sorted(made), ["Telegram", "TelegramNotices"], "startup makes one channel")
            with self.subTest(file=name):
                self.assertEqual(list(raw_client_names(tree)), [], "use the turn channel (chat.turn_channel)")

    def test_core_and_loop_import_no_telegram_adapter(self):
        for name in sorted(NEUTRAL_BRIDGE):
            with self.subTest(file=name):
                found = {m for m in imported_modules((LIB / "chat" / name).read_text()) if "telegram" in m.lower()}
                self.assertLessEqual(found, TELEGRAM_SHARED, "only telegram_bridge.py builds the Telegram client")
        self.assertEqual(set(imported_modules("from chat import telegram_api\nfrom chat.telegram_notices import X")),
                         {"chat", "telegram_api", "telegram_notices"})
        relative = "from . import telegram_format as tf\nfrom .telegram_groups import X"
        self.assertLessEqual({"telegram_format", "telegram_groups"}, set(imported_modules(relative)))

    def test_pinned_cards_leave_formatting_to_the_adapter(self):
        for name in sorted(NEUTRAL_CARDS):
            with self.subTest(file=name):
                found = set(imported_modules((LIB / "chat" / name).read_text())) & CARD_ADAPTER_MODULES
                self.assertEqual(found, set(), "build Markdown or notice() text; send it with notices.send_card")

    def test_telegram_bridge_is_only_startup(self):
        tree = ast.parse((LIB / "chat/telegram_bridge.py").read_text())
        defined = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        self.assertEqual(defined, {"load_chat_config", "main"},
                         "turn code goes in turn_core.py, the loop in chat_bridge.py")
        for path in sorted(LIB.rglob("*.py")):
            with self.subTest(file=path.relative_to(LIB)):
                self.assertFalse(imports(path.read_text(), "telegram_bridge") or "telegram_bridge" in set(
                    imported_modules(path.read_text())), "import the module that owns the name")

    def test_group_checks_ask_the_chat_kind_port(self):
        for path in sorted(LIB.rglob("*.py")):
            name = path.relative_to(LIB).as_posix()
            if path.name.startswith("telegram_") or name in CHAT_ID_RULE_OK:
                continue
            with self.subTest(file=name):
                self.assertNotRegex(code_only(path.read_text()), CHAT_ID_RULE,
                                    "ask chat.chat_kind whether a chat is a group or private")
        for source in ('ok = str(chat).startswith("-")', "x.startswith( '-' )", 're.fullmatch(r"-[0-9]+", v)',
                       r're.match(r"^-\d+$", v)'):
            with self.subTest(source=source):
                self.assertRegex(code_only(source), CHAT_ID_RULE)
        for source in ('CHAT_ID = re.compile(r"-?[0-9]{1,20}")', 'x.lstrip("-")', 'f"{a}-{b}"'):
            with self.subTest(source=source):
                self.assertNotRegex(code_only(source), CHAT_ID_RULE)
        for name in CHAT_ID_RULE_OK:
            self.assertTrue((LIB / name).is_file(), f"remove {name} from CHAT_ID_RULE_OK")

    def test_only_the_port_imports_the_chat_id_rule(self):
        """Neutral code asks chat.chat_kind; importing telegram_chat_ids itself would skip the port."""
        files = sorted(LIB.rglob("*.py")) + sorted(p for p in (ROOT / "host/bin").iterdir()
                                                    if p.is_file() and p.read_text(errors="replace").startswith("#!")
                                                    and "python" in p.read_text(errors="replace").split("\n", 1)[0])
        importers = []
        for path in files:
            if CHAT_ID_RULE_MODULE in imported_modules(path.read_text()):
                importers.append(str(path.relative_to(ROOT)))
        self.assertEqual(importers, ["host/lib/" + CHAT_ID_PORT])

    def test_raw_client_names_are_found(self):
        for source in ("def handle(tg, msg): ...", "self.tg.send(1, 'x')", "from chat.telegram_api import Telegram as T",
                       "from chat import telegram_notices", "channel = TelegramNotices(client)"):
            with self.subTest(source=source):
                self.assertTrue(list(raw_client_names(ast.parse(source))))

    def test_wake_bot_telegram_calls_stay_in_the_adapter(self):
        for path in sorted(WAKE_BOT.glob("*.py")):
            source = path.read_text()
            with self.subTest(file=path.name):
                if path.name not in WAKE_BOT_TELEGRAM:
                    self.assertNotRegex(source, BOT_API, "use the ports: cards.py to send, chats.py for chat lookups")
                if path.name in WAKE_BOT_CARD_PRODUCERS:
                    self.assertNotRegex(source, CARD_FIELDS, "card producers use cards.Card and cards.Tap")
                if path.name not in ("telegram_cards.py", "telegram_bot.py"):
                    self.assertNotRegex(code_only(source), WAKE_BOT_SENDS,
                                        "answer commands and send notices through cards.py")
                if path.name in WAKE_BOT_CHAT_RULES:
                    self.assertNotRegex(code_only(source), CHAT_FIELDS, "ask about chats through chats.py")
                if path.name in WAKE_BOT_TAP_HANDLERS:
                    self.assertEqual(list(tap_handler_violations(source)), [],
                                     "read the tap's neutral fields, answer through cards.py")
                if path.name in WAKE_BOT_EVENT_RULES:
                    self.assertNotRegex(code_only(source), UPDATE_FIELDS, "read updates in telegram_inbound.py")
        # The check itself works: the adapter, which must read these fields, trips it.
        self.assertRegex(code_only((WAKE_BOT / "telegram_inbound.py").read_text()), UPDATE_FIELDS)
        self.assertRegex(code_only((WAKE_BOT / "telegram_cards.py").read_text()), WAKE_BOT_SENDS)
        self.assertTrue(WAKE_BOT_EVENT_RULES <= {path.name for path in WAKE_BOT.glob("*.py")})
        self.assertTrue(WAKE_BOT_TAP_HANDLERS <= {path.name for path in WAKE_BOT.glob("*.py")})
        self.assertTrue(WAKE_BOT_CARD_PRODUCERS <= {path.name for path in WAKE_BOT.glob("*.py")})

    def test_wake_bot_handler_has_no_telegram_code(self):
        # The entry module is platform-neutral: the Bot API client and the Telegram webhook are telegram_bot.py, so a
        # second chat platform adds its own entry next to it.
        handler = (WAKE_BOT / "handler.py").read_text()
        for needle in WAKE_BOT_HANDLER_TELEGRAM:
            with self.subTest(needle=needle):
                self.assertNotIn(needle, handler, "Telegram code goes in telegram_bot.py")
        self.assertNotRegex(code_only(handler), UPDATE_FIELDS, "read updates in telegram_inbound.py / telegram_bot.py")
        # The check itself works: the adapter has each of them.
        adapter = (WAKE_BOT / "telegram_bot.py").read_text() + (LIB / "chat/telegram_failures.py").read_text()
        for needle in WAKE_BOT_HANDLER_TELEGRAM:
            self.assertIn(needle, adapter)

    def test_bridge_taps_guard_rejects_adapter_bypasses(self):
        for source, violation in (
            ("import telegram_cards\ntelegram_cards.ack(tap, text)", "telegram_cards"),
            ("from chat import telegram_api as api", "telegram_api"),
            ("from handler import answer_ok", "answer_ok"),
            ("from handler import answer_ok as ack\nack(tap, text)", "answer_ok"),
            ("import handler as dispatch\ndispatch.answer_ok(tap, text)", "answer_ok"),
            ("import handler\nhandler.answer_ok(tap, text)", "answer_ok"),
            ("tap.raw", ".raw"),
        ):
            with self.subTest(source=source):
                self.assertIn(violation, list(tap_handler_violations(source)))
        self.assertEqual(list(tap_handler_violations("import cards\ncards.ack(tap, text)")), [])

    def test_wake_bot_boto3_stays_in_known_files(self):
        using = {path.name for path in WAKE_BOT.glob("*.py") if imports(path.read_text(), "boto3")}
        self.assertEqual(using, WAKE_BOT_BOTO3, "call cloud services through an adapter module")

    def test_task_rules_use_the_schedule_store_port(self):
        for name in sorted(WAKE_BOT_SCHEDULE_RULES):
            with self.subTest(file=name):
                self.assertNotRegex(code_only((WAKE_BOT / name).read_text()), SCHEDULER_NAMES,
                                    "reach schedules through schedule_store.py")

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
