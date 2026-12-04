"""Offline tests for the laptop browser's host side (docs/architecture/laptop-browser.md): the laptop-browser MCP
server's refusals, set-up and offline answers, session handling against a fake daemon, the metadata-only outbox,
its registry entry, and root's part in ra-homeline (setup token, credential + drop-in, --spool-laptop).

Run: make test   (or: python -m unittest discover -s tests)
"""

import base64
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

import support  # noqa: F401  (host/lib on sys.path, test isolation)
from support import ROOT

sys.path.insert(0, str(ROOT / "host/mcp/servers/laptop-browser"))
import laptop_core as lc  # noqa: E402

import test_home_line as thl  # noqa: E402  (RootBase: ra-homeline in temp dirs)
from ra_common import sealed  # noqa: E402

rh = thl.rh
CFG = {"address": "100.64.0.2", "port": 8788, "token": "a" * 40}
PAGE = {"url": "https://www.zocdoc.com/search?q=dermatologist", "title": "Dermatologists near you", "status": 200,
        "text": "Dr. A\nDr. B\n" * 50, "blocked": None}


class FakeDaemon:
    """The Mac's daemon as DaemonClient sees it: scripted answers per path, every call kept."""

    def __init__(self, up=True):
        self.up = up
        self.calls = []
        self.answers = {}
        self.sessions = 0

    def reachable(self):
        return self.up

    def post(self, path, body=None, session=None, timeout=None):
        self.calls.append((path, body, session))
        if not self.up:
            raise lc.Offline("no route")
        if path == "/session":
            self.sessions += 1
            return 200, {"session": f"s{self.sessions}"}
        queued = self.answers.get(path)
        if isinstance(queued, list):
            return queued.pop(0) if queued else (200, dict(PAGE))
        return queued or (200, dict(PAGE))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.daemon = FakeDaemon()
        self.now = [1_000_000.0]
        self.lb = lc.LaptopBrowser(CFG, self.dir / "state", self.dir / "outbox", client=self.daemon,
                                   clock=lambda: self.now[0])

    def events(self):
        d = self.dir / "state" / lc.OUTBOX_NAME
        return [json.loads(p.read_text()) for p in sorted(d.iterdir(), key=lambda p: p.stat().st_mtime_ns)] \
            if d.exists() else []

    def calls(self):
        return [e for e in self.events() if e["kind"] == "call"]


class RefusalTest(Base):
    def test_non_public_urls_never_reach_the_mac(self):
        for url in ("file:///etc/passwd", "http://192.168.1.1/", "http://localhost:8080/", "http://100.64.0.9/",
                    "http://router.lan/", "https://user:pw@example.com/", "javascript:alert(1)"):
            with self.subTest(url=url):
                out = self.lb.open("k", url)
                self.assertTrue(out.startswith(("Refused", "Only", "URLs with", "Give one", "Port")), out)
        self.assertEqual(self.daemon.calls, [])
        self.assertEqual({e["outcome"] for e in self.calls()}, {"refused"})

    def test_card_numbers_and_long_text_are_refused_here(self):
        self.lb.open("k", "https://www.zocdoc.com/")
        n = len(self.daemon.calls)
        for text in ("4111 1111 1111 1111", "x" * 201, "two\nlines"):
            with self.subTest(text=text[:20]):
                out = self.lb.type("k", "input[name=q]", text)
                self.assertIn("efused" if "4111" in text else "printable", out)
        self.assertEqual(len(self.daemon.calls), n)

    def test_the_macs_refusal_is_passed_on(self):
        self.lb.open("k", "https://www.zocdoc.com/")
        self.daemon.answers["/click"] = (403, {"error": "Refused: it looks like a buy, checkout or sign-in control "
                                                        "(Book now).", "code": "refused"})
        out = self.lb.click("k", "#book")
        self.assertTrue(out.startswith("Refused: it looks like a buy"), out)
        self.daemon.answers["/type"] = (403, {"error": "Refused: it is a password field (no logins).",
                                              "code": "refused"})
        self.assertIn("password field", self.lb.type("k", "#pw", "hunter2"))
        self.assertEqual([e["outcome"] for e in self.calls()][-2:], ["refused", "refused"])

    def test_nothing_open(self):
        for out in (self.lb.read("k"), self.lb.links("k"), self.lb.click("k", "1"), self.lb.type("k", "#q", "x"),
                    self.lb.screenshot("k")):
            self.assertEqual(out, lc.NOTHING_OPEN)
        self.assertEqual(self.daemon.calls, [])


class SetupOfflineTest(Base):
    def test_not_set_up(self):
        lb = lc.LaptopBrowser(None, self.dir / "state", self.dir / "outbox")
        self.assertEqual(lb.open("k", "https://example.com/"), lc.NOT_SET_UP)
        self.assertEqual([e["outcome"] for e in self.calls()], ["not_setup"])

    def test_offline_fails_fast_once(self):
        self.daemon.up = False
        out = self.lb.open("k", "https://www.zocdoc.com/")
        self.assertEqual(out, lc.OFFLINE)
        self.assertIn("don't try again in a loop", out)
        self.assertEqual(self.daemon.calls, [])  # the health check failed: no request at all
        self.assertEqual([e["outcome"] for e in self.calls()], ["offline"])

    def test_busy(self):
        def busy(path, body=None, session=None, timeout=None):
            return 409, {"error": "busy", "code": "busy"}
        self.daemon.post = busy
        self.assertEqual(self.lb.open("k", "https://www.zocdoc.com/"), lc.BUSY)
        self.assertEqual([e["outcome"] for e in self.calls()], ["busy"])

    def test_config_must_be_a_tailnet_address_and_a_real_token(self):
        p = self.dir / "cred"
        for cfg in ({**CFG, "address": "192.168.1.5"}, {**CFG, "token": "short"}, {**CFG, "port": 80},
                    {**CFG, "token": "x" * 39 + "!"}):
            p.write_text(json.dumps(cfg))
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                lc.load_config(p)
        p.write_text(json.dumps(CFG))
        self.assertEqual(lc.load_config(p), CFG)
        (self.dir / "creds").mkdir()
        (self.dir / "creds" / lc.CREDENTIAL).write_text(json.dumps(CFG))
        self.assertEqual(lc.config_from_environment({"CREDENTIALS_DIRECTORY": str(self.dir / "creds")}), CFG)
        self.assertIsNone(lc.config_from_environment({}))


class SessionTest(Base):
    def test_open_read_links_and_the_untrusted_frame(self):
        out = self.lb.open("k", "https://www.zocdoc.com/search?q=dermatologist", max_chars=500)
        self.assertTrue(out.startswith(lc.web_rules.UNTRUSTED))
        self.assertIn("laptop agent Chrome", out)
        self.assertIn("site-ladder record zocdoc.com laptop ok", out)
        self.assertIn('More: laptop_read(cursor="1:', out)
        cursor = out.split('laptop_read(cursor="')[1].split('"')[0]
        self.assertIn("characters", self.lb.read("k", cursor))
        self.daemon.answers["/links"] = (200, {"url": PAGE["url"], "links": [[1, "Dr. A", "https://www.zocdoc.com/a"]]})
        links = self.lb.links("k")
        self.assertIn("laptop_click(target=", links)
        self.assertIn("[1] Dr. A -> https://www.zocdoc.com/a", links)
        self.assertEqual([c[0] for c in self.daemon.calls], ["/session", "/open", "/links"])
        self.assertEqual({c[2] for c in self.daemon.calls[1:]}, {"s1"})

    def test_blocked_is_handed_to_the_owner_not_retried(self):
        self.daemon.answers["/open"] = (200, dict(PAGE, blocked="DataDome bot check"))
        out = self.lb.open("k", "https://www.zocdoc.com/")
        self.assertTrue(out.startswith("Blocked by site: zocdoc.com showed a DataDome bot check"), out)
        self.assertIn("never solve a CAPTCHA", out)
        self.assertIn("site-ladder record zocdoc.com laptop blocked", out)
        self.assertEqual([c[0] for c in self.daemon.calls].count("/open"), 1)
        self.assertEqual(self.calls()[-1]["outcome"], "blocked")

    def test_an_expired_daemon_session_is_reopened_once(self):
        self.lb.open("k", "https://www.zocdoc.com/")
        self.daemon.answers["/read"] = [(401, {"error": "expired", "code": "session"}), (200, dict(PAGE))]
        self.assertTrue(self.lb.read("k").startswith(lc.web_rules.UNTRUSTED))
        self.assertEqual([c[0] for c in self.daemon.calls], ["/session", "/open", "/read", "/session", "/read"])

    def test_screenshot_goes_to_the_outbox_readable(self):
        self.lb.open("k", "https://www.zocdoc.com/")
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
        self.daemon.answers["/screenshot"] = (200, {"png": base64.b64encode(png).decode()})
        out = self.lb.screenshot("k")
        path = pathlib.Path(out.split("saved: ")[1].split(" (")[0])
        self.assertEqual(path.read_bytes(), png)
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o644")
        self.assertIn("never the owner's screen", out)
        self.daemon.answers["/screenshot"] = (200, {"png": base64.b64encode(b"GIF89a").decode()})
        self.assertIn("no PNG", self.lb.screenshot("k"))

    def test_outbox_is_metadata_only_and_sessions_start_and_end(self):
        self.lb.open("k", "https://www.zocdoc.com/search?q=secret-condition")
        self.lb.type("k", "input[name=q]", "my private search")
        self.lb.close("k")
        raw = "".join(p.read_text() for p in (self.dir / "state" / lc.OUTBOX_NAME).iterdir())
        for secret in ("secret-condition", "private search", "input[name=q]", "Dr. A", "search?q"):
            self.assertNotIn(secret, raw)
        sessions = [e for e in self.events() if e["kind"] == "session"]
        self.assertEqual([e["phase"] for e in sessions], ["start", "end"])
        self.assertEqual(sessions[0]["id"], sessions[1]["id"])
        end = sessions[1]
        self.assertEqual((end["opens"], end["sites"], end["why"]), (1, ["zocdoc.com"], "closed"))
        self.assertEqual([(e["tool"], e["domain"], e["outcome"]) for e in self.calls()],
                         [("laptop_open", "zocdoc.com", "ok"), ("laptop_type", "zocdoc.com", "ok"),
                          ("laptop_close", "zocdoc.com", "ok")])
        self.assertEqual(self.daemon.calls[-1][0], "/close")

    def test_idle_sessions_close(self):
        self.lb.open("k", "https://www.zocdoc.com/")
        self.now[0] += lc.IDLE_CLOSE_SEC - 1
        self.assertEqual(self.lb.close_idle(), [])
        self.now[0] += 2
        self.assertEqual(self.lb.close_idle(), ["k"])
        self.assertEqual([e.get("why") for e in self.events() if e["kind"] == "session"], [None, "idle"])
        self.assertEqual(self.daemon.calls[-1][0], "/close")

    def test_each_mcp_session_is_its_own(self):
        self.lb.open("a", "https://www.zocdoc.com/")
        self.assertEqual(self.lb.read("b"), lc.NOTHING_OPEN)


class ClientTest(unittest.TestCase):
    def test_token_and_session_headers(self):
        sent = {}

        class Conn:
            def __init__(self, host, port, timeout):
                sent["to"] = (host, port)

            def request(self, method, path, body, headers):
                sent.update(method=method, path=path, headers=headers, body=body)

            def getresponse(self):
                return types.SimpleNamespace(status=200, read=lambda n: b'{"ok": true}')

            def close(self):
                pass
        c = lc.DaemonClient(CFG, http_connection=Conn)
        self.assertEqual(c.post("/read", {}, session="s9"), (200, {"ok": True}))
        self.assertEqual(sent["to"], ("100.64.0.2", 8788))
        self.assertEqual(sent["headers"]["Authorization"], "Bearer " + "a" * 40)
        self.assertEqual(sent["headers"]["X-Session"], "s9")

        class Down(Conn):
            def request(self, *a):
                raise ConnectionRefusedError("refused")
        with self.assertRaises(lc.Offline):
            lc.DaemonClient(CFG, http_connection=Down).post("/session")


class RegistryTest(unittest.TestCase):
    def test_off_by_default_and_registered_tools(self):
        import mcp_host.mcp_registry as reg
        s = json.loads((ROOT / "host/mcp/servers/laptop-browser/server.json").read_text())
        self.assertIs(s["enabled"], False)
        self.assertEqual(s["host_lib"], ["sandbox_net.py", "web_rules.py"])
        self.assertEqual(set(s["tools"]["allow"]), set(rh.LAPTOP_TOOLS))
        self.assertEqual(reg.validate(s, ROOT / "host/mcp/servers/laptop-browser", ROOT / "host"), [])
        server = (ROOT / "host/mcp/servers/laptop-browser/server.py").read_text()
        for tool in s["tools"]["allow"]:
            self.assertIn(f'name="{tool}"', server)
        self.assertEqual(lc.OUTBOX_NAME, rh.LAPTOP_OUTBOX)
        self.assertEqual(rh.LAPTOP_USER, "ra-mcp-laptop-browser")


# --- root: ra-homeline's laptop part ---------------------------------------------------------------

class RootLaptopTest(thl.RootBase):
    def setUp(self):
        super().setUp()
        self.as_root()
        from ra_common import trace
        self.addCleanup(trace.TRACE.clear)  # rh.main leaves its run's event behind for the next tool
        self.lstate = self.dir / "laptop"
        (self.lstate / rh.LAPTOP_OUTBOX).mkdir(parents=True)
        for target, value in (("LAPTOP_STATE", str(self.lstate)), ("LAPTOP_DROPIN", str(self.dir / "ldrop/60.conf")),
                              ("laptop_uid", lambda: os.getuid())):
            p = mock.patch.object(rh, target, value)
            p.start()
            self.addCleanup(p.stop)

    def actions(self):
        from ra_common import trace
        out = []
        for p in pathlib.Path(trace.TRACE_DIR).glob("*.jsonl"):
            out += [json.loads(ln) for ln in p.read_text().splitlines()]
        return [e for e in out if e["action"].startswith("laptop_browser.")]

    def spool(self, name, data):
        (self.lstate / rh.LAPTOP_OUTBOX / name).write_text(json.dumps(data) if isinstance(data, dict) else data)

    def test_setup_derives_the_laptop_token_too(self):
        code, peer, _ = self.main("--transfer-key")
        private, public = sealed.keypair()
        key = sealed.shared(private, peer.strip(), rh.SETUP_DOMAIN)
        self.assertEqual(self.main("--setup", public, "100.64.0.2", "8787", "-")[0], 0)
        cfg = rh.load_config()
        self.assertEqual(cfg["laptop_token"], sealed.derive(key, rh.LAPTOP_TOKEN_PURPOSE))
        self.assertNotEqual(cfg["laptop_token"], cfg["token"])
        self.assertEqual(rh.laptop_config(cfg), {"address": "100.64.0.2", "port": 8788, "token": cfg["laptop_token"]})

    def test_install_gives_only_the_laptop_unit_its_credential(self):
        rh.write_private(rh.path("config.json"), json.dumps(
            {"address": "100.64.0.2", "port": 8787, "token": thl.TOKEN, "laptop_token": "b" * 40, "laptop_port": 8788}))
        systemctl = []
        tailscale = mock.patch.object(rh, "join_tailnet", lambda: ("100.64.0.7", "joined"))
        with tailscale, mock.patch.object(rh, "systemctl", lambda *a: systemctl.append(a)):
            code, out, err = self.main("--install")
        self.assertEqual(code, 0, err)
        self.assertIn("laptop browser: Mac 100.64.0.2:8788", out)
        dropin = (self.dir / "ldrop/60.conf").read_text()
        self.assertIn(f"LoadCredential=laptop-browser:{rh.path('laptop-browser.json')}", dropin)
        self.assertIn("IPAddressAllow=100.64.0.2/32", dropin)
        creds = json.loads(rh.read_private(rh.path("laptop-browser.json")))
        self.assertEqual((creds["address"], creds["port"], creds["token"]), ("100.64.0.2", 8788, "b" * 40))
        self.assertNotIn(thl.TOKEN, json.dumps(creds))  # the home proxy's token stays the browser's
        self.assertIn(("try-restart", rh.LAPTOP_UNIT), systemctl)
        rh.write_private(rh.path("config.json"), json.dumps({"address": "100.64.0.2", "port": 8787, "token": thl.TOKEN}))
        with tailscale, mock.patch.object(rh, "systemctl", lambda *a: None):
            code, out, _ = self.main("--install")
        self.assertIn("laptop browser: not paired", out)
        self.assertFalse((self.dir / "ldrop/60.conf").exists())
        self.assertFalse(os.path.lexists(rh.path("laptop-browser.json")))

    def test_spool_writes_metadata_traces_and_session_activity(self):
        self.spool("call-0123456789ab.json", {"kind": "call", "tool": "laptop_open", "domain": "zocdoc.com",
                                              "outcome": "blocked"})
        self.spool("call-0123456789ac.json", {"kind": "call", "tool": "rm -rf", "domain": "https://x/?q=secret",
                                              "outcome": "pwned"})
        self.spool("session-0123456789ad.json", {"kind": "session", "phase": "start", "id": "aaaaaaaaaaaa"})
        self.spool("session-0123456789ae.json", {"kind": "session", "phase": "end", "id": "aaaaaaaaaaaa", "opens": 2,
                                                 "calls": 5, "blocked": 1, "refused": 0, "seconds": 90,
                                                 "sites": ["zocdoc.com", "not a host", "example.com"]})
        self.spool("use-0123456789af.json", {"kind": "use"})  # the browser's kind, not this outbox's
        os.symlink("/etc/passwd", self.lstate / rh.LAPTOP_OUTBOX / "call-0123456789b0.json")
        code, out, err = self.main("--spool-laptop")
        self.assertEqual(code, 0, err)
        self.assertIn("4 handled, 2 dropped", out)
        self.assertEqual(list((self.lstate / rh.LAPTOP_OUTBOX).iterdir()), [])
        calls = [e for e in self.actions() if e["action"] == "laptop_browser.call"]
        self.assertEqual([(e["meta"]["tool"], e["meta"]["domain"], e["meta"]["result"], e["outcome"]) for e in calls],
                         [("laptop_open", "zocdoc.com", "blocked", "error"), ("unknown", None, "error", "error")])
        self.assertNotIn("secret", json.dumps(self.actions()))
        sess = [e for e in self.actions() if e["action"] == "laptop_browser.session"]
        self.assertEqual([e["meta"]["phase"] for e in sess], ["start", "end"])
        self.assertEqual(sess[1]["meta"]["sites"], ["example.com", "zocdoc.com"])
        ev = [e for e in self.events() if e["action"] == "laptop-session"]
        self.assertEqual([(e["source"], e["outcome"], e["actor"]) for e in ev],
                         [("homeline", "started", "agent"), ("homeline", "done", "agent")])
        self.assertIn("2 page(s) on example.com, zocdoc.com, 5 calls", ev[1]["subject"])
        self.assertEqual(ev[1]["request_id"], "aaaaaaaaaaaa")

    def test_spool_laptop_is_root_only_and_status_line(self):
        env = mock.patch.dict(os.environ, {"SUDO_USER": "agent"})
        env.start()
        self.addCleanup(env.stop)
        self.assertEqual(self.main("--spool-laptop")[0], 3)
        rh.write_private(rh.path("config.json"), json.dumps(
            {"address": "100.64.0.2", "port": 8787, "token": thl.TOKEN, "laptop_token": "b" * 40}))
        code, out, _ = self.main("--status")
        self.assertIn("Laptop browser: offline (Mac 100.64.0.2:8788)", out)

    def test_units_and_agentctl(self):
        path = (ROOT / "host/systemd/remote-agent-laptop-browser.path").read_text()
        self.assertIn(f"DirectoryNotEmpty=/var/lib/ra-mcp/laptop-browser/{rh.LAPTOP_OUTBOX}", path)
        self.assertIn('LAPTOP_STATE = "/var/lib/ra-mcp/laptop-browser"', (ROOT / "host/bin/ra-homeline").read_text())
        self.assertIn("ra-homeline --spool-laptop", (ROOT / "host/systemd/remote-agent-laptop-browser.service").read_text())
        agentctl = (ROOT / "host/bin/agentctl").read_text()
        self.assertIn("remote-agent-laptop-browser.path", agentctl)
        self.assertIn('LAPTOP_DROPIN = "/etc/systemd/system/ra-mcp@laptop-browser.service.d/60-laptop.conf"',
                      (ROOT / "host/bin/ra-homeline").read_text())


if __name__ == "__main__":
    unittest.main()
