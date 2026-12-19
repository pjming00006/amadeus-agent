"""Offline tests for new private GitHub repos: the host's root-only request (host/bin/ra-repo), the wake bot's
proposal, the owner's Create tap and the GitHub calls it makes (terraform/modules/wake-bot/src/repo_create.py),
and the chat bridge's hand-over for the clone (host/lib/chat/email_relay.py). No network, no AWS, no root.

The end-to-end tests wire the real pieces: ra-repo's invoke_bot calls the Lambda's handler directly, the fake
Telegram records the proposal message, a tap on it runs the Lambda's callback against a fake GitHub, and the
queued {"repo_created"} goes back into `ra-repo --created` through the bridge's relay.
"""

import base64
import io
import json
import os
import pathlib
import re
import shutil
import tempfile
import time
import types
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from support import notice_sender
import support
from support import FakeSSM, ROOT, load_tool


rr = load_tool("ra-repo")

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
from chat import email_relay  # noqa: E402

rc = h = None  # the Lambda's modules: imported in setUp (test_wake_bot_deploy brings its own boto3)


def lambda_modules():
    global rc, h, telegram_bot
    import handler
    import repo_create
    import telegram_bot
    rc, h = repo_create, handler


OWNER = "octo"
OWNER_TG = "42"
PROPOSALS = "/bot/repo-proposals"
TOKEN = "github_pat_test"


def pubkey(seed=1):
    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes([seed]) * 32
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


class Resp(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(json.dumps(body).encode() if body is not None else b"")
        self.status = status


def proposals(ssm):
    return {n: json.loads(v) for n, v in ssm.params.items() if n.startswith(PROPOSALS + "/")}


class FakeGitHub:
    """An in-memory GitHub: repos by lower-cased full name; records every call."""

    def __init__(self, login=OWNER, repos=(), renamed=()):
        self.login, self.repos, self.renamed, self.calls = login, {r.lower(): {} for r in repos}, set(renamed), []
        self.keys = {}

    def __call__(self, req):
        path = req.full_url.removeprefix(rc.API)
        body = json.loads(req.data) if req.data else None
        self.calls.append((req.get_method(), path, body))
        assert req.get_header("Authorization") == f"Bearer {TOKEN}"
        m, p = req.get_method(), path
        if (m, p) == ("GET", "/user"):
            return self.ok(200, {"login": self.login})
        if m == "GET" and re.fullmatch(r"/repos/[^/]+/[^/]+", p):
            full = p[len("/repos/"):].lower()
            if full in self.renamed:
                raise urllib.error.HTTPError(req.full_url, 301, "Moved", {}, io.BytesIO(b"{}"))
            if full in self.repos:
                return self.ok(200, {"full_name": full})
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"message":"Not Found"}'))
        if (m, p) == ("POST", "/user/repos"):
            full = f"{self.login}/{body['name']}"
            if full.lower() in self.repos:
                raise urllib.error.HTTPError(req.full_url, 422, "Unprocessable", {},
                                             io.BytesIO(b'{"message":"name already exists"}'))
            self.repos[full.lower()] = body
            return self.ok(201, {"full_name": full, "private": body["private"], "owner": {"login": self.login}})
        if m == "POST" and p.endswith("/keys"):
            self.keys.setdefault(p.split("/")[3].lower(), []).append(body)
            return self.ok(201, {"id": 1})
        raise AssertionError(f"unexpected GitHub call {m} {p}")

    @staticmethod
    def ok(status, body):
        return Resp(status, body)


class Base(unittest.TestCase):
    def setUp(self):
        lambda_modules()
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.api = support.FakeBotAPI()
        self.tg, self.queued = self.api.calls, []
        self.ssm = FakeSSM({f"{h.SECRETS_PREFIX}/{rc.TOKEN_NAME}": TOKEN,
                            f"{h.SECRETS_PREFIX}/telegram-webhook-secret": "s"})
        self.gh = FakeGitHub()
        patches = [(telegram_bot, "telegram_api", self.api), (h, "ssm", self.ssm),
                   (h, "send_to_bridge", lambda body: self.queued.append(body) if "activity_event" not in body else None),
                   (h, "wake_for_bridge", lambda origin=None: None), (h, "CHAT_QUEUE_URL", "q"),
                   (h, "ALLOWED_USER_IDS", {OWNER_TG}), (rc, "http_open", self.gh)]
        for mod, k, v in patches:
            p = mock.patch.object(mod, k, v)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": OWNER_TG, "GITHUB_OWNER": OWNER,
                                           "REPO_PROPOSALS_PATH": PROPOSALS})
        env.start()
        self.addCleanup(env.stop)

    def propose(self, name="notes", description="Reading notes", key=None):
        r = h.handler({"repo_proposal": {"name": name, "description": description, "pubkey": key or pubkey()}},
                      None)
        return json.loads(json.dumps(r))

    def shown(self):
        """(text, buttons) of the last proposal message."""
        method, params = [t for t in self.tg if t[0] == "sendMessage"][-1]
        return params["text"], params["reply_markup"]["inline_keyboard"]

    def tap(self, which="c", text=None, data=None, user=42, entities=None, secret="s", labels=None):
        shown_text, rows = self.shown()
        buttons = [b for row in rows for b in row]
        button = next(b for b in buttons if b["callback_data"].startswith(f"repo:{which}:"))
        data = data or button["callback_data"]
        if labels is not None:
            rows = [[{"text": labels, "callback_data": data}]]
        msg = {"message_id": 5, "chat": {"id": 42}, "text": shown_text if text is None else text,
               "reply_markup": {"inline_keyboard": rows}}
        if entities is not None:
            msg["entities"] = entities
        cq = {"id": "q1", "from": {"id": user}, "data": data, "message": msg}
        h._secrets["telegram-webhook-secret"] = "s"
        r = telegram_bot.handle_telegram({"body": json.dumps({"callback_query": cq})},
                              {"x-telegram-bot-api-secret-token": secret})
        return json.loads(r["body"]) if r.get("headers", {}).get("Content-Type") == "application/json" else r

    def toasts(self):
        return [p["text"] for m, p in self.tg if m == "answerCallbackQuery"]

    def creates(self):
        return [c for c in self.gh.calls if c[:2] == ("POST", "/user/repos")]


class NameTest(Base):
    GOOD = ["notes", "My-Repo_2", "a", "x.y", "a" * 64, "0day"]
    BAD = ["", "-x", ".hidden", "_x", "a" * 65, "x.git", "X.GIT", "a/b", "a b", "ü", "..", "a\n", None, 5]

    def test_lambda_and_host_agree(self):
        for name in self.GOOD:
            self.assertEqual(rc.check_name(name), name)
            self.assertEqual(rr.check_name(name), name)
        for name in self.BAD:
            with self.assertRaises(rc.Refused, msg=repr(name)):
                rc.check_name(name)
            with self.assertRaises(rr.Refused, msg=repr(name)):
                rr.check_name(name)
        self.assertEqual(rc.NAME_RE.pattern, rr.NAME_RE.pattern)
        self.assertEqual(rc.DESCRIPTION_MAX, rr.DESCRIPTION_MAX)

    def test_descriptions(self):
        for mod in (rc, rr):
            self.assertEqual(mod.check_description("  a   b "), "a b")
            self.assertEqual(mod.check_description(""), "")
            for bad in ("x" * 201, "line\nbreak", "bidi‮evil", "zero​width", "tab\tx"):
                with self.assertRaises(mod.Refused, msg=repr(bad)):
                    mod.check_description(bad)

    def test_pubkey(self):
        self.assertEqual(rc.check_pubkey(pubkey() + " remote-agent@host octo/notes"), pubkey())
        rsa = "ssh-rsa " + base64.b64encode(b"x" * 51).decode()
        for bad in ("", rsa, pubkey()[:-4], pubkey() + "\nssh-ed25519 AAAA", "ssh-ed25519 " + "A" * 68):
            with self.assertRaises(rc.Refused, msg=bad):
                rc.check_pubkey(bad)

    def test_bad_names_never_reach_telegram(self):
        for name in ("x.git", "../etc", "a" * 65):
            self.assertFalse(self.propose(name=name)["ok"])
        self.assertEqual(self.tg, [])
        self.assertEqual(proposals(self.ssm), {})


class ProposalTest(Base):
    def test_shown_in_the_owners_group_or_moved_to_the_private_chat(self):
        import telegram_cards
        self.api.groups = {-100: [42], -200: [42, 7]}
        for name, chat in (("notes", -100), ("notes2", -200), ("notes3", -300)):
            r = h.handler({"repo_proposal": {"name": name, "description": "x", "pubkey": pubkey(), "chat": chat}}, None)
            self.assertTrue(r["ok"], r)
        sends = self.api.sent()
        self.assertEqual([c for c, _ in sends], [-100, 42, -200, 42])
        self.assertIn("notes2", sends[1][1])
        self.assertNotIn("↪️ Sent here:", sends[0][1])
        for i in (1, 3):
            self.assertEqual(sends[i][1].count("↪️ Sent here: repo approval chat"), 1)
        self.assertEqual(sends[2][1], telegram_cards.MOVED_NOTICE)
        self.assertEqual({p["chat_id"] for p in proposals(self.ssm).values()}, {-100, 42})
        self.assertIn("Discarded", self.tap("d")["text"])

    def test_stores_and_shows_it(self):
        r = self.propose()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["owner"], OWNER)
        (stored,) = proposals(self.ssm).values()
        self.assertEqual((stored["name"], stored["description"], stored["pubkey"], stored["owner"]),
                         ("notes", "Reading notes", pubkey(), OWNER))
        self.assertAlmostEqual(stored["exp"], time.time() + 24 * 3600, delta=5)
        text, rows = self.shown()
        for part in (f"Repository: {OWNER}/notes", "Visibility: private", "Description: Reading notes",
                     rc.fingerprint(pubkey()), r["id"]):
            self.assertIn(part, text)
        self.assertEqual([[b["text"] for b in row] for row in rows], [[rc.LABELS["c"], rc.LABELS["d"]]])
        self.assertEqual(rows[0][0]["callback_data"], f"repo:c:{r['id']}:{rc.proposal_hash(stored)}")
        self.assertLessEqual(max(len(b["callback_data"].encode()) for b in rows[0]), 64)
        self.assertEqual(self.gh.calls, [])  # nothing on GitHub before the tap

    def test_fingerprint_matches_ssh_keygen(self):
        if not shutil.which("ssh-keygen"):
            self.skipTest("needs ssh-keygen")
        f = self.tmp / "k.pub"
        f.write_text(pubkey(7) + " c\n")
        import subprocess
        out = subprocess.run(["ssh-keygen", "-lf", str(f)], capture_output=True, text=True).stdout
        self.assertIn(rc.fingerprint(pubkey(7)), out)

    def test_not_set_up(self):
        del self.ssm.params[f"{h.SECRETS_PREFIX}/{rc.TOKEN_NAME}"]
        self.assertIn("make github-repo-admin-token", self.propose()["error"])
        with mock.patch.dict(os.environ, {"GITHUB_OWNER": ""}):
            self.assertIn("isn't set up", self.propose()["error"])
        self.assertEqual(self.tg, [])

    def test_same_name_waiting_and_cap(self):
        self.assertTrue(self.propose()["ok"])
        self.assertIn("already waiting", self.propose(name="NOTES")["error"])
        for i in range(rc.MAX_PENDING - 1):
            self.assertTrue(self.propose(name=f"r{i}")["ok"])
        self.assertIn("limit is 5 requests", self.propose(name="one-more")["error"])

    def test_expired_ones_are_cleaned_up(self):
        self.ssm.params[f"{PROPOSALS}/aaaaaaaaaaaa"] = json.dumps({"name": "old", "exp": 1})
        self.ssm.params[f"{PROPOSALS}/bbbbbbbbbbbb"] = "not json"
        self.assertTrue(self.propose(name="old")["ok"])
        self.assertEqual([p["name"] for p in proposals(self.ssm).values()], ["old"])

    def test_discard_from_the_host(self):
        r = self.propose()
        self.assertTrue(h.handler({"repo_discard": {"id": r["id"]}}, None)["ok"])
        self.assertEqual(proposals(self.ssm), {})
        self.assertIn("Discarded", self.tg[-1][1]["text"])
        self.assertFalse(h.handler({"repo_discard": {"id": r["id"]}}, None)["ok"])
        self.assertFalse(h.handler({"repo_discard": {"id": "../x"}}, None)["ok"])


class TapTest(Base):
    def setUp(self):
        super().setUp()
        self.r = self.propose()
        self.assertTrue(self.r["ok"], self.r)

    def test_create_makes_exactly_one_private_repo_with_the_key(self):
        out = self.tap("c")
        self.assertEqual([c[:2] for c in self.gh.calls],
                         [("GET", "/user"), ("GET", f"/repos/{OWNER}/notes"), ("POST", "/user/repos"),
                          ("POST", f"/repos/{OWNER}/notes/keys")])
        self.assertEqual(self.creates()[0][2], {"name": "notes", "description": "Reading notes", "private": True,
                                                "auto_init": True})
        self.assertEqual(self.gh.keys["notes"], [{"title": "remote-agent (aws)", "key": pubkey(), "read_only": False}])
        self.assertIn(f"✅ Created private repo {OWNER}/notes", out["text"])
        self.assertNotIn("reply_markup", out)  # buttons gone
        body, = self.queued
        self.assertRegex(body["trace_id"], r"^t_[0-9a-f]{16}$")
        self.assertEqual({k: v for k, v in body.items() if k != "trace_id"},
                         {"repo_created": {"id": self.r["id"], "owner": OWNER, "name": "notes"},
                          "chat_id": 42, "user_id": OWNER_TG, "text": ""})
        self.assertEqual(proposals(self.ssm), {})

    def test_failed_wake_preserves_clone_queue_acceptance(self):
        with mock.patch.object(h, "wake_for_bridge", side_effect=OSError), self.assertRaises(OSError):
            self.tap("c")
        body, = self.queued
        events = rc.activity.RECORDED
        self.assertEqual([(e["action"], e["outcome"], e["details"].get("reason")) for e in events],
                         [("create", "approved", None), ("create", "done", None), ("dispatch", "done", None),
                          ("wake", "failed", "wake_failed")])
        self.assertEqual({e["request_id"] for e in events}, {self.r["id"]})
        self.assertEqual({e["details"]["trace_id"] for e in events[2:]}, {body["trace_id"]})
        self.assertEqual(events[-1]["details"]["decision_trace_id"], events[0]["details"]["trace_id"])

    def test_replay_is_refused(self):
        self.tap("c")
        calls = len(self.gh.calls)
        self.tap("c")
        self.assertEqual(len(self.gh.calls), calls)
        self.assertIn("expired, was already used", self.toasts()[-1])
        self.assertEqual(len(self.queued), 1)

    def test_existing_repo_is_never_touched(self):
        self.gh.repos["octo/notes"] = {}
        out = self.tap("c")
        self.assertEqual(self.creates(), [])
        self.assertEqual(self.gh.keys, {})
        self.assertIn("already exists", out["text"])
        self.assertEqual(self.queued, [])

    def test_renamed_repo_old_name_counts_as_taken(self):
        self.gh.renamed.add("octo/notes")
        self.assertIn("already exists", self.tap("c")["text"])
        self.assertEqual(self.creates(), [])

    def test_hidden_repo_fails_at_create_without_a_key(self):
        # A repo the token can't see (404) still makes POST /user/repos fail: no deploy key anywhere.
        real = self.gh.__call__

        def hide(req):
            if req.get_method() == "GET" and req.full_url.endswith("/repos/octo/notes"):
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"{}"))
            return real(req)
        self.gh.repos["octo/notes"] = {}
        with mock.patch.object(rc, "http_open", hide):
            out = self.tap("c")
        self.assertIn("HTTP 422", out["text"])
        self.assertEqual(self.gh.keys, {})

    def test_token_of_another_account(self):
        self.gh.login = "someone-else"
        self.assertIn("token belongs to", self.tap("c")["text"])
        self.assertEqual(self.creates(), [])

    def test_public_result_gets_no_key(self):
        real = self.gh.__call__

        def public(req):
            r = real(req)
            if req.get_method() == "POST" and req.full_url.endswith("/user/repos"):
                return Resp(201, {"full_name": "octo/notes", "private": False, "owner": {"login": OWNER}})
            return r
        with mock.patch.object(rc, "http_open", public):
            out = self.tap("c")
        self.assertIn("no deploy key added", out["text"])
        self.assertEqual(self.gh.keys, {})

    def test_discard(self):
        out = self.tap("d")
        self.assertIn("Discarded", out["text"])
        self.assertEqual((self.gh.calls, self.queued, proposals(self.ssm)), ([], [], {}))
        self.tap("c")  # the Create button of the same message: gone
        self.assertEqual(self.gh.calls, [])

    def test_message_must_be_this_proposal(self):
        text, _ = self.shown()
        for kw in ({"text": text.replace("notes", "other")}, {"text": "Tap ✅ for a cat picture"},
                   {"entities": [{"type": "spoiler", "offset": 0, "length": 3}]},
                   {"labels": "🗑 Discard"},  # a Create button labelled as something else
                   {"data": f"repo:c:{self.r['id']}:{'0' * 32}"}):
            self.tap("c", **kw)
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(len(proposals(self.ssm)), 1)  # a bogus tap doesn't use it up
        self.tap("c")
        self.assertEqual(len(self.creates()), 1)

    def test_only_the_owner_with_the_live_webhook_secret(self):
        self.tap("c", user=7)
        self.assertEqual(self.toasts()[-1], "Not allowed.")
        with mock.patch.object(h, "ALLOWED_USER_IDS", {OWNER_TG, "7"}), \
                mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": f"{OWNER_TG},7"}):
            self.tap("c", user=7)  # allowlisted to chat, but not the owner
        self.assertEqual(self.toasts()[-1], "Not allowed.")
        r = self.tap("c", secret="old")
        self.assertEqual(r["statusCode"], 401)
        self.assertEqual(self.gh.calls, [])

    def test_expired(self):
        (name, p), = proposals(self.ssm).items()
        p["exp"] = int(time.time()) - 1
        self.ssm.params[name] = json.dumps(p)
        # The message shows the old expiry; re-render so only the time check differs.
        _, rows = self.shown()
        data = f"repo:c:{p['id']}:{rc.proposal_hash(p)}"
        rows[0][0]["callback_data"] = data
        self.tg.append(("sendMessage", {"text": rc.render(p), "reply_markup": {"inline_keyboard": rows}}))
        self.tap("c")
        self.assertIn("expired", self.toasts()[-1])
        self.assertEqual(self.gh.calls, [])

    def test_owner_change_since_request(self):
        with mock.patch.dict(os.environ, {"GITHUB_OWNER": "new-owner"}):
            self.assertIn("owner changed", self.tap("c")["text"])
        self.assertEqual(self.creates(), [])


class GitHubAllowlistTest(Base):
    def test_only_the_four_calls(self):
        for method, path in (("DELETE", "/repos/octo/notes"), ("PATCH", "/repos/octo/notes"),
                             ("PUT", "/repos/octo/notes/collaborators/x"), ("POST", "/orgs/x/repos"),
                             ("GET", "/repos/octo/notes/keys"), ("POST", "/repos/octo/notes/transfer"),
                             ("POST", "/user/repos/x"), ("GET", "/repos/octo/../x")):
            with self.assertRaises(rc.Refused, msg=f"{method} {path}"):
                rc.github(TOKEN, method, path)
        self.assertEqual(self.gh.calls, [])

    def test_source_never_asks_for_public(self):
        src = (ROOT / "terraform/modules/wake-bot/src/repo_create.py").read_text()
        self.assertEqual(src.count('"private": True'), 1)
        self.assertNotRegex(src, r'"private":\s*False|"visibility":|"DELETE"|"PATCH"|"PUT"')


class HostNeverHoldsTheTokenTest(unittest.TestCase):
    def test_host_code_never_reads_it(self):
        for p in [*(ROOT / "host").rglob("*")]:
            if p.is_file() and p.suffix not in (".pyc",):
                text = p.read_text(errors="replace")
                self.assertNotIn("github-repo-admin-token", text, p)
                if p.name == "ra-repo":
                    self.assertNotIn("api.github.com", text)

    def test_lambda_only_and_denied_to_the_host(self):
        chat = (ROOT / "terraform/modules/wake-bot/chat.tf").read_text()
        only = re.search(r"lambda_only_secrets\s*=\s*\[([^\]]*)\]", chat).group(1)
        self.assertIn('"github-repo-admin-token"', only)
        self.assertIn("DenyLambdaOnlySecrets", chat)
        self.assertIn("DenyWritingRepoProposals", chat)
        # The host's only allowed secret read is the bot token.
        allowed = re.findall(r'sid\s*=\s*"ReadBotToken".*?resources\s*=\s*\[([^\]]*)\]', chat, re.S)
        self.assertEqual(allowed, ['"arn:aws:ssm:${local.region}:${local.account}:parameter${local.bot_token_parameter}"'])
        self.assertIn('bot_token_parameter = "/${var.name}/secrets/telegram-bot-token"', chat)
        setup = (ROOT / "scripts/wake-setup.sh").read_text()
        self.assertIn("put_secret github-repo-admin-token", setup)
        make = (ROOT / "Makefile").read_text()
        self.assertRegex(make, r"github-repo-admin-token: .*\n\t\$\(WAKE\) github-repo-admin-token")
        self.assertIn('WAKE = ./scripts/wake-setup.sh $(VENV)/bin/aws $(REGION) "$(call tf_output,wake_url)" '
                      '"$(call tf_output,wake_secrets_prefix)"', make)


class HostTest(Base):
    """ra-repo (root faked) wired to the real Lambda handler and the bridge's relay."""

    def setUp(self):
        super().setUp()
        self.agentctl_calls = []
        self.clone_rc = 0
        (self.tmp / "secrets").mkdir(mode=0o700)
        (self.tmp / "workspace").mkdir()
        patches = [(rr, "SECRETS_DIR", str(self.tmp / "secrets")), (rr, "WORKSPACE", str(self.tmp / "workspace")),
                   (rr, "is_root", lambda: True), (rr, "agentctl", self.fake_agentctl),
                   (rr, "chat_config", lambda: {"function_name": "bot", "github_owner": OWNER}),
                   (rr, "invoke_bot", self.invoke)]
        for mod, k, v in patches:
            p = mock.patch.object(mod, k, v)
            p.start()
            self.addCleanup(p.stop)

    def fake_agentctl(self, *args, timeout=300):
        self.agentctl_calls.append(args)
        if args[0] == "repo-key":
            return 0, pubkey(3) + " remote-agent@host " + args[1] + "\n"
        return self.clone_rc, "cloned: /srv/agent/home/workspace/notes (main @ abc1234)\n"

    def invoke(self, cfg, payload):
        out = json.loads(json.dumps(h.handler(json.loads(json.dumps(payload)), None)))
        if not out.get("ok"):
            raise rr.Refused(f"the Telegram bot didn't take it: {out.get('error')}")
        return out

    def main(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = rr.main(list(argv)) if stdin is None else rr.run(list(argv), io.BytesIO(stdin))
        return code, out.getvalue(), err.getvalue()

    def test_request_tap_clone(self):
        origin = "t_0123456789abcdef"
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": origin}):
            code, out, err = self.main("request", "notes", "--description", "Reading notes")
        self.assertEqual(code, 0, err)
        rid = re.search(r"NOT created yet: request ([0-9a-f]{12}) waiting for the owner's approval in Telegram",
                        out).group(1)
        self.assertEqual(self.agentctl_calls, [("repo-key", f"{OWNER}/notes")])
        (stored,) = proposals(self.ssm).values()
        self.assertEqual(stored["pubkey"], pubkey(3))  # comment dropped
        self.assertEqual(stored["origin_trace_id"], origin)
        self.assertIn(rid, self.main("--list-pending")[1])
        self.tap("c")
        self.assertEqual(self.gh.keys["notes"][0]["key"], pubkey(3))
        (body,) = self.queued
        self.assertTrue(email_relay.wanted(body))
        approved, created, dispatch = h.activity.RECORDED
        self.assertEqual((approved["outcome"], approved["actor"]), ("approved", "owner"))
        self.assertEqual((created["outcome"], created["actor"]), ("done", "system"))
        self.assertEqual(created["details"]["origin_trace_id"], origin)
        self.assertNotEqual(created["details"]["trace_id"], body["trace_id"])
        self.assertEqual(dispatch["details"]["trace_id"], body["trace_id"])
        self.assertEqual(dispatch["details"]["decision_trace_id"], created["details"]["trace_id"])
        sent = []
        tg = types.SimpleNamespace(send=lambda chat, text, **_options: sent.append((chat, text)))

        def runner(argv, input, **kw):
            self.assertEqual(argv, ["sudo", "-n", "/usr/local/bin/ra-repo", "--created"])
            with mock.patch.dict(os.environ, {"RA_TRACE_ID": kw["env"]["RA_TRACE_ID"]}):
                code, out, err = self.main("--created", stdin=input)
            return types.SimpleNamespace(returncode=code, stdout=out.encode(), stderr=err.encode())
        email_relay.run_repo_created(notice_sender(tg), body, runner)
        self.assertEqual(self.agentctl_calls[-1], ("clone", f"{OWNER}/notes"))
        self.assertEqual(len(sent), 1)
        result = sent[0][1]
        self.assertTrue(result.startswith(f"✅ Repo cloned\nRepo: {OWNER}/notes\nSaved to: ~/workspace/notes"))
        self.assertIn("main @ abc1234", result.detail)
        self.assertEqual(self.main("--list-pending")[1].strip(), "(no repo requests waiting)")
        with self.assertRaises(rr.Refused):  # used up
            self.main("--created", stdin=json.dumps(body["repo_created"]).encode())
        self.assertEqual(len([c for c in self.agentctl_calls if c[0] == "clone"]), 1)

    def test_clone_failure_is_reported(self):
        self.main("request", "notes")
        self.tap("c")
        self.clone_rc = 128
        code, out, _ = self.main("--created", stdin=json.dumps(self.queued[0]["repo_created"]).encode())
        self.assertEqual(code, 1)
        result = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(result["detailed"])
        summary, detail = result["text"].split("── Details ──")
        self.assertIn("cloning it failed", summary)
        self.assertIn("Retry from an SSM shell", summary)
        self.assertIn("main @ abc1234", detail)

    def test_created_only_for_our_own_requests(self):
        with self.assertRaises(rr.Refused):
            self.main("--created", stdin=json.dumps({"id": "abcdefabcdef", "owner": OWNER, "name": "x"}).encode())
        self.main("request", "notes")
        rid = next(iter(proposals(self.ssm).values()))["id"]
        with self.assertRaises(rr.Refused):
            self.main("--created", stdin=json.dumps({"id": rid, "owner": OWNER, "name": "other"}).encode())
        self.assertNotIn(("clone", f"{OWNER}/other"), self.agentctl_calls)

    def test_refusals(self):
        (self.tmp / "workspace/taken").mkdir()
        self.assertEqual(self.main("request", "taken")[0], 3)
        self.assertEqual(self.main("request", "bad.git")[0], 3)
        self.assertEqual(self.main("request", "x", "--description", "a‮b")[0], 3)
        self.assertEqual(self.agentctl_calls, [])
        self.assertEqual(self.main("request", "notes")[0], 0)
        self.assertEqual(self.main("request", "notes")[0], 3)  # already waiting
        with mock.patch.object(rr, "chat_config", lambda: {"function_name": "bot", "github_owner": ""}):
            code, _, err = self.main("request", "other")
        self.assertEqual(code, 3)
        self.assertIn("aren't set up", err)

    def test_discard(self):
        self.main("request", "notes")
        rid = next(iter(proposals(self.ssm).values()))["id"]
        code, out, _ = self.main("--discard", rid)
        self.assertEqual(code, 0)
        self.assertEqual(proposals(self.ssm), {})
        self.assertEqual(self.main("--discard", rid)[0], 3)
        self.tap("c")
        self.assertEqual(self.gh.calls, [])

    @unittest.skipIf(os.geteuid() == 0, "needs a non-root user")
    def test_needs_root(self):
        with mock.patch.object(rr, "is_root", lambda: False):
            code, _, err = self.main("--list-pending")
        self.assertEqual(code, 1)
        self.assertIn("sudo ra-repo", err)


if __name__ == "__main__":
    unittest.main()
