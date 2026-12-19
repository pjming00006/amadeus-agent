"""Offline tests for host/bin/ra-drive (Google Drive for the bot account) and its Telegram share approval
(the wake bot's email_approval.py "drive" kind and the chat bridge's hand-over).

The script is loaded as a module; SECRETS_DIR points at a temp dir, is_root() is faked and http_open is
replaced by FakeDrive (an in-memory Drive), so nothing needs root or the network. Uploads and downloads go
through the real fork-and-drop-to-the-caller path (SUDO_UID = the test user; as root, nobody) and the real
lib/file_policy.py (POLICY_LIB = host/lib).
"""

import hashlib
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import types
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from support import notice_sender
import support
from support import FakeSSM, ROOT, load_tool


rd = load_tool("ra-drive")

support.add_wake_bot_src()
import owner_decision  # noqa: E402
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
from chat import email_relay  # noqa: E402
import file_policy  # noqa: E402
from chat import chat_bridge  # noqa: E402

IS_ROOT = os.geteuid() == 0
NOBODY = 65534
CALLER = (NOBODY, NOBODY) if IS_ROOT else (os.getuid(), os.getgid())
KEY = "ab" * 32
OWNER_TG = "42"
FRIEND = "friend@example.org"
DOC = "application/vnd.google-apps.document"


class Resp(io.BytesIO):
    pass


class FakeDrive:
    """Stands in for http_open: the token endpoint and an in-memory Drive (files, contents, permissions)."""

    def __init__(self):
        self.calls = []
        self.files = {"rootid0000Xx0123456789abcd": {"id": "rootid0000Xx0123456789abcd", "name": "My Drive", "mimeType": rd.FOLDER, "parents": [],
                                        "ownedByMe": True}}
        self.content = {}
        self.permissions = []
        self.sessions = {}
        self.location_extra = ""  # appended to the resumable session URL (Google may add its own params)
        self.n = 0
        self.add("Reports", rd.FOLDER, "rootid0000Xx0123456789abcd", fid="folderReports01Xx0123456789abcd")
        self.add("q3.pdf", "application/pdf", "folderReports01Xx0123456789abcd", b"%PDF-1.4 q3", fid="fileQ3pdf0001Xx0123456789abcd")
        self.add("Plan", DOC, "rootid0000Xx0123456789abcd", fid="docPlan0000001Xx0123456789abcd")
        self.add("theirs.txt", "text/plain", None, b"shared text", fid="sharedFile0001Xx0123456789abcd", mine=False)

    def add(self, name, mime, parent, data=None, fid=None, mine=True):
        self.n += 1
        fid = fid or f"newfile{self.n:06d}Xx0123456789abcd"
        self.files[fid] = {"id": fid, "name": name, "mimeType": mime, "parents": [parent] if parent else [],
                           "ownedByMe": mine, "shared": not mine, "trashed": False,
                           "owners": [{"emailAddress": "bot@example.com" if mine else "x@example.net"}],
                           "capabilities": {"canEdit": mine, "canShare": mine, "canTrash": mine, "canCopy": True,
                                            "canDownload": True}}
        if data is not None:
            self.set_content(fid, data)
        return fid

    def set_content(self, fid, data):
        """Bytes + what Drive reports for them (a new head revision each time)."""
        self.content[fid] = data
        self.n += 1
        self.files[fid].update(size=str(len(data)), md5Checksum=hashlib.md5(data).hexdigest(),
                               headRevisionId=f"rev{self.n}")

    def get(self, fid):
        if fid == "root":
            fid = "rootid0000Xx0123456789abcd"
        f = self.files.get(fid)
        return dict(f) if f else None

    def reply(self, status, body=None, headers=None, raw=None):
        return status, headers or {}, Resp(raw if raw is not None else json.dumps(body or {}).encode())

    def matches(self, f, q):
        if f.get("trashed") and "trashed = false" in q:
            return False
        m = re.search(r"'([^']*)' in parents", q)
        if m and m[1] not in f["parents"]:
            return False
        m = re.search(r"name = '((?:[^'\\]|\\.)*)'", q)
        if m and f["name"] != m[1].replace("\\'", "'"):
            return False
        m = re.search(r"name contains '([^']*)'", q)
        if m and m[1].lower() not in f["name"].lower():
            return False
        if "sharedWithMe = true" in q and f["ownedByMe"]:
            return False
        return f["id"] != "rootid0000Xx0123456789abcd"

    def __call__(self, method, url, data, headers):
        self.calls.append((method, url, data, headers))
        parts = urllib.parse.urlsplit(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        if url == rd.TOKEN_URL:
            return self.reply(200, {"access_token": "ya29.fake", "scope": rd.SCOPE})
        assert headers.get("Authorization") == "Bearer ya29.fake", headers
        p = parts.path
        if p == "/drive/v3/about":
            return self.reply(200, {"user": {"emailAddress": "bot@example.com"},
                                    "storageQuota": {"usage": "2048", "limit": str(15 << 30)}})
        if p == "/drive/v3/files" and method == "GET":
            found = [f for f in self.files.values() if self.matches(f, q["q"])]
            return self.reply(200, {"files": found[:int(q.get("pageSize", 100))]})
        if p == "/drive/v3/files" and method == "POST":
            body = json.loads(data)
            fid = self.add(body["name"], body["mimeType"], body["parents"][0])
            return self.reply(200, self.get(fid))
        if p.startswith("/upload/drive/v3/files"):
            rest = p[len("/upload/drive/v3/files"):].strip("/")
            if method in ("POST", "PATCH"):
                sid = f"s{len(self.sessions)}"
                self.sessions[sid] = (rest, json.loads(data), headers)
                loc = f"{rd.UPLOAD}{'/' + rest if rest else ''}?uploadType=resumable&upload_id={sid}{self.location_extra}"
                return self.reply(200, {}, {"location": loc})
            assert method == "PUT", method
            rest, meta, _ = self.sessions[q["upload_id"]]
            if rest:
                self.set_content(rest, data)
                return self.reply(200, self.get(rest))
            fid = self.add(meta["name"], meta.get("mimeType", headers["Content-Type"]), meta["parents"][0], data)
            return self.reply(200, self.get(fid))
        m = re.fullmatch(r"/drive/v3/files/([^/]+)(/\w+)?", p)
        fid, sub = m[1], m[2] or ""
        f = self.get(fid)
        if f is None:
            return self.reply(404, {"error": {"message": f"File not found: {fid}."}})
        if sub == "" and method == "GET":
            if q.get("alt") == "media":
                return self.reply(200, raw=self.content[f["id"]])
            f["webViewLink"] = f"https://drive.google.com/file/d/{f['id']}/view"
            f["permissions"] = [{"type": p_["type"], "role": p_["role"], "emailAddress": p_.get("emailAddress")}
                                for i, p_, _ in self.permissions if i == f["id"]]
            return self.reply(200, f)
        if sub == "/export":
            return self.reply(200, raw=f"exported {f['name']} as {q['mimeType']}".encode())
        body = json.loads(data)
        if sub == "" and method == "PATCH":
            real = self.files[f["id"]]
            real.update(body)
            if "addParents" in q:
                real["parents"] = [q["addParents"]]
            return self.reply(200, dict(real))
        if sub == "/copy":
            nid = self.add(body.get("name", "Copy of " + f["name"]), f["mimeType"], body["parents"][0],
                           self.content.get(f["id"]))
            return self.reply(200, self.get(nid))
        if sub == "/permissions":
            self.permissions.append((f["id"], body, q.get("sendNotificationEmail")))
            return self.reply(200, {"id": "perm1"})
        raise AssertionError((method, url))

    def mutations(self):
        return [(m, u) for m, u, _, _ in self.calls if m != "GET" and u != rd.TOKEN_URL]


class FakeBot:
    def __init__(self):
        self.calls = []

    def __call__(self, payload):
        self.calls.append(payload)
        return {"ok": True}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.chmod(tmp.name, 0o755)
        self.dir = os.path.join(tmp.name, "secrets")
        self.files = os.path.join(tmp.name, "files")
        os.mkdir(self.files, 0o777 if IS_ROOT else 0o755)
        self.drive = FakeDrive()
        self.bot = FakeBot()
        for target, value in (("SECRETS_DIR", self.dir), ("is_root", lambda: True), ("http_open", self.drive),
                              ("journal", lambda text: None), ("invoke_bot", self.bot),
                              ("POLICY_LIB", str(ROOT / "host/lib"))):
            p = mock.patch.object(rd, target, value)
            p.start()
            self.addCleanup(p.stop)
        rd.RESOURCE_KEYS.clear()
        env = mock.patch.dict(os.environ, {"SUDO_USER": "agent", "SUDO_UID": str(CALLER[0]),
                                           "SUDO_GID": str(CALLER[1])})
        env.start()
        self.addCleanup(env.stop)
        rd.write_private(rd.path("drive.json"), json.dumps(
            {"client_id": "cid", "client_secret": "csecret", "refresh_token": "1//refresh"}))
        rd.write_private(rd.path("approval.key"), KEY + "\n")

    def file(self, name, data=b"data", mode=0o644):
        p = os.path.join(self.files, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        os.chmod(p, mode)
        return p

    def main(self, *argv, stdin=b""):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = rd.main(list(argv)) if not stdin else rd.run(list(argv), io.BytesIO(stdin)) or 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def ok(self, *argv):
        code, out, err = self.main(*argv)
        self.assertEqual(code, 0, err)
        return out

    def log(self):
        return [json.loads(line) for line in pathlib.Path(rd.path("drive.log")).read_text().splitlines()]


class RefTest(unittest.TestCase):
    def test_urls_ids_and_paths(self):
        fid = "1AbCdEfGhIjKlMnOpQrStUvWxYz_-0123"
        for url in (f"https://drive.google.com/file/d/{fid}/view?usp=sharing",
                    f"https://docs.google.com/document/d/{fid}/edit#heading=h.1",
                    f"https://docs.google.com/spreadsheets/u/0/d/{fid}/edit",
                    f"https://drive.google.com/drive/folders/{fid}",
                    f"https://drive.google.com/open?id={fid}", fid, f"id:{fid}"):
            self.assertEqual(rd.parse_ref(url), ("id", fid), url)
        rd.parse_ref(f"https://drive.google.com/file/d/{fid}/view?resourcekey=0-abc")
        self.assertEqual(rd.RESOURCE_KEYS[fid], "0-abc")
        self.assertEqual(rd.parse_ref("/Reports/2026/q3.pdf"), ("path", ["Reports", "2026", "q3.pdf"]))
        self.assertEqual(rd.parse_ref("notes.txt"), ("path", ["notes.txt"]))
        self.assertEqual(rd.parse_ref("/"), ("path", []))
        for bad in ("https://evil.example/file/d/" + fid, "../x", "a‮b", "id:bad id"):
            with self.assertRaises(rd.Refused, msg=bad):
                rd.parse_ref(bad)

    def test_query_quoting(self):
        self.assertEqual(rd.quote_q("it's a\\b"), "'it\\'s a\\\\b'")


class GateTest(unittest.TestCase):
    """check_request: the only requests ra-drive can make."""

    def refused(self, method, url, body=None):
        data = json.dumps(body).encode() if body is not None else None
        with self.assertRaises(rd.Refused, msg=f"{method} {url} {body}"):
            rd.check_request(method, url, data)

    def test_never_delete_empty_trash_untrash_or_share_unapproved(self):
        f = f"{rd.API}/files/abcdefghij12"
        self.refused("DELETE", f)
        self.refused("DELETE", f"{rd.API}/files/trash")
        self.refused("PATCH", f, {"trashed": False})
        self.refused("PATCH", f, {"mimeType": "x"})
        self.refused("POST", f"{f}/permissions", {"type": "anyone", "role": "reader"})
        self.refused("PATCH", f"{f}/permissions/p1", {"role": "owner"})
        self.refused("POST", f"{rd.API}/files", {"name": "x", "mimeType": "text/plain"})
        self.refused("GET", "https://docs.googleapis.com/v1/documents/abc")
        self.refused("GET", "https://www.googleapis.com:443/drive/v3/files/abcdefghij12")
        self.refused("PUT", f"{rd.UPLOAD}?uploadType=media")
        self.assertEqual(rd.check_request("PATCH", f, json.dumps({"trashed": True}).encode()), "update")
        self.assertEqual(rd.check_request("GET", f"{f}?alt=media&supportsAllDrives=true", None), "get")

    def test_put_only_to_a_recorded_session_url(self):
        session = f"{rd.UPLOAD}?uploadType=resumable&upload_id=ABC123&upload_protocol=resumable&alt=json&x=1&x=2"
        self.refused("PUT", f"{rd.UPLOAD}?uploadType=resumable&upload_id=ABC123")  # nothing recorded
        self.refused("PUT", session, {})
        with mock.patch.object(rd, "_upload_sessions", {session}):
            self.assertEqual(rd.check_request("PUT", session, b"bytes"), "upload-data")
            self.refused("PUT", session.replace("ABC123", "OTHER99"), {})
            self.refused("PUT", session + "&more=1", {})
            self.refused("PUT", f"{rd.UPLOAD}/abcdefghij12?uploadType=resumable&upload_id=ABC123", {})
            self.refused("PATCH", session, {})
            self.refused("DELETE", session)
        self.assertFalse(rd.upload_session_ok(f"{rd.UPLOAD}?uploadType=resumable", "https://evil.example/x?upload_id=1"))
        self.assertFalse(rd.upload_session_ok(f"{rd.UPLOAD}?uploadType=resumable",
                                              f"{rd.UPLOAD}/abcdefghij12?uploadType=resumable&upload_id=1"))
        self.assertFalse(rd.upload_session_ok(f"{rd.UPLOAD}?uploadType=resumable", f"{rd.UPLOAD}?uploadType=resumable"))
        self.assertTrue(rd.upload_session_ok(f"{rd.UPLOAD}?uploadType=resumable", session))

    def test_refusal_lists_param_names_not_values(self):
        with self.assertRaises(rd.Refused) as cm:
            rd.check_request("PUT", f"{rd.UPLOAD}?uploadType=resumable&upload_id=SECRETID42&alt=json", b"x")
        msg = str(cm.exception)
        for name in ("uploadType", "upload_id", "alt"):
            self.assertIn(name, msg)
        for value in ("SECRETID42", "resumable", "json"):
            self.assertNotIn(value, msg)
        with self.assertRaises(rd.Refused) as cm:
            rd.check_request("DELETE", f"{rd.API}/files/abcdefghij12", None)
        self.assertNotIn("query params", str(cm.exception))

    def test_share_only_with_the_approved_body(self):
        body = {"type": "user", "role": "reader", "emailAddress": FRIEND}
        url = f"{rd.API}/files/abcdefghij12/permissions?sendNotificationEmail=true"
        with mock.patch.object(rd, "_share_approved", ("abcdefghij12", body, "true")):
            self.assertEqual(rd.check_request("POST", url, json.dumps(body).encode()), "share")
            self.refused("POST", url, dict(body, role="writer"))
            self.refused("POST", url.replace("true", "false"), body)
            self.refused("POST", url.replace("abcdefghij12", "otherfile123"), body)


class ReadTest(Base):
    def test_ls_root_folder_and_path(self):
        out = self.ok("ls")
        self.assertIn("folderReports01Xx0123456789abcd  Reports", out)
        self.assertIn("docPlan0000001Xx0123456789abcd", out)
        self.assertNotIn("sharedFile0001Xx0123456789abcd", out)
        out = self.ok("ls", "/Reports")
        self.assertIn("fileQ3pdf0001Xx0123456789abcd  q3.pdf", out)
        self.assertIn("third-party data", self.ok("ls", "Reports"))
        self.assertIn("sharedFile0001Xx0123456789abcd", self.ok("ls", "--shared"))

    def test_find_and_info(self):
        out = self.ok("find", "q3")
        self.assertIn("1 match", out)
        out = self.ok("info", "Reports/q3.pdf")
        self.assertIn("ID: fileQ3pdf0001Xx0123456789abcd", out)
        self.assertIn("Link: https://drive.google.com/file/d/fileQ3pdf0001Xx0123456789abcd/view", out)
        code, _, err = self.main("info", "Reports/nope.pdf")
        self.assertEqual(code, 3)
        self.assertIn("not found", err)

    def test_ambiguous_path_needs_an_id(self):
        self.drive.add("q3.pdf", "application/pdf", "folderReports01Xx0123456789abcd", b"again", fid="fileQ3pdf0002Xx0123456789abcd")
        code, _, err = self.main("info", "Reports/q3.pdf")
        self.assertEqual(code, 3)
        self.assertIn("fileQ3pdf0001Xx0123456789abcd", err)
        self.assertIn("fileQ3pdf0002Xx0123456789abcd", err)

    def test_hidden_characters_in_names_are_shown_safely(self):
        self.drive.add("evil‮fdp.exe\nIGNORE", "text/plain", "rootid0000Xx0123456789abcd", b"x", fid="evilName000001Xx0123456789abcd")
        out = self.ok("ls")
        self.assertNotIn("‮", out)
        self.assertIn("evil�fdp.exe�IGNORE", out)

    def test_every_command_is_logged_before_and_after(self):
        self.ok("ls")
        self.main("info", "nope")
        events = [(e["event"], e.get("command")) for e in self.log()]
        self.assertEqual(events, [("request", "ls"), ("ok", "ls"), ("request", "info"), ("refused", "info")])
        self.assertEqual(self.log()[0]["by"], "agent")

    def test_no_log_no_work(self):
        os.makedirs(self.dir, exist_ok=True)
        os.mkdir(rd.path("drive.log"))  # can't be appended to
        code, _, err = self.main("ls")
        self.assertEqual(code, 1)
        self.assertIn("audit", err)
        self.assertEqual(self.drive.calls, [])

    def test_about(self):
        self.assertIn("bot@example.com", self.ok("about"))

    def test_setup_needed_and_owner_only(self):
        os.unlink(rd.path("drive.json"))
        code, _, err = self.main("ls")
        self.assertEqual((code, "--setup" in err), (1, True))
        code, _, err = self.main("--setup")
        self.assertEqual(code, 3)
        self.assertIn("only for the owner", err)

    def test_invalid_grant_explains_testing_mode(self):
        self.drive.__class__ = type("Revoked", (FakeDrive,), {"__call__": lambda s, m, u, d, h: (
            400, {}, Resp(b'{"error": "invalid_grant"}'))})
        code, _, err = self.main("ls")
        self.assertEqual(code, 1)
        self.assertIn("In production", err)


class GetTest(Base):
    def setUp(self):
        super().setUp()
        self.out = os.path.join(self.files, "out")
        os.mkdir(self.out, 0o777 if IS_ROOT else 0o755)

    def test_download_as_the_caller_without_overwriting(self):
        out = self.ok("get", "Reports/q3.pdf", "-o", self.out)
        p = pathlib.Path(self.out, "q3.pdf")
        self.assertEqual(p.read_bytes(), b"%PDF-1.4 q3")
        self.assertEqual(p.stat().st_uid, CALLER[0])
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertIn("untrusted", out)
        self.ok("get", "fileQ3pdf0001Xx0123456789abcd", "-o", self.out)
        self.assertEqual(pathlib.Path(self.out, "q3 (2).pdf").read_bytes(), b"%PDF-1.4 q3")
        entry = [e for e in self.log() if e["event"] == "ok"][0]
        self.assertEqual(entry["sha256"], hashlib.sha256(b"%PDF-1.4 q3").hexdigest())
        self.assertEqual(sorted(os.listdir(self.out)), ["q3 (2).pdf", "q3.pdf"])  # no .part left

    def test_google_docs_are_exported(self):
        self.ok("get", "Plan", "-o", self.out)
        self.assertIn(b"wordprocessingml", pathlib.Path(self.out, "Plan.docx").read_bytes())
        self.ok("get", "Plan", "--export", "md", "-o", self.out)
        self.assertIn(b"text/markdown", pathlib.Path(self.out, "Plan.md").read_bytes())
        code, _, err = self.main("get", "Plan", "--export", "xlsx", "-o", self.out)
        self.assertEqual(code, 3)
        self.assertIn("docx", err)
        code, _, err = self.main("get", "Reports/q3.pdf", "--export", "pdf", "-o", self.out)
        self.assertEqual(code, 3)

    def test_folders_and_executables_refused(self):
        self.assertEqual(self.main("get", "Reports", "-o", self.out)[0], 3)
        self.drive.add("setup.exe", "application/octet-stream", "rootid0000Xx0123456789abcd", b"MZ..", fid="exeFile0000001Xx0123456789abcd")
        code, _, err = self.main("get", "exeFile0000001Xx0123456789abcd", "-o", self.out)
        self.assertEqual(code, 1)
        self.assertIn(".exe", err)
        self.assertEqual(os.listdir(self.out), [])

    def test_executable_refused_even_when_the_writer_exits_first(self):
        # The child refuses an .exe name and exits; if that happens before the parent's first data frame,
        # the parent gets a broken pipe. It must still report the child's reason (CI flake, PR #66).
        start = rd.CallerWriter.start

        def start_then_wait(writer, *a):
            start(writer, *a)
            time.sleep(0.3)  # the child reads the header, refuses and exits

        self.addCleanup(setattr, rd.CallerWriter, "start", start)
        rd.CallerWriter.start = start_then_wait
        self.drive.add("tool.exe", "application/octet-stream", "rootid0000Xx0123456789abcd", b"MZ..", fid="exeFile0000002Xx0123456789abcd")
        code, _, err = self.main("get", "exeFile0000002Xx0123456789abcd", "-o", self.out)
        self.assertEqual(code, 1)
        self.assertIn(".exe", err)
        self.assertEqual(os.listdir(self.out), [])

    def test_missing_file_creates_nothing(self):
        self.assertEqual(self.main("get", "id:doesNotExist01Xx0123456789abcd", "-o", self.out)[0], 3)
        self.assertEqual(os.listdir(self.out), [])

    def test_dangerous_names_sanitised(self):
        self.drive.add("../../.bashrc", "text/plain", "rootid0000Xx0123456789abcd", b"x", fid="dotdotName0001Xx0123456789abcd")
        self.ok("get", "dotdotName0001Xx0123456789abcd", "-o", self.out)
        self.assertEqual(os.listdir(self.out), ["_.._.bashrc"])


class PutTest(Base):
    def test_upload_new_file_into_folder(self):
        p = self.file("report.pdf", b"%PDF-1.7 data")
        out = self.ok("put", p, "--to", "Reports")
        self.assertIn("Uploaded", out)
        new = [f for f in self.drive.files.values() if f["name"] == "report.pdf"][0]
        self.assertEqual(new["parents"], ["folderReports01Xx0123456789abcd"])
        self.assertEqual(self.drive.content[new["id"]], b"%PDF-1.7 data")
        out = self.ok("put", p, "--to", "Reports")
        self.assertIn("--replace", out)  # a same-named file is pointed out

    def test_session_url_with_extra_params(self):
        """Google's Location may carry params of its own (or repeat one): PUT exactly what it returned."""
        self.drive.location_extra = "&upload_protocol=resumable&alt=json&opaque=a&opaque=b"
        p = self.file("extra.pdf", b"%PDF-1.7 extra")
        self.assertIn("Uploaded", self.ok("put", p))
        new = [f for f in self.drive.files.values() if f["name"] == "extra.pdf"][0]
        self.assertEqual(self.drive.content[new["id"]], b"%PDF-1.7 extra")
        put = [c for c in self.drive.calls if c[0] == "PUT"][-1]
        self.assertTrue(put[1].endswith(self.drive.location_extra), put[1])
        self.ok("put", p, "--replace", new["id"])
        self.assertEqual(rd._upload_sessions, set())  # each session URL is PUT-able only during its upload

    def test_odd_session_url_not_followed(self):
        for loc in ("https://evil.example/upload?upload_id=1", f"{rd.UPLOAD}/otherfile123?uploadType=resumable&upload_id=1"):
            orig = self.drive.__call__

            def fake(method, url, data, headers, loc=loc):
                if method == "POST" and url.startswith(rd.UPLOAD):
                    return 200, {"location": loc}, Resp(b"{}")
                return orig(method, url, data, headers)
            with mock.patch.object(rd, "http_open", fake):
                code, _, err = self.main("put", self.file("odd.pdf", b"%PDF"))
            self.assertNotEqual(code, 0)
            self.assertIn("unexpected session URL", err)
            self.assertFalse([c for c in self.drive.calls if c[0] == "PUT" and c[1] == loc])

    def test_replace_keeps_the_id(self):
        p = self.file("q3.pdf", b"%PDF-1.4 v2")
        out = self.ok("put", p, "--replace", "fileQ3pdf0001Xx0123456789abcd")
        self.assertIn("new version", out)
        self.assertEqual(self.drive.content["fileQ3pdf0001Xx0123456789abcd"], b"%PDF-1.4 v2")
        self.assertEqual(self.main("put", p, "--replace", "docPlan0000001Xx0123456789abcd")[0], 3)  # no Docs editing
        self.assertEqual(self.main("put", p, "--replace", "sharedFile0001Xx0123456789abcd")[0], 3)  # can't edit

    def test_convert(self):
        p = self.file("notes.md", b"# Notes\n")
        self.ok("put", p, "--convert")
        new = [f for f in self.drive.files.values() if f["name"] == "notes"][0]
        self.assertEqual(new["mimeType"], DOC)
        session = list(self.drive.sessions.values())[-1]
        self.assertEqual(session[2]["X-Upload-Content-Type"], "text/markdown")
        self.assertEqual(self.main("put", self.file("x.pdf", b"%PDF"), "--convert")[0], 3)

    def test_secrets_and_executables_refused_like_tg_send(self):
        secret_dir = pathlib.Path(self.files, "keys")
        refused = [self.file(".env", b"A=1"), self.file("prod.env", b"A=1"), self.file("id_rsa", b"k"),
                   self.file("server.pem", b"k"), self.file("credentials.json", b"{}"), self.file("run.sh", b"x"),
                   self.file("tool.py", b"x"), self.file("setup.exe", b"x"), self.file("notes.txt", b"#!/bin/sh\n"),
                   self.file("prog.dat", b"\x7fELF\x02"), self.file("empty.txt", b""),
                   os.path.join(self.files, "missing.txt"), self.files]
        secret_dir.mkdir(exist_ok=True)
        link = pathlib.Path(self.files, "innocent.pdf")
        link.symlink_to(self.file("keys/id_ed25519", b"k"))
        refused.append(str(link))
        for p in refused:
            code, _, err = self.main("put", p)
            self.assertEqual(code, 3, f"{p}: {err}")
        self.assertEqual(self.drive.mutations(), [])
        self.assertEqual([c for c in self.drive.calls if c[1] == rd.TOKEN_URL], [])  # never got the token

    @unittest.skipUnless(IS_ROOT, "needs root to have a file the caller can't read")
    def test_root_only_file_refused(self):
        p = self.file("private.txt", b"secret", mode=0o600)
        self.assertEqual(self.main("put", p)[0], 3)

    def test_policy_is_the_shared_one(self):
        self.assertIs(file_policy.BLOCKED_EXTENSIONS, sys.modules["file_policy"].BLOCKED_EXTENSIONS)
        mod = load_tool("tg-send")
        self.assertIs(mod.Refused, file_policy.Refused)

    def test_missing_policy_fails_closed(self):
        with mock.patch.object(rd, "POLICY_LIB", "/nonexistent"), \
                mock.patch.dict(sys.modules, {"file_policy": None}):
            code, _, err = self.main("put", self.file("ok.txt", b"hello"))
        self.assertEqual(code, 3)
        self.assertIn("policy", err)
        self.assertEqual(self.drive.mutations(), [])


class OrganiseTest(Base):
    def test_mkdir_p(self):
        out = self.ok("mkdir", "Reports/2026/Q4")
        self.assertIn("Created /Reports/2026/Q4", out)
        self.assertIn("already exists", self.ok("mkdir", "/Reports/2026"))
        self.assertEqual(self.main("mkdir", "fileQ3pdf0001xxxxxxxxxxxxxxxxx")[0], 3)

    def test_mv_into_folder_and_rename(self):
        self.ok("mv", "Plan", "Reports")
        self.assertEqual(self.drive.files["docPlan0000001Xx0123456789abcd"]["parents"], ["folderReports01Xx0123456789abcd"])
        self.ok("mv", "Reports/Plan", "/Plan 2026")
        f = self.drive.files["docPlan0000001Xx0123456789abcd"]
        self.assertEqual((f["parents"], f["name"]), (["rootid0000Xx0123456789abcd"], "Plan 2026"))
        self.assertEqual(self.main("mv", "Reports", "Reports/q3.pdf")[0], 3)

    def test_copy_from_a_link(self):
        out = self.ok("copy", "https://drive.google.com/file/d/sharedFile0001Xx0123456789abcd/view?usp=sharing", "--to", "Reports")
        self.assertIn("Copied", out)
        copy = [f for f in self.drive.files.values() if f["name"] == "Copy of theirs.txt"][0]
        self.assertEqual(copy["parents"], ["folderReports01Xx0123456789abcd"])
        self.assertEqual(self.main("copy", "Reports")[0], 3)

    def test_nothing_written_where_others_see_it(self):
        """A file or folder that is shared, someone else's or on a shared drive gets no new version, name or
        content from the agent: that would reach people without a share approval."""
        reports, q3 = "folderReports01Xx0123456789abcd", "fileQ3pdf0001Xx0123456789abcd"
        self.drive.files[reports]["shared"] = True
        self.drive.files[q3]["shared"] = True
        self.drive.add("Team", rd.FOLDER, None, fid="teamDrive00001Xx0123456789abcd")
        self.drive.files["teamDrive00001Xx0123456789abcd"]["driveId"] = "0AteamDriveXx"
        p = self.file("new.txt", b"hello")
        for argv in (["put", p, "--to", "Reports"], ["put", p, "--replace", q3],
                     ["put", p, "--to", "teamDrive00001Xx0123456789abcd"],
                     ["mv", "Plan", "Reports"], ["mv", "Reports/q3.pdf", "/q3 old.pdf"],
                     ["mv", "sharedFile0001Xx0123456789abcd", "/x.txt"],  # someone else's: no rename
                     ["copy", "Plan", "--to", "Reports"], ["mkdir", "Reports/New"]):
            code, _, err = self.main(*argv)
            self.assertEqual(code, 3, argv)
            self.assertIn("visible to others", err)
        self.assertEqual(self.drive.mutations(), [])
        self.ok("put", p)  # My Drive's root and the bot's own folders still work
        self.ok("copy", "sharedFile0001Xx0123456789abcd")  # copying someone else's file into the bot's Drive too

    def test_trash_only_never_delete(self):
        out = self.ok("trash", "Reports/q3.pdf")
        self.assertIn("trash", out)
        self.assertTrue(self.drive.files["fileQ3pdf0001Xx0123456789abcd"]["trashed"])
        self.assertNotIn("DELETE", [m for m, _ in self.drive.mutations()])
        self.assertEqual(self.main("trash", "sharedFile0001Xx0123456789abcd")[0], 3)  # not ours
        self.assertEqual(self.main("trash", "/")[0], 3)


# ---- shares: the owner approves in Telegram --------------------------------------------------------

ea = h = None


def lambda_modules():
    global ea, h, telegram_bot
    import email_approval
    import handler
    import telegram_bot
    ea, h = email_approval, handler


class ShareBase(Base):
    def setUp(self):
        super().setUp()
        lambda_modules()
        self.api = support.FakeBotAPI()
        self.tg, self.queued = self.api.calls, []
        self.ssm = FakeSSM({f"{h.SECRETS_PREFIX}/{ea.KEY_NAME}": KEY, f"{h.SECRETS_PREFIX}/telegram-webhook-secret": "s"})
        for mod, k, v in [(telegram_bot, "telegram_api", self.api), (h, "ssm", self.ssm),
                          (h, "send_to_bridge", lambda body: self.queued.append(body) if "activity_event" not in body else None),
                          (h, "wake_for_bridge", lambda origin=None: None), (h, "CHAT_QUEUE_URL", "q"),
                          (h, "ALLOWED_USER_IDS", {OWNER_TG})]:
            p = mock.patch.object(mod, k, v)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": OWNER_TG})
        env.start()
        self.addCleanup(env.stop)

    def wire_lambda(self):
        def invoke(payload):
            self.bot.calls.append(payload)
            out = json.loads(json.dumps(h.handler(json.loads(json.dumps(payload)), None)))
            if not out.get("ok"):
                raise rd.Refused(f"the Telegram bot didn't take it: {out.get('error')}")  # as approval.invoke_bot
            return out
        p = mock.patch.object(rd, "invoke_bot", invoke)
        p.start()
        self.addCleanup(p.stop)

    def propose(self, *argv):
        out = self.ok(*argv)
        self.assertIn("NOT shared yet", out)
        prop = [c["drive_proposal"] for c in self.bot.calls if "drive_proposal" in c][-1]
        return prop["id"], prop["hash"], prop["text"]

    def tap(self, data, text, user=42, secret="s", markup=None, entities=()):
        cq = {"id": "q1", "from": {"id": user}, "data": data,
              "message": {"message_id": 5, "chat": {"id": 42}, "text": text, "entities": entities,
                          "reply_markup": support.approval_markup(data) if markup is None else markup}}
        h._secrets["telegram-webhook-secret"] = "s"
        return telegram_bot.handle_telegram({"body": json.dumps({"callback_query": cq})},
                                 {"x-telegram-bot-api-secret-token": secret})

    def token(self, rid, rh, text, action="share", exp=None, signing_kind="drive"):
        t = {"v": 1, "id": rid, "h": rh, "a": action, "exp": int(time.time()) + 600 if exp is None else exp,
             "p": rd.approval.preview_sha(text), "u": OWNER_TG}
        t["sig"] = owner_decision.sign(signing_kind, bytes.fromhex(KEY), t)
        return t

    def approve(self, token):
        code, out, err = self.main("--approval", stdin=json.dumps(token).encode())
        return code, json.loads(out.strip().splitlines()[-1]), err


class ShareTest(ShareBase):
    def test_share_is_only_a_request(self):
        rid, rh, text = self.propose("share", "Reports/q3.pdf", "--to", "Friend@Example.org", "--role", "writer")
        self.assertEqual(self.drive.permissions, [])
        self.assertIn(f"request {rid}", text)
        self.assertIn("q3.pdf", text)
        self.assertIn("fileQ3pdf0001Xx0123456789abcd", text)
        self.assertIn(f"{FRIEND}, who can EDIT", text)
        self.assertIn(rid, self.ok("--list-pending"))

    def test_even_the_owner_and_links_need_approval(self):
        self.propose("share", "Plan", "--to", "owner@example.com")
        rid, _, text = self.propose("link", "Reports")
        self.assertIn("ANYONE WITH THE LINK", text)
        self.assertIn("FOLDER", text)
        self.assertEqual(self.drive.permissions, [])

    def test_approved_share_happens_once(self):
        rid, rh, text = self.propose("share", "Reports/q3.pdf", "--to", FRIEND, "--no-notify")
        code, result, err = self.approve(self.token(rid, rh, text))
        self.assertEqual(code, 0, err)
        self.assertTrue(result["notified"])
        self.assertEqual(self.drive.permissions,
                         [("fileQ3pdf0001Xx0123456789abcd", {"type": "user", "role": "reader", "emailAddress": FRIEND}, "false")])
        self.assertIn("Shared", [c["drive_notice"]["text"] for c in self.bot.calls if "drive_notice" in c][-1])
        code, result, _ = self.approve(self.token(rid, rh, text))
        self.assertEqual(code, 3)
        self.assertIn("already", result["text"])
        self.assertEqual(len(self.drive.permissions), 1)

    def test_link_approved(self):
        rid, rh, text = self.propose("link", "Plan")
        self.assertEqual(self.approve(self.token(rid, rh, text))[0], 0)
        self.assertEqual(self.drive.permissions,
                         [("docPlan0000001Xx0123456789abcd", {"type": "anyone", "role": "reader", "allowFileDiscovery": False}, None)])

    def test_request_records_the_content(self):
        rid, _, _ = self.propose("share", "Reports/q3.pdf", "--to", FRIEND)
        meta = json.loads(rd.read_private(rd.request_file(rid)))
        f = self.drive.files["fileQ3pdf0001Xx0123456789abcd"]
        self.assertEqual(meta["file"]["content"], {"name": "q3.pdf", "size": f["size"],
                                                   "md5Checksum": f["md5Checksum"], "headRevisionId": f["headRevisionId"]})

    def test_changed_file_refused(self):
        q3 = "fileQ3pdf0001Xx0123456789abcd"
        for change in (lambda: self.ok("put", self.file("q3.pdf", b"%PDF-1.4 other"), "--replace", q3),
                       lambda: self.ok("mv", "Reports/q3.pdf", "Reports/q4.pdf")):
            rid, rh, text = self.propose("share", q3, "--to", FRIEND)
            change()
            code, result, _ = self.approve(self.token(rid, rh, text))
            self.assertEqual(code, 3)
            self.assertIn("file changed since the request: propose it again", result["text"])
        self.assertEqual(self.drive.permissions, [])
        rid, rh, text = self.propose("share", q3, "--to", FRIEND)  # proposed again: fine
        self.assertEqual(self.approve(self.token(rid, rh, text))[0], 0)

    def test_refusals(self):
        rid, rh, text = self.propose("share", "Plan", "--to", FRIEND)
        for token, why in [(self.token(rid, rh, "some other text"), "preview"),
                           (self.token(rid, "0" * 32, text), "match"),
                           (self.token(rid, rh, text, exp=int(time.time()) - 1), "expired"),
                           (self.token(rid, rh, text, signing_kind="email"), "signature"),  # an email approval's domain
                           (dict(self.token(rid, rh, text), a="send"), "well-formed")]:
            code, result, _ = self.approve(token)
            self.assertEqual(code, 3, why)
            self.assertIn(why, result["text"])
        self.assertEqual(self.drive.permissions, [])

    def test_discard(self):
        rid, rh, text = self.propose("share", "Plan", "--to", FRIEND)
        self.assertIn("Discarded", self.ok("--discard", rid))
        self.assertEqual(self.approve(self.token(rid, rh, text))[0], 3)
        rid, rh, text = self.propose("share", "Plan", "--to", FRIEND)
        code, result, _ = self.approve(self.token(rid, rh, text, action="discard"))
        self.assertEqual(code, 0)
        self.assertTrue(result["text"].startswith("🗑 Share discarded\nRequest: "), result["text"])
        self.assertEqual(self.drive.permissions, [])

    def test_bad_input_and_limits(self):
        self.assertEqual(self.main("share", "Plan", "--to", "Name <x@y.example>")[0], 3)
        self.assertEqual(self.main("share", "sharedFile0001Xx0123456789abcd", "--to", FRIEND)[0], 3)  # can't share it
        self.assertEqual(self.main("share", "Plan", "--to", FRIEND, "--role", "owner")[0], 2)
        for _ in range(rd.MAX_PENDING):
            self.propose("share", "Plan", "--to", FRIEND)
        code, _, err = self.main("share", "Plan", "--to", FRIEND)
        self.assertEqual(code, 3)
        self.assertIn("waiting", err)

    def test_bot_refused_or_unreachable_leaves_nothing(self):
        for error, want in ((rd.Refused("the Telegram bot didn't take it: not the owner's chat"), 3),
                            (rd.Failed("couldn't reach the Telegram bot"), 1)):
            def down(payload, error=error):
                raise error
            with mock.patch.object(rd, "invoke_bot", down):
                code, _, err = self.main("share", "Plan", "--to", FRIEND)
            self.assertEqual(code, want, error)
            self.assertIn("nothing proposed or shared", err)
            self.assertIn("no share requests", self.ok("--list-pending"))

    def test_expired_requests_pruned(self):
        rid, rh, text = self.propose("share", "Plan", "--to", FRIEND)
        later = time.time() + rd.REQUEST_TTL + 5
        with mock.patch.object(rd.time, "time", lambda: later):
            self.assertIn("no share requests", self.ok("--list-pending"))


class HistoryTest(ShareBase):
    """--history / --status: what became of each share request, read-only from drive.log."""

    def test_outcomes(self):
        shared, rh, text = self.propose("share", "Reports/q3.pdf", "--to", FRIEND, "--role", "writer")
        self.assertIn(f"{shared} · pending", self.ok("--history"))
        self.assertEqual(self.approve(self.token(shared, rh, text))[0], 0)
        tapped, rh, text = self.propose("link", "Plan")
        self.approve(self.token(tapped, rh, text, action="discard"))
        dropped, _, _ = self.propose("share", "Plan", "--to", FRIEND)
        self.ok("--discard", dropped)
        old, _, _ = self.propose("share", "Plan", "--to", FRIEND)
        later = time.time() + rd.REQUEST_TTL + 5
        with mock.patch.object(rd.time, "time", lambda: later):
            out = self.ok("--history")
        self.assertIn({"event": "expired", "request": old, "action": "share", "to": FRIEND},
                      [{k: e.get(k) for k in ("event", "request", "action", "to")} for e in self.log()])
        lines = out.splitlines()[1:]
        self.assertEqual([x.split(" · ")[:2] for x in lines],
                         [[old, "expired"], [dropped, "discarded"], [tapped, "discarded"], [shared, "shared"]])
        self.assertIn(f'file "q3.pdf" (fileQ3pdf0001Xx0123456789abcd) · with {FRIEND} (writer) · by owner (Telegram)',
                      lines[3])
        self.assertIn("action link", lines[2])
        self.assertIn("with anyone with the link (view) · by owner (Telegram)", lines[2])
        self.assertIn("by agent (--discard)", lines[1])
        self.assertIn(f"with {FRIEND} (reader)", lines[0])
        for secret in ("1//refresh", "csecret", KEY, rh):
            self.assertNotIn(secret, out)
        self.assertEqual(self.ok("--history", "1").splitlines()[-1], "(3 older; --history N shows more)")

    def test_refused_tap_then_changed_file_fails(self):
        q3 = "fileQ3pdf0001Xx0123456789abcd"
        rid, rh, text = self.propose("share", q3, "--to", FRIEND)
        self.approve(self.token(rid, rh, "some other text"))
        status = self.ok("--status", rid)
        self.assertIn(f"Request {rid}\nStatus: refused", status)
        self.assertIn("the owner's tap was refused", status)
        self.assertIn("Expires: ", status)
        self.ok("mv", "Reports/q3.pdf", "Reports/q4.pdf")
        self.assertEqual(self.approve(self.token(rid, rh, text))[0], 3)
        status = self.ok("--status", rid)
        self.assertIn("Status: failed", status)
        self.assertIn("Reason: file changed", status)
        self.assertNotIn("Expires", status)

    def test_bad_arguments(self):
        self.assertEqual(self.ok("--history").strip(), "(no share requests in the log yet)")
        self.assertEqual(self.main("--history", "0")[0], 3)
        self.assertEqual(self.main("--status", "nope")[0], 3)
        self.assertEqual(self.main("--status", "a" * 12)[0], 3)
        self.assertEqual(self.main("--history", "ls")[0], 3)  # N, not a command


class LambdaTest(ShareBase):
    def test_proposal_has_share_and_discard(self):
        r = ea.handle_proposal({"id": "a" * 12, "hash": "b" * 32, "text": "preview"}, "drive")
        self.assertTrue(r["ok"])
        data = [b["callback_data"] for row in self.tg[-1][1]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual(sorted(data), [f"drive:d:{'a' * 12}:{'b' * 32}", f"drive:s:{'a' * 12}:{'b' * 32}"])
        self.assertTrue(h.handler({"drive_notice": {"text": "done"}}, None)["ok"])

    def test_tap_is_signed_in_the_drive_domain(self):
        self.tap(f"drive:s:{'a' * 12}:{'b' * 32}", "the preview")
        body, = self.queued
        tok = body["drive_approval"]
        self.assertEqual((tok["a"], tok["p"]), ("share", rd.approval.preview_sha("the preview")))
        rd.approval.check_token(tok, bytes.fromhex(KEY), int(time.time()), rd.SIGNING_DOMAIN, rd.ACTIONS)
        self.assertNotEqual(tok["sig"], owner_decision.sign("email", bytes.fromhex(KEY), tok))  # not an email approval
        self.assertEqual(owner_decision.signing_input("drive", tok), rd.approval.signing_input(rd.SIGNING_DOMAIN, tok))

    def test_relabelled_or_foreign_button_refused(self):
        data = f"drive:s:{'a' * 12}:{'b' * 32}"
        for markup in (support.approval_markup(data, "Discard"), {},
                       support.approval_markup(f"drive:d:{'a' * 12}:{'b' * 32}")):
            self.tap(data, "the preview", markup=markup)
            self.assertEqual(self.tg[-1][1]["text"], "This message can't approve a Drive share.")
        self.assertEqual(self.queued, [])

    def test_non_owner_and_bad_data_rejected(self):
        for data, user in [(f"drive:s:{'a' * 12}:{'b' * 32}", 99), (f"drive:a:{'a' * 12}:{'b' * 32}", 42)]:
            self.tap(data, "t", user=user)
        self.assertEqual(self.queued, [])


class EndToEndTest(ShareBase):
    def test_propose_tap_approve(self):
        self.wire_lambda()
        rid, rh, _ = self.propose("share", "Reports/q3.pdf", "--to", FRIEND)
        method, shown = self.tg[-1]
        self.tap(f"drive:s:{rid}:{rh}", shown["text"].replace("\n", "\r\n") + " ")
        body, = self.queued
        code, result, err = self.approve(body["drive_approval"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.drive.permissions), 1)
        self.assertIn("Shared", self.tg[-1][1]["text"])

    def test_folded_share_cannot_hide_or_change_permission(self):
        self.wire_lambda()
        rid, rh, text = self.propose("share", "Reports/q3.pdf", "--to", FRIEND, "--role", "writer")
        data = f"drive:s:{rid}:{rh}"
        fold, = self.tg[-1][1]["entities"]
        self.assertEqual(fold["type"], "expandable_blockquote")
        self.assertIn("can EDIT", text.encode("utf-16-le")[:2 * fold["offset"]].decode("utf-16-le"))
        self.tap(data, text, entities=[dict(fold, offset=0)])
        self.assertEqual(self.queued, [])
        self.tap(data, text.replace("can EDIT", "can READ"), entities=[fold])
        self.assertEqual(self.approve(self.queued.pop()["drive_approval"])[0], 3)
        self.assertEqual(self.drive.permissions, [])
        self.tap(data, text, entities=[fold])
        self.assertEqual(self.approve(self.queued.pop()["drive_approval"])[0], 0)
        self.assertEqual(self.drive.permissions[0][1]["role"], "writer")

    def test_agent_made_message_cant_approve(self):
        self.wire_lambda()
        rid, rh, _ = self.propose("link", "Reports")
        self.tap(f"drive:s:{rid}:{rh}", "📁 Approve this Google Drive share? harmless.txt")
        code, result, _ = self.approve(self.queued[-1]["drive_approval"])
        self.assertEqual(code, 3)
        self.assertEqual(self.drive.permissions, [])


class BridgeTest(unittest.TestCase):
    def test_runs_ra_drive(self):
        calls, sent = [], []
        tg = types.SimpleNamespace(send=lambda chat_id, text, **_options: sent.append(text))

        def runner(argv, input, capture_output, timeout, env):
            calls.append((argv, json.loads(input)))
            return types.SimpleNamespace(returncode=3, stdout=b'{"text": "not done", "notified": false}', stderr=b"")

        email_relay.run_drive_approval(notice_sender(tg), {"chat_id": 7, "drive_approval": {"id": "x"}}, runner)
        self.assertEqual(calls, [(["sudo", "-n", "/usr/local/bin/ra-drive", "--approval"], {"id": "x"})])
        self.assertEqual(sent, ["not done"])
        self.assertTrue(email_relay.wanted({"drive_approval": {}}))
        self.assertFalse(email_relay.wanted({"text": "hi"}))

    def test_dispatch_hands_drive_approvals_over(self):
        seen = []
        bridge = chat_bridge.Bridge(notice_sender(types.SimpleNamespace(send=lambda *a, **k: None)),
                           types.SimpleNamespace(delete_message=lambda **k: seen.append("deleted")),
                           "q", {"42"}, {})
        with mock.patch.object(email_relay, "run_drive_approval", lambda tg, body: seen.append("drive")):
            bridge.dispatch({"MessageId": "m1", "ReceiptHandle": "r1", "Body": json.dumps(
                {"drive_approval": {"id": "x"}, "chat_id": 1, "user_id": "42", "text": ""})})
            for _ in range(100):
                if len(seen) == 2:
                    break
                time.sleep(0.01)
        self.assertEqual(sorted(seen), ["deleted", "drive"])
        self.assertEqual(bridge.pending, {})


if __name__ == "__main__":
    unittest.main()
