"""Pin the owner-decision wire protocol and keep its HMAC checks in two modules."""

import ast
import json
import unittest
from unittest import mock

import support
from ra_common import approval, signed

support.add_wake_bot_src()
import owner_decision  # noqa: E402

# Recorded by running the original signers in origin/main at 2cd26193e38c46893fa7c3cc4ae418833eae77c4 (the routes
# commands re-signed with the same signer after their account value became a neutral example name).
# Settings signatures pin the new protocol. Button MACs are short base64url strings.
GOLDEN = json.loads((support.ROOT / "tests/fixtures/owner_decisions.json").read_text())
KEY = bytes(range(32))
DEPLOY_KEY = b"owner-deploy-fixture"
NOW = 1_700_000_000
VARIANTS = {"deploy_now": "deploy", "routes_command_legacy": "routes_command"}
HOST_ONLY = {"job_v1", "job_v2", "job_decision"}


class WireTest(unittest.TestCase):
    def test_lambda_signs_and_verifies_the_original_signatures(self):
        self.assertEqual(set(owner_decision.KINDS), set(GOLDEN) - HOST_ONLY - VARIANTS.keys())
        domains = [domain for domain, _ in owner_decision.KINDS.values()]
        self.assertEqual(len(set(domains)), len(domains))
        for name, token in GOLDEN.items():
            if name in HOST_ONLY:
                continue
            kind = VARIANTS.get(name, name)
            key = DEPLOY_KEY if kind == "deploy" else KEY
            with self.subTest(name=name):
                self.assertEqual(owner_decision.sign(kind, key, token), token["sig"])
                self.assertTrue(owner_decision.verify(kind, key, token))
                self.assertFalse(owner_decision.verify(kind, bytes(32), token))
                for other in owner_decision.KINDS.keys() - {kind}:
                    self.assertFalse(owner_decision.verify(other, key, token), other)

    def test_deploy_signature_binds_immediate_restart(self):
        self.assertFalse(owner_decision.verify("deploy", DEPLOY_KEY, dict(GOLDEN["deploy"], now=True)))
        self.assertFalse(owner_decision.verify("deploy", DEPLOY_KEY, dict(GOLDEN["deploy_now"], now=False)))

    def test_malformed_signatures_are_refused_before_utf8_encoding(self):
        for kind, signatures in (
            ("task_request", ("a" * 63, "A" * 64, "g" * 64)),
            ("gpu_request", ("a" * 63, "A" * 64, "g" * 64)),
            ("deploy", ("a" * 11, "a" * 11 + "=")),
        ):
            for sig in signatures:
                with self.subTest(kind=kind, sig=sig):
                    token = dict(GOLDEN[kind], sig=sig, bad="\ud800")
                    if kind == "deploy":
                        token["sha"] = "\ud800"
                    self.assertFalse(owner_decision.verify(kind, KEY, token))

    def test_host_accepts_original_card_signatures(self):
        cards = {
            "email": ("ra-email", "SIGNING_DOMAIN", "ACTIONS"),
            "drive": ("ra-drive", "SIGNING_DOMAIN", "ACTIONS"),
            "app": ("ra-app", "SIGNING_DOMAIN", "ACTIONS"),
            "calendar": ("ra-calendar", "SIGNING_DOMAIN", "ACTIONS"),
            "homeline": ("ra-homeline", "OPEN_DOMAIN", "ACTIONS"),
            "routes": ("ra-routes", "PROPOSAL_DOMAIN", "ACTIONS"),
            "peer": ("ra-mail", "CARD_DOMAIN", "CARD_ACTIONS"),
        }
        for kind, (name, domain, actions) in cards.items():
            with self.subTest(kind=kind):
                tool = support.load_tool(name)
                token = GOLDEN[kind]
                self.assertEqual(approval.check_token(token, KEY, NOW, getattr(tool, domain), getattr(tool, actions)),
                                 token)

    def test_host_accepts_original_sender_and_switch_signatures(self):
        email, homeline, mail = (support.load_tool(name) for name in ("ra-email", "ra-homeline", "ra-mail"))
        for kind, check in (("sendas", email.check_sendas_token), ("peer_command", mail.check_switch_token),
                            ("homeline_switch", homeline.check_switch_token),
                            ("laptop_switch", homeline.check_switch_token)):
            with self.subTest(kind=kind):
                self.assertEqual(check(GOLDEN[kind], KEY, NOW), GOLDEN[kind])

    def test_original_command_signatures_match_host_inputs(self):
        idle = support.load_tool("ra-idle")
        routes = support.load_tool("ra-routes")
        for kind, encode in (("idle_command", idle.command_signing_input),
                             ("routes_command", routes.command_signing_input),
                             ("routes_command_legacy", routes.command_signing_input),
                             ("profiles_command", routes.destinations.profile_command_input)):
            token = GOLDEN[kind]
            with self.subTest(kind=kind):
                self.assertTrue(signed.verify(KEY, encode(token), token["sig"]))

    def test_host_still_issues_original_task_and_gpu_signatures(self):
        task = GOLDEN["task_request"]
        with mock.patch.object(signed, "current_trace_id", return_value=None):
            self.assertEqual(signed.sign_task(KEY, {"action": "create", "title": "Café"}, None, NOW,
                                              nonce=task["nonce"]), task)
        self.assertEqual(signed.check_task(KEY, task, NOW), task)
        gpu = GOLDEN["gpu_request"]
        self.assertEqual(signed.sign_gpu(KEY, "start", None, NOW, via="bridge", nonce=gpu["nonce"]), gpu)

    def test_original_job_stamps_and_decisions(self):
        for version in (1, 2):
            job = GOLDEN[f"job_v{version}"].copy()
            stamp = {"v": version, "iat": job.pop("iat"), "sig": job.pop("sig")}
            if version == 2:
                self.assertEqual(signed.sign_job(KEY, job, None, NOW), stamp)
            self.assertEqual(signed.check_job(KEY, dict(job, signed=stamp), NOW, set()), job["id"])
        decision = GOLDEN["job_decision"]
        job, choice, nonce = (decision[k] for k in ("job", "choice", "nonce"))
        self.assertEqual(signed.sign_decision(KEY, {"job": job, "choice": choice}, None, NOW, nonce=nonce), decision)
        self.assertEqual(signed.check_decision(KEY, {"decision": decision, "job": job, "since": NOW}, NOW, set()),
                         (job, choice, nonce))


# Non-decision authentication and encryption. ra-app also has a legacy secret transfer protocol.
HMAC_MODULES = {
    "terraform/modules/wake-bot/src/owner_decision.py",
    "terraform/modules/wake-bot/src/github_webhook.py",
    "host/rootlib/ra_common/signed.py",
    "host/rootlib/ra_common/sealed.py",
    "host/lib/gateway/gateway_hooks.py",
    "host/lib/laptop_mcp_auth.py",
    "host/lib/sandbox_net.py",
    "host/lib/tracing/turn_record.py",
    "laptop/agent-browser/agent_browser.py",
    "laptop/home-proxy/home_proxy.py",
}
HMAC_FUNCTIONS = {"host/bin/ra-app": {"_keystream", "_tag", "open_secret"}}
HMAC_OPERATIONS = {"new", "digest", "compare_digest"}


class SigningTidyTest(unittest.TestCase):
    def test_hmac_calls_stay_in_signing_and_existing_auth_modules(self):
        root = support.ROOT
        modules = [path for area in ("host", "terraform/modules/wake-bot/src", "laptop")
                   for path in (root / area).rglob("*.py")]
        for path in (root / "host/bin").iterdir():
            if path.is_file() and path.suffix != ".py":
                with path.open("rb") as script:
                    shebang = script.readline()
                if shebang.startswith(b"#!") and b"python" in shebang:
                    modules.append(path)
        self.assertIn(root / "host/bin/ra-email", modules)
        self.assertIn(root / "host/bin/ra-turn", modules)
        violations = []
        for path in modules:
            name = path.relative_to(root).as_posix()
            if name in HMAC_MODULES:
                continue
            tree = ast.parse(path.read_bytes(), filename=name)
            exempt = {node for fn in tree.body
                      if isinstance(fn, ast.FunctionDef) and fn.name in HMAC_FUNCTIONS.get(name, ())
                      for node in ast.walk(fn)}
            aliases = {"hmac"} | {alias.asname for node in ast.walk(tree) if isinstance(node, ast.Import)
                                  for alias in node.names if alias.name == "hmac" and alias.asname}
            for node in ast.walk(tree):
                if node in exempt:
                    continue
                uses_hmac = (isinstance(node, ast.Attribute) and node.attr in HMAC_OPERATIONS
                             and isinstance(node.value, ast.Name) and node.value.id in aliases)
                imports_hmac = (isinstance(node, ast.ImportFrom) and node.module == "hmac"
                                and any(alias.name in HMAC_OPERATIONS | {"*"} for alias in node.names))
                if uses_hmac or imports_hmac:
                    violations.append(f"{name}:{node.lineno}")
        self.assertEqual(violations, [], "Route decision signatures through owner_decision.py or signed.py")
