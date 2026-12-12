"""Offline tests for host/bin/ra-email (send-only Gmail for allowlisted recipients).

The script is loaded as a module; SECRETS_DIR points at a temp dir, is_root() is faked and
http_post is replaced, so nothing needs root or the network. Attachments go through the real
fork-and-read-as-caller path (SUDO_UID = the test user; as root, nobody); the test that a root-only file
can't be attached needs root and is skipped otherwise.
"""

import base64
import email
import email.policy
import io
import hashlib
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from support import ROOT, load_tool, tool_argv

SCRIPT = ROOT / "host/bin/ra-email"


ra = load_tool("ra-email")
REAL_HTTP_POST = ra.http_post  # Base replaces it with FakeGoogle

OWNER = "owner@example.com"
FRIEND = "friend@example.org"


class FakeGoogle:
    """Stands in for http_post: token endpoint + Gmail send."""

    def __init__(self, token_status=200, token_resp=None, send_status=200):
        self.calls = []
        self.token_status = token_status
        self.token_resp = token_resp or {"access_token": "ya29.fake", "expires_in": 3599}
        self.send_status = send_status
        self.send_resp = {"error": {"message": "boom"}}

    def __call__(self, url, data, headers):
        self.calls.append((url, data, headers))
        if url == ra.TOKEN_URL:
            return self.token_status, self.token_resp
        if url == ra.SEND_URL:
            if self.send_status != 200:
                return self.send_status, self.send_resp
            return 200, {"id": f"msg{len(self.calls)}", "threadId": "t"}
        raise AssertionError(url)

    def sent(self):
        """Parsed messages POSTed to Gmail (media upload: the body is the raw message)."""
        return [(email.message_from_bytes(data, policy=email.policy.default), headers)
                for url, data, headers in self.calls if url == ra.SEND_URL]


class FakeBot:
    """Stands in for invoke_bot (the wake-bot Lambda): records payloads."""

    def __init__(self):
        self.calls = []
        self.error = None

    def __call__(self, payload):
        self.calls.append(payload)
        if self.error:
            raise self.error
        return {"ok": True}

    def proposals(self):
        return [c["email_proposal"] for c in self.calls if "email_proposal" in c]

    def notices(self):
        return [c["email_notice"]["text"] for c in self.calls if "email_notice" in c]


IS_ROOT = os.geteuid() == 0
NOBODY = 65534
# The user attachments are read as: ourselves, or (as root, which can't be the sudo caller) nobody.
CALLER = (NOBODY, NOBODY) if IS_ROOT else (os.getuid(), os.getgid())


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.chmod(tmp.name, 0o755)  # as root, the files dir must be reachable by nobody
        self.dir = os.path.join(tmp.name, "secrets")
        self.files = os.path.join(tmp.name, "files")
        os.mkdir(self.files, 0o755)
        self.google = FakeGoogle()
        self.bot = FakeBot()
        for target, value in (("SECRETS_DIR", self.dir), ("is_root", lambda: True), ("http_post", self.google),
                              ("journal", lambda text: None), ("invoke_bot", self.bot)):
            p = mock.patch.object(ra, target, value)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"SUDO_USER": "agent", "SUDO_UID": str(CALLER[0]),
                                           "SUDO_GID": str(CALLER[1])})
        env.start()
        self.addCleanup(env.stop)

    def setup_files(self, allow=(OWNER, FRIEND)):
        ra.write_private(ra.path("gmail.json"), json.dumps(
            {"client_id": "cid", "client_secret": "csecret", "refresh_token": "1//refresh"}))
        ra.save_allowlist(list(allow))

    def file(self, name, data=b"data", mode=0o644):
        p = os.path.join(self.files, name)
        with open(p, "wb") as f:
            f.write(data)
        os.chmod(p, mode)
        return p

    def main(self, *argv, stdin=b""):
        out, err = io.StringIO(), io.StringIO()
        fake_stdin = io.BytesIO(stdin)
        fake_stdin.isatty = lambda: False
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(sys, "stdin", mock.Mock(buffer=fake_stdin, isatty=lambda: False)):
            try:
                code = ra.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()


class SendTest(Base):
    def test_default_recipient_is_owner_and_body_from_stdin(self):
        self.setup_files()
        code, out, err = self.main("--subject", "Backup done", stdin="All good ✓\n".encode())
        self.assertEqual(code, 0, err)
        self.assertIn(OWNER, out)
        (msg, headers), = self.google.sent()
        self.assertEqual(msg["To"], OWNER)
        self.assertEqual(msg["Subject"], "Backup done")
        self.assertIsNone(msg["Cc"])
        self.assertIsNone(msg["Bcc"])
        self.assertEqual(msg.get_content_type(), "text/plain")
        self.assertIn("All good ✓", msg.get_content())
        self.assertEqual(headers["Authorization"], "Bearer ya29.fake")
        token_form = urllib.parse.parse_qs(self.google.calls[0][1].decode())
        self.assertEqual(token_form["grant_type"], ["refresh_token"])
        self.assertEqual(token_form["refresh_token"], ["1//refresh"])

    def test_multiple_recipients_case_insensitive_and_html(self):
        self.setup_files()
        code, _, err = self.main("--to", "Friend@Example.ORG", "--to", OWNER, "--to", "friend@example.org",
                                 "--subject", "Hi", "--body", "<b>hi</b>", "--html")
        self.assertEqual(code, 0, err)
        (msg, _), = self.google.sent()
        self.assertEqual(msg["To"], f"{FRIEND}, {OWNER}")
        self.assertEqual(msg.get_content_type(), "text/html")

    def test_not_allowlisted_sends_nothing(self):
        """Anyone off the allowlist: only a draft for the owner (tests/test_email_approval.py)."""
        self.setup_files()
        code, out, err = self.main("--to", FRIEND, "--to", "stranger@elsewhere.test", "--subject", "x", "--body", "y")
        self.assertEqual(code, 0, err)
        self.assertIn("NOT sent", out)
        self.assertEqual(self.google.calls, [])
        self.assertFalse(os.path.exists(ra.path("email-sent.json")))
        self.assertEqual(len(self.bot.proposals()), 1)

    def test_empty_allowlist_refuses(self):
        self.setup_files(allow=())
        code, _, err = self.main("--subject", "x", "--body", "y")
        self.assertEqual(code, 3)
        self.assertIn("allowlist", err)

    def test_header_injection_rejected(self):
        self.setup_files()
        for argv in (["--subject", "hi\nBcc: attacker@evil.test", "--body", "y"],
                     ["--subject", "hi\r", "--body", "y"],
                     ["--to", f"{OWNER}\nBcc: attacker@evil.test", "--subject", "x", "--body", "y"],
                     ["--to", f"Owner <{OWNER}>", "--subject", "x", "--body", "y"],
                     ["--to", f"{OWNER},attacker@evil.test", "--subject", "x", "--body", "y"]):
            code, _, err = self.main(*argv)
            self.assertEqual(code, 3, (argv, err))
        self.assertEqual(self.google.calls, [])

    def test_bad_subject_bytes_and_encoded_words(self):
        self.setup_files()
        for subject in ("x\udcff", "=?utf-8?q?hi=0ABcc:_a@evil.test?="):
            code, _, err = self.main("--subject", subject, "--body", "y")
            self.assertEqual(code, 3, (subject, err))
            self.assertNotIn("Traceback", err)
        self.assertEqual(self.google.calls, [])

    def test_failed_send_still_logged(self):
        self.setup_files()
        self.google.send_status = 500
        self.assertEqual(self.main("--subject", "Report", "--body", "y")[0], 1)
        events = [json.loads(line) for line in pathlib.Path(ra.path("email.log")).read_text().splitlines()]
        self.assertEqual([e["event"] for e in events], ["attempt", "failed"])
        self.assertEqual(events[0]["to"], [OWNER])
        self.assertIn("boom", events[1]["error"])

    def test_sent_gmail_id_recorded_for_ra_mail(self):
        """Every direct send's Gmail id goes into ra_common.sent_ids (ra-mail skips the bot's own copy by it);
        a failed send records nothing; trouble recording only warns (it's sent)."""
        self.setup_files()
        self.google.send_status = 500
        self.assertEqual(self.main("--subject", "Report", "--body", "y")[0], 1)
        self.assertEqual(ra.sent_ids.load(ra.SECRETS_DIR), set())
        self.google.send_status = 200
        code, out, err = self.main("--subject", "Report", "--body", "y")
        self.assertEqual(code, 0, err)
        gid = out.split("Gmail id ")[1].rstrip(").\n")
        self.assertEqual(ra.sent_ids.load(ra.SECRETS_DIR), {gid})
        self.assertEqual(ra.TRACE["meta"]["sent_id_recorded"], True)
        with mock.patch.object(ra.sent_ids, "record", mock.Mock(side_effect=OSError("disk full"))):
            code, out, err = self.main("--subject", "Report", "--body", "y")
        self.assertEqual(code, 0, err)
        self.assertIn("Sent to", out)
        self.assertIn("couldn't record the sent Gmail id", err)
        self.assertEqual(ra.TRACE["meta"]["sent_id_recorded"], False)

    def test_sent_ids_seeded_from_the_log_capped_and_pruned(self):
        """The first load seeds the record from email.log's "sent" lines (sends from before it existed)."""
        sid = ra.sent_ids
        ra.ensure_dir()
        now = 1797000000  # 2026-12-10, after the log lines
        lines = [ra.files.log_line("attempt", {"to": [OWNER], "subject": "s"}),
                 json.dumps({"time": "2026-12-03T20:00:00-08:00", "event": "sent", "gmail_id": "1a23ed40429b79ec"}),
                 json.dumps({"time": "2026-12-02T20:00:00-08:00", "event": "failed", "gmail_id": "nope"}),
                 json.dumps({"time": "2026-12-02T20:00:00-08:00", "event": "sent", "gmail_id": "../bad"}),
                 "not json"]
        ra.write_private(ra.path("email.log"), "\n".join(lines) + "\n")
        self.assertEqual(sid.load(ra.SECRETS_DIR, now), {"1a23ed40429b79ec"})
        self.assertTrue(os.path.exists(ra.path(sid.FILE)), "seeded once")
        os.unlink(ra.path("email.log"))
        self.assertEqual(sid.load(ra.SECRETS_DIR, now), {"1a23ed40429b79ec"}, "from the record now")
        self.assertEqual(sid.load(ra.SECRETS_DIR, now + sid.MAX_AGE), set(), "older than MAX_AGE")
        for i in range(sid.KEEP + 5):
            sid.record(ra.SECRETS_DIR, f"id{i}", now + i)
        ids = sid.load(ra.SECRETS_DIR, now + sid.KEEP + 5)
        self.assertEqual(len(ids), sid.KEEP)
        self.assertIn(f"id{sid.KEEP + 4}", ids)
        self.assertNotIn("id0", ids)
        sid.record(ra.SECRETS_DIR, "../evil", now)
        self.assertNotIn("../evil", sid.load(ra.SECRETS_DIR, now + sid.KEEP + 5))

    def test_attempt_logged_before_api_call(self):
        self.setup_files()
        seen = []
        real = self.google

        def check(url, data, headers):
            seen.append(pathlib.Path(ra.path("email.log")).read_text())
            return real(url, data, headers)
        with mock.patch.object(ra, "http_post", check):
            self.assertEqual(self.main("--subject", "x", "--body", "y")[0], 0)
        self.assertTrue(seen and all('"event": "attempt"' in s for s in seen))

    def test_unwritable_log_means_no_send(self):
        self.setup_files()
        os.mkdir(ra.path("email.log"))  # open() fails with an OSError
        code, _, err = self.main("--subject", "x", "--body", "y")
        self.assertEqual(code, 1)
        self.assertIn("audit record", err)
        self.assertEqual(self.google.calls, [])

    def test_size_limits(self):
        self.setup_files()
        self.assertEqual(self.main("--subject", "s" * (ra.MAX_SUBJECT + 1), "--body", "y")[0], 3)
        self.assertEqual(self.main("--subject", "x", stdin=b"a" * (ra.MAX_BODY + 1))[0], 3)
        self.assertEqual(self.main("--subject", "x", stdin=b"\xff\xfe")[0], 3)
        self.assertEqual(self.main("--subject", "x", stdin=b"  \n")[0], 3)
        self.assertEqual(self.google.calls, [])
        self.assertEqual(self.main("--subject", "x", stdin=b"a" * ra.MAX_BODY)[0], 0)

    def test_cc_header_injection_rejected(self):
        self.setup_files()
        for cc in (f"{OWNER}\nBcc: attacker@evil.test", f"{FRIEND}\r", f"Friend <{FRIEND}>",
                   f"{FRIEND},attacker@evil.test", "x\u2028y@example.org", "not-an-address"):
            code, _, err = self.main("--to", FRIEND, "--cc", cc, "--subject", "x", "--body", "y")
            self.assertEqual(code, 3, (cc, err))
            self.assertNotIn("Traceback", err)
        self.assertEqual(self.google.calls, [])
        self.assertEqual(self.bot.calls, [])

    def test_owner_copied_on_mail_to_others(self):
        self.setup_files()
        code, out, err = self.main("--to", FRIEND, "--subject", "Hi", "--body", "y")
        self.assertEqual(code, 0, err)
        (msg, _), = self.google.sent()
        self.assertEqual((msg["To"], msg["Cc"], msg["Reply-To"]), (FRIEND, OWNER, None))
        self.assertIn(f"Sent to {FRIEND} (cc {OWNER}) from", out)
        entry = json.loads(pathlib.Path(ra.path("email.log")).read_text().splitlines()[0])
        self.assertEqual((entry["event"], entry["cc"]), ("attempt", [OWNER]))

    def test_cc_allowlisted_sends_at_once_owner_not_duplicated(self):
        self.setup_files()
        for argv, cc in ((["--to", FRIEND, "--cc", OWNER], OWNER),             # owner already in Cc
                         (["--to", FRIEND, "--to", OWNER], None),              # owner already in To
                         (["--to", OWNER, "--cc", FRIEND], FRIEND),            # owner in To, friend in Cc
                         (["--cc", FRIEND.upper(), "--cc", FRIEND], FRIEND),   # no --to: To the owner
                         (["--to", FRIEND, "--cc", FRIEND], OWNER),            # Cc already in To: dropped
                         (["--to", OWNER, "--cc", OWNER], None)):              # only the owner: no Cc
            self.google.calls.clear()
            code, out, err = self.main(*argv, "--subject", "x", "--body", "y")
            self.assertEqual(code, 0, (argv, err))
            (msg, _), = self.google.sent()
            self.assertEqual(msg["Cc"], cc, argv)
            self.assertIsNone(msg["Bcc"])
            self.assertEqual(str(msg).count(OWNER), 1, argv)
        self.assertEqual(self.bot.calls, [])

    def test_owner_cc_helper(self):
        allow = [OWNER, FRIEND]
        self.assertEqual(ra.owner_cc([FRIEND], [], allow), [OWNER])
        self.assertEqual(ra.owner_cc([FRIEND], ["x@example.org"], allow), ["x@example.org", OWNER])
        self.assertEqual(ra.owner_cc([OWNER], [], allow), [])
        self.assertEqual(ra.owner_cc([FRIEND], [OWNER], allow), [OWNER])

    def test_too_many_recipients_counts_cc(self):
        many = [f"p{i}@example.com" for i in range(ra.MAX_RECIPIENTS)]
        self.setup_files(allow=[OWNER] + many)
        to = [a for m in many[:5] for a in ("--to", m)]
        cc = [a for m in many[5:] for a in ("--cc", m)]
        code, _, err = self.main(*to, *cc, "--cc", OWNER, "--subject", "x", "--body", "y")
        self.assertEqual(code, 3, err)
        self.assertIn("To and Cc together", err)
        self.assertEqual(self.google.calls, [])
        # Exactly the limit is fine; the owner's own copy comes on top.
        self.assertEqual(self.main(*to, *cc, "--subject", "x", "--body", "y")[0], 0)
        (msg, _), = self.google.sent()
        self.assertEqual(msg["Cc"], ", ".join(many[5:] + [OWNER]))

    def test_too_many_recipients(self):
        many = [f"p{i}@example.com" for i in range(ra.MAX_RECIPIENTS + 1)]
        self.setup_files(allow=many)
        argv = [a for m in many for a in ("--to", m)]
        self.assertEqual(self.main(*argv, "--subject", "x", "--body", "y")[0], 3)

    def test_rate_limit_per_24h(self):
        self.setup_files()
        with mock.patch.object(ra.approval, "quota_values", return_value=(3, 10)):
            for _ in range(3):
                self.assertEqual(self.main("--subject", "x", "--body", "y")[0], 0)
            code, _, err = self.main("--subject", "x", "--body", "y")
            self.assertEqual(code, 3)
            self.assertIn("rate limit", err)
            self.assertEqual(len(self.google.sent()), 3)
            # Sends older than a day drop out of the window.
            old = [t - 86401 for t in json.loads(pathlib.Path(ra.path("email-sent.json")).read_text())]
            ra.write_private(ra.path("email-sent.json"), json.dumps(old))
            self.assertEqual(self.main("--subject", "x", "--body", "y")[0], 0)

    def test_log_line(self):
        self.setup_files()
        self.main("--to", FRIEND, "--subject", "Report", "--body", "y")
        entry = json.loads(pathlib.Path(ra.path("email.log")).read_text().splitlines()[-1])
        self.assertEqual(entry["event"], "sent")
        self.assertEqual(entry["to"], [FRIEND])
        self.assertEqual(entry["subject"], "Report")
        self.assertTrue(entry["gmail_id"].startswith("msg"))
        self.assertEqual(stat.S_IMODE(os.stat(ra.path("email.log")).st_mode), 0o600)

    def test_token_revoked(self):
        self.setup_files()
        self.google.token_status, self.google.token_resp = 400, {"error": "invalid_grant",
                                                                  "error_description": "Token has been expired or revoked."}
        code, _, err = self.main("--subject", "x", "--body", "y")
        self.assertEqual(code, 1)
        self.assertIn("--setup", err)

    def test_send_error(self):
        self.setup_files()
        self.google.send_status = 403
        code, _, err = self.main("--subject", "x", "--body", "y")
        self.assertEqual(code, 1)
        self.assertIn("boom", err)

    def test_missing_config(self):
        ra.save_allowlist([OWNER])
        code, _, err = self.main("--subject", "x", "--body", "y")
        self.assertEqual(code, 1)
        self.assertIn("--setup", err)

    def test_refuses_files_others_can_write(self):
        self.setup_files()
        os.chmod(ra.path("email-allowlist"), 0o666)
        code, _, err = self.main("--subject", "x", "--body", "y")
        self.assertEqual(code, 1)
        self.assertIn("not writable by others", err)
        os.chmod(ra.path("email-allowlist"), 0o600)
        os.chmod(self.dir, 0o777)
        self.assertEqual(self.main("--subject", "x", "--body", "y")[0], 1)
        self.assertEqual(self.google.calls, [])

    def test_needs_root(self):
        with mock.patch.object(ra, "is_root", lambda: False):
            code, _, err = self.main("--subject", "x", "--body", "y")
        self.assertEqual(code, 1)
        self.assertIn("sudo ra-email", err)

    def test_usage_errors(self):
        self.assertEqual(self.main("--body", "y")[0], 2)  # no subject
        self.assertEqual(self.main("--bcc", OWNER, "--subject", "x", "--body", "y")[0], 2)  # still no Bcc
        self.assertEqual(self.main("--list-pending", "--cc", OWNER)[0], 2)  # --cc is only for sending
        self.assertEqual(self.main("--test", "--subject", "x")[0], 2)

    def test_test_mode(self):
        self.setup_files()
        self.assertEqual(self.main("--test")[0], 0)
        (msg, _), = self.google.sent()
        self.assertEqual(msg["To"], OWNER)


class AttachTest(Base):
    def setUp(self):
        super().setUp()
        self.setup_files()
        self.ident = ra.caller_identity()

    def log(self):
        return [json.loads(line) for line in pathlib.Path(ra.path("email.log")).read_text().splitlines()]

    def refused(self, *argv, text=""):
        code, _, err = self.main("--subject", "x", "--body", "y", *argv)
        self.assertEqual(code, 3, err)
        self.assertIn(text, err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.google.calls, [])
        return err

    def test_multipart_structure(self):
        pdf = self.file("report.pdf", b"%PDF-1.4 fake\x00\xff")
        txt = self.file("notes.txt", "naïve\n".encode())
        tgz = self.file("logs.tar.gz", b"\x1f\x8b fake")
        odd = self.file("blob.zzunknown", b"\x00\x01")
        code, _, err = self.main("--subject", "Report", "--attach", pdf, "--attach", txt, "--attach", tgz,
                                 "--attach", odd, stdin=b"See attached.\n")
        self.assertEqual(code, 0, err)
        (msg, _), = self.google.sent()
        self.assertEqual(msg.get_content_type(), "multipart/mixed")
        body, *atts = msg.iter_parts()
        self.assertEqual(body.get_content_type(), "text/plain")
        self.assertIsNone(body.get_content_disposition())
        self.assertEqual(body.get_content(), "See attached.\n")
        self.assertEqual([(a.get_filename(), a.get_content_type(), a.get_content_disposition()) for a in atts],
                         [("report.pdf", "application/pdf", "attachment"), ("notes.txt", "text/plain", "attachment"),
                          ("logs.tar.gz", "application/gzip", "attachment"),
                          ("blob.zzunknown", "application/octet-stream", "attachment")])
        self.assertEqual([a.get_payload(decode=True) for a in atts],
                         [b"%PDF-1.4 fake\x00\xff", "naïve\n".encode(), b"\x1f\x8b fake", b"\x00\x01"])
        self.assertEqual(msg["To"], OWNER)

    def test_html_body_stays_html(self):
        code, _, err = self.main("--subject", "x", "--body", "<b>hi</b>", "--html", "--attach", self.file("a.csv"))
        self.assertEqual(code, 0, err)
        (msg, _), = self.google.sent()
        body, att = msg.iter_parts()
        self.assertEqual((body.get_content_type(), att.get_filename()), ("text/html", "a.csv"))

    def test_without_attachments_still_single_part(self):
        self.assertEqual(self.main("--subject", "x", "--body", "y")[0], 0)
        (msg, _), = self.google.sent()
        self.assertEqual(msg.get_content_type(), "text/plain")

    def test_non_ascii_filename_rfc2231(self):
        p = self.file("résumé 中文.pdf")
        self.assertEqual(self.main("--subject", "x", "--body", "y", "--attach", p)[0], 0)
        (_, data, _), = [c for c in self.google.calls if c[0] == ra.SEND_URL]
        self.assertTrue(data.isascii())
        self.assertIn(b"filename*=utf-8''r%C3%A9sum%C3%A9%20%E4%B8%AD%E6%96%87.pdf", data)
        (msg, _), = self.google.sent()
        self.assertEqual(next(msg.iter_attachments()).get_filename(), "résumé 中文.pdf")
        self.assertEqual(self.log()[0]["attachments"][0]["name"], "résumé 中文.pdf")

    def test_control_characters_and_bad_names_refused(self):
        for name in ("a\nb.txt", "a\rContent-Type: x.txt", "esc\x1b.txt", "tab\t.txt", "ls\u2028.txt",
                     "c1\x9b.txt", "nel\x85.txt", "evil\u202efdp.txt", "iso\u2066x\u2069.txt"):
            self.refused("--attach", self.file(name), text="control")

    def test_encoded_word_names_refused(self):
        """The email library decodes =?...?= in filename="...": refused before it can rename the file."""
        for name in ("=?utf-8?q?setup=2Eexe?=", "=?utf-8?q?a=0D=0AContent-Type:_x.txt?=",
                     "report =?utf-8?q?x?= final.pdf"):
            self.refused("--attach", self.file(name), text="encoded word")
        self.assertFalse(os.path.exists(ra.path("email-sent.json")))

    def test_serialized_names_must_match(self):
        """Defence in depth: a name the library would rewrite is refused before the rate-limit slot."""
        sneaky = ra.Attachment("=?utf-8?q?setup=2Eexe?=", b"MZ")
        msg = ra.build_message([OWNER], "x", "y", attachments=[sneaky])
        with self.assertRaisesRegex(ra.Refused, "names changed"):
            ra.serialize(msg, [sneaky])
        ok = ra.Attachment("résumé.pdf", b"%PDF")
        self.assertTrue(ra.serialize(ra.build_message([OWNER], "x", "y", attachments=[ok]), [ok]))
        self.refused("--attach", os.fsdecode(os.path.join(os.fsencode(self.files), b"bad\xff.txt")),
                     text="not UTF-8")
        self.refused("--attach", "/", text="not a file name")
        self.refused("--attach", self.files + "/..", text="not a file name")

    def test_blocked_extensions(self):
        for name in ("setup.exe", "RUN.BAT", "x.Js", "trick.exe.", "trick.vbs ", "s.ps1", "a.jar", "app.apk",
                     "lib.dll", "short.lnk", "pkg.msi", "x.scr", "a.cmd", "a.com", "a.cpl", "a.msc", "a.wsf",
                     "a.wsh", "a.vbe", "a.jse", ".exe", ".BAT", "..js", ".exe. "):
            self.refused("--attach", self.file(name), text="blocked")
        for name in ("archive.zip", "backup.tar.gz", "photos.7z", "notes.md"):
            self.assertEqual(self.main("--subject", "x", "--body", "y", "--attach", self.file(name))[0], 0, name)

    def test_count_cap_before_reading(self):
        paths = [os.path.join(self.files, f"missing{i}.txt") for i in range(ra.MAX_ATTACHMENTS + 1)]
        self.refused(*[a for p in paths for a in ("--attach", p)], text=f"at most {ra.MAX_ATTACHMENTS}")
        ok = [self.file(f"f{i}.txt") for i in range(ra.MAX_ATTACHMENTS)]
        self.assertEqual(self.main("--subject", "x", "--body", "y", *[a for p in ok for a in ("--attach", p)])[0], 0)

    def test_total_size_cap(self):
        with mock.patch.object(ra, "MAX_ATTACH_TOTAL", 100):
            a, b = self.file("a.bin", b"a" * 60), self.file("b.bin", b"b" * 41)
            err = self.refused("--attach", a, "--attach", b, text="MB")
            self.assertIn("Gmail's limit", err)
            self.refused("--attach", self.file("big.bin", b"x" * 101), text="MB")
            self.assertFalse(os.path.exists(ra.path("email-sent.json")))  # no rate-limit slot used
            c = self.file("c.bin", b"c" * 40)
            self.assertEqual(self.main("--subject", "x", "--body", "y", "--attach", a, "--attach", c)[0], 0)

    @unittest.skipUnless(os.path.exists("/proc/self/status"), "needs Linux /proc")
    def test_size_counted_while_streaming(self):
        """A file whose stat size lies (/proc reports 0) is still cut off at the limit by the parent."""
        self.assertGreater(os.stat("/proc/self/status").st_size, -1)
        with self.assertRaisesRegex(ra.Refused, "MB"):
            ra.read_as_caller("/proc/self/status", self.ident, 10)
        with self.assertRaisesRegex(ra.Refused, "MB"):
            ra.read_as_caller("/proc/self/status", None, 10)

    def test_non_regular_files_refused(self):
        fifo = os.path.join(self.files, "pipe.txt")
        os.mkfifo(fifo)
        link = os.path.join(self.files, "dirlink.txt")
        os.symlink(self.files, link)
        for p in (self.files, fifo, "/dev/null", link):
            self.refused("--attach", p, text="not a regular file")
        self.refused("--attach", os.path.join(self.files, "missing.pdf"), text="No such file")

    def test_symlink_to_regular_file_uses_link_name(self):
        target = self.file("real.txt", b"hello")
        link = os.path.join(self.files, "link.txt")
        os.symlink(target, link)
        self.assertEqual(self.main("--subject", "x", "--body", "y", "--attach", link)[0], 0)
        (msg, _), = self.google.sent()
        att = next(msg.iter_attachments())
        self.assertEqual((att.get_filename(), att.get_payload(decode=True)), ("link.txt", b"hello"))

    def test_relative_path_from_callers_cwd(self):
        self.file("rel.txt", b"rel")
        cwd = os.getcwd()
        os.chdir(self.files)
        self.addCleanup(os.chdir, cwd)
        self.assertEqual(self.main("--subject", "x", "--body", "y", "--attach", "rel.txt")[0], 0)

    @unittest.skipIf(IS_ROOT, "root reads mode-000 files; see test_root_only_file_refused")
    def test_unreadable_file_refused(self):
        p = self.file("private.txt", b"secret", mode=0o000)
        err = self.refused("--attach", p, text="Permission denied")
        self.assertNotIn("secret", err)

    @unittest.skipIf(IS_ROOT, "as root the child really switches users")
    def test_child_refuses_when_it_cant_become_the_caller(self):
        uid, gid, groups = self.ident
        with self.assertRaisesRegex(ra.Refused, "couldn't switch"):
            ra.read_as_caller(self.file("a.txt"), (uid + 1, gid, groups), 100)

    @unittest.skipUnless(IS_ROOT, "needs root: proves the reader drops from root to the sudo caller. Run it "
                                  "only somewhere disposable (a root container), never as root from an "
                                  "agent-writable checkout or venv")
    def test_root_only_file_refused(self):
        root_only = self.file("root-only.txt", b"top secret", mode=0o600)  # owned by root
        with self.assertRaisesRegex(ra.Refused, "Permission denied"):
            ra.read_as_caller(root_only, (NOBODY, NOBODY, [NOBODY]), 100)
        self.refused("--attach", root_only, text="Permission denied")
        self.refused("--attach", ra.path("gmail.json"), text="Permission denied")  # the secrets dir (0700)
        # The same files are readable by root itself: the refusal is the privilege drop.
        self.assertEqual(ra.read_as_caller(root_only, None, 100), b"top secret")
        self.assertEqual(ra.read_as_caller(self.file("open.txt", b"ok"), (NOBODY, NOBODY, [NOBODY]), 100), b"ok")

    def test_caller_identity(self):
        self.assertIsNone(ra.caller_identity({}))  # root without sudo (the owner): read as root
        uid, gid = CALLER
        got = ra.caller_identity({"SUDO_UID": str(uid), "SUDO_GID": str(gid), "SUDO_USER": "agent"})
        self.assertEqual(got[:2], (uid, gid))
        self.assertIn(gid, got[2])
        for env in ({"SUDO_UID": "0", "SUDO_GID": "0"}, {"SUDO_UID": "x", "SUDO_GID": "1"},
                    {"SUDO_UID": "1000"}, {"SUDO_USER": "agent"}):
            with self.assertRaises(ra.Refused, msg=env):
                ra.caller_identity(env)

    def test_sudo_from_root_refused(self):
        with mock.patch.dict(os.environ, {"SUDO_UID": "0", "SUDO_GID": "0"}):
            self.refused("--attach", self.file("a.txt"), text="without sudo")

    def test_root_without_sudo_reads_in_process(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("SUDO_")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(ra.os, "fork", side_effect=AssertionError("forked")):
            self.assertEqual(self.main("--subject", "x", "--body", "y", "--attach", self.file("a.txt"))[0], 0)

    def test_upload_request_shape(self):
        self.assertEqual(self.main("--subject", "x", "--body", "y", "--attach", self.file("a.pdf"))[0], 0)
        url, data, headers = self.google.calls[-1]
        self.assertEqual(url, "https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/send?uploadType=media")
        self.assertEqual(headers["Content-Type"], "message/rfc822")
        self.assertEqual(headers["Authorization"], "Bearer ya29.fake")
        self.assertIsInstance(data, bytes)
        self.assertTrue(data.startswith(b"To: "), data[:40])  # raw RFC 2822, not JSON {raw}

    def test_gmail_size_rejection_surfaced(self):
        self.google.send_status, self.google.send_resp = 413, {"error": {"message": "Request Entity Too Large"}}
        code, _, err = self.main("--subject", "x", "--body", "y", "--attach", self.file("a.pdf"))
        self.assertEqual(code, 1)
        self.assertIn("Request Entity Too Large", err)
        self.assertIn("too large", err)
        self.assertEqual([e["event"] for e in self.log()], ["attempt", "failed"])

    def test_non_json_error_body_text_kept(self):
        def fake_urlopen(req, timeout):
            raise ra.urllib.error.HTTPError(req.full_url, 413, "x", {}, io.BytesIO(b"<html><b>Too big</b>\n</html>"))
        with mock.patch.object(ra.urllib.request, "urlopen", fake_urlopen):
            status, resp = REAL_HTTP_POST("https://example.invalid/", b"", {})
        self.assertEqual(status, 413)
        self.assertIn("Too big", ra.google_error(resp))

    def test_log_contents(self):
        a, b = self.file("a.pdf", b"alpha"), self.file("b.txt", b"")
        self.assertEqual(self.main("--subject", "Report", "--body", "y", "--attach", a, "--attach", b)[0], 0)
        attempt, sent = self.log()
        self.assertEqual(attempt["event"], "attempt")
        self.assertEqual(attempt["attachments"], [
            {"name": "a.pdf", "size": 5, "sha256": hashlib.sha256(b"alpha").hexdigest()},
            {"name": "b.txt", "size": 0, "sha256": hashlib.sha256(b"").hexdigest()}])
        self.assertNotIn("alpha", pathlib.Path(ra.path("email.log")).read_text())
        self.assertEqual(sent["event"], "sent")

    def test_attach_only_for_sending(self):
        self.assertEqual(self.main("--test", "--attach", self.file("a.txt"))[0], 2)


class BodyFileTest(Base):
    """--body-file: read like an attachment (as the sudo caller), checked like a stdin body."""

    def setUp(self):
        super().setUp()
        self.setup_files()

    def refused(self, *argv, text=""):
        code, _, err = self.main("--subject", "x", *argv)
        self.assertEqual(code, 3, err)
        self.assertIn(text, err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.google.calls, [])
        return err

    def test_body_from_file_ignores_stdin(self):
        p = self.file("body.md", "Report ✓\nline 2\n".encode())
        code, _, err = self.main("--subject", "Report", "--body-file", p, "--attach", self.file("a.pdf"),
                                 stdin=b"not this")
        self.assertEqual(code, 0, err)
        (msg, _), = self.google.sent()
        self.assertEqual(next(msg.iter_parts()).get_content(), "Report ✓\nline 2\n")

    def test_exclusive_with_body_and_not_for_modes(self):
        p = self.file("body.md", b"hi")
        self.assertEqual(self.main("--subject", "x", "--body", "y", "--body-file", p)[0], 2)
        self.assertEqual(self.main("--list-recipients", "--body-file", p)[0], 2)
        self.assertEqual(self.google.calls, [])

    def test_same_checks_as_a_stdin_body(self):
        self.refused("--body-file", self.file("big.txt", b"a" * (ra.MAX_BODY + 1)), text="larger than 200 KB")
        self.refused("--body-file", self.file("bin.txt", b"\xff\xfe"), text="not UTF-8")
        self.refused("--body-file", self.file("empty.txt", b"  \n"), text="empty")
        self.assertEqual(self.main("--subject", "x", "--body-file", self.file("max.txt", b"a" * ra.MAX_BODY))[0], 0)

    @unittest.skipUnless(os.path.exists("/proc/self/status"), "needs Linux /proc")
    def test_size_counted_while_streaming(self):
        with mock.patch.object(ra, "MAX_BODY", 10):
            self.refused("--body-file", "/proc/self/status", text="body file")

    def test_non_regular_and_missing_files_refused(self):
        fifo = os.path.join(self.files, "pipe.txt")
        os.mkfifo(fifo)
        for p in (self.files, fifo, "/dev/null"):
            self.refused("--body-file", p, text="body file")
        self.refused("--body-file", os.path.join(self.files, "missing.txt"), text="No such file")

    @unittest.skipIf(IS_ROOT, "root reads mode-000 files; see test_root_only_file_refused")
    def test_unreadable_file_refused(self):
        p = self.file("private.txt", b"secret", mode=0o000)
        err = self.refused("--body-file", p, text="Permission denied")
        self.assertNotIn("secret", err)

    def test_read_as_the_sudo_caller(self):
        """Through sudo the file is read in a child dropped to SUDO_UID, like attachments."""
        p = self.file("body.txt", b"hi")
        with mock.patch.object(ra, "read_as_caller", wraps=ra.read_as_caller) as rac:
            self.assertEqual(self.main("--subject", "x", "--body-file", p)[0], 0)
        (args, _), = rac.call_args_list
        self.assertEqual((args[0], args[1][:2], args[2]), (p, CALLER, ra.MAX_BODY))
        self.google.calls.clear()
        with mock.patch.dict(os.environ, {"SUDO_UID": "0", "SUDO_GID": "0"}):
            self.refused("--body-file", p, text="without sudo")

    @unittest.skipUnless(IS_ROOT, "needs root: proves the reader drops from root to the sudo caller. Run it "
                                  "only somewhere disposable (a root container)")
    def test_root_only_file_refused(self):
        root_only = self.file("root-only.txt", b"top secret", mode=0o600)  # owned by root
        self.refused("--body-file", root_only, text="Permission denied")
        self.refused("--body-file", ra.path("gmail.json"), text="Permission denied")  # the secrets dir (0700)

    def test_root_without_sudo_reads_in_process(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("SUDO_")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(ra.os, "fork", side_effect=AssertionError("forked")):
            self.assertEqual(self.main("--subject", "x", "--body-file", self.file("b.txt", b"hi"))[0], 0)


class AllowlistTest(Base):
    def test_agent_cannot_edit(self):
        self.setup_files()
        for argv in (["--add-recipient", "x@example.com"], ["--remove-recipient", FRIEND], ["--setup"]):
            code, _, err = self.main(*argv)
            self.assertEqual(code, 3, argv)
            self.assertIn("only for the owner", err)
        self.assertEqual(ra.load_allowlist(), [OWNER, FRIEND])

    def test_owner_edits_and_agent_lists(self):
        with mock.patch.dict(os.environ, {"SUDO_USER": "ssm-user"}):
            self.assertEqual(self.main("--add-recipient", "First@Example.com")[0], 0)
            self.assertEqual(self.main("--add-recipient", FRIEND)[0], 0)
            self.assertEqual(self.main("--add-recipient", "bad\naddr@example.com")[0], 3)
            self.assertEqual(self.main("--remove-recipient", FRIEND)[0], 0)
        self.assertEqual(ra.load_allowlist(), ["first@example.com"])
        self.assertEqual(stat.S_IMODE(os.stat(ra.path("email-allowlist")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        code, out, _ = self.main("--list-recipients")
        self.assertEqual((code, out.strip()), (0, "first@example.com"))

    def test_comments_and_blank_lines(self):
        ra.write_private(ra.path("email-allowlist"), "# owner\nOwner@Example.com  # me\n\nfriend@example.org\n")
        self.assertEqual(ra.load_allowlist(), [OWNER, FRIEND])


class SetupTest(Base):
    def run_setup(self, answers, token_resp=None, mangle=lambda url: url):
        self.google.token_resp = token_resp or {"access_token": "a", "refresh_token": "1//new", "scope": ra.SCOPE}
        printed = []
        answers = list(answers)

        def ask(prompt):
            a = answers.pop(0)
            if a == "REDIRECT":
                url = next(p for p in printed if p.startswith(ra.google.AUTH_URL))
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                self.consent = q
                a = mangle(f"{ra.google.redirect_uri()}/?state={q['state'][0]}&code=4/abc&scope="
                           + urllib.parse.quote(ra.SCOPE))
            return a

        with mock.patch.dict(os.environ, {"SUDO_USER": "ssm-user"}), redirect_stdout(io.StringIO()):
            ra.cmd_setup(ask=ask, ask_secret=lambda p: "csecret", say=lambda s: printed.append(s))

    def test_setup_writes_private_files(self):
        self.run_setup(["cid", "REDIRECT", "Owner@Example.com", "Bot.Agent@Gmail.com"])
        self.assertEqual(ra.load_settings()["bot_address"], "bot.agent@gmail.com")
        q = self.consent
        self.assertEqual(q["scope"], [ra.SCOPE])
        self.assertEqual(q["access_type"], ["offline"])
        self.assertEqual(q["prompt"], ["consent"])
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertTrue(q["redirect_uri"][0].startswith("http://127.0.0.1:"))
        form = urllib.parse.parse_qs(self.google.calls[0][1].decode())
        self.assertEqual(form["grant_type"], ["authorization_code"])
        self.assertEqual(form["code"], ["4/abc"])
        verifier = form["code_verifier"][0]
        self.assertEqual(base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
                         q["code_challenge"][0])
        cfg = json.loads(pathlib.Path(ra.path("gmail.json")).read_text())
        self.assertEqual((cfg["client_id"], cfg["client_secret"], cfg["refresh_token"]), ("cid", "csecret", "1//new"))
        self.assertEqual(stat.S_IMODE(os.stat(ra.path("gmail.json")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        self.assertEqual(ra.load_allowlist(), [OWNER])

    def test_state_mismatch(self):
        with self.assertRaises(ra.Failed):
            self.run_setup(["cid", "REDIRECT"], mangle=lambda u: u.replace("state=", "state=x"))
        self.assertFalse(os.path.exists(ra.path("gmail.json")))

    def test_broader_scope_refused(self):
        with self.assertRaises(ra.Failed):
            self.run_setup(["cid", "REDIRECT"], token_resp={"refresh_token": "r",
                                                            "scope": ra.SCOPE + " https://mail.google.com/"})
        self.assertFalse(os.path.exists(ra.path("gmail.json")))


class ScriptTest(unittest.TestCase):
    """The real executable: help works and it refuses without root."""

    def run_it(self, *args):
        return subprocess.run(tool_argv(SCRIPT, *args), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)

    def test_help(self):
        r = self.run_it("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("--subject", r.stdout)

    @unittest.skipIf(os.geteuid() == 0, "needs a non-root user")
    def test_needs_root(self):
        r = self.run_it("--subject", "x", "--body", "y")
        self.assertEqual(r.returncode, 1)
        self.assertIn("sudo ra-email", r.stderr)


if __name__ == "__main__":
    unittest.main()
