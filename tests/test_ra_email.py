"""Offline tests for host/bin/ra-email (send-only Gmail for allowlisted recipients).

The script is loaded as a module; SECRETS_DIR points at a temp dir, is_root() is faked and
http_post is replaced, so nothing needs root or the network.
"""

import base64
import email
import email.policy
import importlib.machinery
import importlib.util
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

from support import ROOT

SCRIPT = ROOT / "host/bin/ra-email"


def load():
    loader = importlib.machinery.SourceFileLoader("ra_email", str(SCRIPT))
    spec = importlib.util.spec_from_loader("ra_email", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


ra = load()

OWNER = "owner@example.com"
FRIEND = "friend@example.org"


class FakeGoogle:
    """Stands in for http_post: token endpoint + Gmail send."""

    def __init__(self, token_status=200, token_resp=None, send_status=200):
        self.calls = []
        self.token_status = token_status
        self.token_resp = token_resp or {"access_token": "ya29.fake", "expires_in": 3599}
        self.send_status = send_status

    def __call__(self, url, data, headers):
        self.calls.append((url, data, headers))
        if url == ra.TOKEN_URL:
            return self.token_status, self.token_resp
        if url == ra.SEND_URL:
            if self.send_status != 200:
                return self.send_status, {"error": {"message": "boom"}}
            return 200, {"id": f"msg{len(self.calls)}", "threadId": "t"}
        raise AssertionError(url)

    def sent(self):
        """Parsed messages POSTed to Gmail."""
        out = []
        for url, data, headers in self.calls:
            if url == ra.SEND_URL:
                raw = json.loads(data)["raw"]
                out.append((email.message_from_bytes(base64.urlsafe_b64decode(raw), policy=email.policy.default),
                            headers))
        return out


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, "secrets")
        self.google = FakeGoogle()
        for target, value in (("SECRETS_DIR", self.dir), ("is_root", lambda: True), ("http_post", self.google),
                              ("journal", lambda text: None)):
            p = mock.patch.object(ra, target, value)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"SUDO_USER": "agent"})
        env.start()
        self.addCleanup(env.stop)

    def setup_files(self, allow=(OWNER, FRIEND)):
        ra.write_private(ra.path("gmail.json"), json.dumps(
            {"client_id": "cid", "client_secret": "csecret", "refresh_token": "1//refresh"}))
        ra.save_allowlist(list(allow))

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
        self.setup_files()
        code, _, err = self.main("--to", FRIEND, "--to", "attacker@evil.test", "--subject", "x", "--body", "y")
        self.assertEqual(code, 3)
        self.assertIn("attacker@evil.test", err)
        self.assertEqual(self.google.calls, [])
        self.assertFalse(os.path.exists(ra.path("email-sent.json")))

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

    def test_too_many_recipients(self):
        many = [f"p{i}@example.com" for i in range(ra.MAX_RECIPIENTS + 1)]
        self.setup_files(allow=many)
        argv = [a for m in many for a in ("--to", m)]
        self.assertEqual(self.main(*argv, "--subject", "x", "--body", "y")[0], 3)

    def test_rate_limit_per_24h(self):
        self.setup_files()
        with mock.patch.object(ra, "MAX_PER_DAY", 3):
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
        self.assertEqual(self.main("--cc", OWNER, "--subject", "x", "--body", "y")[0], 2)
        self.assertEqual(self.main("--test", "--subject", "x")[0], 2)

    def test_test_mode(self):
        self.setup_files()
        self.assertEqual(self.main("--test")[0], 0)
        (msg, _), = self.google.sent()
        self.assertEqual(msg["To"], OWNER)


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
                url = next(p for p in printed if p.startswith(ra.AUTH_URL))
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                self.consent = q
                a = mangle(f"{ra.redirect_uri()}/?state={q['state'][0]}&code=4/abc&scope="
                           + urllib.parse.quote(ra.SCOPE))
            return a

        with mock.patch.dict(os.environ, {"SUDO_USER": "ssm-user"}), redirect_stdout(io.StringIO()):
            ra.cmd_setup(ask=ask, ask_secret=lambda p: "csecret", say=lambda s: printed.append(s))

    def test_setup_writes_private_files(self):
        self.run_setup(["cid", "REDIRECT", "Owner@Example.com"])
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
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True,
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
