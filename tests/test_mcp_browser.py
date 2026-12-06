"""Offline tests for the browser MCP server (host/mcp/servers/browser, docs/MCP.md "Browser"): URL and
address filtering, refused fields and clicks, bot-check detection, output truncation and cursors, and the
session's lifecycle against a fake Playwright. No network, no Chromium, no mcp package.

Run: make test   (or: python -m unittest discover -s tests)
"""

import asyncio
import base64
import contextvars
import os
import pathlib
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import support  # noqa: F401  (host/lib on sys.path, test isolation)
from support import ROOT

BROWSER_DIR = ROOT / "host/mcp/servers/browser"
sys.path.insert(0, str(BROWSER_DIR))
import browser_core as core  # noqa: E402
import browser_trace  # noqa: E402

PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))]


def proxy_auth(creds):
    """The Proxy-Authorization header line for start_proxy's credentials."""
    token = base64.b64encode(f"{creds['username']}:{creds['password']}".encode())
    return b"Proxy-Authorization: Basic " + token + b"\r\n"


def addrinfo(ip):
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return lambda *a, **k: [(fam, socket.SOCK_STREAM, 6, "", (ip, 443))]


class UrlTest(unittest.TestCase):
    def test_public_http_urls_pass(self):
        self.assertEqual(core.check_url("https://example.com/p?q=1"), "https://example.com/p?q=1")
        self.assertEqual(core.check_url("http://example.com:80/"), "http://example.com:80/")
        self.assertEqual(core.check_url("  www.example.com/item/42 "), "https://www.example.com/item/42")
        self.assertEqual(core.check_url("https://93.184.215.14/"), "https://93.184.215.14/")

    def test_other_schemes_are_refused(self):
        for url in ("file:///etc/passwd", "chrome://settings", "chrome-extension://abc/x.html", "javascript:alert(1)",
                    "data:text/html,hi", "ftp://example.com/", "view-source:https://example.com", "about:blank",
                    "ws://example.com/"):
            with self.subTest(url=url), self.assertRaises(core.Refused):
                core.check_url(url)

    def test_private_and_local_addresses_are_refused(self):
        for url in ("http://169.254.169.254/latest/meta-data/", "http://127.0.0.1/", "http://127.1/",
                    "http://0x7f000001/", "http://2130706433/", "http://0177.0.0.1/", "http://[::1]/",
                    "http://[fc00::1]/", "http://[fd00:ec2::254]/", "http://[fe80::1]/", "http://10.0.0.5/",
                    "http://172.16.5.4/", "http://192.168.1.1/", "http://100.64.0.1/", "http://0.0.0.0/",
                    "http://[::ffff:127.0.0.1]/", "http://[::ffff:a9fe:a9fe]/", "http://localhost/",
                    "http://app.localhost/", "http://instance-data/", "http://metadata.google.internal/",
                    "http://ip-10-0-0-1.us-west-2.compute.internal/", "http://printer.local/", "http://intranet/",
                    "https://LOCALHOST./"):
            with self.subTest(url=url), self.assertRaises(core.Refused):
                core.check_url(url)

    def test_credentials_odd_ports_and_junk_are_refused(self):
        for url in ("https://user:pw@example.com/", "https://user@example.com/", "https://example.com:8443/",
                    "http://example.com:22/", "https://example.com:99999/", "", "https://exa mple.com/",
                    "https://example.com/\x00", "https://example.com/" + "a" * 3000):
            with self.subTest(url=url), self.assertRaises(core.Refused):
                core.check_url(url)

    def test_dns_is_checked_before_opening(self):
        with mock.patch("socket.getaddrinfo", addrinfo("10.1.2.3")):
            why, denied = core.resolve_navigation("https://rebind.example.com/")
            self.assertIn("not a public address", why)
            self.assertTrue(denied)
        with mock.patch("socket.getaddrinfo", addrinfo("169.254.169.254")):
            self.assertTrue(core.resolve_navigation("http://evil.example.com/")[1])
        with mock.patch("socket.getaddrinfo", addrinfo("::1")):
            self.assertTrue(core.resolve_navigation("https://v6.example.com/")[1])
        with mock.patch("socket.getaddrinfo", lambda *a, **k: PUBLIC):
            self.assertEqual(core.resolve_navigation("https://example.com/"), (None, False))
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("nope")):
            why, denied = core.resolve_navigation("https://nx.example.com/")
            self.assertIn("can't resolve", why)
            self.assertFalse(denied)

    def test_subrequests_and_redirect_targets(self):
        r = core.request_refusal
        self.assertIsNone(r("https://cdn.example.com/app.js", "script"))
        self.assertIsNone(r("data:image/png;base64,AAAA", "image"))
        self.assertIsNone(r("blob:https://example.com/123", "fetch"))
        self.assertIn("private", r("http://10.0.0.1/admin", "xhr"))
        self.assertIn("private", r("http://169.254.169.254/latest/api/token", "fetch", True))
        self.assertIn("local", r("http://localhost:39101/mcp", "fetch"))
        self.assertIn("blocked", r("file:///etc/passwd", "document", True))
        self.assertIn("blocked", r("chrome://version", "document", True))
        self.assertIsNotNone(r("https://example.com/v.mp4", "media"))
        self.assertIn("checkout", r("https://shop.example.com/checkout/pay", "document", True, "POST"))
        self.assertIn("login", r("https://example.com/login", "document", True, "POST"))
        self.assertIsNone(r("https://example.com/search", "document", True, "POST"))
        self.assertIsNone(r("https://example.com/login", "document", True, "GET"))

    @mock.patch.object(core, "log", lambda msg: None)
    def test_the_proxy_is_sandbox_nets(self):
        """Chromium's traffic goes through sandbox_net.Proxy: a refused address never gets a connection."""
        refusals = []
        proxy, port, creds = core.start_proxy(refusals)
        auth = proxy_auth(creds)
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            with mock.patch("socket.getaddrinfo", addrinfo("127.0.0.1")):  # DNS answers with loopback
                s.sendall(b"CONNECT sneaky.example.com:443 HTTP/1.1\r\nHost: sneaky.example.com:443\r\n" + auth
                          + b"\r\n")
                reply = s.recv(200)
                s.close()
            self.assertTrue(reply.startswith(b"HTTP/1.1 403"))
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            s.sendall(b"GET http://example.com:8080/ HTTP/1.1\r\nHost: example.com\r\n" + auth + b"\r\n")
            self.assertTrue(s.recv(200).startswith(b"HTTP/1.1 403"))
            s.close()
            # another tab's context (or any local process) without this tab's credentials: nothing
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            s.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n"
                      b"Proxy-Authorization: Basic cmEteDp3cm9uZw==\r\n\r\n")
            self.assertTrue(s.recv(200).startswith(b"HTTP/1.1 407"))
            s.close()
        finally:
            proxy.stop()
        self.assertEqual(len(refusals), 3)
        self.assertEqual(proxy.max_connections, core.PROXY_CONNECTIONS)
        self.assertEqual(core.PROXY_CONNECTIONS, 128)  # per tab; MAX_CONTEXTS of them (server.json TasksMax)
        self.assertEqual(proxy.idle_timeout, core.PROXY_IDLE_SEC)
        self.assertTrue(proxy.log_each_busy)

    @mock.patch.object(core, "log", lambda msg: None)
    @mock.patch.object(core, "PROXY_IDLE_SEC", 0.4)
    def test_idle_tunnels_are_closed_and_free_their_slots(self):
        """Chromium's pooled, idle CONNECT tunnels used to hold every slot until new hosts failed."""
        up = socket.socket()
        up.bind(("127.0.0.1", 0))
        up.listen(8)
        self.addCleanup(up.close)
        upstream = []

        def accept():
            while True:
                try:
                    upstream.append(up.accept()[0])
                except OSError:
                    return
        threading.Thread(target=accept, daemon=True).start()
        refusals = []
        proxy, port, creds = core.start_proxy(refusals, 2, resolver=lambda h, p: [(socket.AF_INET, up.getsockname())])
        self.addCleanup(proxy.stop)

        def tunnel():
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            self.addCleanup(s.close)
            s.sendall(b"CONNECT a.example.com:443 HTTP/1.1\r\n" + proxy_auth(creds) + b"\r\n")
            try:
                return s, s.recv(200)
            except ConnectionResetError:  # refused with our request unread: what Chromium sees
                return s, b""

        held = [tunnel() for _ in range(2)]
        self.assertTrue(all(reply.startswith(b"HTTP/1.1 200") for _, reply in held))
        s, reply = tunnel()  # full: closed at once, and the browser hears about it
        self.assertEqual(reply, b"")
        self.assertEqual(proxy.busy, 1)
        self.assertTrue(any("connection limit" in r for r in refusals), refusals)
        for s, _ in held:  # idle for PROXY_IDLE_SEC: the proxy closes them
            self.assertEqual(s.recv(1), b"")
        for _ in range(50):
            if proxy.idle_closed == 2:
                break
            time.sleep(0.05)
        self.assertEqual(proxy.idle_closed, 2)
        s, reply = tunnel()
        self.assertTrue(reply.startswith(b"HTTP/1.1 200"), reply)
        s.sendall(b"x")  # traffic keeps a tunnel open past the idle time
        for _ in range(4):
            time.sleep(0.2)
            s.sendall(b"x")
        upstream[-1].settimeout(2)
        got = b""
        while len(got) < 5:
            got += upstream[-1].recv(10)
        self.assertEqual(got, b"xxxxx")  # all relayed: the tunnel was never cut
        refusals.clear()
        tunnel(), tunnel()  # full again: logged again, not only the first time ever
        self.assertTrue(any("connection limit" in r for r in refusals), refusals)


class FieldAndClickTest(unittest.TestCase):
    def field(self, **kw):
        info = {"tag": "input", "type": "text", "autocomplete": "", "name": "q", "id": "", "aria_label": "Search",
                "placeholder": "", "editable": False, "form_sensitive": False}
        info.update(kw)
        return info

    def test_search_boxes_and_filters_are_fine(self):
        for f in (self.field(), self.field(type="search"), self.field(type="number", name="min_price"),
                  self.field(tag="textarea", type=""), self.field(tag="div", type="", editable=True),
                  self.field(type="date", name="checkin")):
            with self.subTest(f=f):
                self.assertIsNone(core.field_refusal(f, "running shoes"))

    def test_passwords_cards_and_logins_are_refused(self):
        for f in (self.field(type="password"), self.field(type="PASSWORD"),
                  self.field(autocomplete="cc-number"), self.field(autocomplete="billing cc-exp"),
                  self.field(autocomplete="cc-csc"), self.field(autocomplete="current-password"),
                  self.field(autocomplete="one-time-code"), self.field(autocomplete="username"),
                  self.field(type="email"), self.field(type="tel"), self.field(name="cardnumber"),
                  self.field(id="cvv"), self.field(name="password_confirm"), self.field(aria_label="Security code"),
                  self.field(placeholder="Email address"), self.field(name="login"),
                  self.field(form_sensitive=True), self.field(type="hidden"), self.field(type="file"),
                  self.field(tag="button", type="submit")):
            with self.subTest(f=f):
                self.assertIsNotNone(core.field_refusal(f, "x"))

    def test_card_numbers_are_refused_as_text(self):
        self.assertTrue(core.luhn_card("4111 1111 1111 1111"))
        self.assertTrue(core.luhn_card("4111-1111-1111-1111"))
        self.assertFalse(core.luhn_card("4111 1111 1111 1112"))
        self.assertFalse(core.luhn_card("iphone 15 pro 256gb"))
        for text in ("4111.1111.1111.1111", "4111/1111/1111/1111", "4111_1111_1111_1111", "4111,1111;1111:1111",
                     "card 4111 1111 1111 1111 exp 12/27 cvv 123", "4111x1111y1111z1111", "４１１１１１１１１１１１１１１１"):
            self.assertTrue(core.luhn_card(text), text)
        self.assertFalse(core.luhn_card("flights SFO HNL 2026-12-02"))
        # other digits in front of or behind the card: whole groups, or glued on
        for text in ("1 4111 1111 1111 1111", "order 12 4111111111111111", "4111 1111 1111 1111 99",
                     "124111111111111111", "41111111111111119", "ref 9 378282246310005", "5555555555554444 0 1",
                     "７ ４１１１１１１１１１１１１１１１", "1 2 3 6011 1111 1111 1117"):
            self.assertTrue(core.luhn_card(text), text)
        # ordinary numbers stay fine: no card prefix inside a long one, no Luhn match in the groups
        for text in ("order 12 4111111111111112", "1 4111 1111 1111 1112", "tracking 9400100000000000000000",
                     "ISBN 978-0-306-40615-7", "call 415 555 1234 or 650 555 9876", "12345678901234567890",
                     "2026-12-02 10:30 2 adults 1 child", "00000000000000000000000000"):
            self.assertFalse(core.luhn_card(text), text)
        self.assertTrue(core.split_card(["4111 1111"], "1111 1111"))
        self.assertTrue(core.split_card(["4111", "1111", "1111"], "1111"))
        self.assertFalse(core.split_card(["4111", "1111", "1111"], "1112"))
        self.assertFalse(core.split_card([], "tent"))
        self.assertIn("card", core.field_refusal(self.field(), "4111111111111111"))

    def test_clicks(self):
        ok = {"tag": "a", "type": "", "text": "Next page", "href": "https://example.com/list?page=2"}
        self.assertIsNone(core.click_refusal(ok))
        self.assertIsNone(core.click_refusal({"tag": "button", "text": "Show more", "is_submit": False}))
        self.assertIsNone(core.click_refusal({"tag": "button", "text": "Search", "is_submit": True,
                                              "form_action": "https://example.com/search"}))
        for info in ({"text": "Add to Cart"}, {"text": "Buy Now"}, {"text": "Proceed to checkout"},
                     {"text": "Place your order"}, {"text": "Sign in"}, {"text": "Log in"}, {"id": "login-button"},
                     {"aria_label": "Pay with card"}, {"text": "Subscribe"}, {"text": "Create an account"},
                     {"text": "Cart", "href": "https://shop.example.com/cart"},
                     {"text": "Go", "href": "https://shop.example.com/checkout/step1"},
                     {"text": "Mail us", "href": "mailto:a@example.com"},
                     {"text": "Admin", "href": "http://192.168.0.1/"},
                     {"text": "Continue", "is_submit": True, "form_sensitive": True},
                     {"text": "Continue", "is_submit": True, "form_action": "https://example.com/payment"}):
            with self.subTest(info=info):
                self.assertIsNotNone(core.click_refusal(info))


class BlockTest(unittest.TestCase):
    def test_challenge_pages(self):
        self.assertIn("Cloudflare", core.detect_block(403, "Just a moment...", "Checking your browser",
                                                      ["Cloudflare bot check"]))
        self.assertIsNotNone(core.detect_block(403, "Just a moment...", "Enable JavaScript and cookies to continue"))
        self.assertIsNotNone(core.detect_block(200, "Attention Required! | Cloudflare", "Sorry, you have been blocked"))
        self.assertIsNotNone(core.detect_block(403, "Access Denied", "You don't have permission to access"))
        self.assertIsNotNone(core.detect_block(200, "Amazon.com", "Type the characters you see", ["Amazon CAPTCHA"]))
        self.assertIsNotNone(core.detect_block(200, "", "Press & Hold to confirm you are a human", []))
        self.assertIn("429", core.detect_block(429, "Shop", "x" * 5000))
        self.assertIsNotNone(core.detect_block(200, "Verify", "please solve", ["CAPTCHA"]))

    def test_normal_pages_are_not_blocks(self):
        long = "Price $19.99. In stock. " * 300
        self.assertIsNone(core.detect_block(200, "Widget - Shop", long))
        self.assertIsNone(core.detect_block(200, "Contact us", long + " protected by reCAPTCHA", ["CAPTCHA"]))
        self.assertIsNone(core.detect_block(200, "Captcha solving services compared", long))
        self.assertIsNone(core.detect_block(404, "Not found", "This page doesn't exist."))

    def test_bare_403_pages_are_blocks(self):
        # flyertalk.com/forum/ on the AWS address: HTTP 403, body "403 Unauthorized", nothing else
        self.assertEqual(core.detect_block(403, "", "403 Unauthorized"), "block page (HTTP 403)")
        self.assertIsNotNone(core.detect_block(403, "403 Forbidden", "Forbidden\nnginx"))
        self.assertIsNotNone(core.detect_block(403, "", ""))  # an empty 403
        self.assertIsNotNone(core.detect_block(403, "Error", "You are not authorized to view this page."))

    def test_403_with_content_or_other_statuses_are_not_bare_blocks(self):
        long = "Members only. " + "Lots of forum text here. " * 40
        self.assertIsNone(core.detect_block(403, "Private forum", long))  # a real page that happens to be 403
        self.assertIsNone(core.detect_block(403, "Members", "This thread is for members. Log in to read it."))
        self.assertIsNone(core.detect_block(200, "403 Unauthorized", "403 Unauthorized"))  # no 403 status
        self.assertIsNone(core.detect_block(401, "", "401 Unauthorized"))  # a login prompt, not a bot check
        self.assertIsNone(core.detect_block(404, "", "404 Forbidden fruit"))

    def test_message_names_the_site_and_says_no_retry(self):
        msg = core.blocked_message("https://www.example.com/x", "Cloudflare bot check")
        self.assertTrue(msg.startswith("Blocked by site: www.example.com"))
        self.assertIn("Not retried", msg)


class OutputTest(unittest.TestCase):
    def snap(self, text, sid=3):
        return core.Snapshot(sid, "https://example.com/p", "Title\nwith newline", 200, text)

    def test_chunks_and_cursor(self):
        text = "\n".join(f"line {i} " + "x" * 50 for i in range(1000))
        s = self.snap(text)
        out = core.render(s, 0, 2000)
        self.assertTrue(out.startswith(core.UNTRUSTED))
        self.assertIn("Title: Title with newline", out)
        self.assertIn(f"<<<page-text {s.boundary}>>>", out)
        self.assertIn(f"<<<end page-text {s.boundary}>>>", out)
        body = out.split(f"<<<page-text {s.boundary}>>>\n", 1)[1].split("\n<<<end page-text", 1)[0]
        self.assertLessEqual(len(body), 2000)
        self.assertTrue(body.endswith("x"))  # cut at a line break, not mid-word
        sid, offset = core.parse_cursor(out.rsplit('cursor="', 1)[1].split('"', 1)[0])
        self.assertEqual((sid, offset), (3, len(body) + 1))
        rest = core.render(s, offset, core.MAX_CHUNK)
        self.assertIn(f"characters {offset}-", rest)
        last = core.render(s, len(s.text) - 10, 2000)
        self.assertIn("End of the page text.", last)
        self.assertNotIn("More:", last)

    def test_limits(self):
        s = self.snap("y" * (core.MAX_TEXT + 5000))
        self.assertEqual(len(s.text), core.MAX_TEXT)
        self.assertEqual(core.clamp_chars(10 ** 9), core.MAX_CHUNK)
        self.assertEqual(core.clamp_chars(1), 500)
        self.assertEqual(core.clamp_chars("junk"), core.CHUNK)
        out = core.render(s, 0, 10 ** 9)
        self.assertLess(len(out), core.MAX_CHUNK + 1000)

    def test_text_is_cleaned_and_markers_unguessable(self):
        s = self.snap("a\x1b[31mred\x00\n\n\n\n\nb   \nc")
        self.assertEqual(s.text, "a [31mred\n\nb\nc")
        self.assertNotEqual(self.snap("x").boundary, self.snap("x").boundary)
        with self.assertRaises(core.Refused):
            core.parse_cursor("next")

    def test_links_list_is_capped(self):
        links = [[i, f"link {i}\n", f"https://example.com/{i}" + "z" * 500] for i in range(1, 400)]
        out = core.render_links("https://example.com/", links, "abcd")
        self.assertTrue(out.startswith(core.UNTRUSTED))
        self.assertIn("[1] link 1 -> https://example.com/1", out)
        self.assertIn("list cut", out)
        self.assertLess(len(out), core.MAX_CHUNK + 1000)


# --- a fake Playwright ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status):
        self.status = status


class FakeLocator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector
        self.first = self

    async def count(self):
        return 1 if self.selector in self.page.elements else 0

    async def evaluate(self, js):
        return self.page.elements[self.selector]

    async def click(self, timeout=None):
        self.page.actions.append(("click", self.selector))
        if self.page.on_click:
            self.page.on_click(self.selector)

    async def fill(self, text, timeout=None):
        self.page.actions.append(("fill", self.selector, text))

    async def press(self, key, timeout=None):
        self.page.actions.append(("press", self.selector, key))
        self.page.url = "https://example.com/search?q=shoes"


class FakePage:
    def __init__(self, ctx):
        self.ctx, self.url, self.closed = ctx, "about:blank", False
        self.elements, self.actions, self.on_click = {}, [], None
        self.title, self.text, self.markers, self.status = "Shop", "Widget $19.99 in stock", [], 200
        self.links = [[1, "Next page", "https://example.com/p2"], [2, "Add to cart", "https://example.com/cart/add"]]

    def is_closed(self):
        return self.closed

    async def goto(self, url, wait_until=None, timeout=None):
        self.url = url
        return FakeResponse(self.status)

    async def wait_for_load_state(self, state=None, timeout=None):
        return None

    async def evaluate(self, js, arg=None):
        if js == core.TEXT_JS:
            return {"title": self.title, "url": self.url, "text": self.text, "markers": self.markers}
        if js == core.LINKS_JS:
            for n, text, _ in self.links:
                self.elements[f'[data-ra-link="{n}"]'] = {"tag": "a", "text": text, "href": self.links[n - 1][2]}
            return self.links[:arg]
        return 2000  # scrollHeight

    def locator(self, selector):
        return FakeLocator(self, selector)

    async def screenshot(self, path, **kw):
        self.ctx.shots.append(kw)
        pathlib.Path(path).write_bytes(b"\x89PNG fake")

    async def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, kw):
        self.kw, self.handlers, self.routes, self.pages, self.shots, self.closed = kw, {}, [], [], [], False

    def set_default_timeout(self, ms):
        self.timeout = ms

    def set_default_navigation_timeout(self, ms):
        self.nav_timeout = ms

    async def route(self, pattern, handler):
        self.routes.append((pattern, handler))

    def on(self, event, handler):
        self.handlers[event] = handler

    async def new_page(self):
        p = FakePage(self)
        self.pages.append(p)
        if "page" in self.handlers:
            self.handlers["page"](p)
        return p

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, kw):
        self.launch_kw, self.contexts, self.closed = kw, [], False

    def is_connected(self):
        return not self.closed

    async def new_context(self, **kw):
        c = FakeContext(kw)
        self.contexts.append(c)
        return c

    async def close(self):
        self.closed = True


class FakePlaywright:
    def __init__(self):
        self.browsers, self.stopped = [], False
        self.chromium = self

    async def launch(self, **kw):
        b = FakeBrowser(kw)
        self.browsers.append(b)
        return b

    async def stop(self):
        self.stopped = True


class FakeProxy:
    stopped = False
    busy = 0

    def stop(self):
        self.stopped = True


class FakeRoute:
    def __init__(self, url, resource_type="document", nav=False, method="GET"):
        self.request = mock.Mock(url=url, resource_type=resource_type, method=method)
        self.request.is_navigation_request.return_value = nav
        self.result = None

    async def abort(self, code=None):
        self.result = ("abort", code)

    async def continue_(self):
        self.result = ("continue",)


class SessionTest(unittest.TestCase):
    def setUp(self):
        quiet = mock.patch.object(core, "log", lambda msg: None)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.outbox = pathlib.Path(self.tmp.name) / "outbox"
        self.pws, self.proxies, self.now = [], [], [1000.0]

        async def launcher():
            pw = FakePlaywright()
            self.pws.append(pw)
            return pw

        def proxy_starter(refusals, max_connections, *, on_decision=None):
            p = FakeProxy()
            p.max_connections = max_connections
            self.proxies.append(p)
            return p, 41234, {"username": f"ra-{len(self.proxies)}", "password": "pw"}

        self.sandbox = [None]  # what the sandbox check finds (None: on)

        def sandbox_check():
            out = self.sandbox[0]
            return out() if callable(out) else out

        self.client = ""  # the MCP session calls come from (core.LOCAL)
        self.s = core.Browser("/opt/chromium/chrome-headless-shell", self.outbox, launcher=launcher,
                              proxy_starter=proxy_starter, clock=lambda: self.now[0],
                              resolver=lambda url: (None, False), sandbox_check=sandbox_check)

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, tool, *args, client=None, trace_id=None):
        return asyncio.run(self._call(tool, *args, client=client, trace_id=trace_id))

    async def _call(self, tool, *args, client=None, trace_id=None):
        client = self.client if client is None else client
        if trace_id is None:
            out = await self.s.call(client, tool, *args)
        else:
            headers = {"mcp-session-id": client or core.LOCAL, browser_trace.TRACE_HEADER: trace_id}
            ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers=headers)))
            out = await browser_trace.call(ctx, self.s, tool, *args)
        if self.s.idle_task:
            self.s.idle_task.cancel()
            self.s.idle_task = None
        return out

    def tab(self, client=None):
        return self.s.tabs[(self.client if client is None else client) or core.LOCAL]

    def page(self, client=None):
        return self.tab(client).page

    async def _ready_tab(self, client=None):
        tab = await self.s._tab((self.client if client is None else client) or core.LOCAL, True)
        await tab.ensure()
        self.s.idle_task.cancel()
        self.s.idle_task = None
        return tab

    def test_lazy_start_with_a_fresh_locked_down_profile(self):
        self.assertEqual(self.pws, [])  # nothing runs until the first call
        out = self.call("open", "https://example.com/item")
        self.assertIn("Widget $19.99 in stock", out)
        self.assertTrue(out.startswith(core.UNTRUSTED))
        launch = self.pws[0].browsers[0].launch_kw
        self.assertEqual(launch["executable_path"], "/opt/chromium/chrome-headless-shell")
        self.assertEqual(launch["proxy"], {"server": "http://127.0.0.1:41234"})  # no credentials: nothing gets through
        self.assertEqual(self.proxies[0].max_connections, core.FALLBACK_PROXY_CONNECTIONS)
        self.assertTrue(launch["headless"])
        self.assertIs(launch["chromium_sandbox"], True)  # Playwright adds --no-sandbox only when this is False
        self.assertFalse(set(launch["args"]) & set(core.SANDBOX_OFF_FLAGS))
        self.assertNotIn("user_data_dir", launch)  # launch(), not launch_persistent_context(): nothing kept
        self.assertIn("--disable-extensions", launch["args"])
        self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", launch["args"])
        ctx = self.pws[0].browsers[0].contexts[0]
        self.assertFalse(ctx.kw["accept_downloads"])
        self.assertEqual(ctx.kw["service_workers"], "block")
        self.assertEqual(ctx.kw["permissions"], [])
        self.assertEqual(ctx.nav_timeout, core.PAGE_TIMEOUT_MS)
        self.assertEqual(ctx.routes[0][0], "**/*")
        # the context's own proxy, with its own credentials
        self.assertEqual(ctx.kw["proxy"], {"server": "http://127.0.0.1:41234", "username": "ra-2", "password": "pw"})
        self.assertEqual(self.proxies[1].max_connections, core.PROXY_CONNECTIONS)

    def test_route_handler_aborts_refused_requests(self):
        self.call("open", "https://example.com/")
        handler = self.pws[0].browsers[0].contexts[0].routes[0][1]
        for url, nav, method, rtype, want in (
                ("https://cdn.example.com/a.js", False, "GET", "script", "continue"),
                ("http://169.254.169.254/latest/meta-data/", False, "GET", "fetch", "abort"),
                ("http://127.0.0.1:39101/mcp", False, "POST", "fetch", "abort"),
                ("file:///etc/passwd", True, "GET", "document", "abort"),
                ("https://shop.example.com/checkout", True, "POST", "document", "abort")):
            r = FakeRoute(url, rtype, nav, method)
            asyncio.run(handler(r))
            self.assertEqual(r.result[0], want, url)

    def test_route_refusals_are_deduplicated_during_a_tool_call(self):
        self.call("open", "https://example.com/")
        handler = self.pws[0].browsers[0].contexts[0].routes[0][1]
        page = self.page()
        original_goto = page.goto
        events = []
        self.s.spool = lambda kind, **fields: events.append((kind, fields))

        async def goto(*args, **kwargs):
            for url, resource in (("file:///synthetic/one", "document"),
                                  ("file:///synthetic/two", "document"),
                                  ("https://example.com/synthetic/video", "media")):
                route = FakeRoute(url, resource, False, "GET")
                # Playwright's callback can run outside the request's context.
                await asyncio.create_task(handler(route), context=contextvars.Context())
                self.assertEqual(route.result[0], "abort")
            return await original_goto(*args, **kwargs)

        page.goto = goto
        headers = {"mcp-session-id": core.LOCAL, browser_trace.TRACE_HEADER: "t_aaaaaaaa"}
        ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers=headers)))
        asyncio.run(browser_trace.call(ctx, self.s, "open", "https://example.com/"))
        asyncio.run(handler(FakeRoute("file:///synthetic/idle", "document", False, "GET")))
        self.assertEqual(events, [("call", {"tool": "browser_open", "reason": "request_policy",
                                           "trace_id": "t_aaaaaaaa"})])

    def test_proxy_reports_denied_subrequests_and_excludes_connection_failures(self):
        self.call("open", "https://example.com/")
        tab, page = self.tab(), self.page()
        events = []
        self.s.spool = lambda kind, **fields: events.append((kind, fields))

        # An unused local test port fails on connect. The upstream lookup represents a public site.
        with socket.socket() as upstream:
            upstream.bind(("127.0.0.1", 0))

            def resolve(host, port):
                if host == "denied.example":
                    raise PermissionError("non-public upstream")
                return [(socket.AF_INET, upstream.getsockname())]

            proxy, port, creds = core.start_proxy(tab.refusals, resolver=resolve, on_decision=tab._proxy_decision)
            self.addCleanup(proxy.stop)

            def connect(host):
                with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
                    s.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n".encode() + proxy_auth(creds) + b"\r\n")
                    return s.recv(512).split(b" ")[1]

            async def unreachable(*args, **kwargs):
                self.assertEqual(await asyncio.to_thread(connect, "public.example"), b"502")
                raise RuntimeError("net::ERR_TUNNEL_CONNECTION_FAILED")

            page.goto = unreachable
            self.assertIn("connection failed", self.call("open", "https://public.example/"))
            self.assertEqual(events, [])

            async def with_denied_subrequests(url, **kwargs):
                for _ in range(2):
                    self.assertEqual(await asyncio.to_thread(connect, "denied.example"), b"403")
                page.url = url
                return FakeResponse(200)

            page.goto = with_denied_subrequests
            headers = {"mcp-session-id": core.LOCAL, browser_trace.TRACE_HEADER: "t_aabbccdd"}
            ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers=headers)))
            answer = asyncio.run(browser_trace.call(ctx, self.s, "open", "https://public.example/"))
            self.assertTrue(answer.startswith(core.UNTRUSTED))
            self.assertEqual(connect("denied.example"), b"403")  # no active tool
            self.assertEqual(events, [("call", {"tool": "browser_open", "reason": "proxy_policy",
                                               "trace_id": "t_aabbccdd"})])

    def test_a_full_proxy_is_named_not_a_generic_reset(self):
        self.call("open", "https://example.com/")
        page, proxy = self.page(), self.tab().proxy

        async def reset(url, wait_until=None, timeout=None):
            proxy.busy += 1
            raise RuntimeError("Page.goto: net::ERR_CONNECTION_RESET at https://onthesnow.example/")
        page.goto = reset
        out = self.call("open", "https://onthesnow.example/")
        self.assertIn(f"limit of {core.PROXY_CONNECTIONS} open connections", out)
        self.assertIn("browser_close", out)

        async def partial(url, wait_until=None, timeout=None):
            proxy.busy += 1
            page.url = url
            return FakeResponse(200)
        page.goto = partial
        out = self.call("open", "https://example.com/ads")
        self.assertIn("Widget", out)
        self.assertIn("connection limit was reached", out)

        async def fine(url, wait_until=None, timeout=None):  # an earlier call's refusals don't count
            page.url = url
            return FakeResponse(200)
        page.goto = fine
        self.assertNotIn("connection limit", self.call("open", "https://example.com/"))

    def test_refused_urls_never_start_the_browser(self):
        out = self.call("open", "http://169.254.169.254/latest/meta-data/")
        self.assertIn("private or local", out)
        events = []
        self.s.spool = lambda kind, **fields: events.append(fields["reason"])
        self.s.resolver = core.resolve_navigation
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("no answer")):
            self.assertIn("can't resolve", self.call("open", "https://nx.example.com/"))
        self.assertEqual(events, [])
        with mock.patch("socket.getaddrinfo", addrinfo("10.0.0.1")):
            self.assertIn("not a public address", self.call("open", "https://rebind.example.com/"))
        self.assertEqual(events, ["resolve_policy"])
        self.assertEqual(self.pws, [])

    def test_read_with_cursor_and_stale_cursor(self):
        asyncio.run(self._open_long())
        first = self.call("open", "https://example.com/long")
        cursor = first.rsplit('cursor="', 1)[1].split('"', 1)[0]
        more = self.call("read", cursor)
        self.assertIn(f"characters {cursor.split(':')[1]}-", more)
        self.call("open", "https://example.com/other")
        self.assertIn("earlier page", self.call("read", cursor))
        self.assertIn("Fresh copy", self.call("read", ""))

    async def _open_long(self):
        (await self._ready_tab()).page.text = "word " * 10000

    def test_tools_need_an_open_page(self):
        for fn, args in (("read", ("1:0",)), ("list_links", ()), ("click", ("1",)),
                         ("type", ("#q", "x")), ("screenshot", ())):
            self.assertIn("browser_open first", self.call(fn, *args))

    def test_links_and_clicks(self):
        self.call("open", "https://example.com/")
        out = self.call("list_links")
        self.assertIn("[1] Next page -> https://example.com/p2", out)
        self.page().on_click = lambda sel: setattr(self.page(), "url", "https://example.com/p2")
        out = self.call("click", "1")
        self.assertIn("now on a new page", out)
        self.assertIn(("click", '[data-ra-link="1"]'), self.page().actions)
        self.assertIn("No link [2]", self.call("click", "2"))  # numbers are per listing
        self.call("list_links")
        out = self.call("click", "2")
        self.assertIn("Not clicking", out)
        self.assertNotIn(("click", '[data-ra-link="2"]'), self.page().actions)
        self.assertIn("No link [9]", self.call("click", "9"))
        self.assertIn("Nothing on the page matches", self.call("click", "#missing"))

    def test_typing(self):
        self.call("open", "https://example.com/")
        p = self.page()
        p.elements["#q"] = {"tag": "input", "type": "search", "name": "q", "form_sensitive": False}
        p.elements["#pw"] = {"tag": "input", "type": "password", "name": "pw"}
        p.elements["#cc"] = {"tag": "input", "type": "text", "autocomplete": "cc-number"}
        self.assertIn("Not submitted", self.call("type", "#q", "shoes"))
        out = self.call("type", "#q", "shoes", True)
        self.assertIn("Typed and pressed Enter", out)
        self.assertIn(("press", "#q", "Enter"), p.actions)
        for sel in ("#pw", "#cc"):
            self.assertIn("Not typing there", self.call("type", sel, "hunter2"))
            self.assertFalse([a for a in p.actions if a[1] == sel])
        self.assertIn("At most", self.call("type", "#q", "x" * (core.MAX_TYPE + 1)))

    def test_card_split_over_typing_calls_is_refused(self):
        self.call("open", "https://example.com/")
        p = self.page()
        p.elements["#a"] = {"tag": "input", "type": "text", "name": "a", "field": "f1"}
        p.elements["input[name=a]"] = {"tag": "input", "type": "text", "name": "a", "field": "f1"}  # same field
        p.elements["#b"] = {"tag": "input", "type": "text", "name": "b", "field": "f2"}
        self.assertIn("Not submitted", self.call("type", "#a", "4111 1111"))
        self.assertIn("Not submitted", self.call("type", "#b", "1111 1111"))  # another field: alone
        out = self.call("type", "input[name=a]", "1111.1111")
        self.assertIn("together with what was typed into this field before", out)
        self.assertNotIn(("fill", "input[name=a]", "1111.1111"), p.actions)
        self.call("open", "https://example.com/")  # a new page starts afresh
        self.assertIn("Not submitted", self.call("type", "#a", "1111 1111"))

    def test_blocked_by_site(self):
        asyncio.run(self._prepare_block())
        out = self.call("open", "https://www.example.com/item")
        self.assertTrue(out.startswith("Blocked by site: www.example.com"))
        self.assertNotIn("Checking your browser", out)

    async def _prepare_block(self):
        page = (await self._ready_tab()).page
        page.title, page.text, page.status = "Just a moment...", "Checking your browser", 403

    def test_screenshots_are_readable_and_pruned(self):
        self.call("open", "https://example.com/")
        self.outbox.mkdir(parents=True)
        for i in range(core.MAX_SCREENSHOTS + 3):
            old = self.outbox / f"browser-{self.tab().tag}-old-{i:02d}.png"  # this session's
            old.write_bytes(b"x")
            os.utime(old, (i, i))
        for i in range(core.MAX_SCREENSHOTS_TOTAL):
            other = self.outbox / f"browser-0th3r5e5-old-{i:02d}.png"  # another session's, older still
            other.write_bytes(b"x")
            os.utime(other, (i - 1000, i - 1000))
        out = self.call("screenshot", True)
        path = pathlib.Path(out.split("Screenshot saved: ", 1)[1].split(" (", 1)[0])
        self.assertTrue(path.is_file())
        self.assertTrue(path.name.startswith(f"browser-{self.tab().tag}-"))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        self.assertEqual(len(list(self.outbox.glob(f"browser-{self.tab().tag}-*.png"))), core.MAX_SCREENSHOTS)
        self.assertEqual(len(list(self.outbox.glob("browser-*.png"))), core.MAX_SCREENSHOTS_TOTAL)
        self.assertEqual(len(list(self.outbox.glob("browser-0th3r5e5-*.png"))),
                         core.MAX_SCREENSHOTS_TOTAL - core.MAX_SCREENSHOTS)  # the oldest went first
        shot = self.pws[0].browsers[0].contexts[0].shots[-1]
        self.assertTrue(shot["full_page"])
        self.assertLessEqual(shot["clip"]["height"], core.MAX_SCREENSHOT_HEIGHT)
        self.assertIn("untrusted", out)

    def test_idle_close_and_restart(self):
        async def scenario():
            await self.s.call("", "open", "https://example.com/")
            with mock.patch.object(core, "IDLE_POLL_SEC", 0):
                self.now[0] += core.IDLE_CLOSE_SEC - 1
                await asyncio.sleep(0.01)
                self.assertIsNotNone(self.s.browser)
                self.now[0] += 2
                await asyncio.wait_for(self.s.idle_task, 1)
            self.assertIsNone(self.s.browser)
            self.assertTrue(self.pws[0].stopped)
            self.assertTrue(self.proxies[0].stopped)
            self.assertEqual(self.s.tabs, {})
            await self.s.call("", "open", "https://example.com/")  # starts again, fresh
            self.assertEqual(len(self.pws), 2)
            self.s.idle_task.cancel()
        asyncio.run(scenario())

    def test_close_and_crash(self):
        self.assertEqual(core.NOTHING_OPEN, self.call("close_tool"))
        self.assertEqual(self.pws, [])
        self.call("open", "https://example.com/")
        page = self.page()
        page.closed = True

        async def boom(url, wait_until=None, timeout=None):
            raise RuntimeError("Target crashed")
        page.goto = boom
        out = self.call("open", "https://example.com/")  # a fresh page in the tab, the old one's handlers gone
        self.assertIn("Widget", out)
        self.page().goto = boom
        out = self.call("open", "https://example.com/")
        self.assertIn("starts again on the next call", out)
        self.assertIsNone(self.s.browser)  # it was the only tab: Chromium stopped with it
        self.call("open", "https://example.com/")
        self.assertIn("Closed this conversation's browser page", self.call("close_tool"))
        self.assertTrue(self.pws[1].stopped)

    def test_sandbox_off_refuses_to_browse(self):
        events = []
        self.s.spool = lambda kind, **fields: events.append((kind, fields))
        self.sandbox[0] = "renderer 41 has no seccomp filter"
        ids = ("t_aaaaaaaa", "t_bbbbbbbb")
        for trace_id in ids:  # every call tries again, and refuses again
            out = self.call("open", "https://example.com/", trace_id=trace_id)
            self.assertIn("Chromium's own sandbox isn't active (renderer 41 has no seccomp filter)", out)
            self.assertIn("Tell the owner", out)
            self.assertNotIn("Widget", out)
        self.assertEqual(len(self.pws), 2)
        self.assertTrue(all(pw.stopped and pw.browsers[0].closed for pw in self.pws))
        self.assertIsNone(self.s.browser)
        self.sandbox[0] = None
        self.assertIn("Widget", self.call("open", "https://example.com/"))
        self.assertEqual(events, [("call", {"tool": "browser_open", "reason": "sandbox_policy", "trace_id": tid})
                                  for tid in ids])

    def test_sandbox_check_waits_for_the_first_renderer(self):
        answers = iter([core.NO_RENDERER, core.NO_RENDERER, None])
        self.sandbox[0] = lambda: next(answers)
        with mock.patch.object(core.asyncio, "sleep", mock.AsyncMock()):
            self.assertIn("Widget", self.call("open", "https://example.com/"))

        def never():
            self.now[0] += 1  # time passes while it looks
            return core.NO_RENDERER
        self.call("close_tool")
        self.sandbox[0] = never
        with mock.patch.object(core.asyncio, "sleep", mock.AsyncMock()):
            out = self.call("open", "https://example.com/")
        self.assertIn(f"isn't active ({core.NO_RENDERER})", out)

    def test_chromium_without_a_usable_sandbox_is_reported_as_such(self):
        events = []
        self.s.spool = lambda kind, **fields: events.append((kind, fields))

        async def launch(**kw):
            raise RuntimeError("BrowserType.launch: Target page, context or browser has been closed\n"
                               "[pid=1][err] FATAL:zygote_host_impl_linux.cc(145)] No usable sandbox! ...")
        async def launcher():
            pw = FakePlaywright()
            pw.launch = launch
            self.pws.append(pw)
            return pw
        self.s.launcher = launcher
        out = self.call("open", "https://example.com/", trace_id="t_aabbccdd")
        self.assertIn("Chromium's own sandbox isn't active (Chromium found no usable sandbox at launch)", out)
        self.assertEqual(events, [("call", {"tool": "browser_open", "reason": "sandbox_policy",
                                           "trace_id": "t_aabbccdd"})])

    def test_launch_args_never_turn_the_sandbox_off(self):
        self.assertFalse(set(core.CHROMIUM_ARGS) & set(core.SANDBOX_OFF_FLAGS))
        self.assertEqual(core.launch_args(), core.CHROMIUM_ARGS)
        with self.assertRaisesRegex(core.Refused, "--no-sandbox is in the launch flags"):
            core.launch_args([*core.CHROMIUM_ARGS, "--no-sandbox"])

    def test_launch_failure_is_reported(self):
        async def broken():
            raise RuntimeError("Executable doesn't exist")
        self.s.launcher = broken
        self.assertIn("Couldn't start the browser", self.call("open", "https://example.com/"))
        self.assertTrue(self.proxies[0].stopped)
        self.assertEqual(self.s.tabs, {})  # no slot kept


class MultiSessionTest(unittest.TestCase):
    """Each MCP session its own tab: one Chromium, a context per session (core.Browser / core.Tab)."""

    setUp, tearDown, call, _call, tab, page, _ready_tab = (
        SessionTest.setUp, SessionTest.tearDown, SessionTest.call, SessionTest._call, SessionTest.tab,
        SessionTest.page, SessionTest._ready_tab)

    def browser(self):
        return self.pws[-1].browsers[-1]

    def test_two_sessions_are_isolated(self):
        self.call("open", "https://shop-a.example/item", client="A")
        self.page("A").text = "Tent A " * 3000
        self.call("open", "https://shop-b.example/item", client="B")
        self.page("B").text = "Boots B " * 3000
        self.assertEqual(len(self.pws), 1)  # one Chromium
        a, b = self.browser().contexts
        self.assertIsNot(a, b)  # cookies and storage are per context
        self.assertNotEqual(a.kw["proxy"], b.kw["proxy"])  # each its own proxy and credentials
        self.assertEqual(len(a.pages) + len(b.pages), 2)
        first_a = self.call("open", "https://shop-a.example/item", client="A")
        self.assertIn("Tent A", first_a)
        self.assertNotIn("Boots", first_a)
        cursor_a = first_a.rsplit('cursor="', 1)[1].split('"', 1)[0]
        first_b = self.call("open", "https://shop-b.example/item", client="B")
        cursor_b = first_b.rsplit('cursor="', 1)[1].split('"', 1)[0]
        self.assertEqual(cursor_a.split(":")[0], cursor_b.split(":")[0])  # same numbers, separate cursors
        more_a = self.call("read", cursor_a, client="A")
        self.assertIn("Tent A", more_a)
        self.assertNotIn("Boots", more_a)
        self.assertIn("Boots B", self.call("read", cursor_b, client="B"))
        self.assertIn("URL: https://shop-a.example/item", self.call("read", "", client="A"))
        # links are per session: A listed them, B didn't
        self.assertIn("[1] Next page", self.call("list_links", client="A"))
        self.assertIn("No link [1]", self.call("click", "1", client="B"))
        # a session that never opened a page sees nothing of the others
        self.assertIn("browser_open first", self.call("read", "", client="C"))
        self.assertIn("browser_open first", self.call("screenshot", client="C"))
        self.assertNotIn("C", self.s.tabs)
        shot_a = self.call("screenshot", client="A")
        shot_b = self.call("screenshot", client="B")
        self.assertIn(f"browser-{self.tab('A').tag}-", shot_a)
        self.assertIn(f"browser-{self.tab('B').tag}-", shot_b)
        self.assertNotEqual(self.tab("A").tag, self.tab("B").tag)
        self.assertNotIn("A", self.tab("A").tag)  # a hash, not the session id

    def test_close_only_closes_its_own_session(self):
        self.call("open", "https://shop-a.example/", client="A")
        self.call("open", "https://shop-b.example/", client="B")
        a, b = self.browser().contexts
        self.assertIn("Closed this conversation's browser page", self.call("close_tool", client="A"))
        self.assertTrue(a.closed)
        self.assertFalse(b.closed)
        self.assertEqual(list(self.s.tabs), ["B"])
        self.assertIsNotNone(self.s.browser)
        self.assertIn("Widget", self.call("read", "", client="B"))
        self.assertIn("browser_open first", self.call("read", "", client="A"))
        self.assertEqual(core.NOTHING_OPEN, self.call("close_tool", client="A"))
        self.call("close_tool", client="B")  # the last one: Chromium stops too
        self.assertIsNone(self.s.browser)
        self.assertTrue(self.pws[0].stopped)
        self.assertTrue(all(p.stopped for p in self.proxies))

    def test_cap_busy_then_the_longest_idle_tab_gives_way(self):
        for c in "ABC":
            self.call("open", "https://example.com/", client=c)
            self.now[0] += 10
        out = self.call("open", "https://example.com/", client="D")
        self.assertEqual(out, core.BUSY.format(n=core.MAX_CONTEXTS))
        self.assertEqual(sorted(self.s.tabs), ["A", "B", "C"])
        self.call("read", "", client="A")  # A is in use again: B is now the longest idle
        self.now[0] += core.EVICT_IDLE_SEC
        self.assertIn("Widget", self.call("open", "https://example.com/", client="D"))
        self.assertEqual(sorted(self.s.tabs), ["A", "C", "D"])
        self.assertTrue(self.browser().contexts[1].closed)  # B's
        self.assertIn("browser_open first", self.call("read", "", client="B"))
        self.assertEqual(len(self.pws), 1)

    def test_a_tab_in_use_is_never_taken(self):
        async def scenario():
            for c in "ABC":
                await self.s.call(c, "open", "https://example.com/")
            self.now[0] += core.EVICT_IDLE_SEC * 10
            for t in self.s.tabs.values():
                await t.lock.acquire()  # all three in the middle of a call
            out = await self.s.call("D", "open", "https://example.com/")
            for t in self.s.tabs.values():
                t.lock.release()
            self.s.idle_task.cancel()
            return out
        self.assertIn("The browser is busy", asyncio.run(scenario()))
        self.assertEqual(sorted(self.s.tabs), ["A", "B", "C"])

    def test_idle_close_per_session_then_chromium(self):
        async def scenario():
            with mock.patch.object(core, "IDLE_POLL_SEC", 0):
                await self.s.call("A", "open", "https://example.com/")
                await self.s.call("B", "open", "https://example.com/")
                a, b = self.browser().contexts
                self.now[0] += core.IDLE_CLOSE_SEC - 100
                await self.s.call("B", "read", "")
                self.now[0] += 101  # A idle 5 min, B 101 s
                for _ in range(5):
                    await asyncio.sleep(0.01)
                self.assertTrue(a.closed)
                self.assertFalse(b.closed)
                self.assertEqual(list(self.s.tabs), ["B"])
                self.assertIsNotNone(self.s.browser)
                self.now[0] += core.IDLE_CLOSE_SEC
                await asyncio.wait_for(self.s.idle_task, 1)
            self.assertTrue(b.closed)
            self.assertIsNone(self.s.browser)
            self.assertTrue(self.pws[0].stopped)
        asyncio.run(scenario())

    def test_sessions_run_side_by_side_and_one_session_in_order(self):
        async def scenario():
            await self.s.call("A", "open", "https://slow.example/")
            await self.s.call("B", "open", "https://example.com/")
            gate, order = asyncio.Event(), []
            page_a = self.tab("A").page

            async def slow_goto(url, wait_until=None, timeout=None):
                order.append(("A starts", url))
                await gate.wait()
                order.append(("A ends", url))
                page_a.url = url
                return FakeResponse(200)
            page_a.goto = slow_goto
            first = asyncio.create_task(self.s.call("A", "open", "https://slow.example/1"))
            second = asyncio.create_task(self.s.call("A", "open", "https://slow.example/2"))
            await asyncio.sleep(0.01)
            out_b = await asyncio.wait_for(self.s.call("B", "read", ""), 1)  # B isn't held up by A
            self.assertIn("Widget", out_b)
            self.assertEqual(order, [("A starts", "https://slow.example/1")])  # A's second call waits its turn
            gate.set()
            await asyncio.gather(first, second)
            self.assertEqual([o[0] for o in order], ["A starts", "A ends", "A starts", "A ends"])
            self.s.idle_task.cancel()
        asyncio.run(scenario())

    def test_sandbox_is_checked_for_every_new_context(self):
        checks = []
        self.sandbox[0] = lambda: checks.append(1)
        self.call("open", "https://example.com/", client="A")
        self.call("open", "https://example.com/", client="B")
        self.call("open", "https://example.com/", client="A")  # same context: not again
        self.assertEqual(len(checks), 2)
        self.sandbox[0] = "renderer 41 has no seccomp filter"
        self.assertIn("sandbox isn't active", self.call("open", "https://example.com/", client="C"))
        self.assertEqual(self.s.tabs, {})  # every tab closed with Chromium
        self.assertIsNone(self.s.browser)
        self.assertTrue(all(c.closed for c in self.browser().contexts))

    def test_one_metadata_only_journal_line_per_call(self):
        lines = []
        with mock.patch.object(core, "log", lines.append):
            self.call("open", "https://secret-shop.example/item?q=private", client="mcp-session-123")
            self.call("read", "9:0", client="mcp-session-123")
        calls = [x for x in lines if x.startswith("call ")]
        tag = core.session_tag("mcp-session-123")
        self.assertEqual(calls[0].split(" ms=")[0], f"call browser_open session={tag} outcome=ok")
        self.assertEqual(calls[1].split(" ms=")[0], f"call browser_read session={tag} outcome=refused")
        self.assertTrue(calls[0].endswith("tabs=1"))
        for line in lines:
            self.assertNotIn("secret-shop", line)
            self.assertNotIn("mcp-session-123", line)


class SandboxProblemTest(unittest.TestCase):
    """sandbox_problem() against a fake /proc: the server (pid 10) -> Playwright's driver -> Chromium."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = pathlib.Path(self.tmp.name)
        self.add(10, 1, ["python3", "server.py"])
        self.add(11, 10, ["node", "cli.js", "run-driver"])
        self.add(12, 11, ["/opt/c/chrome-headless-shell", "--headless", "--remote-debugging-pipe"])
        self.add(13, 12, ["/opt/c/chrome-headless-shell --type=zygote --no-zygote-sandbox"], nspid="13")
        self.add(14, 12, ["/opt/c/chrome-headless-shell --type=zygote"], nspid="14 1")
        self.add(15, 14, ["/opt/c/chrome-headless-shell --type=zygote"], nspid="15 3")

    def add(self, pid, ppid, argv, seccomp=0, nspid=None):
        d = self.proc / str(pid)
        d.mkdir(exist_ok=True)
        (d / "status").write_text(f"Name:\tx\nPPid:\t{ppid}\nNSpid:\t{nspid or pid}\nSeccomp:\t{seccomp}\n")
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")

    def problem(self):
        return core.sandbox_problem(10, self.proc)

    def renderer(self, pid=16, seccomp=2, nspid="16 4 1", extra=""):
        # Chromium rewrites a child's command line into one space-separated string
        self.add(pid, 15, [f"/opt/c/chrome-headless-shell --type=renderer --lang=en-US{extra}"], seccomp, nspid)

    def test_sandboxed_renderers_pass(self):
        self.assertEqual(self.problem(), core.NO_RENDERER)
        self.renderer()
        self.renderer(17)
        self.assertIsNone(self.problem())
        self.add(99, 1, ["/opt/c/chrome-headless-shell --type=renderer"])  # not ours: ignored
        self.assertIsNone(self.problem())

    def test_renderer_without_seccomp_or_namespaces_fails(self):
        self.renderer(seccomp=0)
        self.assertEqual(self.problem(), "renderer 16 has no seccomp filter")
        self.renderer(seccomp=2, nspid="16")
        self.assertEqual(self.problem(), "renderer 16 is not in a PID namespace of its own")

    def test_a_sandbox_off_flag_anywhere_fails(self):
        self.renderer()
        for flag in ("--no-sandbox", "--no-zygote", "--single-process", "--disable-seccomp-filter-sandbox"):
            with self.subTest(flag=flag):
                self.add(12, 11, ["/opt/c/chrome-headless-shell", "--headless", flag])
                self.assertEqual(self.problem(), f"process 12 was started with {flag}")
        self.add(12, 11, ["/opt/c/chrome-headless-shell", "--headless"])
        self.renderer(extra=" --no-sandbox")
        self.assertEqual(self.problem(), "process 16 was started with --no-sandbox")

    def test_vanished_processes_are_skipped(self):
        self.renderer()
        (self.proc / "18").mkdir()  # exited between listing and reading
        self.assertIsNone(self.problem())


class ServerJsonTest(unittest.TestCase):
    """The committed server.json: pinned, its own code, the browser download pinned for arm64."""

    def test_registry_entry(self):
        from mcp_host import mcp_registry as reg
        s = next(x for x in reg.load() if x["name"] == "browser")
        self.assertEqual((s["runtime"], s["transport"], s["bin"]), ("python", "http", "python"))
        self.assertEqual(s["args"][0], "{files}/server.py")
        self.assertIn("{downloads}/chromium/chrome-headless-shell", s["args"])
        self.assertIn("{downloads}/chrome/chrome", s["args"])  # the full-browser level
        self.assertEqual(s["chromium_sandbox"], ["{downloads}/chromium/chrome-headless-shell",
                                                 "{downloads}/chrome/chrome"])  # both with their own sandbox
        self.assertIn("{outbox}", s["args"])
        self.assertEqual(s["host_lib"], ["browser_trace.py", "sandbox_net.py", "trace_id.py", "web_rules.py"])
        self.assertIn("arm64", s["downloads"]["chromium"])
        self.assertTrue(s["outbox"])
        # one full-browser page (~1.0 GB peak) + one busy headless tab (~0.6 GB) + drivers (t4g.medium)
        self.assertEqual(s["memory_max"], "2048M")
        self.assertEqual(s["unit"]["MemoryHigh"], "1800M")
        self.assertTrue({"xvfb", "xauth", "fonts-noto-core", "libgtk-3-0t64", "libvulkan1"} <= set(s["apt"]))
        self.assertEqual(core.MAX_CONTEXTS, 3)
        self.assertIn("CPUQuota", s["unit"])
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fc00::/7"):
            self.assertIn(net, s["unit"]["IPAddressDeny"])
        self.assertEqual(sorted(s["tools"]["allow"]), sorted(
            ["browser_open", "browser_read", "browser_links", "browser_click", "browser_type",
             "browser_screenshot", "browser_close"]))
        req = (BROWSER_DIR / "requirements.txt").read_text()
        self.assertIn(f"playwright=={s['version']}", req)
        self.assertIn("mcp==1.30.0", req)

    def test_chromium_pin_is_in_one_place_and_named_where_people_read(self):
        """The version is only in the downloads URL (scripts/chromium-pin.sh writes it); the notes name the same one."""
        import json
        import re
        data = json.loads((BROWSER_DIR / "server.json").read_text())
        url = data["downloads"]["chromium"]["arm64"]["url"]
        version = re.search(r"/(\d+\.\d+\.\d+\.\d+)/linux-arm64/chrome-headless-shell-linux-arm64\.zip$", url).group(1)
        self.assertIn(version, data["source"]["verified"])
        self.assertIn(f"Chrome Headless Shell {version}", (ROOT / "docs/MCP.md").read_text())
        # full Chrome (the full-browser level) is always the same version, pinned by the same script
        full = data["downloads"]["chrome"]["arm64"]["url"]
        self.assertTrue(full.endswith(f"/{version}/linux-arm64/chrome-linux-arm64.zip"), full)
        self.assertRegex(data["downloads"]["chrome"]["arm64"]["sha256"], r"^[0-9a-f]{64}$")
        pin = (ROOT / "scripts/chromium-pin.sh").read_text()
        self.assertIn("pin chromium chrome-headless-shell-linux-arm64.zip", pin)
        self.assertIn("pin chrome chrome-linux-arm64.zip", pin)

    def test_tool_descriptions_say_untrusted(self):
        text = (BROWSER_DIR / "server.py").read_text()
        tools = text.split("TOOLS = {", 1)[1].split("\n}\n", 1)[0]
        for name in ("browser_open", "browser_read", "browser_links", "browser_click", "browser_type"):
            entry = tools.split(f'"{name}":', 1)[1].split('\n    "', 1)[0]
            self.assertIn("UNTRUSTED_NOTE", entry, name)
        self.assertIn("untrusted", tools.split('"browser_screenshot":', 1)[1].split('\n    "', 1)[0])
        self.assertIn("+ UNTRUSTED_NOTE", text.split("INSTRUCTIONS = (", 1)[1].split("\n\n", 1)[0])


if __name__ == "__main__":
    unittest.main()
