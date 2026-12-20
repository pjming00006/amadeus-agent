"""Offline tests for emails to people off the ra-email allowlist: drafts (host/bin/ra-email), the owner's
Telegram tap signed by the wake bot (terraform/modules/wake-bot/src/email_approval.py) and the chat
bridge's hand-over (host/lib/chat/chat_bridge.py). No network, no AWS, no root needed.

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

from support import notice_sender
import support
from support import FakeSSM
from test_ra_email import FRIEND, OWNER, Base, ra

REAL_INVOKE_BOT = ra.invoke_bot  # Base replaces it with FakeBot

support.add_wake_bot_src()
import owner_decision  # noqa: E402
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
import commands  # noqa: E402
from chat import email_relay  # noqa: E402
from chat import chat_bridge, turn_core as tb  # noqa: E402

ea = h = None  # the Lambda's modules: imported in setUp, after discovery (test_wake_bot_deploy brings its own boto3)


def lambda_modules():
    global ea, h, telegram_bot
    import email_approval
    import handler
    import telegram_bot
    ea, h = email_approval, handler

HOTEL = "reservations@hotel.example"
KEY = "ab" * 32
OWNER_TG = "42"


class EmailBase(Base):
    """ra-email in a temp dir (Base), plus the wake bot with a fake Telegram, SSM and queue."""

    def setUp(self):
        super().setUp()
        lambda_modules()
        self.api = support.FakeBotAPI()
        self.tg = self.api.calls  # (method, params) the Lambda sent to Telegram
        self.queued = []     # bodies the Lambda queued for the bridge
        self.ssm = FakeSSM({f"{h.SECRETS_PREFIX}/{ea.KEY_NAME}": KEY,
                            f"{h.SECRETS_PREFIX}/telegram-webhook-secret": "s"})
        patches = [(telegram_bot, "telegram_api", self.api), (h, "ssm", self.ssm),
                   (h, "send_to_bridge", lambda body: self.queued.append(body) if "activity_event" not in body else None),
                   (h, "wake_for_bridge", lambda origin=None: None), (h, "CHAT_QUEUE_URL", "q"),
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

    def wire_lambda(self):
        """ra-email's invoke_bot -> the Lambda's direct-invoke handler (as boto3 would)."""
        def invoke(payload):
            self.bot.calls.append(payload)
            out = json.loads(json.dumps(h.handler(json.loads(json.dumps(payload)), None)))
            if not out.get("ok"):
                raise ra.Refused(f"the Telegram bot didn't take it: {out.get('error')}")  # as approval.invoke_bot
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
             "p": ra.approval.preview_sha(text), "u": user}
        t["sig"] = owner_decision.sign("email", bytes.fromhex(key), t)
        return t

    def approve(self, token):
        code, out, err = self.main("--approval", stdin=json.dumps(token).encode())
        return code, json.loads(out.strip().splitlines()[-1]), err

    def tap(self, data, text, user=42, entities=None, secret="s", markup=None, message_id=5):
        msg = {"message_id": message_id, "chat": {"id": 42}, "text": text,
               "reply_markup": support.approval_markup(data) if markup is None else markup}
        if entities is not None:
            msg["entities"] = entities
        cq = {"id": "q1", "from": {"id": user}, "data": data, "message": msg}
        h._secrets["telegram-webhook-secret"] = "s"
        return telegram_bot.handle_telegram({"body": json.dumps({"callback_query": cq})},
                                 {"x-telegram-bot-api-secret-token": secret})

    def log_events(self):
        return [json.loads(line)["event"] for line in pathlib.Path(ra.path("email.log")).read_text().splitlines()]


class CorrespondentApprovalTest(EmailBase):
    def setUp(self):
        super().setUp()
        self.registry = ra.correspondents.Registry()
        patch = mock.patch.object(ra.correspondents, "load", lambda: self.registry)
        patch.start()
        self.addCleanup(patch.stop)
        ra.save_settings({"mode": "bot", "bot_address": "bot@example.com"})

    def test_peer_in_cc_ignores_temporary_allow_and_keeps_budget_blocked_draft(self):
        entry = ra.correspondents.new_entry("muse", "peer", HOTEL, outbound=1)
        self.registry.entries = [entry]
        ra.save_temp_allowlist({HOTEL: int(time.time()) + 3600})
        self.propose("--cc", HOTEL, to=(OWNER,))
        proposal = self.bot.proposals()[-1]
        self.assertFalse(proposal["allow"])
        did, hsh, preview = proposal["id"], proposal["hash"], proposal["text"]
        self.assertEqual(self.approve(self.token(did, hsh, preview))[0], 0)
        self.assertFalse(os.path.exists(ra.path("email-external-sent.json")))
        self.assertEqual(self.google.sent()[0][0]["Reply-To"], "bot@example.com")
        second = self.propose()
        result = self.approve(self.token(*second))
        self.assertEqual(result[0], 3)
        self.assertIn("stays pending", result[1]["text"])
        self.assertTrue(os.path.exists(ra.draft_file(second[0])))
        self.assertEqual(len(self.google.sent()), 1)

    def test_peer_send_counters_and_budget_notices_never_share_a_file(self):
        """Peers "muse" and "notice-muse" together: muse's budget notice mustn't use up notice-muse's send
        budget, and notice-muse's sends mustn't suppress muse's notice."""
        muse = ra.correspondents.new_entry("muse", "peer", HOTEL, outbound=1)
        other = ra.correspondents.new_entry("notice-muse", "peer", "desk@notice.example", outbound=1)
        self.registry.entries = [muse, other]
        now = int(time.time())
        files = {b.name for b in (ra.peer_send_bucket(muse), ra.peer_send_bucket(other),
                                  ra.peer_notice_bucket("muse"), ra.peer_notice_bucket("notice-muse"))}
        self.assertEqual(len(files), 4)
        with ra.Lock("email-pending"):
            ra.peer_notice_bucket("muse").take(now)  # muse hit its budget: its one notice today
            ra.reserve_peer_send({"to": [OWNER], "cc": [other.address]}, self.registry, [other], now)
        self.assertEqual(len(ra.peer_send_bucket(other).recent(now)), 1, "notice-muse could still send")
        self.assertEqual(len(ra.peer_notice_bucket("muse").recent(now)), 1, "muse's notice mark untouched")
        self.assertEqual(ra.peer_notice_bucket("notice-muse").recent(now), [])
        self.assertEqual(ra.peer_send_bucket(muse).recent(now), [])
        with self.assertRaises(ra.PeerBudget):
            ra.reserve_peer_send({"to": [OWNER], "cc": [other.address]}, self.registry, [other], now)

    def test_registered_owner_defaults_to_registry_and_old_allow_cannot_send_to_peer(self):
        previous = self.propose()
        self.registry.entries = [ra.correspondents.new_entry("owner", "owner", "new@example.com"),
                                 ra.correspondents.new_entry("muse", "peer", HOTEL)]
        self.assertEqual(self.approve(self.token(*previous, action="allow"))[0], 3)
        self.assertEqual(self.google.sent(), [])
        self.assertEqual(self.main("--subject", "Owner copy", stdin=b"Hello")[0], 0)
        self.assertEqual(self.google.sent()[0][0]["To"], "new@example.com")

    def test_signed_peer_commands_and_card_reach_root(self):
        from support import load_tool

        mail = load_tool("ra-mail")
        with mock.patch.object(mail, "SECRETS_DIR", ra.SECRETS_DIR), \
                mock.patch.object(mail, "registry", lambda: self.registry), \
                mock.patch.object(mail, "TURNS_DIR", os.path.join(self.dir, "spool")), \
                mock.patch.object(mail, "agent_identity", lambda: (os.getuid(), os.getgid(), [], self.dir)):
            entry = ra.correspondents.new_entry("muse", "peer", HOTEL)
            self.registry.entries = [entry]
            now = int(time.time())
            rid = mail.make_card({"id": "abc123", "path": "/archive/abc123"}, entry, os.getgid(), now)
            meta = json.loads(mail.read_private(mail.card_file(rid)))
            digest = mail.approval.request_hash(meta)
            preview = mail.render_card(meta, digest)
            self.tap(f"peer:p:{rid}:{digest}", preview, user=7)
            self.assertEqual(self.queued, [])
            with mock.patch.object(mail, "trace") as traces, mock.patch.object(mail, "log_event") as events, \
                    mock.patch.object(ea.time, "time", return_value=now):
                ea.cmd_peer("/peer on muse", 42, OWNER_TG, now, 1)
                stale_on = self.queued.pop()["peer_approval"]
                ea.cmd_peer("/peer off muse", 42, OWNER_TG, now, 2)
                off = self.queued.pop()["peer_approval"]
                key = bytes.fromhex(KEY)
                mail.apply_switch(off, key, now)
                self.assertEqual(stale_on["iat"], off["iat"])
                with self.assertRaisesRegex(mail.Refused, "newer /peer change"):
                    mail.apply_switch(stale_on, key, now)
                with self.assertRaisesRegex(mail.Refused, "signature"):
                    mail.apply_switch(dict(stale_on, order=f"{now}:3"), key, now)
                self.tap(f"peer:p:{rid}:{digest}", preview)
                tap = self.queued.pop()["peer_approval"]
                with self.assertRaisesRegex(mail.Refused, "paused"):
                    mail.apply_card(tap, key, now)
                ea.cmd_peer("/peer on muse", 42, OWNER_TG, now, 3)
                mail.apply_switch(self.queued.pop()["peer_approval"], key, now)
                mail.apply_card(tap, key, now)
                self.assertTrue(any(c.args[:1] == ("mail.card_process",) for c in traces.call_args_list))
                self.assertTrue(any(c.args[0] == "peer-process" for c in events.call_args_list))
                with self.assertRaises(mail.Refused):
                    mail.apply_card(tap, key, now)
            self.assertEqual(len(list(pathlib.Path(mail.TURNS_DIR).glob("*.peer.json"))), 1)

    def test_approved_peer_send_records_where_a_reply_goes_back(self):
        """An ordinary chat turn's conversation (the bridge's RA_* environment, kept through sudo) is frozen in
        the draft and recorded after the send with the Message-ID actually sent; a correspondent-mail turn's
        environment never counts (only root's turn record would)."""
        self.registry.entries = [ra.correspondents.new_entry("muse", "peer", HOTEL)]
        conv = {"RA_CHAT_ID": "-100777", "RA_CONV_ID": "0a1b2c3d", "RA_ACCOUNT": "alt", "RA_AGENT": "codex"}
        with mock.patch.dict(os.environ, conv):
            did, dh, preview = self.propose()
        meta = json.loads(ra.read_private(ra.draft_file(did)))
        self.assertEqual(meta["origin"], {"chat": "-100777", "conv": "0a1b2c3d", "account": "alt", "agent": "codex"})
        self.assertNotIn("0a1b2c3d", preview, "the origin is never shown or mailed")
        with mock.patch.object(ra, "trace", wraps=ra.trace) as traces:
            self.assertEqual(self.approve(self.token(did, dh, preview))[0], 0)
        [(sent, _headers)] = self.google.sent()
        self.assertNotIn("0a1b2c3d", sent.as_string())
        rec = ra.delegations.get(ra.SECRETS_DIR, did)
        self.assertEqual((rec["peer"], rec["address"], rec["set_id"], rec["gmail_thread"], rec["rfc_id"]),
                         ("muse", HOTEL, sent["Message-ID"], "t", None))
        self.assertTrue(rec["gmail_id"].startswith("msg"))
        self.assertEqual(rec["origin"]["conv"], "0a1b2c3d")
        self.assertIn(mock.call(delegation="recorded"), traces.call_args_list)
        events = ra.activity.read_local(ra.activity.parse_since("2d"), owner_uid=os.getuid())
        self.assertTrue(any(e["source"] == "peer" and e["action"] == "delegate" and e["request_id"] == did
                            for e in events))

        with mock.patch.dict(os.environ, conv), mock.patch.object(ra.turn, "kind_of", return_value="peer_mail"), \
                mock.patch.object(ra.turn, "origin_of", return_value=None):
            did2, dh2, preview2 = self.propose()
        self.assertNotIn("origin", json.loads(ra.read_private(ra.draft_file(did2))))
        with mock.patch.object(ra, "trace", wraps=ra.trace) as traces:
            self.assertEqual(self.approve(self.token(did2, dh2, preview2))[0], 0)
        self.assertIsNone(ra.delegations.get(ra.SECRETS_DIR, did2))
        self.assertIn(mock.call(delegation="no_origin"), traces.call_args_list)

    def test_resume_tap_is_signed_single_use_and_rechecked(self):
        """Resume Conversation: the Lambda signs the "r" tap, root rechecks the switch and the reply mapping,
        spools one resume turn (never twice), and a mapping closed since the card was shown gets the fallback
        card, whose New Conversation tap still works."""
        from support import load_tool

        mail = load_tool("ra-mail")
        origin = {"chat": "42", "conv": "0a1b2c3d", "account": "main", "agent": "claude"}
        spool = pathlib.Path(self.dir, "spool")
        with mock.patch.object(mail, "SECRETS_DIR", ra.SECRETS_DIR), \
                mock.patch.object(mail, "registry", lambda: self.registry), \
                mock.patch.object(mail, "TURNS_DIR", str(spool)), \
                mock.patch.object(mail, "agent_identity", lambda: (os.getuid(), os.getgid(), [], self.dir)), \
                mock.patch.object(mail, "trace"), mock.patch.object(mail, "trace_write"), \
                mock.patch.object(mail, "log_event") as events:
            entry = ra.correspondents.new_entry("muse", "peer", HOTEL)
            self.registry.entries = [entry]
            now = int(time.time())
            key = bytes.fromhex(KEY)
            for draft in ("a" * 12, "b" * 12):
                mail.delegations.record(ra.SECRETS_DIR, draft=draft, peer="muse", address=HOTEL, gmail_id="s" + draft,
                                        gmail_thread=None, set_id=None, origin=origin, thread=None, now=now)
                mail.delegations.confirm(ra.SECRETS_DIR, draft, f"<{draft}@mail.gmail.com>", now)

            def card(email_id, irt):
                rid = mail.make_card({"id": email_id, "path": f"/archive/{email_id}", "irt": irt}, entry,
                                     os.getgid(), now)
                meta = json.loads(mail.read_private(mail.card_file(rid)))
                digest = mail.approval.request_hash(meta)
                return rid, digest, meta

            def tap(letter, rid, digest, text):
                self.tap(f"peer:{letter}:{rid}:{digest}", text)
                return self.queued.pop()["peer_approval"]

            rid, digest, meta = card("abc123", "<aaaaaaaaaaaa@mail.gmail.com>")
            self.assertEqual(meta["resume"]["draft"], "a" * 12)
            preview = mail.render_card(meta, digest)
            self.tap(f"peer:r:{rid}:{digest}", preview,
                     markup=support.approval_markup(f"peer:r:{rid}:{digest}", label="Later"))
            self.assertEqual(self.queued, [], "a Resume tap on a relabelled button")
            footer = ('↪️ Sent here: mail chat "Mailbox" is not usable (group moved to a new id); '
                      'Run /mailchat here in the new group with just you and the bot.')
            tampered = tap("r", rid, digest, preview + "\nChanged preview\n" + footer)
            with self.assertRaisesRegex(mail.Refused, "isn't this card's own text"):
                mail.apply_card(tampered, key, now)
            resume = tap("r", rid, digest, preview + "\n" + footer)
            self.assertEqual(resume["a"], "resume")
            self.assertEqual(resume["p"], mail.approval.preview_sha(preview))
            peers = mail.load_peers()
            peers["off"]["muse"] = now
            mail.save_peers(peers)
            with self.assertRaisesRegex(mail.Refused, "paused"):
                mail.apply_card(resume, key, now)
            peers["off"].clear()
            mail.save_peers(peers)
            out = mail.apply_card(resume, key, now)
            self.assertEqual(out["title"], "✅ Sent back to its conversation")
            turns = [json.loads(p.read_text()) for p in spool.glob("*.peer.json")]
            self.assertEqual(len(turns), 1)
            self.assertEqual(turns[0]["peer"]["resume"], dict(origin, draft="a" * 12))
            self.assertIn("can't take this reply", turns[0]["peer"]["fallback"]["text"])
            with self.assertRaisesRegex(mail.Refused, "already went back"):
                mail.apply_card(resume, key, now)
            self.assertEqual(len(list(spool.glob("*.peer.json"))), 1)
            self.assertTrue(any(c.args[0] == "peer-resume" for c in events.call_args_list))

            rid2, digest2, meta2 = card("def456", "<bbbbbbbbbbbb@mail.gmail.com>")
            resume2 = tap("r", rid2, digest2, mail.render_card(meta2, digest2))
            mail.delegations.close(ra.SECRETS_DIR, "b" * 12, "owner", now)
            out = mail.apply_card(resume2, key, now)
            self.assertEqual(out["title"], "⚠️ Original conversation unavailable")
            self.assertIn(("Reason", "its reply mapping was closed"), out["lines"])
            fallback = [json.loads(p.read_text())["card"] for p in spool.glob("*.card.json")
                        if json.loads(p.read_text())["card"]["id"] == rid2 and "resume" not in
                        json.loads(p.read_text())["card"]]
            self.assertEqual(len(fallback), 1)
            self.assertNotIn("0a1b2c3d", fallback[0]["text"])
            self.assertTrue(any(c.args[0] == "peer-fallback" and c.kwargs["reason"] == "closed"
                                for c in events.call_args_list))
            self.assertEqual(len(list(spool.glob("*.peer.json"))), 1, "no turn from a fallback")
            process = tap("p", rid2, digest2, fallback[0]["text"])
            self.assertEqual(mail.apply_card(process, key, now)["title"], "✅ Sent to the agent")
            fresh = [json.loads(p.read_text())["peer"] for p in spool.glob("*.peer.json")]
            self.assertEqual(sorted("resume" in p for p in fresh), [False, True])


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
        self.assertEqual(ra.approval.request_hash(meta), dh)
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

    def test_off_allowlist_cc_makes_a_draft(self):
        code, out, err = self.main("--to", "friend@example.org", "--cc", HOTEL, "--subject", "Late check-in",
                                   "--body", "y")
        self.assertEqual(code, 0, err)
        self.assertIn("NOT sent", out)
        self.assertIn(f"(cc {HOTEL}, {OWNER})", out)
        self.assertEqual(self.google.calls, [])
        prop = self.bot.proposals()[-1]
        meta = json.loads(pathlib.Path(ra.draft_file(prop["id"])).read_text())
        self.assertTrue(meta["external"])
        self.assertEqual((meta["to"], meta["cc"], meta["reply_to"]), (["friend@example.org"], [HOTEL, OWNER], OWNER))
        self.assertIn(f"Cc: {HOTEL}, {OWNER}\nReply-To: {OWNER}", prop["text"])
        self.assertIn(f"to friend@example.org (cc {HOTEL}, {OWNER})", self.main("--list-pending")[1])

    def test_propose_flag_to_allowlisted_other_copies_owner(self):
        did, _, text = self.propose("--propose", to=("friend@example.org",))
        meta = json.loads(pathlib.Path(ra.draft_file(did)).read_text())
        self.assertFalse(meta["external"])
        self.assertEqual((meta["cc"], meta["reply_to"]), ([OWNER], None))
        self.assertIn(f"Cc: {OWNER}", text)
        self.assertNotIn("Reply-To", text)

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

    def test_invisible_characters_in_body_file_refused(self):
        code, _, err = self.main("--to", HOTEL, "--subject", "x",
                                 "--body-file", self.file("body.txt", "zero\u200bwidth".encode()))
        self.assertEqual(code, 3, err)
        self.assertIn("the body", err)
        self.assertIn("invisible characters", err)
        self.assertEqual(self.bot.calls, [])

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

    def test_proposal_the_bot_refuses_is_exit_3_and_leaves_nothing(self):
        self.bot.error = ra.Refused("the Telegram bot didn't take it: not the owner's chat")
        code, _, err = self.main("--to", HOTEL, "--subject", "x", "--body", "y")
        self.assertEqual(code, 3)
        self.assertIn("nothing proposed or sent", err)
        self.assertEqual(ra.pending_drafts(), [])

    def test_pending_cap(self):
        with mock.patch.object(ra.approval, "quota_admission", return_value=(2, 30)):
            self.propose()
            self.propose()
            code, _, err = self.main("--to", HOTEL, "--subject", "x", "--body", "y")
        self.assertEqual(code, 3)
        self.assertIn("Email draft limit is 2", err)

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
        self.assertTrue(self.bot.notices()[-1].startswith("✅ Email sent\nFrom: "), self.bot.notices()[-1])
        self.assertTrue(os.path.exists(ra.draft_file(did, "used.json")))
        self.assertFalse(os.path.exists(ra.draft_file(did)))
        self.assertEqual(self.log_events()[-3:], ["approved", "attempt", "sent"])

    def test_approved_send_records_its_gmail_id_for_ra_mail(self):
        """ra-mail skips the bot's own copy of an approved send by this id (ra_common.sent_ids)."""
        did, dh, text = self.propose()
        self.assertEqual(ra.sent_ids.load(ra.SECRETS_DIR), set(), "a proposal sends nothing")
        code, result, err = self.approve(self.token(did, dh, text))
        self.assertEqual(code, 0, err)
        gid = json.loads(pathlib.Path(ra.path("email.log")).read_text().splitlines()[-1])["gmail_id"]
        self.assertIn(f"Gmail ID: {gid}", self.bot.notices()[-1])
        self.assertEqual(ra.sent_ids.load(ra.SECRETS_DIR), {gid})
        stored = json.loads(pathlib.Path(ra.path(ra.sent_ids.FILE)).read_text())
        self.assertEqual(list(stored), [gid], "ids and times only")
        self.assertEqual(stat.S_IMODE(os.stat(ra.path(ra.sent_ids.FILE)).st_mode), 0o600)

    def test_request_chat_is_stored_and_the_notice_follows_it(self):
        with mock.patch.dict(os.environ, {"RA_CHAT_ID": "-1001"}):
            did, dh, text = self.propose()
        self.assertEqual(self.bot.proposals()[-1]["chat"], -1001)
        self.assertEqual(json.loads(pathlib.Path(ra.draft_file(did)).read_text())["chat"], -1001)
        code, result, err = self.approve(self.token(did, dh, text))
        self.assertEqual(code, 0, err)
        notice, = [c["email_notice"] for c in self.bot.calls if "email_notice" in c]
        self.assertEqual(notice["chat"], -1001)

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
        self.refused(self.token(did, dh, text, exp=int(time.time()) + 10 * ra.approval.APPROVAL_TTL), "too far")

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
        self.assertTrue(result["text"].startswith("🗑 Email discarded\nFrom: "), result["text"])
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
        self.assertTrue(result["text"].startswith("✅ Email sent\nFrom: "), result["text"])
        self.assertIn("\n⚠️ Couldn't allow the recipients", result["text"])
        self.assertNotIn("not sent", result["text"])

    def test_notice_failure_reported_to_bridge(self):
        did, dh, text = self.propose()
        self.bot.error = ra.Failed("down")
        code, result, _ = self.approve(self.token(did, dh, text))
        self.assertEqual(code, 0)
        self.assertIsNone(result["notified"])

    def test_external_daily_cap(self):
        with mock.patch.object(ra.approval, "quota_values", return_value=(20, 1)):
            for i in range(2):
                did, dh, text = self.propose()
                code, result, _ = self.approve(self.token(did, dh, text))
            self.assertEqual(code, 3)
            self.assertIn("off the allowlist", result["text"])
        self.assertEqual(len(self.google.sent()), 1)
        self.assertEqual(len(json.loads(pathlib.Path(ra.path("email-sent.json")).read_text())), 1)
        self.assertEqual(self.main("--subject", "to owner", "--body", "y")[0], 0)  # allowlisted mail unaffected


class HistoryTest(EmailBase):
    """--history / --status: what became of each draft, read-only from email.log, nothing secret."""

    def history(self, *argv):
        code, out, err = self.main("--history", *argv)
        self.assertEqual(code, 0, err)
        return out

    def test_sent_after_the_owners_tap(self):
        did, dh, text = self.propose("--attach", self.file("passport.pdf", b"x" * 3000))
        self.assertIn(f"{did} · pending", self.history())
        self.assertEqual(self.approve(self.token(did, dh, text))[0], 0)
        gmail_id = json.loads(pathlib.Path(ra.path("email.log")).read_text().splitlines()[-1])["gmail_id"]
        out = self.history()
        line, = [x for x in out.splitlines() if x.startswith(did)]
        for want in (f"{did} · sent", "requested ", "decided ", "from bot", f"to {HOTEL}", f"cc {OWNER}",
                     'subject "Late check-in"', "attachments passport.pdf", f"gmail id {gmail_id}",
                     "by owner (Telegram)"):
            self.assertIn(want, line)
        for secret in ("quiet room", dh, dh[:16], "1//refresh", "csecret", KEY):  # body, hash, OAuth, key
            self.assertNotIn(secret, out)
        status = self.main("--status", did)[1]
        self.assertIn(f"Draft {did}\nStatus: sent\n", status)
        self.assertIn(f"Gmail id: {gmail_id}", status)
        self.assertNotIn("Expires", status)

    def test_cc_in_history_status_and_sent_notice(self):
        did, dh, text = self.propose("--cc", "friend@example.org")
        code, result, _ = self.approve(self.token(did, dh, text, action="allow"))
        self.assertEqual(code, 0, result)
        self.assertIn(f"Cc: friend@example.org, {OWNER}\n", result["text"])
        line, = [x for x in self.history().splitlines() if x.startswith(did)]
        self.assertIn(f"cc friend@example.org, {OWNER}", line)
        self.assertIn(f"Cc: friend@example.org, {OWNER}", self.main("--status", did)[1])
        self.main("--to", "friend@example.org", "--subject", "direct", "--body", "y")
        direct = self.history().splitlines()[1]
        self.assertTrue(direct.startswith("direct · sent"), direct)
        self.assertIn(f"cc {OWNER}", direct)

    def test_discarded_by_tap_or_by_the_agent(self):
        did, dh, text = self.propose()
        self.approve(self.token(did, dh, text, action="discard"))
        other, _, _ = self.propose()
        self.main("--discard", other)
        out = self.history()
        self.assertIn(f"{did} · discarded", out)
        self.assertIn("by owner (Telegram)", out)
        self.assertRegex(out, rf"{other} · discarded .*by agent \(--discard\)")

    def test_expired_is_logged_and_shown(self):
        did, _, _ = self.propose()
        with mock.patch.object(ra.time, "time", return_value=time.time() + ra.DRAFT_TTL + 1):
            out = self.history()
        self.assertIn("expired", self.log_events())
        self.assertRegex(out, rf"{did} · expired · requested .* · expired .* · to {HOTEL}")
        self.assertEqual(self.main("--list-pending")[1].strip(), "(no drafts waiting)")

    def test_refused_tap_keeps_waiting_then_sends(self):
        did, dh, text = self.propose()
        self.approve(self.token(did, dh, text, key="cd" * 32))
        status = self.main("--status", did)[1]
        self.assertIn("Status: refused", status)
        self.assertIn("signature is wrong", status)
        self.assertIn("Expires: ", status)
        self.assertEqual(self.approve(self.token(did, dh, text))[0], 0)
        self.approve(self.token(did, dh, text))  # a replay: refused, the draft stays sent
        status = self.main("--status", did)[1]
        self.assertIn("Status: sent", status)
        self.assertNotIn("refused", status)

    def test_over_the_daily_limit_leaves_the_draft_available_to_retry(self):
        did, dh, text = self.propose()
        ra.write_private(ra.path("email-external-sent.json"), json.dumps([time.time()]))
        with mock.patch.object(ra.approval, "quota_values", return_value=(20, 1)):
            code, result, _ = self.approve(self.token(did, dh, text))
        self.assertEqual(code, 3)
        self.assertIn("emails to people off the allowlist", result["text"])
        self.assertTrue(result["quota_refusal"])
        self.assertEqual([draft["id"] for draft in ra.pending_drafts()], [did])
        self.assertEqual(self.approve(self.token(did, dh, text))[0], 0)
        self.assertIn("Status: sent", self.main("--status", did)[1])

    def test_direct_sends_and_count(self):
        for i in range(3):
            self.assertEqual(self.main("--subject", f"note {i}", "--body", "secret body")[0], 0)
        out = self.history("2")
        lines = out.splitlines()
        self.assertTrue(lines[1].startswith("direct · sent"), out)
        self.assertIn('subject "note 2"', lines[1])
        self.assertIn('subject "note 1"', lines[2])
        self.assertEqual(lines[3], "(1 older; --history N shows more)")
        self.assertNotIn("secret body", out)
        for bad in ("0", "x", "999"):
            self.assertEqual(self.main("--history", bad)[0], 3)
        self.assertEqual(self.main("--status", "nonsense")[0], 3)
        code, _, err = self.main("--status", "a" * 12)
        self.assertEqual(code, 3)
        self.assertIn("no draft", err)

    def test_empty_and_untrusted_log_lines(self):
        self.assertEqual(self.history().strip(), "(no emails in the log yet)")
        events = [{"time": "2026-12-01T10:00:00-08:00", "event": "proposed", "draft": "a" * 12,
                   "to": ["x@example.org"], "subject": "hi\u202e\u200bthere\nBcc: evil", "sender": "me",
                   "from": "me@example.com"},
                  {"time": "2026-12-01T10:05:00-08:00", "event": "approval-refused", "draft": "b" * 12,
                   "reason": "forged"},  # an id the log never proposed: left out
                  {"time": "2026-12-01T10:06:00-08:00", "event": "sendas", "to": [], "subject": ""}]
        (e,) = ra.history_entries(events)
        self.assertEqual((e.id, e.outcome, e.proposed), ("a" * 12, "pending", "2026-12-01 10:00 PST"))
        self.assertEqual(e.fields["From"], "me (me@example.com)")
        self.assertNotIn("\n", e.fields["Subject"])
        self.assertNotIn("\u202e", e.fields["Subject"])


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

    def test_allow_takes_only_the_to_addresses_the_preview_names(self):
        """A Cc the agent slipped in (or an allowlisted To) is never allowed; the preview and the agent's
        line name exactly the addresses the tap allows."""
        other = "someone@attacker.example"
        did, dh, text = self.propose("--cc", other, to=(HOTEL, FRIEND))
        self.assertIn(f"\n{ra.ALLOW_LABEL}: {HOTEL}\n", text)
        self.assertEqual(json.loads(pathlib.Path(ra.draft_file(did)).read_text())["allow"], [HOTEL])
        self.assertTrue(self.bot.proposals()[-1]["allow"])
        code, result, _ = self.approve(self.token(did, dh, text, action="allow"))
        self.assertEqual(code, 0, result)
        self.assertEqual(list(ra.load_temp_allowlist()), [HOTEL])
        self.assertIn("Allowed until", result["text"])
        self.assertNotIn(other, result["text"].split("Allowed until")[1])

    def test_only_cc_external_offers_no_allow(self):
        did, dh, text = self.propose("--cc", HOTEL, to=(FRIEND,))
        self.assertNotIn(ra.ALLOW_LABEL, text)
        self.assertIs(self.bot.proposals()[-1]["allow"], False)
        self.approve(self.token(did, dh, text, action="allow"))
        self.assertEqual(ra.load_temp_allowlist(), {})

    def test_draft_from_before_the_allow_line_allows_to_only(self):
        did, dh, _ = self.propose("--cc", "someone@attacker.example")
        f = pathlib.Path(ra.draft_file(did))
        meta = json.loads(f.read_text())
        del meta["allow"]
        f.write_text(json.dumps(meta))
        dh = ra.approval.request_hash(meta)
        self.approve(self.token(did, dh, ra.render_preview(meta, dh), action="allow"))
        self.assertEqual(list(ra.load_temp_allowlist()), [HOTEL])

    def test_owner_removes_temporary_entry(self):
        did, dh, text = self.propose()
        self.approve(self.token(did, dh, text, action="allow"))
        with mock.patch.dict(os.environ, {"SUDO_USER": "ssm-user"}):
            code, out, _ = self.main("--remove-recipient", HOTEL)
        self.assertIn("temporary", out)
        self.assertEqual(ra.load_temp_allowlist(), {})


def as_owner():
    """The owner's SSM shell: sudo from ssm-user."""
    return mock.patch.dict(os.environ, {"SUDO_USER": "ssm-user"})


BOT = "bot.agent@gmail.example"


class SendAsTest(EmailBase):
    def test_owner_sets_from_for_external_mail_only(self):
        for argv in (["--set-from", OWNER], ["--forget-from"], ["--set-bot-address", BOT]):
            code, _, err = self.main(*argv)
            self.assertEqual(code, 3, argv)  # the agent can't
            self.assertIn("only for the owner", err)
        with as_owner():
            self.assertEqual(self.main("--set-from", "Owner@Example.com")[0], 0)
        code, out, _ = self.main("--to", HOTEL, "--subject", "x", "--body", "y")
        self.assertIn(f"from 👤 ME (your address) <{OWNER}>", out)  # the agent can tell the owner
        did, dh, text = self.propose()
        self.assertTrue(text.startswith(f"From: 👤 as you ({OWNER})\n"), text)  # the card's first line
        self.assertIn("⚠ SENDING AS YOU", text)
        self.assertLess(text.index("SENDING AS YOU"), text.index("To:"))  # at the top
        self.approve(self.token(did, dh, text))
        self.assertEqual(self.google.sent()[-1][0]["From"], OWNER)
        self.main("--subject", "internal", "--body", "y")
        self.assertIsNone(self.google.sent()[-1][0]["From"])  # allowlist: the bot (address unknown here)
        self.main("--to", FRIEND, "--subject", "internal", "--body", "y")
        self.assertIsNone(self.google.sent()[-1][0]["From"])
        with as_owner():
            self.main("--set-from", "none")
        s = ra.load_settings()
        self.assertEqual((s["mode"], s["alias"]), ("bot", OWNER))  # alias kept for /sendas
        with as_owner():
            self.main("--forget-from")
        self.assertNotIn("alias", ra.load_settings())

    def test_bot_address_frozen_in_the_draft(self):
        with as_owner():
            self.assertEqual(self.main("--set-bot-address", BOT)[0], 0)
        did, dh, text = self.propose()
        self.assertTrue(text.startswith(f"From: 🤖 as the bot ({BOT})\n📧 Approve this email? (draft {did})\n"),
                        text)
        self.assertNotIn("SENDING AS YOU", text)
        raw = pathlib.Path(ra.draft_file(did, "eml")).read_bytes()
        self.assertIn(f"From: {BOT}".encode(), raw)  # in the hashed bytes
        self.assertEqual(self.approve(self.token(did, dh, text))[0], 0)
        self.assertEqual(self.google.sent()[-1][0]["From"], BOT)

    def test_unknown_bot_address_is_labelled(self):
        _, _, text = self.propose()
        self.assertIn("From: 🤖 as the bot (address unknown", text)
        self.assertIn("--set-bot-address", text)

    def test_settings_of_earlier_versions(self):
        ra.write_private(ra.path("email-settings.json"), json.dumps({"from": OWNER}))
        s = ra.load_settings()
        self.assertEqual((s["mode"], s["alias"]), ("me", OWNER))
        self.assertEqual(ra.sender(True), ("me", OWNER))
        self.assertEqual(ra.sender(False), ("bot", None))

    def test_v1_draft_still_approvable(self):
        """A draft proposed before this version keeps its preview (and its approval) working."""
        did, dh, text = self.propose()
        meta = json.loads(pathlib.Path(ra.draft_file(did)).read_text())
        for k in ("sender",):
            meta.pop(k)
        meta.update(v=1, **{"from": None})
        ra.write_private(ra.draft_file(did), json.dumps(meta))
        h1 = ra.approval.request_hash(meta)
        text1 = ra.render_preview(meta, h1)
        self.assertIn("From: the bot Gmail account", text1)
        self.assertEqual(self.approve(self.token(did, h1, text1))[0], 0)

    def test_v2_draft_keeps_its_preview_and_its_from(self):
        """A draft proposed before the From line moved to the top: same preview, and a later /sendas
        switch doesn't block it either."""
        with as_owner():
            self.main("--set-bot-address", BOT)
        did, dh, text = self.propose()
        meta = json.loads(pathlib.Path(ra.draft_file(did)).read_text())
        meta.pop("sender_choice")
        meta["v"] = 2
        ra.write_private(ra.draft_file(did), json.dumps(meta))
        h2 = ra.approval.request_hash(meta)
        text2 = ra.render_preview(meta, h2)
        self.assertTrue(text2.startswith(f"📧 Approve this email? (draft {did})\nFrom: 🤖 BOT <{BOT}>\n"), text2)
        with as_owner():
            self.main("--set-from", OWNER)  # the default is Me now
        self.assertEqual(self.approve(self.token(did, h2, text2))[0], 0)
        self.assertEqual(self.google.sent()[-1][0]["From"], BOT)


class FromChoiceTest(EmailBase):
    """--from bot|me: the agent picks one draft's sender; mail without the owner's tap is always the bot's."""

    def setUp(self):
        super().setUp()
        with as_owner():
            self.main("--set-bot-address", BOT)
            self.main("--set-from", OWNER)
            self.main("--set-from", "none")  # alias registered, default Bot

    def test_from_without_propose_refused_and_nothing_sent(self):
        for choice in ("me", "bot"):
            for to in (FRIEND, HOTEL):  # allowlisted (would go at once) or not (would be a draft)
                code, out, err = self.main("--to", to, "--from", choice, "--subject", "x", "--body", "y")
                self.assertEqual(code, 3, (choice, to, out))
                self.assertIn("--from only works with --propose", err)
                self.assertIn("nothing was sent", err)
        self.assertEqual(self.google.calls, [])
        self.assertEqual(self.bot.proposals(), [])
        self.assertFalse(os.path.exists(ra.path("email.log")))
        self.assertEqual(ra.TRACE["meta"].get("sendas_choice"), "agent")
        code, _, err = self.main("--list-pending", "--from", "me")
        self.assertEqual(code, 2)
        self.assertIn("only for sending", err)

    def test_from_me_overrides_the_bot_default(self):
        did, dh, text = self.propose("--propose", "--from", "me")
        self.assertTrue(text.startswith(f"From: 👤 as you ({OWNER})\n⚠ SENDING AS YOU"), text)
        meta = json.loads(pathlib.Path(ra.draft_file(did)).read_text())
        self.assertEqual((meta["sender"], meta["sender_choice"], meta["from"]), ("me", "agent", OWNER))
        self.assertEqual(ra.TRACE["meta"]["sendas"], "me")
        self.assertEqual(ra.TRACE["meta"]["sendas_choice"], "agent")
        self.assertEqual(self.approve(self.token(did, dh, text))[0], 0)
        self.assertEqual(self.google.sent()[-1][0]["From"], OWNER)

    def test_from_bot_overrides_the_me_default(self):
        with as_owner():
            self.main("--set-from", OWNER)
        did, dh, text = self.propose("--propose", "--from", "bot")
        self.assertTrue(text.startswith(f"From: 🤖 as the bot ({BOT})\n"), text)
        self.assertNotIn("SENDING AS YOU", text)
        self.assertEqual(self.approve(self.token(did, dh, text))[0], 0)
        self.assertEqual(self.google.sent()[-1][0]["From"], BOT)

    def test_from_me_to_an_allowlisted_recipient_still_needs_the_tap(self):
        did, dh, text = self.propose("--propose", "--from", "me", to=(FRIEND,))
        self.assertIn(f"From: 👤 as you ({OWNER})", text)
        self.assertEqual(self.google.calls, [])
        self.assertEqual(self.approve(self.token(did, dh, text))[0], 0)
        self.assertEqual(self.google.sent()[-1][0]["From"], OWNER)

    def test_default_choice_is_recorded(self):
        did, _, _ = self.propose("--propose")
        meta = json.loads(pathlib.Path(ra.draft_file(did)).read_text())
        self.assertEqual((meta["sender"], meta["sender_choice"]), ("bot", "default"))
        self.assertEqual(ra.TRACE["meta"]["sendas_choice"], "default")

    def test_identity_in_the_log_and_activity(self):
        did, _, _ = self.propose("--propose", "--from", "me")
        ev = [json.loads(line) for line in pathlib.Path(ra.path("email.log")).read_text().splitlines()][-1]
        self.assertEqual((ev["event"], ev["sender"], ev["sender_choice"], ev["from"]),
                         ("proposed", "me", "agent", OWNER))
        acts = [e for e in ra.activity.read_local(ra.activity.parse_since("1d")) if e["request_id"] == did]
        self.assertEqual(acts[-1]["details"].get("sender"), "me")
        self.assertEqual(acts[-1]["details"].get("sender_choice"), "agent")
        self.assertIn("From: me (", self.main("--status", did)[1])

    def test_from_me_without_alias_refused(self):
        with as_owner():
            self.main("--forget-from")
        code, _, err = self.main("--to", HOTEL, "--propose", "--from", "me", "--subject", "x", "--body", "y")
        self.assertEqual(code, 3)
        self.assertIn("no alias is registered", err)
        self.assertEqual(self.bot.proposals(), [])

    def test_draft_keeps_its_identity_across_sendas_switches(self):
        mine, mh, mtext = self.propose("--propose", "--from", "me")
        bots, bh, btext = self.propose("--propose")  # the default: Bot
        with as_owner():
            self.main("--set-from", OWNER)  # default: Me
        self.assertEqual(self.approve(self.token(bots, bh, btext))[0], 0)
        self.assertEqual(self.google.sent()[-1][0]["From"], BOT)
        with as_owner():
            self.main("--set-from", "none")  # default: Bot again
        self.assertEqual(self.approve(self.token(mine, mh, mtext))[0], 0)
        self.assertEqual(self.google.sent()[-1][0]["From"], OWNER)

    def test_me_draft_refused_once_the_alias_is_gone(self):
        did, dh, text = self.propose("--propose", "--from", "me")
        with as_owner():
            self.main("--forget-from")
        code, result, _ = self.approve(self.token(did, dh, text))
        self.assertEqual(code, 3, result)
        self.assertIn("no alias is registered now", result["text"])
        self.assertIn("propose it again", result["text"])
        self.assertEqual(self.google.calls, [])
        self.assertEqual(self.approve(self.token(did, dh, text, action="discard"))[0], 0)

    def test_bot_draft_refused_once_the_bot_address_changed(self):
        did, dh, text = self.propose("--propose", "--from", "bot")
        with as_owner():
            self.main("--set-bot-address", "other.bot@gmail.example")
        code, result, _ = self.approve(self.token(did, dh, text))
        self.assertEqual(code, 3, result)
        self.assertIn("bot's address is now", result["text"])
        self.assertEqual(self.google.calls, [])

    def test_mail_without_a_tap_is_always_from_the_bot(self):
        """The invariant: Me only ever goes out on the owner's tap. With the default on Me, mail to the
        allowlist and to addresses a "Send + Allow To 7 Days" tap allowed still comes from the bot."""
        with as_owner():
            self.main("--set-from", OWNER)  # default: Me
        did, dh, text = self.propose("--propose", "--from", "me")
        self.assertEqual(self.approve(self.token(did, dh, text, action="allow"))[0], 0)
        self.assertEqual(self.google.sent()[-1][0]["From"], OWNER)  # the tapped draft: as shown
        self.assertIn(HOTEL, ra.load_temp_allowlist())  # only its To, as a recipient
        for to in (HOTEL, FRIEND, OWNER):
            code, out, err = self.main("--to", to, "--subject", "no tap", "--body", "y")
            self.assertEqual(code, 0, err)
            self.assertIn(f"from 🤖 BOT <{BOT}>", out)
            self.assertEqual(self.google.sent()[-1][0]["From"], BOT)
            self.assertEqual(ra.TRACE["meta"]["sendas"], "bot")
        self.assertEqual(len(self.bot.proposals()), 1)
        self.assertEqual(ra.direct_sender(), ("bot", BOT))


class SendAsTapTest(EmailBase):
    """/sendas: the Lambda signs the owner's Bot/Me tap, root ra-email applies it."""

    def setUp(self):
        super().setUp()
        with as_owner():
            self.main("--set-bot-address", BOT)

    def sendas_token(self, mode, iat=None, key=KEY, user=OWNER_TG, n=None):
        iat = int(time.time()) if iat is None else iat
        t = {"v": 1, "act": "set_from", "mode": mode, "n": n or os.urandom(16).hex(), "iat": iat,
             "exp": iat + ra.approval.APPROVAL_TTL, "u": user}
        t["sig"] = owner_decision.sign("sendas", bytes.fromhex(key), t)
        return t

    def register_alias(self, mode="bot"):
        with as_owner():
            self.main("--set-from", OWNER)
            if mode == "bot":
                self.main("--set-from", "none")
        # Taps issued in the same second as the owner's change still count: back-date the change.
        s = ra.load_settings()
        s["changed_at"] -= 5
        ra.save_settings(s)

    def refused(self, token, want):
        code, result, _ = self.approve(token)
        self.assertEqual(code, 3, result)
        self.assertIn("Sender not changed", result["text"])
        self.assertIn(want, result["text"])

    def test_tap_switches_and_confirms(self):
        self.register_alias()
        code, result, _ = self.approve(self.sendas_token("me"))
        self.assertEqual(code, 0, result)
        self.assertIn(f"✅ Sender changed\nFrom: 👤 ME (your address) <{OWNER}>", result["text"])
        self.assertEqual(ra.sender(True), ("me", OWNER))
        self.assertTrue(self.bot.notices()[-1].startswith("✅ Sender changed\nFrom: "))
        self.assertEqual(self.approve(self.sendas_token("bot"))[0], 0)
        self.assertEqual(ra.sender(True), ("bot", BOT))
        self.assertIn("sendas", self.log_events())

    def test_me_without_alias_refused(self):
        self.refused(self.sendas_token("me"), "no alias is registered")
        self.assertEqual(ra.sender(True), ("bot", BOT))

    def test_replay_refused(self):
        self.register_alias()
        tok = self.sendas_token("me")
        self.assertEqual(self.approve(tok)[0], 0)
        self.approve(self.sendas_token("bot"))
        self.refused(tok, "already applied")
        self.assertEqual(ra.sender(True), ("bot", BOT))

    def test_expired_refused(self):
        self.register_alias()
        self.refused(self.sendas_token("me", iat=int(time.time()) - ra.approval.APPROVAL_TTL - 1), "expired")
        t = self.sendas_token("me")
        t["exp"] += 60
        self.refused(t, "signature is wrong")

    def test_older_tap_cant_undo_a_newer_one(self):
        """The agent relays taps: it may hold one back and deliver it after a later one. Refused."""
        self.register_alias()
        older, newer = self.sendas_token("me", iat=int(time.time()) - 10), self.sendas_token("bot")
        self.assertEqual(self.approve(newer)[0], 0)
        self.refused(older, "older choice")
        self.assertEqual(ra.sender(True), ("bot", BOT))

    def test_owner_ssm_change_beats_taps_in_flight(self):
        self.register_alias()
        tok = self.sendas_token("me", iat=int(time.time()) - 1)
        with as_owner():
            self.main("--set-from", "none")
        self.refused(tok, "older choice")

    def test_signature_domains_are_separate(self):
        self.register_alias()
        did, dh, text = self.propose()
        approval = self.token(did, dh, text)
        sendas = self.sendas_token("me")
        swapped = dict(sendas, sig=approval["sig"])
        self.refused(swapped, "signature is wrong")
        code, result, _ = self.approve(dict(approval, sig=sendas["sig"]))
        self.assertEqual(code, 3)
        self.assertIn("signature is wrong", result["text"])
        # A sendas signature computed over the draft-approval input doesn't verify either.
        draft = {"id": did, "h": dh, "a": "send", "exp": sendas["exp"], "p": "0" * 64, "u": OWNER_TG}
        forged = dict(sendas, sig=owner_decision.sign("email", bytes.fromhex(KEY), draft))
        self.refused(forged, "signature is wrong")
        self.assertFalse(owner_decision.signing_input("sendas", sendas).startswith(b"ra-email-approval/"))
        # A sendas token with an extra or missing field is no approval either.
        code, result, _ = self.approve({k: v for k, v in sendas.items() if k != "act"})
        self.assertIn("not a well-formed", result["text"])
        self.assertEqual(self.google.calls, [])
        self.assertEqual(ra.sender(True)[0], "bot")

    def test_wrong_key_or_shape(self):
        self.register_alias()
        self.refused(self.sendas_token("me", key="cd" * 32), "signature is wrong")
        t = self.sendas_token("me")
        t["mode"] = "alias"
        self.refused(t, "not a well-formed")

    def test_mode_change_between_propose_and_approve_keeps_the_drafts_from(self):
        self.register_alias()
        did, dh, text = self.propose()
        self.assertIn(f"From: 🤖 as the bot ({BOT})", text)
        code, result, _ = self.approve(self.sendas_token("me"))
        self.assertEqual(code, 0)
        self.assertIn(f"Drafts waiting keep the From they show: {did}", result["text"])
        code, result, _ = self.approve(self.token(did, dh, text))
        self.assertEqual(code, 0, result)
        self.assertEqual(self.google.sent()[-1][0]["From"], BOT)  # what the owner saw, not the new default

    def test_alias_change_after_propose_refused(self):
        self.register_alias(mode="me")
        did, dh, text = self.propose()
        with as_owner():
            self.main("--set-from", "other@example.net")
        self.assertEqual(self.approve(self.token(did, dh, text))[0], 3)
        self.assertEqual(self.google.calls, [])

    def test_status_for_anyone(self):
        self.register_alias()
        code, out, _ = self.main("--sendas-status")
        self.assertEqual(code, 0)
        self.assertIn(f"Default From: 🤖 BOT <{BOT}>", out)
        self.assertIn(f"\nAlias (Me): {OWNER}\n", out)
        self.assertIn("always comes from the bot", out)


class SendAsLambdaTest(EmailBase):
    def setUp(self):
        super().setUp()
        self.state = {"Name": "running"}
        self.sqs_sent = []
        for k, v in (("instance", lambda: {"State": self.state}),
                     ("send_to_bridge", self.sqs_sent.append),
                     ("queue_for_bridge", self.queued.append)):
            p = mock.patch.object(h, k, v)
            p.start()
            self.addCleanup(p.stop)

    def menu(self):
        h._secrets["telegram-webhook-secret"] = "s"
        r = telegram_bot.handle_telegram({"body": json.dumps({"message": {"message_id": 1, "chat": {"id": 42},
                                                              "from": {"id": 42}, "text": "/sendas"}})},
                              {"x-telegram-bot-api-secret-token": "s"})
        return json.loads(r["body"])

    def tap_menu(self, menu, mode, user=42, label=None):
        markup = json.loads(json.dumps(menu["reply_markup"]))
        if label:
            for row in markup["inline_keyboard"]:
                for b in row:
                    if b["callback_data"] == f"sendas:{mode}":
                        b["text"] = label
        cq = {"id": "q1", "from": {"id": user}, "data": f"sendas:{mode}",
              "message": {"message_id": 9, "chat": {"id": 42}, "text": menu["text"], "reply_markup": markup}}
        return telegram_bot.handle_telegram({"body": json.dumps({"callback_query": cq})},
                                 {"x-telegram-bot-api-secret-token": "s"})

    def test_menu_has_both_buttons_and_asks_the_host(self):
        menu = self.menu()
        self.assertTrue(menu["text"].startswith(ea.SENDAS_TITLE))
        data = [b["callback_data"] for row in menu["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual(data, ["sendas:bot", "sendas:me"])
        self.assertEqual(self.sqs_sent, [{"sendas_status": True, "chat_id": 42, "user_id": "42", "text": ""}])
        self.state["Name"] = "stopped"
        self.assertIn("unknown", self.menu()["text"])
        self.assertEqual(len(self.sqs_sent), 1)  # nothing queued, no wake just to show the menu

    def test_owner_tap_signed_and_host_accepts(self):
        r = self.tap_menu(self.menu(), "me")
        body, = self.queued
        tok = body["email_approval"]
        self.assertEqual((tok["act"], tok["mode"], tok["u"]), ("set_from", "me", OWNER_TG))
        ra.check_sendas_token(tok, bytes.fromhex(KEY), int(time.time()))
        self.assertEqual(json.loads(r["body"])["reply_markup"], {"inline_keyboard": []})

    def test_menu_is_unformatted_and_old_emoji_labels_still_work(self):
        menu = self.menu()
        self.assertNotIn("entities", menu, "a tap is only honoured on a menu without formatting entities")
        self.assertEqual([b["text"] for row in menu["reply_markup"]["inline_keyboard"] for b in row],
                         ["Bot", "Me (My Address)"])
        self.tap_menu(menu, "me", label="👤 Me (my address)")  # a menu sent before the labels lost their emoji
        self.assertEqual(len(self.queued), 1)
        self.tap_menu(menu, "me", label="🤖 Bot")  # the old "Bot" label on a "me" button: still refused
        self.assertEqual(len(self.queued), 1)

    def test_wrong_user_mislabelled_button_or_other_message_rejected(self):
        menu = self.menu()
        self.tap_menu(menu, "me", user=99)
        self.tap_menu(menu, "me", label=ea.SENDAS_LABELS["bot"])  # agent-made: "Bot" on a "me" button
        self.tap_menu(dict(menu, text="Pick one"), "me")
        self.assertEqual(self.queued, [])
        self.assertEqual([p["text"] for m, p in self.tg if m == "answerCallbackQuery"][0], "Not allowed.")

    def test_end_to_end_switch(self):
        self.wire_lambda()
        with as_owner():
            self.main("--set-from", OWNER)
            self.main("--set-from", "none")
        s = ra.load_settings()
        s["changed_at"] -= 5
        ra.save_settings(s)
        self.tap_menu(self.menu(), "me")
        code, result, err = self.approve(self.queued[-1]["email_approval"])
        self.assertEqual(code, 0, err)
        self.assertIn("✅ Sender changed\nFrom: 👤 ME", self.tg[-1][1]["text"])
        _, _, text = self.propose()
        self.assertIn("⚠ SENDING AS YOU", text)

    def test_same_signing_input_as_the_host(self):
        t = {"act": "set_from", "mode": "me", "n": "a" * 32, "iat": 5, "exp": 3605, "u": "42"}
        self.assertEqual(owner_decision.signing_input("sendas", t), ra.sendas_signing_input(t))
        self.assertIn(("sendas", "External email From: Bot or Me"), commands.MENU)


class SendAsBridgeTest(unittest.TestCase):
    def test_status_runs_ra_email_and_reports(self):
        sent, calls = [], []
        tg = types.SimpleNamespace(send=lambda chat_id, text, **_options: sent.append((chat_id, text)))

        def runner(argv, input, capture_output, timeout):
            calls.append(argv)
            return types.SimpleNamespace(returncode=0, stdout="External mail goes out as: 🤖 BOT".encode(),
                                         stderr=b"")
        email_relay.run_sendas_status(notice_sender(tg), {"chat_id": 7, "sendas_status": True}, runner)
        self.assertEqual(calls, [["sudo", "-n", "/usr/local/bin/ra-email", "--sendas-status"]])
        self.assertTrue(sent[-1][1].startswith("✉️ Sender setting\n"), sent[-1][1])

    def test_dispatch(self):
        seen = []
        bridge = chat_bridge.Bridge(notice_sender(types.SimpleNamespace(send=lambda *a, **k: None)),
                           types.SimpleNamespace(delete_message=lambda **k: seen.append("deleted")),
                           "q", {"42"}, {})
        with mock.patch.object(email_relay, "run_sendas_status", lambda tg, body: seen.append("status")):
            bridge.dispatch({"MessageId": "m1", "ReceiptHandle": "r1", "Body": json.dumps(
                {"sendas_status": True, "chat_id": 1, "user_id": "42", "text": ""})})
            for _ in range(100):
                if len(seen) == 2:
                    break
                time.sleep(0.01)
        self.assertEqual(sorted(seen), ["deleted", "status"])
        self.assertEqual(bridge.pending, {})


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

        def client(name, region_name=None, config=None):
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

    def test_no_allow_button_when_every_to_is_allowlisted(self):
        ea.handle_proposal({"id": "a" * 12, "hash": "b" * 32, "text": "preview", "allow": False})
        data = [b["callback_data"] for row in self.tg[-1][1]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual(sorted(d.split(":")[1] for d in data), ["d", "s"])
        self.assertEqual(ea.KINDS["email"]["labels"]["a"], "Send + Allow To 7 Days")

    def test_old_allow_label_still_works(self):
        data = f"email:a:{'a' * 12}:{'b' * 32}"
        self.tap(data, "the preview", markup=support.approval_markup(data, "Send + Allow Recipients 7 Days"))
        self.assertEqual(self.queued[-1]["email_approval"]["a"], "allow")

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
        self.assertEqual(tok["p"], ra.approval.preview_sha("the preview"))
        self.assertEqual((tok["card"], tok["footer"]), ("42:5", ""))
        ra.approval.check_token(tok, bytes.fromhex(KEY), int(time.time()), ra.SIGNING_DOMAIN, ra.ACTIONS,
                                extra=ra.CARD_FIELDS)
        self.assertAlmostEqual(tok["exp"], time.time() + ra.approval.APPROVAL_TTL, delta=60)
        self.assertEqual(r["statusCode"], 200)
        self.assertTrue(body["keep_approval"])

    def test_non_owner_and_bad_data_rejected(self):
        for data, user in [(f"email:s:{'a' * 12}:{'b' * 32}", 99), ("email:x:aaaaaaaaaaaa:" + "b" * 32, 42),
                           ("email:s:AAAAAAAAAAAA:" + "b" * 32, 42), (f"email:s:{'a' * 12}:{'b' * 32}\n", 42)]:
            self.tap(data, "t", user=user)
        self.assertEqual(self.queued, [])
        self.assertTrue(all(p["text"] == "Not allowed." for _, p in self.tg))

    def test_tap_needs_the_actions_own_label(self):
        """With the bot token the agent can relabel buttons (editMessageReplyMarkup): a "Discard" label on a
        send/allow button, a button under a message without that keyboard, or a mixed keyboard signs nothing."""
        did, dh = "a" * 12, "b" * 32
        for data, markup in [
                (f"email:s:{did}:{dh}", support.approval_markup(f"email:s:{did}:{dh}", "Discard")),
                (f"email:a:{did}:{dh}", support.approval_markup(f"email:a:{did}:{dh}", "Send")),
                (f"email:s:{did}:{dh}", {}),
                (f"email:s:{did}:{dh}", support.approval_markup(f"email:d:{did}:{dh}")),
                (f"email:s:{did}:{dh}", {"inline_keyboard": [
                    [{"text": "Send", "callback_data": f"email:s:{did}:{dh}"}],
                    [{"text": "Discard", "callback_data": f"email:s:{did}:{dh}"}]]})]:
            r = self.tap(data, "the preview", markup=markup)
            self.assertEqual(r["body"], "ok")
            self.assertEqual(self.tg[-1][1]["text"], "This message can't approve an email.")
        self.assertEqual(self.queued, [])
        self.tap(f"email:d:{did}:{dh}", "the preview")  # the real Discard button still works
        self.assertEqual(self.queued[0]["email_approval"]["a"], "discard")

    def test_other_allowlisted_user_cant_approve_or_switch_sender(self):
        """Approvals are the owner's (first ALLOWED_USER_IDS entry) alone, not any allowlisted user's."""
        with mock.patch.object(h, "ALLOWED_USER_IDS", {OWNER_TG, "7"}), \
                mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": f"{OWNER_TG},7"}):
            self.tap(f"email:s:{'a' * 12}:{'b' * 32}", "the preview", user=7)
            menu = ea.sendas_text("x")
            self.tap("sendas:me", menu, user=7, markup={"inline_keyboard": [[
                {"text": ea.SENDAS_LABELS["me"], "callback_data": "sendas:me"}]]})
            self.assertEqual(self.queued, [])
            self.assertTrue(all(p["text"] == "Not allowed." for m, p in self.tg if m == "answerCallbackQuery"))
            self.tap(f"email:s:{'a' * 12}:{'b' * 32}", "the preview")  # the owner's tap still works
            self.assertEqual(len(self.queued), 1)

    def test_stale_cached_webhook_secret_cant_sign(self):
        """After rotation a warm environment still caches the old secret (which the host could read before
        the IAM Deny): an email tap is checked against SSM itself."""
        self.ssm.params[f"{h.SECRETS_PREFIX}/telegram-webhook-secret"] = "rotated"
        r = self.tap(f"email:s:{'a' * 12}:{'b' * 32}", "t", secret="s")  # tap() caches "s"
        self.assertEqual(r["statusCode"], 401)
        self.assertEqual(self.queued, [])
        h._secrets["telegram-webhook-secret"] = "rotated"
        telegram_bot.handle_telegram({"body": json.dumps({"callback_query": {
            "id": "q", "from": {"id": 42}, "data": f"email:s:{'a' * 12}:{'b' * 32}",
            "message": {"message_id": 5, "chat": {"id": 42}, "text": "t",
                        "reply_markup": support.approval_markup(f"email:s:{'a' * 12}:{'b' * 32}")}}})},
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
            self.assertEqual(ea.preview_sha(text), ra.approval.preview_sha(text))
        t = {"id": "a" * 12, "h": "b" * 32, "a": "allow", "exp": 5, "p": "c" * 64, "u": "42"}
        self.assertEqual(owner_decision.signing_input("email", t), ra.approval.signing_input(ra.SIGNING_DOMAIN, t))
        self.assertEqual(ea.APPROVAL_TTL, ra.approval.APPROVAL_TTL)


class EndToEndTest(EmailBase):
    def test_ack_failure_leaves_a_successful_queue_handoff(self):
        did, digest, preview = self.propose()
        with mock.patch.object(ea.activity, "write"), mock.patch.object(telegram_bot, "answer_callback", return_value={"ok": False}):
            self.tap(f"email:s:{did}:{digest}", preview)
        body, = self.queued
        events = ea.activity.RECORDED
        self.assertEqual([(e["action"], e["outcome"], e["details"].get("reason")) for e in events],
                         [("send", "approved", None), ("dispatch", "done", None), ("notify", "failed", "ack_failed")])
        self.assertEqual({(e["request_id"], e["details"]["trace_id"]) for e in events}, {(did, body["trace_id"])})

    def test_queue_failure_has_no_wake_or_acknowledgment(self):
        did, digest, preview = self.propose()
        with mock.patch.object(ea.activity, "write"), mock.patch.object(h, "wake_for_bridge") as wake, \
                mock.patch.object(telegram_bot, "answer_callback") as ack, \
                mock.patch.object(h, "send_to_bridge", side_effect=OSError), self.assertRaises(OSError):
            self.tap(f"email:s:{did}:{digest}", preview)
        wake.assert_not_called()
        ack.assert_not_called()
        tap, dispatch = ea.activity.RECORDED
        self.assertEqual((dispatch["action"], dispatch["outcome"], dispatch["details"]["reason"]),
                         ("dispatch", "failed", "queue_failed"))
        self.assertEqual(dispatch["details"]["trace_id"], tap["details"]["trace_id"])

    def test_proposal_tap_execution_and_notice_join_by_request_and_trace(self):
        from ra_common import trace as root_trace

        self.wire_lambda()
        origin = "t_0123456789abcdef"
        bridge_tg = support.FakeTelegram(ids=True)
        for real_preview in (True, False):
            with self.subTest(real_preview=real_preview), \
                    mock.patch.object(ra.activity, "write_local") as activity, \
                    mock.patch.object(root_trace, "TRACE_DIR", ra.path("test-traces")), \
                    mock.patch.object(ea.activity, "write"), \
                    mock.patch.object(tb.tracing, "write_action") as bridge_trace:
                with mock.patch.dict(os.environ, {"RA_TRACE_ID": origin}):
                    did, digest, preview = self.propose(body="Private email body")
                self.tap(f"email:s:{did}:{digest}", preview if real_preview else "Different preview")
                body = self.queued[-1]
                tap, dispatch = ea.activity.RECORDED
                self.assertEqual(tap["request_id"], did)
                self.assertEqual(tap["details"]["trace_id"], body["trace_id"])
                self.assertEqual((dispatch["outcome"], dispatch["details"]["trace_id"]), ("done", body["trace_id"]))
                self.assertNotEqual(body["trace_id"], origin)

                def run(argv, input, env, **kwargs):
                    with mock.patch.dict(os.environ, {"RA_TRACE_ID": env["RA_TRACE_ID"]}):
                        code, out, err = self.main("--approval", stdin=input)
                    return types.SimpleNamespace(returncode=code, stdout=out.encode(), stderr=err.encode())

                email_relay.run_email_approval(notice_sender(bridge_tg), body, run)
                self.assertEqual(self.bot.calls[-1]["email_notice"]["trace_id"], body["trace_id"])
                events = [call.args[0] for call in activity.call_args_list]
                request = next(e for e in events if e["outcome"] == "proposed")
                self.assertEqual((request["request_id"], request["details"]["trace_id"]), (did, origin))
                expected = "sent" if real_preview else "refused"
                result = next(e for e in events if e["outcome"] == expected)
                self.assertEqual((result["request_id"], result["details"]["trace_id"]), (did, body["trace_id"]))
                self.assertEqual(result["details"].get("origin_trace_id"), origin if real_preview else None)
                root_file, = pathlib.Path(root_trace.TRACE_DIR).glob("*.jsonl")
                event = json.loads(root_file.read_text().splitlines()[-1])
                self.assertEqual(event["trace_id"], body["trace_id"])
                self.assertEqual(event["meta"]["request_id"], did)
                self.assertEqual(event["outcome"], "ok" if real_preview else "refused")
                self.assertNotIn("Private email body", json.dumps(event))
                self.assertEqual([call.args[1] for call in bridge_trace.call_args_list],
                                 ["bridge.approval_relay", "bridge.approval_notice"])
        self.assertEqual(len(self.google.sent()), 1)

    def test_quota_refusal_updates_the_draft_card_and_allows_retry(self):
        self.wire_lambda()
        did, digest, _ = self.propose(body="Private draft body")
        _, shown = self.tg[-1]
        data = f"email:s:{did}:{digest}"
        bridge_tg = support.FakeTelegram(ids=True)
        notices = notice_sender(bridge_tg)

        def run(argv, input, env, **kwargs):
            code, out, err = self.main("--approval", stdin=input)
            return types.SimpleNamespace(returncode=code, stdout=out.encode(), stderr=err.encode())

        self.tap(data, shown["text"], markup=shown["reply_markup"], entities=shown["entities"])
        ra.write_private(ra.path("email-external-sent.json"), json.dumps([time.time()]))
        with mock.patch.object(ra.approval, "quota_values", return_value=(20, 1)):
            email_relay.run_email_approval(notices, self.queued[-1], run)
        edited, = bridge_tg.text_edits
        self.assertEqual(edited["message_id"], self.queued[-1]["message_id"])
        self.assertTrue(edited["text"].startswith(shown["text"] + "\n"))
        self.assertIn("1 emails to people off the allowlist per 24 hours", edited["text"])
        self.assertIn("Next slot after ", edited["text"])
        self.assertFalse(bridge_tg.sent)
        self.assertNotIn("Private draft body", json.dumps(self.queued))
        self.assertEqual(len(ra.pending_drafts()), 1)
        self.assertEqual(len(self.google.sent()), 0)
        markup = {"inline_keyboard": [[{"text": label, "callback_data": cb} for label, cb in row]
                                      for row in edited["buttons"]]}
        self.assertEqual([[b["text"] for b in row] for row in markup["inline_keyboard"]],
                         [[b["text"] for b in row] for row in shown["reply_markup"]["inline_keyboard"]])
        retry = next(b["callback_data"] for row in markup["inline_keyboard"] for b in row if b["text"] == "Send")
        self.assertNotEqual(retry, data)
        self.tap(retry, edited["text"], markup=markup)
        with mock.patch.object(ra.approval, "quota_values", return_value=(20, 1)):
            email_relay.run_email_approval(notices, self.queued[-1], run)
        self.assertEqual(len(bridge_tg.text_edits), 1)
        for tap_data, text, buttons, message_id in (
            (retry, edited["text"].replace("Private draft body", "Changed draft body"), markup, 5),
            (retry, edited["text"] + " Changed quota footer.", markup, 5),
            (data, shown["text"] + "\n❌ Email not sent · Changed quota footer.", shown["reply_markup"], 5),
            (retry, edited["text"], markup, 6),
        ):
            self.tap(tap_data, text, markup=buttons, message_id=message_id)
            email_relay.run_email_approval(notices, self.queued[-1], run)
            self.assertEqual(len(self.google.sent()), 0)
            self.assertEqual(len(ra.pending_drafts()), 1)
        self.tap(retry, edited["text"], markup=markup)
        email_relay.run_email_approval(notices, self.queued[-1], run)
        self.assertEqual(len(self.google.sent()), 1)
        self.assertEqual(len(bridge_tg.button_edits), 1)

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
        self.assertTrue(self.tg[-1][1]["text"].startswith("✅ Email sent\nFrom: "), self.tg[-1][1]["text"])
        self.assertIn(HOTEL, ra.load_temp_allowlist())

    def test_only_the_exact_footer_can_fold_and_the_draft_stays_visible(self):
        self.wire_lambda()
        body = "Hello 👋 <b>there</b> & friends\nPlease reserve two seats."
        did, digest, text = self.propose(body=body)
        _, shown = self.tg[-1]
        data = f"email:s:{did}:{digest}"
        fold, = shown["entities"]
        units = text.encode("utf-16-le")
        start = 2 * fold["offset"]
        self.assertIn(body, units[:start].decode("utf-16-le"))
        self.assertEqual(units[start:].decode("utf-16-le"), f"── Details ──\nHash: {digest}")
        self.assertEqual(fold["length"] * 2, len(units) - start)
        hidden = dict(fold, offset=0, length=len(units) // 2)
        for forged in ([hidden], [fold, fold], [dict(fold, length=3)], [dict(fold, type="blockquote")],
                       [fold, {"type": "spoiler", "offset": 0, "length": 4}],
                       [fold, {"type": "text_link", "url": "https://example.com", "offset": 3, "length": 6}]):
            self.tap(data, text, entities=forged)
            self.assertEqual(self.queued, [])
        for changed in (text.replace("two seats", "one seat!"), text.replace("two seats", "two\nseats")):
            self.tap(data, changed, entities=[fold])
            token = self.queued.pop()["email_approval"]
            self.assertEqual(self.approve(token)[0], 3)
        self.assertEqual(self.google.calls, [])
        self.tap(data, text, entities=[{"type": "email"}, fold])
        self.assertEqual(self.approve(self.queued.pop()["email_approval"])[0], 0)
        sent = self.tg[-1][1]
        self.assertIn("From:", sent["text"].partition("── Details ──")[0])
        self.assertEqual(sent["entities"][-1]["type"], "expandable_blockquote")

    def test_untrusted_second_heading_forces_visible_preview(self):
        self.wire_lambda()
        did, digest, text = self.propose(body="Draft\n── Details ──\nStill part of the draft")
        self.assertNotIn("entities", self.tg[-1][1])
        self.tap(f"email:s:{did}:{digest}", text, entities=[{"type": "expandable_blockquote",
                                                             "offset": 0, "length": 4}])
        self.assertEqual(self.queued, [])
        self.tap(f"email:s:{did}:{digest}", text)
        self.assertEqual(self.approve(self.queued.pop()["email_approval"])[0], 0)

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
        tg = types.SimpleNamespace(send=lambda chat_id, text, **_options: sent.append((chat_id, text)))
        calls = []

        def runner(argv, input, capture_output, timeout, env, out=b'{"text": "done", "notified": true}'):
            calls.append((argv, json.loads(input)))
            return types.SimpleNamespace(returncode=0, stdout=out, stderr=b"")

        email_relay.run_email_approval(notice_sender(tg), {"chat_id": 7, "email_approval": {"id": "x"}}, runner)
        self.assertEqual(calls, [(["sudo", "-n", "/usr/local/bin/ra-email", "--approval"], {"id": "x"})])
        email_relay.run_email_approval(notice_sender(tg), {"chat_id": 7, "email_approval": {}},
                              lambda *a, **k: runner(*a, **k, out=b'{"text": "done", "notified": null}'))
        self.assertEqual(sent, [])
        email_relay.run_email_approval(notice_sender(tg), {"chat_id": 7, "email_approval": {}},
                              lambda *a, **k: runner(*a, **k, out=b'{"text": "not sent: x", "notified": false}'))
        self.assertEqual(sent, [(7, "not sent: x")])

        def broken(*a, **k):
            return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"sudo: a password is required")
        email_relay.run_email_approval(notice_sender(tg), {"chat_id": 7, "email_approval": {}}, broken)
        self.assertIn("password is required", sent[-1][1])

    def test_dispatch_hands_approvals_over_not_to_the_agent(self):
        seen = []
        bridge = chat_bridge.Bridge(notice_sender(types.SimpleNamespace(send=lambda *a, **k: None)),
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
