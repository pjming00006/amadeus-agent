"""The root tools' Telegram approvals and Google setup come from ra_common only (approval.py, google.py).

- no root tool keeps its own copy of check_token / signing_input / preview_sha / request_hash / the AWS env
  helpers / invoke_bot, or of the OAuth setup helpers (pkce_pair, redirect_uri, consent_url, parse_redirect,
  existing_client); the thin invoke_bot / load_approval_key wrappers left (tests replace them) only delegate
- each tool's signing domain is pinned and matches the wake-bot Lambda's signer; a tap signed for one tool
  never passes for another
- a bot that answers but doesn't take a payload is Refused (exit 3) in every tool, through the tool's own
  invoke_bot; one that can't be reached is Failed (exit 1)
- parse_redirect keeps the strict rules (exact scopes, display-safe error text)

Each tool's own tests (test_email_approval, test_ra_drive, test_ra_app, test_ra_calendar, test_home_line)
prove preview binding and single use end to end.
"""

import ast
import hashlib
import io
import json
import os
import sys
import time
import types
import unittest
from unittest import mock

import support
from support import ROOT, load_tool

from ra_common import Failed, Refused, approval, google  # noqa: E402  (host/rootlib, put on sys.path by support)

support.add_wake_bot_src()
import owner_decision  # noqa: E402

KEY = bytes.fromhex("ab" * 32)
TOOLS = {name: load_tool(name) for name in ("ra-email", "ra-drive", "ra-app", "ra-calendar", "ra-homeline", "ra-repo")}
# tool -> (attribute holding its draft/request signing domain, the pinned value, the Lambda's kind)
DOMAINS = {
    "ra-email": ("SIGNING_DOMAIN", "ra-email-approval/v1", "email"),
    "ra-drive": ("SIGNING_DOMAIN", "ra-drive-share/v1", "drive"),
    "ra-app": ("SIGNING_DOMAIN", "ra-app-approval/v1", "app"),
    "ra-calendar": ("SIGNING_DOMAIN", "ra-calendar-event/v1", "calendar"),
    "ra-homeline": ("OPEN_DOMAIN", "ra-homeline-open/v1", "homeline"),
}
COPIES = ("check_token", "signing_input", "normalize_preview", "preview_sha", "request_hash", "draft_hash",
          "read_env_file", "root_aws_environment", "pkce_pair", "redirect_uri", "consent_url", "parse_redirect",
          "existing_client", "send_client")
WRAPPERS = ("invoke_bot", "load_approval_key", "aws", "chat_config")


def root_tools():
    """Every Python root tool in host/bin that loads ra_common."""
    for p in sorted((ROOT / "host/bin").glob("ra-*")):
        src = p.read_text()
        if src.startswith("#!/usr/bin/python3") and "\nload_rootlib()\n" in src:
            yield p.name, src


class NoCopiesTest(unittest.TestCase):
    def test_no_tool_keeps_its_own_approval_or_oauth_helpers(self):
        names = [n for n, _ in root_tools()]
        self.assertGreaterEqual(len(names), 7, names)
        for name, src in root_tools():
            for fn in ast.parse(src).body:
                if not isinstance(fn, ast.FunctionDef):
                    continue
                self.assertNotIn(fn.name, COPIES, f"{name} defines its own {fn.name}(); use ra_common")
                if fn.name in WRAPPERS:  # only a delegating wrapper (tests replace it): docstring + return
                    body = [s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
                    self.assertEqual(len(body), 1, f"{name}.{fn.name}")
                    self.assertIsInstance(body[0], ast.Return, f"{name}.{fn.name}")
                    self.assertIn("approval.", ast.unparse(body[0]), f"{name}.{fn.name} must call ra_common.approval")
            self.assertNotRegex(src, r"\bimport boto3\b", f"{name}: boto3 only through approval.aws()")
            self.assertNotIn('client("lambda"', src, name)
            self.assertNotIn("def check_signed", src, name)


class SigningDomainTest(unittest.TestCase):
    def token(self, kind, action, now):
        t = {"v": 1, "id": "a" * 12, "h": "b" * 32, "a": action, "exp": now + 600,
             "p": approval.preview_sha("the preview"), "u": "42"}
        t["sig"] = owner_decision.sign(kind, KEY, t)
        return t

    def test_domains_are_pinned_and_separate(self):
        now = int(time.time())
        domains = {name: getattr(TOOLS[name], attr) for name, (attr, _, _) in DOMAINS.items()}
        self.assertEqual(domains, {name: d for name, (_, d, _) in DOMAINS.items()})
        self.assertEqual(len(set(domains.values())), len(domains))
        for name, (_, domain, kind) in DOMAINS.items():
            tool = TOOLS[name]
            tok = self.token(kind, tool.ACTIONS[0], now)
            self.assertEqual(approval.check_token(dict(tok), KEY, now, domain, tool.ACTIONS), tok, name)
            for other, (_, other_domain, _) in DOMAINS.items():
                if other != name:
                    with self.assertRaisesRegex(Refused, "signature is wrong", msg=f"{name} tap for {other}"):
                        approval.check_token(dict(tok), KEY, now, other_domain, tool.ACTIONS)
            # every signed field is bound, and an action the tool doesn't know is refused
            for k, v in (("id", "c" * 12), ("h", "c" * 32), ("p", "c" * 64), ("u", "7"), ("exp", now + 601)):
                with self.assertRaises(Refused, msg=f"{name} {k}"):
                    approval.check_token(dict(tok, **{k: v}), KEY, now, domain, tool.ACTIONS)
            with self.assertRaisesRegex(Refused, "well-formed", msg=name):
                approval.check_token(dict(tok, a="nope"), KEY, now, domain, tool.ACTIONS)
            with self.assertRaisesRegex(Refused, "expired", msg=name):
                approval.check_token(dict(tok), KEY, now + 600, domain, tool.ACTIONS)

    def test_email_sendas_taps_keep_their_own_domain(self):
        now = int(time.time())
        t = {"v": 1, "act": "set_from", "mode": "me", "n": "c" * 32, "iat": now, "exp": now + approval.APPROVAL_TTL,
             "u": "42"}
        t["sig"] = owner_decision.sign("sendas", KEY, t)
        re_ = TOOLS["ra-email"]
        self.assertEqual(re_.check_sendas_token(dict(t), KEY, now), t)
        draft = self.token("email", "send", now)
        with self.assertRaisesRegex(Refused, "well-formed /sendas tap"):
            re_.check_sendas_token(draft, KEY, now)
        with self.assertRaisesRegex(Refused, "signature is wrong"):
            re_.check_sendas_token(dict(t, sig=owner_decision.sign("email", KEY, draft)), KEY, now)

    def test_preview_hash_and_request_hash_match_the_lambda(self):
        # Keep the Lambda handler out of sys.modules for tests with their own boto3 clients.
        with mock.patch.dict(sys.modules), mock.patch.dict(os.environ, {
            "INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42",
        }):
            sys.modules["boto3"] = types.SimpleNamespace(client=lambda *a, **k: None)
            import email_approval as ea
        text = " Héllo\r\n  world \n"
        self.assertEqual(approval.preview_sha(text), ea.preview_sha(text))
        meta = {"id": "a" * 12, "to": ["x@example.org"], "subject": "ü"}
        canon = json.dumps(meta, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(approval.request_hash(meta), hashlib.sha256(canon.encode()).hexdigest()[:32])


class FakeBoto3:
    """boto3 for approval.aws(): the chat config from SSM and the Lambda's reply (or an error)."""

    def __init__(self, reply=None, error=None, cfg=None):
        self.reply, self.error, self.payloads = reply, error, []
        self.cfg = {"function_name": "bot"} if cfg is None else cfg

    def client(self, name, region_name=None, config=None):
        if name == "ssm":
            return types.SimpleNamespace(get_parameter=lambda Name: {"Parameter": {"Value": json.dumps(self.cfg)}})

        self.config = config

        def invoke(FunctionName, Payload):
            if self.error:
                raise self.error
            self.payloads.append(json.loads(Payload))
            return {"Payload": io.BytesIO(json.dumps(self.reply).encode())}
        return types.SimpleNamespace(invoke=invoke)


class InvokeBotTest(unittest.TestCase):
    def call(self, name, fake):
        tool = TOOLS[name]
        with mock.patch.dict(sys.modules, {"boto3": fake}), mock.patch.dict(os.environ, {}), \
                mock.patch.object(tool, "ENV_FILE", os.devnull):
            if name == "ra-repo":
                return tool.invoke_bot(tool.chat_config(), {"x": 1})
            return tool.invoke_bot({"x": 1})

    def test_every_tool_refuses_on_a_bot_refusal_and_fails_when_unreachable(self):
        for name in TOOLS:
            fake = FakeBoto3({"ok": True, "id": "x"})
            self.assertEqual(self.call(name, fake), {"ok": True, "id": "x"}, name)
            self.assertEqual(fake.payloads, [{"x": 1}], name)
            self.assertIsNone(fake.config)
            for reply in ({"ok": False, "error": "not the owner's chat"}, None, ["ok"]):
                with self.assertRaisesRegex(Refused, "didn't take it", msg=name):
                    self.call(name, FakeBoto3(reply))
            with self.assertRaises(Failed, msg=name) as cm:
                self.call(name, FakeBoto3(error=OSError("no route")))
            self.assertNotIsInstance(cm.exception, Refused)
            self.assertIn("couldn't reach the Telegram bot", str(cm.exception))
            with self.assertRaisesRegex(Failed, "isn't set up", msg=name):
                self.call(name, FakeBoto3({"ok": True}, cfg={}))

    def test_only_an_explicit_safe_refusal_allows_the_bridge_to_repeat_a_notice(self):
        payload = {"email_notice": {"text": "private"}}
        for reply, expected in (({"ok": False}, None), (None, None), ({"ok": True}, True),
                                ({"ok": False, "fallback_safe": True}, False)):
            fake = FakeBoto3(reply)
            with mock.patch.object(approval, "aws", return_value=(fake, "region", None)):
                result = approval.notify(lambda body: approval.invoke_bot(body, None, {"function_name": "bot"}), payload)
            self.assertIs(result, expected)
            self.assertEqual(fake.payloads, [payload])
            self.assertEqual(fake.config.retries, {"total_max_attempts": 1})

    def test_refused_is_exit_3_failed_exit_1_in_every_tool(self):
        self.assertFalse(issubclass(Refused, Failed))
        for name, src in root_tools():
            if name == "ra-transcript":
                # test_transcript exercises the standalone writer's exit codes directly.
                continue
            main = src[src.index("\ndef main("):]
            self.assertRegex(main, r"except Refused as e:\n(?:.*\n){0,3}?\s+(return 3|code(, \w+)? = 3)\b", name)
            self.assertRegex(main, r"except \(?Failed[^:]*:\n(?:.*\n){0,3}?\s+(return 1|code(, \w+)? = 1)\b", name)


class ParseRedirectTest(unittest.TestCase):
    """The strict version every tool now shares (ra-email's had no display-safe error text)."""

    def test_error_text_is_one_safe_line_and_scopes_exact(self):
        url = f"{google.redirect_uri()}/?error=access_denied%0A%E2%80%AEspoof&state=s"
        with self.assertRaises(Failed) as cm:
            google.parse_redirect(url, "s", ["x"])
        self.assertNotIn("\n", str(cm.exception))
        self.assertNotIn("\u202e", str(cm.exception))
        ok = f"{google.redirect_uri()}/?state=s&code=4/abc&scope=x"
        self.assertEqual(google.parse_redirect(ok, "s", ["x"]), "4/abc")
        for bad in (ok.replace("state=s", "state=t"), ok.replace("scope=x", "scope=x+y"), ok.replace("code=4/abc", "")):
            with self.assertRaises(Failed):
                google.parse_redirect(bad, "s", ["x"])


if __name__ == "__main__":
    unittest.main()
