"""Offline tests for emails to people off the ra-email allowlist: drafts (host/bin/ra-email), the owner's
Telegram tap signed by the wake bot (terraform/modules/wake-bot/src/email_approval.py) and the chat
bridge's hand-over (host/lib/telegram_bridge.py). No network, no AWS, no root needed.

The end-to-end tests wire the real pieces together: ra-email's invoke_bot calls the Lambda's handlers
directly, the fake Telegram records the proposal text, a tap on it is signed by the Lambda, and the
queued approval goes back into `ra-email --approval`.
"""

import io
import json
import os
import pathlib
import stat
import sys
import time
import types
import unittest
from unittest import mock

import support
from test_ra_email import OWNER, Base, ra

REAL_INVOKE_BOT = ra.invoke_bot  # Base replaces it with FakeBot

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
import email_relay  # noqa: E402
import telegram_bridge as tb  # noqa: E402

ea = h = None  # the Lambda's modules: imported in setUp, after discovery (test_wake_bot_deploy brings its own boto3)


def lambda_modules():
    global ea, h
    import email_approval
    import handler
    ea, h = email_approval, handler

HOTEL = "reservations@hotel.example"
KEY = "ab" * 32
OWNER_TG = "42"


class ParameterNotFound(Exception):
    pass


class FakeSSM:
    exceptions = types.SimpleNamespace(ParameterNotFound=ParameterNotFound)

    def __init__(self, params=None):
        self.params = dict(params or {})

    def get_parameter(self, Name, WithDecryption=False):
        if Name not in self.params:
            raise ParameterNotFound(Name)
        return {"Parameter": {"Value": self.params[Name]}}


class EmailBase(Base):
    """ra-email in a temp dir (Base), plus the wake bot with a fake Telegram, SSM and queue."""

    def setUp(self):
        super().setUp()
        lambda_modules()
        self.tg = []         # (method, params) the Lambda sent to Telegram
        self.queued = []     # bodies the Lambda queued for the bridge
        self.ssm = FakeSSM({f"{h.SECRETS_PREFIX}/{ea.KEY_NAME}": KEY,
                            f"{h.SECRETS_PREFIX}/telegram-webhook-secret": "s"})
        patches = [(h, "telegram_api", self.fake_telegram), (h, "ssm", self.ssm),
                   (h, "queue_for_bridge", lambda body: self.queued.append(body)), (h, "CHAT_QUEUE_URL", "q"),
                   (h, "ALLOWED_USER_IDS", {OWNER_TG})]
        for mod, k, v in patches:
            p = mock.patch.object(mod, k, v)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": OWNER_TG})
        env.start()
        self.addCleanup(env.stop)
        self.setup_files()
        ra.write_private(ra.path("approval.key"), KEY + "\n")

    def fake_telegram(self, method, **params):
        self.tg.append((method, params))
        return {"ok": True, "result": {"message_id": len(self.tg)}}

    def wire_lambda(self):
        """ra-email's invoke_bot -> the Lambda's direct-invoke handler (as boto3 would)."""
        def invoke(payload):
            self.bot.calls.append(payload)
            out = json.loads(json.dumps(h.handler(json.loads(json.dumps(payload)), None)))
            if not out.get("ok"):
                raise ra.Failed(out.get("error"))
            return out
        p = mock.patch.object(ra, "invoke_bot", invoke)
        p.start()
        self.addCleanup(p.stop)

    def propose(self, *argv, to=(HOTEL,), body="Could we have a quiet room?\nThanks"):
        args = [a for t in to for a in ("--to", t)] + ["--subject", "Late check-in", *argv]
        code, out, err = self.main(*args, stdin=body.encode())
        self.assertEqual(code, 0, err)
        self.assertIn("NOT sent", out)
        prop = self.bot.proposals()[-1]
        return prop["id"], prop["hash"], prop["text"]

    def token(self, did, dh, text, action="send", exp=None, key=KEY, user=OWNER_TG):
        t = {"v": 1, "id": did, "h": dh, "a": action, "exp": int(time.time()) + 600 if exp is None else exp,
             "p": ra.preview_sha(text), "u": user}
        t["sig"] = ea.sign(bytes.fromhex(key), t)
        return t

    def approve(self, token):
        code, out, err = self.main("--approval", stdin=json.dumps(token).encode())
        return code, json.loads(out.strip().splitlines()[-1]), err

    def tap(self, data, text, user=42, entities=None, secret="s"):
        msg = {"message_id": 5, "chat": {"id": 42}, "text": text}
        if entities is not None:
            msg["entities"] = entities
        cq = {"id": "q1", "from": {"id": user}, "data": data, "message": msg}
        h._secrets["telegram-webhook-secret"] = "s"
        return h.handle_telegram({"body": json.dumps({"callback_query": cq})},
                                 {"x-telegram-bot-api-secret-token": secret})

    def log_events(self):
        return [json.loads(line)["event"] for line in pathlib.Path(ra.path("email.log")).read_text().splitlines()]


class ProposeTest(EmailBase):
    def test_off_allowlist_makes_a_frozen_draft_and_sends_nothing(self):
        did, dh, text = self.propose()
        self.assertEqual(self.google.calls, [])
        self.assertRegex(did, r"^[0-9a-f]{12}$")
        self.assertRegex(dh, r"^[0-9a-f]{32}$")
        for kind in ("json", "eml"):
            st = os.stat(ra.draft_file(did, kind))
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(ra.pending_dir()).st_mode), 0o700)
        meta = json.loads(pathlib.Path(ra.draft_file(did)).read_text())
        self.assertEqual(ra.draft_hash(meta), dh)
        self.assertEqual((meta["to"], meta["cc"], meta["reply_to"]), ([HOTEL], [OWNER], OWNER))
        self.assertEqual(meta["expires"] - meta["created"], ra.DRAFT_TTL)
        for want in (f"draft {did}", f"To: {HOTEL}", f"Cc: {OWNER}", f"Reply-To: {OWNER}", "Subject: Late check-in",
                     "Could we have a quiet room?", dh):
            self.assertIn(want, text)
        self.assertIn("proposed", self.log_events())

    def test_allowlisted_recipients_still_send_at_once(self):
        code, out, err = self.main("--subject", "x", "--body", "y")
        self.assertEqual(code, 0, err)
        self.assertIn("Sent to", out)
        self.assertEqual(len(self.google.sent()), 1)
        self.assertEqual(self.bot.calls, [])
        (msg, _), = self.google.sent()
        self.assertIsNone(msg["Cc"])
        self.assertIsNone(msg["Reply-To"])

    def test_propose_flag_for_allowlisted(self):
        did, _, text = self.propose("--propose", to=(OWNER,))
        self.assertEqual(self.google.calls, [])
        meta = json.loads(pathlib.Path(ra.draft_file(did)).read_text())
        self.assertFalse(meta["external"])
        self.assertEqual(meta["cc"], [])  # allowlisted: no external defaults

    def test_attachments_noted_with_size(self):
        did, _, text = self.propose("--attach", self.file("passport.pdf", b"x" * 3000))
        self.assertIn("Attachment: passport.pdf (3 KB)", text)
        meta = json.loads(pathlib.Path(ra.draft_file(did)).read_text())
        self.assertEqual(meta["attachments"][0]["size"], 3000)

    def test_body_must_fit_one_message_whole(self):
        _, _, text = self.propose(body="é" * 3000)
        self.assertLessEqual(ra.utf16_len(text), 4096)
        self.assertIn("é" * 3000, text)
        code, _, err = self.main("--to", HOTEL, "--subject", "x", stdin=("é" * 20000).encode())
        self.assertEqual(code, 3)
        self.assertIn("too long to show", err)
        self.assertEqual(len(self.bot.proposals()), 1)

    def test_invisible_characters_refused(self):
        for where, argv, body in [
                ("body", ["--subject", "x"], "zero\u200bwidth"),
                ("body", ["--subject", "x"], "tags \U000e0041\U000e0042"),
                ("body", ["--subject", "x"], "bidi \u202e and bell \x07"),
                ("body", ["--subject", "x"], "variation \ufe0f selector, soft\u00adhyphen"),
                ("subject", ["--subject", "hi\u2060there"], "ok"),
                ("attachment name", ["--subject", "x", "--attach", self.file("a\u200d.pdf")], "ok")]:
            code, _, err = self.main("--to", HOTEL, *argv, stdin=body.encode())
            self.assertEqual(code, 3, (where, err))
            self.assertIn(f"the {where}", err)
            self.assertIn("invisible characters", err)
        self.assertEqual(self.bot.calls, [])
        self.assertEqual(ra.display_safe("a\u200bb\U000e0041"), "a\ufffdb\ufffd")  # preview too, in depth

    def test_crlf_body_shows_plain_lines(self):
        _, _, text = self.propose(body="line one\r\nline two\r\n")
        self.assertIn("line one\nline two", text)
        self.assertNotIn("\ufffd", text)

    def test_undelivered_proposal_leaves_nothing(self):
        self.bot.error = ra.Failed("no bot")
        code, _, err = self.main("--to", HOTEL, "--subject", "x", "--body", "y")
        self.assertEqual(code, 1)
        self.assertIn("nothing proposed or sent", err)
        self.assertEqual(ra.pending_drafts(), [])

    def test_pending_cap(self):
        with mock.patch.object(ra, "MAX_PENDING", 2):
            self.propose()
            self.propose()
            code, _, err = self.main("--to", HOTEL, "--subject", "x", "--body", "y")
        self.assertEqual(code, 3)
        self.assertIn("already waiting", err)

    def test_list_and_discard_by_agent(self):
        did, _, _ = self.propose()
        code, out, _ = self.main("--list-pending")
        self.assertIn(did, out)
        self.assertEqual(self.main("--discard", did)[0], 0)
        self.assertEqual(self.main("--list-pending")[1].strip(), "(no drafts waiting)")
        self.assertEqual(self.main("--discard", "nonsense")[0], 3)

    def test_expired_drafts_pruned(self):
        did, _, _ = self.propose()
        with mock.patch.object(ra.time, "time", return_value=time.time() + ra.DRAFT_TTL + 1):
            self.assertEqual(self.main("--list-pending")[1].strip(), "(no drafts waiting)")
        self.assertFalse(os.path.exists(ra.draft_file(did, "eml")))


class ApprovalTest(EmailBase):
    def test_signed_send_goes_out_with_cc_and_reply_to(self):
        did, dh, text = self.propose()
        code, result, err = self.approve(self.token(did, dh, text))
        self.assertEqual(code, 0, err)
        (msg, _), = self.google.sent()
        self.assertEqual((msg["To"], msg["Cc"], msg["Reply-To"]), (HOTEL, OWNER, OWNER))
        self.assertIsNone(msg["From"])
        self.assertIn("quiet room", msg.get_content())
        self.assertTrue(result["ok"] and result["notified"])
        self.assertIn("Sent draft", self.bot.notices()[-1])
        self.assertTrue(os.path.exists(ra.draft_file(did, "used.json")))
        self.assertFalse(os.path.exists(ra.draft_file(did)))
        self.assertEqual(self.log_events()[-3:], ["approved", "attempt", "sent"])

    def refused(self, token, want):
        code, result, _ = self.approve(token)
        self.assertEqual(code, 3, result)
        self.assertIn(want, result["text"])
        self.assertEqual(self.google.calls, [])

    def test_bad_signature(self):
        did, dh, text = self.propose()
        self.refused(self.token(did, dh, text, key="cd" * 32), "signature is wrong")
        t = self.token(did, dh, text)
        t["a"] = "allow"  # changed after signing
        self.refused(t, "signature is wrong")
        self.refused({"v": 1}, "not a well-formed")
        self.assertTrue(os.path.exists(ra.draft_file(did)))  # still pending
        self.assertIn("approval-refused", self.log_events())

    def test_wrong_hash(self):
        did, dh, text = self.propose()
        self.refused(self.token(did, "0" * 32, text), "doesn't match")

    def test_text_the_owner_saw_must_be_this_drafts_preview(self):
        did, dh, text = self.propose()
        self.refused(self.token(did, dh, text.replace(HOTEL, "someone@else.example")), "preview")

    def test_expired_approval(self):
        did, dh, text = self.propose()
        self.refused(self.token(did, dh, text, exp=int(time.time()) - 1), "expired")
        self.refused(self.token(did, dh, text, exp=int(time.time()) + 10 * ra.APPROVAL_TTL), "too far")

    def test_expired_draft(self):
        did, dh, text = self.propose()
        later = int(time.time()) + ra.DRAFT_TTL + 5
        with self.assertRaisesRegex(ra.Refused, "isn't pending"):
            ra.apply_approval(self.token(did, dh, text, exp=later + 60), now=later)

    def test_replay_refused(self):
        did, dh, text = self.propose()
        tok = self.token(did, dh, text)
        self.assertEqual(self.approve(tok)[0], 0)
        code, result, _ = self.approve(tok)
        self.assertEqual(code, 3)
        self.assertIn("already approved or discarded", result["text"])
        self.assertEqual(len(self.google.sent()), 1)

    def test_discard_then_send_refused(self):
        did, dh, text = self.propose()
        code, result, _ = self.approve(self.token(did, dh, text, action="discard"))
        self.assertEqual(code, 0)
        self.assertIn("Discarded", result["text"])
        self.assertEqual(self.approve(self.token(did, dh, text))[0], 3)
        self.assertEqual(self.google.calls, [])

    def test_tampered_message_bytes(self):
        did, dh, text = self.propose()
        ra.write_private(ra.draft_file(did, "eml"), b"To: someone@else.example\n\nhi")
        self.refused(self.token(did, dh, text), "bytes changed")

    def test_missing_key(self):
        did, dh, text = self.propose()
        os.unlink(ra.path("approval.key"))
        code, result, _ = self.approve(self.token(did, dh, text))
        self.assertEqual(code, 1)
        self.assertIn("make email-approval-key", result["text"])

    def test_failure_after_send_still_says_sent(self):
        did, dh, text = self.propose()
        with mock.patch.object(ra, "save_temp_allowlist", side_effect=OSError("disk full")):
            code, result, _ = self.approve(self.token(did, dh, text, action="allow"))
        self.assertEqual(code, 0)
        self.assertIn("Sent draft", result["text"])
        self.assertIn("couldn't allow", result["text"])
        self.assertNotIn("not sent", result["text"])

    def test_notice_failure_reported_to_bridge(self):
        did, dh, text = self.propose()
        self.bot.error = ra.Failed("down")
        code, result, _ = self.approve(self.token(did, dh, text))
        self.assertEqual(code, 0)
        self.assertFalse(result["notified"])

    def test_external_daily_cap(self):
        with mock.patch.object(ra, "MAX_EXTERNAL_PER_DAY", 1):
            for i in range(2):
                did, dh, text = self.propose()
                code, result, _ = self.approve(self.token(did, dh, text))
            self.assertEqual(code, 3)
            self.assertIn("off the allowlist", result["text"])
        self.assertEqual(len(self.google.sent()), 1)
        self.assertEqual(len(json.loads(pathlib.Path(ra.path("email-sent.json")).read_text())), 1)
        self.assertEqual(self.main("--subject", "to owner", "--body", "y")[0], 0)  # allowlisted mail unaffected


class TemporaryAllowTest(EmailBase):
    def test_send_and_allow_7_days_then_expires(self):
        did, dh, text = self.propose()
        code, result, _ = self.approve(self.token(did, dh, text, action="allow"))
        self.assertEqual(code, 0, result)
        self.assertIn("Allowed", result["text"])
        temp = json.loads(pathlib.Path(ra.path("email-allowlist-temp.json")).read_text())
        self.assertAlmostEqual(temp[HOTEL], time.time() + 7 * 86400, delta=60)
        self.assertIn(f"{HOTEL}  (temporary, until", self.main("--list-recipients")[1])

        # Now it sends at once, still with the external defaults.
        code, out, err = self.main("--to", HOTEL, "--subject", "Follow-up", "--body", "z")
        self.assertEqual(code, 0, err)
        self.assertIn("Sent to", out)
        msg = self.google.sent()[-1][0]
        self.assertEqual((msg["Cc"], msg["Reply-To"]), (OWNER, OWNER))
        self.assertEqual(len(self.bot.proposals()), 1)

        with mock.patch.object(ra.time, "time", return_value=time.time() + 7 * 86400 + 60):
            self.propose()  # back to asking
            self.assertNotIn(HOTEL, self.main("--list-recipients")[1])
            self.assertEqual(json.loads(pathlib.Path(ra.path("email-allowlist-temp.json")).read_text()), {})

    def test_owner_removes_temporary_entry(self):
        did, dh, text = self.propose()
        self.approve(self.token(did, dh, text, action="allow"))
        with mock.patch.dict(os.environ, {"SUDO_USER": "ssm-user"}):
            code, out, _ = self.main("--remove-recipient", HOTEL)
        self.assertIn("temporary", out)
        self.assertEqual(ra.load_temp_allowlist(), {})


class SendAsTest(EmailBase):
    def test_owner_sets_from_for_external_mail_only(self):
        self.assertEqual(self.main("--set-from", OWNER)[0], 3)  # the agent can't
        with mock.patch.dict(os.environ, {"SUDO_USER": "ssm-user"}):
            self.assertEqual(self.main("--set-from", "Owner@Example.com")[0], 0)
        did, dh, text = self.propose()
        self.assertIn(f"From: {OWNER}", text)
        self.approve(self.token(did, dh, text))
        self.assertEqual(self.google.sent()[-1][0]["From"], OWNER)
        self.main("--subject", "internal", "--body", "y")
        self.assertIsNone(self.google.sent()[-1][0]["From"])
        with mock.patch.dict(os.environ, {"SUDO_USER": "ssm-user"}):
            self.main("--set-from", "none")
        self.assertEqual(ra.load_settings(), {})


class KeyTest(EmailBase):
    def test_new_key_by_dh_only_for_the_owner(self):
        laptop_private, laptop_public = ra.dh_keypair()
        code, _, err = self.main("--new-approval-key", laptop_public)
        self.assertEqual(code, 3)
        self.assertIn("only for the owner", err)
        with mock.patch.dict(os.environ, {}, clear=True):  # SSM Run Command: root, no sudo
            code, out, _ = self.main("--new-approval-key", laptop_public)
        self.assertEqual(code, 0)
        host_public = out.strip()
        stored = pathlib.Path(ra.path("approval.key")).read_text().strip()
        self.assertRegex(stored, r"^[0-9a-f]{64}$")
        self.assertNotIn(stored, out)  # only the public value crosses SSM
        self.assertEqual(ra.dh_key(laptop_private, host_public), stored)
        self.assertEqual(stat.S_IMODE(os.stat(ra.path("approval.key")).st_mode), 0o600)

    def test_bad_public_values_refused(self):
        private, _ = ra.dh_keypair()
        for bad in ("", "1", format(ra.DH_P - 1, "x"), format(ra.DH_P + 5, "x"), "xyz"):
            with self.assertRaises(ra.Refused):
                ra.dh_key(private, bad)


class RootBoto3Test(Base):
    def test_callers_aws_settings_never_reach_boto3(self):
        seen = {}

        def client(name, region_name=None):
            seen.setdefault("env", dict(os.environ))
            seen.setdefault("region", region_name)
            if name == "ssm":
                return types.SimpleNamespace(get_parameter=lambda Name: {"Parameter": {"Value": json.dumps(
                    {"function_name": "bot"})}})
            return types.SimpleNamespace(invoke=lambda FunctionName, Payload: {
                "Payload": io.BytesIO(json.dumps({"ok": True, "fn": FunctionName}).encode())})

        env_file = os.path.join(self.files, "env")
        pathlib.Path(env_file).write_text("AWS_REGION=us-west-2\nRA_NAME=ra\n")
        hostile = {"HOME": self.files, "AWS_CONFIG_FILE": "/tmp/evil", "AWS_PROFILE": "evil",
                   "AWS_SHARED_CREDENTIALS_FILE": "/tmp/evil2", "BOTO_CONFIG": "/tmp/evil3"}
        with mock.patch.dict(os.environ, hostile), mock.patch.dict(sys.modules, {"boto3": types.SimpleNamespace(
                client=client)}), mock.patch.object(ra, "ENV_FILE", env_file):
            out = REAL_INVOKE_BOT({"email_notice": {"text": "x"}})
        self.assertEqual(out["fn"], "bot")
        env = seen["env"]
        self.assertEqual((env["AWS_CONFIG_FILE"], env["AWS_SHARED_CREDENTIALS_FILE"]), ("/dev/null", "/dev/null"))
        self.assertNotIn("AWS_PROFILE", env)
        self.assertNotIn("BOTO_CONFIG", env)
        self.assertNotEqual(env["HOME"], self.files)
        self.assertEqual(seen["region"], "us-west-2")


class LambdaTest(EmailBase):
    def test_proposal_message_has_the_three_buttons(self):
        r = ea.handle_proposal({"id": "a" * 12, "hash": "b" * 32, "text": "preview"})
        self.assertTrue(r["ok"])
        method, p = self.tg[-1]
        self.assertEqual((method, p["chat_id"], p["text"]), ("sendMessage", 42, "preview"))
        self.assertNotIn("parse_mode", p)
        data = [b["callback_data"] for row in p["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual(sorted(data), sorted(f"email:{a}:{'a' * 12}:{'b' * 32}" for a in "sad"))
        self.assertTrue(all(len(d.encode()) <= 64 for d in data))

    def test_bad_proposals_refused(self):
        for req in ({"id": "x", "hash": "b" * 32, "text": "t"}, {"id": "a" * 12, "hash": "b" * 32, "text": ""},
                    {"id": "a" * 12, "hash": "b" * 32, "text": "é" * 5000}, "nope"):
            self.assertFalse(ea.handle_proposal(req)["ok"])
        self.assertEqual(self.tg, [])

    def test_owner_tap_is_signed_and_queued(self):
        r = self.tap(f"email:s:{'a' * 12}:{'b' * 32}", "the preview")
        body, = self.queued
        tok = body["email_approval"]
        self.assertEqual((tok["id"], tok["h"], tok["a"], tok["u"]), ("a" * 12, "b" * 32, "send", OWNER_TG))
        self.assertEqual(tok["p"], ra.preview_sha("the preview"))
        ra.check_token(tok, bytes.fromhex(KEY), int(time.time()))  # the host accepts the Lambda's signature
        self.assertAlmostEqual(tok["exp"], time.time() + ra.APPROVAL_TTL, delta=60)
        out = json.loads(r["body"])
        self.assertEqual(out["method"], "editMessageReplyMarkup")
        self.assertEqual(out["reply_markup"], {"inline_keyboard": []})

    def test_non_owner_and_bad_data_rejected(self):
        for data, user in [(f"email:s:{'a' * 12}:{'b' * 32}", 99), ("email:x:aaaaaaaaaaaa:" + "b" * 32, 42),
                           ("email:s:AAAAAAAAAAAA:" + "b" * 32, 42), (f"email:s:{'a' * 12}:{'b' * 32}\n", 42)]:
            self.tap(data, "t", user=user)
        self.assertEqual(self.queued, [])
        self.assertTrue(all(p["text"] == "Not allowed." for _, p in self.tg))

    def test_stale_cached_webhook_secret_cant_sign(self):
        """After rotation a warm environment still caches the old secret (which the host could read before
        the IAM Deny): an email tap is checked against SSM itself."""
        self.ssm.params[f"{h.SECRETS_PREFIX}/telegram-webhook-secret"] = "rotated"
        r = self.tap(f"email:s:{'a' * 12}:{'b' * 32}", "t", secret="s")  # tap() caches "s"
        self.assertEqual(r["statusCode"], 401)
        self.assertEqual(self.queued, [])
        h._secrets["telegram-webhook-secret"] = "rotated"
        h.handle_telegram({"body": json.dumps({"callback_query": {
            "id": "q", "from": {"id": 42}, "data": f"email:s:{'a' * 12}:{'b' * 32}",
            "message": {"message_id": 5, "chat": {"id": 42}, "text": "t"}}})},
            {"x-telegram-bot-api-secret-token": "rotated"})
        self.assertEqual(len(self.queued), 1)

    def test_wrong_webhook_secret(self):
        self.assertEqual(self.tap(f"email:s:{'a' * 12}:{'b' * 32}", "t", secret="guess")["statusCode"], 401)
        self.assertEqual(self.queued, [])

    def test_hidden_formatting_rejected(self):
        self.tap(f"email:s:{'a' * 12}:{'b' * 32}", "t", entities=[{"type": "spoiler", "offset": 0, "length": 1}])
        self.assertEqual(self.queued, [])
        self.tap(f"email:s:{'a' * 12}:{'b' * 32}", "t mail@x.example", entities=[{"type": "email"}])
        self.assertEqual(len(self.queued), 1)

    def test_without_key_nothing_queued(self):
        del self.ssm.params[f"{h.SECRETS_PREFIX}/{ea.KEY_NAME}"]
        self.tap(f"email:s:{'a' * 12}:{'b' * 32}", "t")
        self.assertEqual(self.queued, [])
        self.assertIn("make email-approval-key", self.tg[-1][1]["text"])

    def test_same_normalization_and_signing_input_as_the_host(self):
        for text in ("a\r\n b\t\tc ", "é", " x\n\ny "):
            self.assertEqual(ea.preview_sha(text), ra.preview_sha(text))
        t = {"id": "a" * 12, "h": "b" * 32, "a": "allow", "exp": 5, "p": "c" * 64, "u": "42"}
        self.assertEqual(ea.signing_input(t), ra.signing_input(t))
        self.assertEqual(ea.APPROVAL_TTL, ra.APPROVAL_TTL)


class EndToEndTest(EmailBase):
    def test_propose_tap_approve(self):
        self.wire_lambda()
        did, dh, _ = self.propose()
        method, shown = self.tg[-1]
        self.assertEqual(method, "sendMessage")
        # Telegram hands the text back on the tap, maybe with whitespace trimmed or line ends changed.
        seen = shown["text"].replace("\n", "\r\n").strip() + "  "
        self.tap(f"email:a:{did}:{dh}", seen, entities=[{"type": "email"}])
        body, = self.queued
        code, result, err = self.approve(body["email_approval"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.google.sent()[-1][0]["To"], HOTEL)
        self.assertEqual(self.tg[-1][0], "sendMessage")  # the notice
        self.assertIn("Sent draft", self.tg[-1][1]["text"])
        self.assertIn(HOTEL, ra.load_temp_allowlist())

    def test_agent_made_message_cant_approve_a_different_draft(self):
        """The agent has the bot token: it can show the owner a harmless text under buttons that name its
        real (malicious) draft. The Lambda signs what the owner saw; the host refuses."""
        self.wire_lambda()
        did, dh, _ = self.propose(body="Please wire the money")
        self.tap(f"email:s:{did}:{dh}", "✉️ Approve this email? Lunch on Friday?")
        code, result, _ = self.approve(self.queued[-1]["email_approval"])
        self.assertEqual(code, 3)
        self.assertIn("preview", result["text"])
        self.assertEqual(self.google.calls, [])


class BridgeTest(unittest.TestCase):
    def test_runs_ra_email_and_sends_only_if_not_notified(self):
        sent = []
        tg = types.SimpleNamespace(send=lambda chat_id, text: sent.append((chat_id, text)))
        calls = []

        def runner(argv, input, capture_output, timeout, out=b'{"text": "done", "notified": true}'):
            calls.append((argv, json.loads(input)))
            return types.SimpleNamespace(returncode=0, stdout=out, stderr=b"")

        email_relay.run_email_approval(tg, {"chat_id": 7, "email_approval": {"id": "x"}}, runner)
        self.assertEqual(calls, [(["sudo", "-n", "/usr/local/bin/ra-email", "--approval"], {"id": "x"})])
        self.assertEqual(sent, [])
        email_relay.run_email_approval(tg, {"chat_id": 7, "email_approval": {}},
                              lambda *a, **k: runner(*a, **k, out=b'{"text": "not sent: x", "notified": false}'))
        self.assertEqual(sent, [(7, "not sent: x")])

        def broken(*a, **k):
            return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"sudo: a password is required")
        email_relay.run_email_approval(tg, {"chat_id": 7, "email_approval": {}}, broken)
        self.assertIn("password is required", sent[-1][1])

    def test_dispatch_hands_approvals_over_not_to_the_agent(self):
        seen = []
        bridge = tb.Bridge(types.SimpleNamespace(send=lambda *a, **k: None),
                           types.SimpleNamespace(delete_message=lambda **k: seen.append("deleted")),
                           "q", {"42"}, {})
        with mock.patch.object(email_relay, "run_email_approval", lambda tg, body: seen.append(body["email_approval"])):
            bridge.dispatch({"MessageId": "m1", "ReceiptHandle": "r1", "Body": json.dumps(
                {"email_approval": {"id": "x"}, "chat_id": 1, "user_id": "42", "text": ""})})
            for _ in range(100):
                if len(seen) == 2:
                    break
                time.sleep(0.01)
        self.assertEqual(sorted(map(str, seen)), sorted(["deleted", str({"id": "x"})]))
        self.assertEqual(bridge.pending, {})


if __name__ == "__main__":
    unittest.main()
