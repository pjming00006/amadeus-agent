"""Offline tests for the laptop agent-browser daemon (laptop/agent-browser/agent_browser.py,
docs/architecture/laptop-browser.md): its request validation (peer, token, session, caps, body), the phase-1
click and field rules, URL checks, the signed-in profile check, Chrome's command line and the WebSocket framing.
No Chrome, no macOS, no network: a fake Chrome stands in for the real one.

Run: make test   (or: python -m unittest discover -s tests)
"""

import json
import pathlib
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import support  # noqa: F401  (host/lib on sys.path, test isolation)
from support import ROOT

sys.path.insert(0, str(ROOT / "laptop/agent-browser"))
import agent_browser as ab  # noqa: E402

TOKEN = "t" * 40
PAGE = {"url": "https://www.zocdoc.com/", "title": "Zocdoc", "status": 200, "text": "Find a doctor", "blocked": None}


class FakeChrome:
    """What Daemon needs of Chrome: running(), start(), navigate(), snapshot(), element() ..."""

    def __init__(self):
        self.proc = None
        self.started = 0
        self.home_guard = None
        self.element_info = {}
        self.clicks, self.typed, self.navigated = [], [], []
        self.landed = dict(PAGE)
        self.cdp = type("C", (), {"mark": staticmethod(lambda: 0)})()

    def running(self):
        return self.started > 0

    def start(self):
        self.started += 1

    def navigate(self, url):
        self.navigated.append(url)
        return 200

    def snapshot(self, status=None):
        return dict(self.landed)

    def evaluate(self, expr):
        return [[1, "Dr. A", "https://www.zocdoc.com/a"]] if "data-ra-link" in expr else True

    def element(self, selector, js):
        return dict({"tag": "input", "type": "search", "x": 10, "y": 10, "w": 100, "h": 20, "field": "f1"},
                    **self.element_info)

    def click_at(self, x, y):
        self.clicks.append((x, y))

    def type_text(self, text, submit):
        self.typed.append((text, submit))

    def wait_load(self, since, timeout=30):
        return 200

    def screenshot(self):
        return "iVBORw0KGgo="

    def stop(self):
        self.started = 0


class Base(unittest.TestCase):
    def setUp(self):
        self.now = [5000.0]
        self.chrome = FakeChrome()
        self.lines = []
        self.d = ab.Daemon({"token": TOKEN, "peers": ["100.64.0.7"]}, self.chrome, self.lines.append,
                           clock=lambda: self.now[0], sleep=lambda s: self.now.__setitem__(0, self.now[0] + s))

    def session(self):
        return self.d.handle("/session", None, {})[1]["session"]

    def call(self, path, body, sid):
        try:
            return self.d.handle(path, sid, body)
        except ab.Refused as e:
            return e.status, {"error": str(e), "code": e.code}


class AuthSessionTest(Base):
    def test_token(self):
        self.assertTrue(self.d.authorized({"authorization": f"Bearer {TOKEN}"}))
        for bad in ("", f"Basic {TOKEN}", "Bearer nope", f"Bearer {TOKEN}x"):
            self.assertFalse(self.d.authorized({"authorization": bad}), bad)

    def test_calls_need_the_current_session(self):
        self.assertEqual(self.call("/open", {"url": "https://www.zocdoc.com/"}, None)[1]["code"], "session")
        sid = self.session()
        self.assertEqual(self.call("/open", {"url": "https://www.zocdoc.com/"}, "f" * 16)[1]["code"], "session")
        self.assertEqual(self.call("/open", {"url": "https://www.zocdoc.com/"}, sid)[0], 200)
        self.now[0] += ab.WINDOW_SEC + 1
        self.assertEqual(self.call("/read", {}, sid)[1]["code"], "session")

    def test_one_session_at_a_time_until_idle(self):
        sid = self.session()
        with self.assertRaises(ab.Refused) as e:
            self.session()
        self.assertEqual(e.exception.code, "busy")
        self.now[0] += ab.TAKEOVER_SEC + 1
        self.assertNotEqual(self.session(), sid)

    def test_unknown_paths_and_bad_bodies(self):
        sid = self.session()
        self.assertEqual(self.call("/eval", {}, sid)[0], 404)
        self.assertEqual(self.call("/open", ["x"], sid)[0], 400)
        self.assertEqual(self.call("/read", {}, sid)[1]["code"], "no_page")  # nothing opened yet


class CapsTest(Base):
    def test_opens_per_site_and_human_pace(self):
        sid = self.session()
        start = self.now[0]
        for i in range(ab.MAX_OPENS_PER_SITE):
            self.assertEqual(self.call("/open", {"url": f"https://www.zocdoc.com/p{i}"}, sid)[0], 200)
        status, ans = self.call("/open", {"url": "https://zocdoc.com/again"}, sid)
        self.assertEqual((status, ans["code"]), (429, "cap"))
        self.assertGreaterEqual(self.now[0] - start, ab.MIN_GAP_SEC * (ab.MAX_OPENS_PER_SITE - 1))  # it waited
        self.assertEqual(self.call("/open", {"url": "https://example.com/"}, sid)[0], 200)

    def test_hourly_call_cap(self):
        sid = self.session()
        self.d.calls.extend([self.now[0]] * ab.MAX_CALLS_PER_HOUR)
        self.assertEqual(self.call("/open", {"url": "https://example.com/"}, sid)[1]["code"], "cap")


class UrlTest(Base):
    def test_refused_urls_never_navigate(self):
        sid = self.session()
        for url in ("http://192.168.1.1/", "http://100.100.100.100/", "file:///Users/me/.ssh/id_rsa",
                    "chrome://settings", "https://accounts.google.com/ServiceLogin", "http://localhost:9222/json",
                    "https://myaccount.google.com/"):
            with self.subTest(url=url):
                status, _ = self.call("/open", {"url": url}, sid)
                self.assertIn(status, (400, 403))
        self.assertEqual(self.chrome.navigated, [])

    def test_a_redirect_to_sign_in_leaves_a_blank_tab(self):
        sid = self.session()
        self.chrome.landed = dict(PAGE, url="https://accounts.google.com/signin/v2")
        status, ans = self.call("/open", {"url": "https://example.com/"}, sid)
        self.assertEqual(ans["code"], "redirect")
        self.assertEqual(self.chrome.navigated[-1], "about:blank")


class PhaseOneRulesTest(Base):
    def click(self, **info):
        return ab.click_refusal(dict({"tag": "button", "text": ""}, **info))

    def test_clicks(self):
        self.assertIsNone(self.click(text="Show more results"))
        self.assertIsNone(self.click(text="Search", is_submit=True, form_search=True))
        self.assertIsNone(self.click(text="Next page"))
        for info in ({"text": "Book appointment"}, {"text": "Send message"}, {"text": "Delete"}, {"text": "Post review"},
                     {"text": "Submit"}, {"text": "Confirm"}, {"text": "Sign in"}, {"text": "Checkout"},
                     {"text": "Go", "is_submit": True, "form_search": False},
                     {"text": "x", "href": "https://shop.example.com/cart"}):
            with self.subTest(info=info):
                self.assertIsNotNone(self.click(**info))

    def test_fields(self):
        ok = {"tag": "input", "type": "search", "name": "q", "form_fields": 2}
        self.assertIsNone(ab.field_refusal(ok, "dermatologist"))
        for info, text in (({"tag": "textarea"}, "hi"), ({"tag": "div", "editable": True}, "hi"),
                           ({"tag": "input", "type": "password"}, "x"), ({"tag": "input", "type": "email"}, "x"),
                           ({"tag": "input", "type": "text", "name": "card-number"}, "x"),
                           ({"tag": "input", "type": "text", "form_fields": 7}, "x"),
                           ({"tag": "input", "type": "text", "form_textarea": True}, "x"),
                           (ok, "4111 1111 1111 1111")):
            with self.subTest(info=info):
                self.assertIsNotNone(ab.field_refusal(info, text))
        self.assertIsNone(ab.field_refusal(dict(ok, form_fields=7, form_search=True), "x"))

    def test_type_and_click_through_the_daemon(self):
        sid = self.session()
        self.call("/open", {"url": "https://www.zocdoc.com/"}, sid)
        self.assertEqual(self.call("/type", {"selector": "input[name=q]", "text": "dermatologist", "submit": True},
                                   sid)[0], 200)
        self.assertEqual(self.chrome.typed, [("dermatologist", True)])
        self.chrome.element_info = {"tag": "button", "text": "Book online", "type": ""}
        self.assertEqual(self.call("/click", {"target": "#book"}, sid)[0], 403)
        self.chrome.element_info = {"tag": "input", "type": "text", "field": "card"}
        self.assertEqual(self.call("/type", {"selector": "#n", "text": "4111 1111"}, sid)[0], 200)
        status, ans = self.call("/type", {"selector": "#n", "text": "1111 1111"}, sid)  # a card split over two calls
        self.assertEqual(status, 403)
        self.assertIn("card", ans["error"])
        for body in ({"selector": "#q", "text": ""}, {"selector": "#q", "text": "x" * 201},
                     {"selector": "#q", "text": "a\nb"}, {"selector": "", "text": "x"},
                     {"selector": "x" * 301, "text": "y"}):
            self.assertEqual(self.call("/type", body, sid)[0], 400, body)
        self.chrome.element_info = {"tag": "a", "text": "Dr. A", "href": "https://www.zocdoc.com/a"}
        self.assertEqual(self.call("/click", {"target": "1"}, sid)[0], 200)
        self.assertTrue(any("REFUSE" in ln for ln in self.lines))


class ProfileChromeTest(unittest.TestCase):
    def test_signed_in_profile_is_detected(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(ab.signed_in(d))
            state = {"profile": {"info_cache": {"Default": {"name": "Person 1", "user_name": ""}}}}
            (pathlib.Path(d) / "Local State").write_text(json.dumps(state))
            self.assertFalse(ab.signed_in(d))
            state["profile"]["info_cache"]["Default"]["user_name"] = "someone@gmail.com"
            (pathlib.Path(d) / "Local State").write_text(json.dumps(state))
            self.assertTrue(ab.signed_in(d))
            chrome = ab.Chrome(chrome=__file__, profile=d, launcher=lambda *a, **k: self.fail("launched"))
            with self.assertRaises(ab.Refused) as e:
                chrome.start()
            self.assertEqual(e.exception.code, "signed_in")

    def test_chrome_flags(self):
        args = ab.chrome_args(ab.CHROME, "/tmp/agent-profile", 41234, 41235)
        joined = " ".join(args)
        self.assertIn("--user-data-dir=/tmp/agent-profile", args)
        self.assertIn("--remote-debugging-port=41234", args)
        self.assertIn("--proxy-server=http://127.0.0.1:41235", args)
        self.assertIn("--proxy-bypass-list=<-loopback>", args)
        self.assertIn("--disable-sync", args)
        for bad in ("--remote-debugging-port=0", "--remote-debugging-pipe", "--enable-automation", "--headless",
                    "--remote-allow-origins", "--remote-debugging-address", "--no-sandbox", "Default"):
            self.assertNotIn(bad, joined)

    def test_devtools_must_be_local(self):
        for url in ("ws://10.0.0.5:9222/devtools/browser/x", "wss://127.0.0.1:9222/x", "ws://example.com:1/x"):
            with self.assertRaises(OSError):
                ab.WebSocket(url, connect=lambda *a, **k: self.fail("connected"))


class WebSocketTest(unittest.TestCase):
    def test_frames_round_trip_and_pings_are_answered(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        ws = ab.WebSocket.__new__(ab.WebSocket)
        ws.sock, ws.buf, ws.send_lock = a, b"", threading.Lock()
        big = "x" * 70000

        def unmasked(opcode, payload, fin=True):
            n = len(payload)
            head = bytes([(0x80 if fin else 0) | opcode])
            head += bytes([n]) if n < 126 else bytes([126]) + n.to_bytes(2, "big") if n < 65536 else \
                bytes([127]) + n.to_bytes(8, "big")
            return head + payload
        b.sendall(unmasked(9, b"hi") + unmasked(1, b'{"id": 1', fin=False) + unmasked(0, b"}"))
        self.assertEqual(ws.recv(), '{"id": 1}')
        pong = b.recv(100)
        self.assertEqual(pong[0], 0x8A)  # FIN + pong, masked
        b.sendall(unmasked(1, big.encode()))
        self.assertEqual(ws.recv(), big)
        frame = ab.WebSocket.frame(1, b"abc", mask=b"\x01\x02\x03\x04")
        self.assertEqual(frame[:2], b"\x81\x83")
        self.assertEqual(bytes(x ^ frame[2 + i % 4] for i, x in enumerate(frame[6:])), b"abc")
        b.sendall(unmasked(8, b""))
        with self.assertRaises(OSError):
            ws.recv()


class FakeCDP:
    """Chrome's answers for one page load: Page.navigate, then a Document response and the load event."""

    def __init__(self, status, page):
        self.lock = threading.Condition()
        self.events, self.seq, self.closed, self.sent = [], 0, False, []
        self.status, self.page = status, page

    def mark(self):
        return self.seq

    def events_after(self, since):
        return [ev for n, ev in self.events if n > since]

    def call(self, method, params=None, session=None, timeout=None):
        self.sent.append(method)
        if method == "Page.navigate":
            for ev in ({"method": "Network.responseReceived", "params": {"type": "Document",
                                                                         "response": {"status": self.status}}},
                       {"method": "Page.loadEventFired", "params": {}}):
                self.seq += 1
                self.events.append((self.seq, dict(ev, sessionId=session)))
            return {"frameId": "f"}
        if method == "Runtime.evaluate":
            return {"result": {"value": self.page}}
        return {}


class ChromePageTest(unittest.TestCase):
    def chrome(self, status, page):
        c = ab.Chrome(chrome=__file__, profile=tempfile.gettempdir())
        c.cdp, c.session = FakeCDP(status, page), "S"
        return c

    def test_load_status_and_block_detection(self):
        import unittest.mock as m
        with m.patch.object(ab, "SETTLE_SEC", 0):
            c = self.chrome(200, {"url": "https://www.zocdoc.com/", "title": "Zocdoc", "text": "Find a doctor" * 200,
                                  "markers": []})
            self.assertEqual(c.navigate("https://www.zocdoc.com/"), 200)
            snap = c.snapshot(200)
            self.assertEqual((snap["title"], snap["blocked"]), ("Zocdoc", None))
            c = self.chrome(403, {"url": "https://www.zocdoc.com/", "title": "zocdoc.com", "text": "",
                                  "markers": ["DataDome bot check"]})
            status = c.navigate("https://www.zocdoc.com/")
            self.assertEqual(c.snapshot(status)["blocked"], "DataDome bot check")
            self.assertNotIn("Input.dispatchMouseEvent", c.cdp.sent)  # reading never clicks


class HttpTest(unittest.TestCase):
    """The real HTTP handler on 127.0.0.1 (the peer list says which client addresses are the host)."""

    def serve(self, peers):
        d = ab.Daemon({"token": TOKEN, "peers": peers}, FakeChrome(), sleep=lambda s: None)
        server = ab.http.server.ThreadingHTTPServer(("127.0.0.1", 0), ab.make_handler(d))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def post(self, base, path, body=b"{}", token=TOKEN, session=None):
        req = urllib.request.Request(base + path, data=body, method="POST",
                                     headers={"Authorization": f"Bearer {token}", **({"X-Session": session} if session else {})})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_token_session_and_body_checks(self):
        base = self.serve(["127.0.0.1"])
        self.assertEqual(self.post(base, "/session", token="wrong")[0], 401)
        status, ans = self.post(base, "/session")
        self.assertEqual(status, 200)
        self.assertEqual(self.post(base, "/open", json.dumps({"url": "https://example.com/"}).encode())[0], 401)
        self.assertEqual(self.post(base, "/open", b"not json", session=ans["session"])[0], 400)
        self.assertEqual(self.post(base, "/open", b"{" + b" " * ab.MAX_BODY + b"}", session=ans["session"])[0], 413)
        status, page = self.post(base, "/open", json.dumps({"url": "https://example.com/"}).encode(),
                                 session=ans["session"])
        self.assertEqual((status, page["title"]), (200, "Zocdoc"))

    def test_other_peers_get_nothing(self):
        base = self.serve(["100.64.0.7"])
        with self.assertRaises((urllib.error.URLError, ConnectionError, OSError)):
            self.post(base, "/session")


class ConfigTest(unittest.TestCase):
    def test_config_rules_and_configure(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "c.json"
            good = {"listen": "100.64.0.2", "port": 8788, "peers": ["100.64.0.7"], "token": TOKEN}
            for bad in ({**good, "listen": "0.0.0.0"}, {**good, "peers": ["192.168.1.9"]}, {**good, "port": 80},
                        {**good, "token": "short"}, {**good, "chrome": "relative/chrome"}):
                p.write_text(json.dumps(bad))
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    ab.load_config(p)
            ab.configure(str(p), "100.64.0.2", 8788, "100.64.0.7", TOKEN)
            self.assertEqual(ab.load_config(p), good)
            self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")
            with self.assertRaises(SystemExit):
                ab.configure(str(p), "192.168.1.2", 8788, "100.64.0.7", TOKEN)

    def test_install_script_copies_the_shared_modules(self):
        script = (ROOT / "laptop/agent-browser/agent-browser.sh").read_text()
        for f in ("agent_browser.py", "home_proxy.py", "sandbox_net.py", "web_rules.py"):
            self.assertIn(f, script)
        make = (ROOT / "Makefile").read_text()
        for target in ("agent-browser-install", "agent-browser-uninstall", "agent-browser-status", "agent-browser-reset"):
            self.assertIn(f"{target}:", make)


if __name__ == "__main__":
    unittest.main()
