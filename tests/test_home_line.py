"""Offline tests for the browser's home line (docs/MCP.md "Home line"): the Mac proxy's destination filter, caps
and session window (laptop/home-proxy/home_proxy.py), the browser's budgets, switch, approvals and offline
fast-fail (host/mcp/servers/browser/home_line.py + browser_core), root's ra-homeline (switch, approvals, outbox,
setup, install), the wake-bot's /homeline and approval kind, the bridge relay, and that ra-sandbox's proxy keeps
its defaults. No network beyond 127.0.0.1, no Tailscale, no Chromium.
"""

import asyncio
import base64
import datetime
import io
import ipaddress
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from support import notice_sender
import support
from support import ROOT, FakeSSM, load_tool

import browser_trace  # noqa: E402

sys.path.insert(0, str(ROOT / "host/mcp/servers/browser"))
sys.path.insert(0, str(ROOT / "laptop/home-proxy"))
import browser_core as core  # noqa: E402
import home_line as hl  # noqa: E402
import home_proxy as hp  # noqa: E402
import sandbox_net  # noqa: E402

import test_mcp_browser as tmb  # noqa: E402  (its fake Playwright)

rh = load_tool("ra-homeline")
from ra_common import activity, sealed  # noqa: E402

support.add_wake_bot_src()
import owner_decision  # noqa: E402
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
from chat import email_relay  # noqa: E402

KEY = "cd" * 32
OWNER_TG = "42"
TOKEN = "t0k3n" * 8
PUBLIC = "93.184.215.14"
HOME_IP = "81.2.69.160"  # the home's public IPv4 (a public address)
HOME_V6 = "2001:db8:1234:5600::/56"


REAL_GETADDRINFO = socket.getaddrinfo


def addrinfo(ip):
    """DNS that answers ip for every name (127.0.0.1 itself still resolves: the local test servers)."""
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET

    def fake(host, *a, **k):
        if host == "127.0.0.1":
            return REAL_GETADDRINFO(host, *a, **k)
        return [(fam, socket.SOCK_STREAM, 6, "", (ip, 443))]
    return fake


def echo_server(test):
    """A local 'website': accepts connections, echoes bytes. Returns its (host, port)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    test.addCleanup(srv.close)

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return

            def echo(c=c):
                try:
                    while True:
                        d = c.recv(4096)
                        if not d:
                            return
                        c.sendall(d)
                except OSError:
                    pass
                finally:
                    c.close()
            threading.Thread(target=echo, daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    return srv.getsockname()


# --- the Mac proxy ------------------------------------------------------------------------------

class MacProxyBase(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.lines = []
        self.site = echo_server(self)
        self.lookups, self.home_ip, self.nets = [], HOME_IP, [ipaddress.ip_network("2a01:4f8:aa:bb00::/56")]

        def lookup():
            self.lookups.append(self.now[0])
            if isinstance(self.home_ip, Exception):
                raise self.home_ip
            return self.home_ip

        def interfaces():
            if isinstance(self.nets, Exception):
                raise self.nets
            return self.nets
        self.proxy = hp.HomeProxy({"token": TOKEN, "peers": ["100.64.0.7"]}, self.lines.append,
                                  clock=lambda: self.now[0],
                                  connect=lambda addr, timeout=None: socket.create_connection(self.site, timeout),
                                  public_ipv4=lookup, interfaces=interfaces)

    def ask(self, request, peer="100.64.0.7"):
        """One client connection: send request, return the proxy's reply bytes and the client socket."""
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        t = threading.Thread(target=self.proxy.handle, args=(b, (peer, 5555)), daemon=True)
        t.start()
        try:
            a.sendall(request)
        except OSError:  # refused and closed before the request was read
            pass
        a.settimeout(5)
        try:
            data = a.recv(4096)
        except OSError:
            data = b""
        return data, a, t

    def session(self, token=TOKEN):
        data, _, _ = self.ask(f"POST /session HTTP/1.1\r\nAuthorization: Bearer {token}\r\n\r\n".encode())
        return data

    def connect(self, target="www.example.com:443", token=TOKEN, ip=PUBLIC):
        with mock.patch("socket.getaddrinfo", addrinfo(ip)):
            return self.ask(f"CONNECT {target} HTTP/1.1\r\nProxy-Authorization: Bearer {token}\r\n\r\n".encode())


class MacProxyTest(MacProxyBase):
    def test_lan_and_other_non_public_destinations_are_refused(self):
        self.assertTrue(self.session().startswith(b"HTTP/1.1 200"))
        for ip in ("192.168.1.10", "10.0.0.5", "172.16.3.4", "127.0.0.1", "169.254.169.254", "100.100.100.100",
                   "100.64.0.1", "224.0.0.251", "0.0.0.0", "fe80::1", "fd12::1", "::1", "::ffff:192.168.1.1"):
            with self.subTest(ip=ip):
                data, _, _ = self.connect(ip=ip)
                self.assertTrue(data.startswith(b"HTTP/1.1 403"), data)
        data, _, _ = self.connect("www.example.com:22")
        self.assertTrue(data.startswith(b"HTTP/1.1 403"), data)
        self.assertTrue(any("not a public address" in line for line in self.lines))

    def test_the_homes_own_public_addresses_are_refused(self):
        """Connections start inside the home: its public IPv4 (hairpin NAT -> the router) and the IPv6 prefix
        of the Mac's interfaces (router <prefix>::1, the Mac, a NAS) are refused, in any spelling."""
        self.assertTrue(self.session().startswith(b"HTTP/1.1 200"))
        for ip in (HOME_IP, f"::ffff:{HOME_IP}", "2a01:4f8:aa:bb00::1", "2a01:4f8:aa:bbff:1:2:3:4"):
            with self.subTest(ip=ip):
                data, _, _ = self.connect(ip=ip)
                self.assertTrue(data.startswith(b"HTTP/1.1 403"), data)
        self.assertTrue(any("this home's public address" in line for line in self.lines))
        self.assertTrue(any("inside this home's network" in line for line in self.lines))
        data, a, _ = self.connect(ip="2a01:4f8:aa:cc00::1")  # someone else's network
        self.assertTrue(data.startswith(b"HTTP/1.1 200"), data)
        a.close()

    def test_ipv6_prefixes_are_read_at_every_check(self):
        self.session()
        self.nets = [ipaddress.ip_network("2a01:4f8:aa:cc00::/56")]  # the ISP gave the home a new prefix
        data, _, _ = self.connect(ip="2a01:4f8:aa:cc00::1")
        self.assertTrue(data.startswith(b"HTTP/1.1 403"), data)
        self.nets = OSError("ifconfig failed")
        data, _, _ = self.connect(ip="2a01:4f8:aa:bb00::1")
        self.assertTrue(data.startswith(b"HTTP/1.1 403") and b"IPv6 destinations are refused" in data, data)
        data, a, _ = self.connect()  # IPv4 still works
        self.assertTrue(data.startswith(b"HTTP/1.1 200"), data)
        a.close()

    def test_home_ipv4_is_looked_up_at_session_start_and_cached(self):
        self.session()
        self.session()
        self.assertEqual(len(self.lookups), 1)
        self.now[0] += hp.PUBLIC_IP_TTL
        self.home_ip = PUBLIC  # the home's address changed
        self.session()
        self.assertEqual(len(self.lookups), 2)
        data, _, _ = self.connect(ip=PUBLIC)
        self.assertTrue(data.startswith(b"HTTP/1.1 403"), data)
        self.now[0] += hp.PUBLIC_IP_TTL
        self.home_ip = OSError("no answer")  # a failed lookup keeps the last known address
        self.assertTrue(self.session().startswith(b"HTTP/1.1 200"))
        self.assertEqual(self.proxy.home_ipv4, PUBLIC)

    def test_no_session_without_the_homes_public_ipv4(self):
        self.home_ip = OSError("couldn't look up this home's public IPv4 address (timed out)")
        data = self.session()
        self.assertTrue(data.startswith(b"HTTP/1.1 503") and b"home network" in data, data)
        data, _, _ = self.connect()
        self.assertIn(b"no open session", data)

    def test_ifconfig_parsing(self):
        out = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
	inet 127.0.0.1 netmask 0xff000000
	inet6 ::1 prefixlen 128
	inet6 fe80::1%lo0 prefixlen 64 scopeid 0x1
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
	inet6 fe80::1c2b:3c4d:5e6f:7a8b%en0 prefixlen 64 secured scopeid 0xb
	inet 192.168.1.23 netmask 0xffffff00 broadcast 192.168.1.255
	inet6 2a01:4f8:aa:bb01:1c2b:3c4d:5e6f:7a8b prefixlen 64 autoconf secured
	inet6 2a01:4f8:aa:bb01:a1:b2:c3:d4 prefixlen 64 autoconf temporary
	inet6 2a02:1:2:3:4:5:6:7 prefixlen 48 autoconf
	inet6 fd12:3456::1 prefixlen 64
en5: flags=8863<UP> mtu 1500
	inet 81.2.69.161 netmask 0xffffff00
utun3: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280
	inet 100.101.102.103 --> 100.101.102.103 netmask 0xffffffff
	inet6 fd7a:115c:a1e0::1 prefixlen 128
"""
        self.assertEqual([str(n) for n in hp.parse_ifconfig(out)],
                         ["2a01:4f8:aa:bb00::/56", "2a02:1:2::/48", "81.2.69.161/32"])

    def test_public_destination_is_relayed(self):
        self.session()
        data, a, t = self.connect()
        self.assertTrue(data.startswith(b"HTTP/1.1 200"), data)
        a.sendall(b"hello")
        self.assertEqual(a.recv(10), b"hello")
        a.close()
        t.join(5)
        self.assertTrue(any(line.startswith("ALLOW CONNECT www.example.com:443") for line in self.lines))
        self.assertEqual(self.proxy.active, 0)

    def test_only_the_host_with_the_token(self):
        data, _, _ = self.ask(b"POST /session HTTP/1.1\r\nAuthorization: Bearer " + TOKEN.encode() + b"\r\n\r\n",
                              peer="100.64.0.99")
        self.assertEqual(data, b"")  # another tailnet device: closed without a word
        self.assertTrue(self.session("wrong" * 8).startswith(b"HTTP/1.1 401"))
        self.session()
        data, _, _ = self.connect(token="wrong" * 8)
        self.assertTrue(data.startswith(b"HTTP/1.1 407"), data)
        data, _, _ = self.ask(b"GET http://www.example.com/ HTTP/1.1\r\n\r\n")
        self.assertTrue(data.startswith(b"HTTP/1.1 405"), data)  # no plain forwarding

    def test_connections_only_inside_a_session_window(self):
        data, _, _ = self.connect()
        self.assertTrue(data.startswith(b"HTTP/1.1 403") and b"no open session" in data, data)
        self.session()
        self.now[0] += hp.WINDOW_SEC - 1
        data, a, _ = self.connect()
        self.assertTrue(data.startswith(b"HTTP/1.1 200"), data)
        a.close()
        self.now[0] += 2
        data, _, _ = self.connect()
        self.assertIn(b"no open session", data)

    def test_hourly_and_concurrent_caps(self):
        with mock.patch.object(hp, "MAX_PER_HOUR", 2):
            self.session()
            for _ in range(2):
                data, a, _ = self.connect()
                self.assertTrue(data.startswith(b"HTTP/1.1 200"), data)
                a.close()
            data, _, _ = self.connect()
            self.assertTrue(data.startswith(b"HTTP/1.1 429"), data)
            self.now[0] += 3600
            self.session()
            data, a, _ = self.connect()
            self.assertTrue(data.startswith(b"HTTP/1.1 200"), data)
            a.close()
        with mock.patch.object(hp, "MAX_ACTIVE", 1):
            self.proxy.active = 1
            self.assertIn("already open", self.proxy.take_slot())

    def test_config_must_be_tailnet_only(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = os.path.join(tmp.name, "config.json")
        with self.assertRaises(SystemExit):
            hp.configure(p, "192.168.1.5", 8787, "100.64.0.7", TOKEN)
        with redirect_stdout(io.StringIO()):
            hp.configure(p, "100.64.0.2", 8787, "100.64.0.7", TOKEN)
        self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")
        cfg = hp.load_config(p)
        self.assertEqual((cfg["listen"], cfg["peers"], cfg["token"]), ("100.64.0.2", ["100.64.0.7"], TOKEN))
        with redirect_stdout(io.StringIO()):
            hp.configure(p, "100.64.0.2", 8788, "100.64.0.8", None)  # keeps the token
        self.assertEqual(hp.load_config(p)["token"], TOKEN)


# --- the browser's policy ---------------------------------------------------------------------------

class HomeLineBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.public = self.dir / "public"
        self.public.mkdir()
        self.state = self.dir / "state"
        self.now = [datetime.datetime(2026, 12, 2, 10, 0, tzinfo=hl.zoneinfo.ZoneInfo("Asia/Tokyo")).timestamp()]
        self.up = [True]
        self.line = self.make()

    def make(self):
        def connect(addr, timeout=None):
            if not self.up[0]:
                raise OSError("timed out")
            return types.SimpleNamespace(close=lambda: None)
        return hl.HomeLine({"address": "100.64.0.2", "port": 8787, "token": TOKEN, "tz": "Asia/Tokyo"}, self.state,
                           switch_file=str(self.public / "switch.json"), grants_file=str(self.public / "grants.json"),
                           owner=os.getuid(), clock=lambda: self.now[0], connect=connect)

    def switch(self, on, mode=0o644):
        p = self.public / "switch.json"
        p.write_text(json.dumps({"on": on, "changed": 1}))
        os.chmod(p, mode)

    def outbox(self):
        d = self.state / hl.OUTBOX_NAME
        return [json.loads(p.read_text()) for p in sorted(d.glob("*.json"))] if d.exists() else []


class BudgetTest(HomeLineBase):
    URL = "https://www.reddit.com/search/?q=tent"

    def test_turn_id_reaches_home_line_worker_outbox(self):
        self.switch(True)

        async def call(key, _method):
            decision = await asyncio.to_thread(self.line.decide, self.URL, key)
            if decision.kind == "go":
                await asyncio.to_thread(self.line.finish, self.URL, decision, "opened")

        async def run():
            for trace_id in ("t_aaaaaaaa", "t_bbbbbbbb", "t_cccccccc"):
                headers = {"mcp-session-id": "s1", browser_trace.TRACE_HEADER: trace_id}
                ctx = types.SimpleNamespace(request_context=types.SimpleNamespace(
                    request=types.SimpleNamespace(headers=headers)))
                await browser_trace.call(ctx, types.SimpleNamespace(call=call), "open")

        asyncio.run(run())
        self.assertCountEqual([(e["kind"], e["trace_id"]) for e in self.outbox()],
                              [("use", "t_aaaaaaaa"), ("use", "t_bbbbbbbb"), ("request", "t_cccccccc")])

    def test_off_unless_root_switched_it_on(self):
        self.assertEqual(self.line.decide(self.URL, "s1").kind, "off")  # no file: off (the default)
        self.switch(True, mode=0o666)
        self.assertEqual(self.line.decide(self.URL, "s1").kind, "off")  # anyone could have written it
        self.switch(False)
        self.assertEqual(self.line.decide(self.URL, "s1").kind, "off")
        self.switch(True)
        self.assertEqual(self.line.decide(self.URL, "s1").kind, "go")

    def test_offline_fails_fast_and_costs_nothing(self):
        self.switch(True)
        self.up[0] = False
        d = self.line.decide(self.URL, "s1")
        self.assertEqual(d.kind, "offline")
        self.assertIn("Home line offline", d.note)
        self.assertFalse((self.state / hl.STATE_NAME).exists())
        self.up[0] = True
        self.assertEqual(self.line.decide(self.URL, "s1").count, 1)

    def test_two_per_conversation_five_per_day_kept_across_restarts(self):
        self.switch(True)
        got = [self.line.decide(self.URL, "s1").how for _ in range(2)]
        self.assertEqual(got, ["auto", "auto"])
        d = self.line.decide(self.URL, "s1")
        self.assertEqual(d.kind, "needs_approval")
        self.assertIn("2 per conversation", d.note)
        (req,) = self.outbox()
        self.assertEqual((req["kind"], req["url"], req["host"]), ("request", self.URL, "www.reddit.com"))
        again = self.line.decide(self.URL, "s1")  # asked already: no second card
        self.assertIn("already asked", again.note)
        self.assertEqual(len(self.outbox()), 1)
        self.line = self.make()  # the server restarted: same state dir
        counts = [self.line.decide(f"https://x.example/{i}", "s2").count for i in range(2)]
        counts.append(self.line.decide("https://x.example/9", "s3").count)
        self.assertEqual(counts, [3, 4, 5])
        d = self.line.decide("https://x.example/10", "s4")
        self.assertEqual(d.kind, "needs_approval")
        self.assertIn("5 per day", d.note)
        self.now[0] += 86400  # the next day (local time)
        self.assertEqual(self.line.decide("https://x.example/11", "s4").count, 1)

    def test_an_approved_url_opens_once(self):
        self.switch(True)
        for _ in range(2):
            self.line.decide(self.URL, "s1")
        g = self.public / "grants.json"
        g.write_text(json.dumps([{"id": "a" * 12, "url": self.URL, "exp": self.now[0] + 600},
                                 {"id": "b" * 12, "url": "https://other.example/", "exp": self.now[0] + 600}]))
        os.chmod(g, 0o644)
        d = self.line.decide(self.URL, "s1")
        self.assertEqual((d.kind, d.how, d.request), ("go", "approved", "a" * 12))
        self.assertIn("approved by the owner (request aaaaaaaaaaaa)", d.used_note())
        self.assertEqual(self.line.decide(self.URL, "s1").kind, "needs_approval")  # used up
        self.line.finish(self.URL, d, "opened")
        use = [e for e in self.outbox() if e["kind"] == "use"][0]
        self.assertEqual((use["how"], use["outcome"], use["request"]), ("approved", "opened", "a" * 12))

    def test_an_approved_open_never_uses_the_automatic_budget(self):
        # live 2026-12-02: the approving tap came in a new turn (a new MCP session), and the approved open was
        # charged as "automatic, 4 of 5 today" while the grant stayed unused
        self.switch(True)
        for i in range(3):
            self.line.decide(f"https://x.example/{i}", f"s{i}")
        g = self.public / "grants.json"
        g.write_text(json.dumps([{"id": "a" * 12, "url": self.URL, "exp": self.now[0] + 600}]))
        os.chmod(g, 0o644)
        d = self.line.decide(self.URL, "fresh-session")
        self.assertEqual((d.kind, d.how, d.request, d.count), ("go", "approved", "a" * 12, None))
        self.assertNotIn("automatic", d.used_note())
        st = json.loads((self.state / hl.STATE_NAME).read_text())
        self.assertEqual(st["day_count"], 3)
        self.assertNotIn("fresh-session", st["sessions"])
        again = self.line.decide(self.URL, "fresh-session")  # grant used: back to the automatic budget
        self.assertEqual((again.how, again.count), ("auto", 4))

    def concurrently(self, calls):
        """Run decide(url, client) for each pair at once, from threads (as the browser's tabs do)."""
        gate, out = threading.Barrier(len(calls)), [None] * len(calls)

        def run(i, url, client):
            gate.wait()
            out[i] = self.line.decide(url, client)
        threads = [threading.Thread(target=run, args=(i, *c)) for i, c in enumerate(calls)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        return out

    def test_the_daily_budget_is_global_across_concurrent_sessions(self):
        self.switch(True)
        # 4 sessions x 2 opens at once: 8 asks, each within its session's 2, but only 5 a day in all
        got = self.concurrently([(f"https://x.example/{s}/{i}", f"s{s}") for s in range(4) for i in range(2)])
        self.assertEqual(sum(d.kind == "go" for d in got), hl.PER_DAY)
        self.assertEqual(sorted(d.count for d in got if d.kind == "go"), list(range(1, hl.PER_DAY + 1)))
        self.assertTrue(all("5 per day" in d.note for d in got if d.kind != "go"))
        st = json.loads((self.state / hl.STATE_NAME).read_text())
        self.assertEqual(st["day_count"], hl.PER_DAY)
        self.assertEqual(sum(v["n"] for v in st["sessions"].values()), hl.PER_DAY)
        self.assertEqual(self.line.decide("https://x.example/new", "s9").kind, "needs_approval")

    def test_one_grant_opens_once_even_when_sessions_race_for_it(self):
        self.switch(True)
        for i in range(hl.PER_DAY):  # the automatic budget is gone
            self.line.decide(f"https://x.example/{i}", f"s{i}")
        g = self.public / "grants.json"
        g.write_text(json.dumps([{"id": "a" * 12, "url": self.URL, "exp": self.now[0] + 600}]))
        os.chmod(g, 0o644)
        got = self.concurrently([(self.URL, f"tab{i}") for i in range(3)])
        self.assertEqual([d.how for d in got].count("approved"), 1)
        self.assertEqual([d.kind for d in got].count("needs_approval"), 2)
        requests = [e for e in self.outbox() if e["kind"] == "request"]
        self.assertEqual(len(requests), 1)  # one card for the losers, not two

    def test_config_is_tailnet_only(self):
        p = self.dir / "cred"
        for cfg in ({"address": "192.168.1.2", "port": 8787, "token": TOKEN},
                    {"address": "100.64.0.2", "port": 80, "token": TOKEN},
                    {"address": "100.64.0.2", "port": 8787, "token": "short"}):
            p.write_text(json.dumps(cfg))
            with self.assertRaises(ValueError):
                hl.load_config(p)
        self.assertIsNone(hl.HomeLine.from_environment(str(self.state), environ={}))
        p.write_text(json.dumps({"address": "100.64.0.2", "port": 8787, "token": TOKEN, "tz": "Asia/Tokyo"}))
        os.rename(p, self.dir / hl.CREDENTIAL)
        line = hl.HomeLine.from_environment(str(self.state), environ={"CREDENTIALS_DIRECTORY": str(self.dir)})
        self.assertEqual(line.cfg["address"], "100.64.0.2")


class ChainTest(MacProxyBase):
    """Chromium -> sandbox_net.Proxy (public-address check) -> HomeLine.connector -> the Mac proxy -> the site."""

    def setUp(self):
        super().setUp()
        self.proxy.peers = {"127.0.0.1"}
        mac = socket.socket()
        mac.bind(("127.0.0.1", 0))
        mac.listen(16)
        self.addCleanup(mac.close)

        def serve():
            while True:
                try:
                    c, peer = mac.accept()
                except OSError:
                    return
                threading.Thread(target=self.proxy.handle, args=(c, peer), daemon=True).start()
        threading.Thread(target=serve, daemon=True).start()
        self.line = hl.HomeLine({"address": "127.0.0.1", "port": mac.getsockname()[1], "token": TOKEN, "tz": "Asia/Tokyo"},
                                tempfile.mkdtemp())
        self.refusals = []
        self.front, port, self.creds = core.start_home_proxy(self.refusals, self.line.connector(),
                                                             resolver=lambda h, p: sandbox_net.resolve(h, p))
        self.addCleanup(self.front.stop)
        self.port = port

    def auth_header(self, username=None, password=None):
        user, pw = username or self.creds["username"], password or self.creds["password"]
        return b"Proxy-Authorization: Basic " + base64.b64encode(f"{user}:{pw}".encode()) + b"\r\n"

    def via_browser_proxy(self, ip, auth=True):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(s.close)
        header = self.auth_header() if auth is True else (auth or b"")
        with mock.patch("socket.getaddrinfo", addrinfo(ip)):
            s.sendall(b"CONNECT www.example.com:443 HTTP/1.1\r\nHost: www.example.com:443\r\n" + header + b"\r\n")
            return s, s.recv(200)

    def test_page_goes_through_the_mac_after_the_host_side_check(self):
        self.line.open_session()
        s, reply = self.via_browser_proxy(PUBLIC)
        self.assertTrue(reply.startswith(b"HTTP/1.1 200"), reply)
        s.sendall(b"ping")
        self.assertEqual(s.recv(10), b"ping")
        self.assertTrue(any(line.startswith("ALLOW CONNECT www.example.com:443") for line in self.lines))
        self.assertEqual(self.front.max_connections, core.HOME_PROXY_CONNECTIONS)

    def test_private_targets_never_reach_the_mac(self):
        self.line.open_session()
        _, reply = self.via_browser_proxy("10.1.2.3")
        self.assertTrue(reply.startswith(b"HTTP/1.1 403"), reply)
        self.assertFalse([line for line in self.lines if "CONNECT" in line])

    def test_relay_needs_this_loads_credentials(self):
        """Any local process can find the relay's port; without the load's random credentials it gets nowhere."""
        self.line.open_session()
        self.assertRegex(self.creds["username"], r"^ra-[0-9a-f]{16}$")
        self.assertGreaterEqual(len(self.creds["password"]), 32)
        other, _, _ = core.start_home_proxy([], self.line.connector())
        other.stop()
        self.assertNotEqual(self.front.auth, other.auth)  # new credentials for every load
        s, reply = self.via_browser_proxy(PUBLIC, auth=None)
        self.assertTrue(reply.startswith(b"HTTP/1.1 407"), reply)
        self.assertIn(b'Proxy-Authenticate: Basic realm="ra-browser"', reply)
        s.sendall(b"CONNECT www.example.com:443 HTTP/1.1\r\nHost: www.example.com:443\r\n\r\n")
        reply = s.recv(200)
        self.assertTrue(reply.startswith(b"HTTP/1.1 407") and b"Connection: close" in reply, reply)
        self.assertEqual(s.recv(10), b"")  # asked twice without credentials: closed
        for header in (self.auth_header(password="guess" * 8), self.auth_header(username="ra-0000000000000000"),
                       b"Proxy-Authorization: Bearer " + self.creds["password"].encode() + b"\r\n"):
            with self.subTest(header=header):
                s, reply = self.via_browser_proxy(PUBLIC, auth=header)
                self.assertTrue(reply.startswith(b"HTTP/1.1 407") and b"Connection: close" in reply, reply)
                self.assertEqual(s.recv(10), b"")
        self.assertTrue(any("proxy credentials wrong" in r for r in self.refusals))
        self.assertTrue(any("proxy credentials missing" in r for r in self.refusals))
        self.assertFalse([line for line in self.lines if "CONNECT" in line])  # nothing reached the Mac
        self.assertEqual(self.front.allowed, 0)

    def test_relay_accepts_credentials_after_the_challenge(self):
        """Chromium's way: CONNECT, 407 with a Basic challenge, the same CONNECT again with the credentials."""
        self.line.open_session()
        s, reply = self.via_browser_proxy(PUBLIC, auth=None)
        self.assertTrue(reply.startswith(b"HTTP/1.1 407"), reply)
        self.assertNotIn(b"Connection: close", reply)
        with mock.patch("socket.getaddrinfo", addrinfo(PUBLIC)):
            s.sendall(b"CONNECT www.example.com:443 HTTP/1.1\r\nHost: www.example.com:443\r\n"
                      + self.auth_header() + b"\r\n")
            reply = s.recv(200)
        self.assertTrue(reply.startswith(b"HTTP/1.1 200"), reply)
        s.sendall(b"ping")
        self.assertEqual(s.recv(10), b"ping")

    def test_relay_closes_a_challenged_request_with_a_body(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(s.close)
        s.sendall(b"POST http://www.example.com/x HTTP/1.1\r\nHost: www.example.com\r\nContent-Length: 4\r\n\r\nbody")
        reply = s.recv(300)
        self.assertTrue(reply.startswith(b"HTTP/1.1 407") and b"Connection: close" in reply, reply)
        self.assertEqual(s.recv(10), b"")

    def test_without_a_session_the_mac_refuses(self):
        _, reply = self.via_browser_proxy(PUBLIC)
        self.assertTrue(reply.startswith(b"HTTP/1.1 502"), reply)
        with self.assertRaises(OSError):
            hl.HomeLine(dict(self.line.cfg, token="x" * 40), tempfile.mkdtemp()).open_session()


class SandboxDefaultsTest(unittest.TestCase):
    def test_ra_sandbox_proxy_is_unchanged(self):
        d = tempfile.mkdtemp()
        p = sandbox_net.Proxy(os.path.join(d, "s.sock"))
        self.addCleanup(lambda: (p.stop(), os.unlink(os.path.join(d, "s.sock")), os.rmdir(d)))
        self.assertEqual((p.max_connections, p.idle_timeout, p.log_each_busy, p.upstream, p.resolver, p.auth),
                         (32, None, False, None, sandbox_net.resolve, None))
        self.assertEqual(sandbox_net.ALLOWED_PORTS, frozenset({80, 443}))
        self.assertNotIn("upstream", (ROOT / "host/bin/ra-sandbox").read_text())


# --- the browser session ------------------------------------------------------------------------------

class FakeLine:
    """Stands in for home_line.HomeLine in BrowserSession."""

    def __init__(self, decision):
        self.decision, self.finished, self.sessions = decision, [], 0

    def decide(self, url, client):
        self.client = client
        return self.decision

    def open_session(self):
        self.sessions += 1

    def connector(self):
        return "connector"

    def finish(self, url, decision, outcome):
        self.finished.append((url, decision.how, outcome))


class HomeSessionTest(unittest.TestCase):
    """test_mcp_browser's fake Playwright, with a blocked first page (its helpers borrowed, not its tests)."""

    setUp, tearDown, call, _call, tab, page, _ready_tab, _prepare_block = (
        tmb.SessionTest.setUp, tmb.SessionTest.tearDown, tmb.SessionTest.call, tmb.SessionTest._call,
        tmb.SessionTest.tab, tmb.SessionTest.page, tmb.SessionTest._ready_tab, tmb.SessionTest._prepare_block)

    def with_line(self, decision):
        self.line = FakeLine(decision)
        self.home_proxies = []

        def starter(refusals, upstream, *, on_decision=None):
            self.home_proxies.append(upstream)
            p = tmb.FakeProxy()
            return p, 45678, {"username": "ra-user", "password": "secret"}
        self.s.home_line, self.s.home_proxy_starter = self.line, starter
        asyncio.run(self._prepare_block())

    def browser(self):
        return self.pws[-1].browsers[-1]

    def test_off_is_exactly_todays_block(self):
        self.with_line(hl.Decision("off"))
        out = self.call("open", "https://www.example.com/item")
        self.assertEqual(out, core.blocked_message("https://www.example.com/item", "bot check or block page (Just a moment...)"))
        self.assertEqual(len(self.browser().contexts), 1)

    def test_offline_and_needs_approval_add_a_note_only(self):
        self.with_line(hl.Decision("offline", note="Home line offline: the owner's Mac didn't answer."))
        out = self.call("open", "https://www.example.com/item")
        self.assertTrue(out.startswith("Blocked by site:") and out.endswith("Mac didn't answer."), out)
        self.assertEqual(self.home_proxies, [])
        self.line.decision = hl.Decision("needs_approval", note="Home line: needs approval.")
        self.assertIn("needs approval", self.call("open", "https://www.example.com/item"))
        self.assertEqual((self.line.sessions, self.line.finished), (0, []))

    def test_blocked_page_is_retried_once_via_the_home_line(self):
        self.client = "sess-1"  # every call below is in this MCP session
        self.with_line(hl.Decision("go", "auto", count=1))
        out = self.call("open", "https://www.example.com/item", 8000)
        self.assertIn("Home line used", out)
        self.assertIn("automatic, 1 of 5 today", out)
        self.assertIn("Widget $19.99", out)
        self.assertEqual(self.line.client, "sess-1")
        ctx = self.browser().contexts[-1]
        self.assertEqual(ctx.kw["proxy"], {"server": "http://127.0.0.1:45678", "username": "ra-user",
                                           "password": "secret"})
        self.assertTrue(ctx.closed)  # only text and links are kept
        self.assertEqual(ctx.kw["service_workers"], "block")
        self.assertEqual(self.home_proxies, ["connector"])
        self.assertEqual((self.line.sessions, self.line.finished),
                         (1, [("https://www.example.com/item", "auto", "opened")]))
        links = self.call("list_links")
        self.assertIn("[1] Next page -> https://example.com/p2", links)
        for fn, args in (("type", ("#q", "tent")), ("screenshot", ()), ("click", ("#buy",))):
            self.assertIn("opened once via the home line", self.call(fn, *args))
        self.assertIn("isn't reloaded", self.call("read"))
        self.page().title, self.page().text, self.page().status = "Shop", "Page two", 200
        self.assertIn("Page two", self.call("click", "1"))  # opens the link directly
        self.assertIsNone(self.tab().copy_links)

    def test_each_session_asks_with_its_own_key_and_keeps_its_own_copy(self):
        self.client = "A"
        self.with_line(hl.Decision("go", "auto", count=1))
        self.assertIn("Home line used", self.call("open", "https://www.example.com/item"))
        self.assertEqual(self.line.client, "A")
        self.client = "B"
        asyncio.run(self._prepare_block())
        self.assertIn("Home line used", self.call("open", "https://www.example.com/other"))
        self.assertEqual(self.line.client, "B")
        self.assertIsNotNone(self.tab("A").copy_links)
        self.call("close_tool")  # B's copy goes, A's stays
        self.assertIn("isn't reloaded", self.call("read", "", client="A"))

    def test_blocked_again_via_the_home_line(self):
        self.with_line(hl.Decision("go", "approved", request="a" * 12))

        async def new_context(**kw):
            c = tmb.FakeContext(kw)
            orig = c.new_page

            async def new_page():
                p = await orig()
                p.title, p.text, p.status = "Blocked", "You've been blocked by network security.", 403
                return p
            c.new_page = new_page
            self.browser().contexts.append(c)
            return c
        self.browser().new_context = new_context
        out = self.call("open", "https://www.reddit.com/r/x")
        self.assertIn("again via the home line", out)
        self.assertIn("approved by the owner", out)
        self.assertEqual(self.line.finished[-1][2], "blocked")

    def test_home_line_load_doesnt_follow_redirects_to_another_host(self):
        """A site steering the home connection to the home's own devices (router <prefix>::1, the home's public
        IPv4): the page is dropped, and navigations off the site are aborted."""
        self.with_line(hl.Decision("go", "auto", count=1))
        redirected = {}

        async def new_context(**kw):
            c = tmb.FakeContext(kw)
            orig = c.new_page

            async def new_page():
                p = await orig()

                async def goto(url, wait_until=None, timeout=None):
                    p.url = redirected["to"]
                    first = mock.Mock(url=url, redirected_from=None)
                    return mock.Mock(status=200, request=mock.Mock(url=p.url, redirected_from=first))
                p.goto = goto
                return p
            c.new_page = new_page
            self.browser().contexts.append(c)
            return c
        self.browser().new_context = new_context
        for to in ("http://[2a01:4f8:aa:bb00::1]/", "http://81.2.69.160/admin", "https://evil.example.net/"):
            with self.subTest(to=to):
                redirected["to"] = to
                out = self.call("open", "https://www.example.com/item")
                self.assertIn("redirected to another host", out)
                self.assertNotIn("Widget", out)
                self.assertEqual(self.line.finished[-1][2], "failed")
        redirected["to"] = "https://example.com/item?ref=1"  # the www twin is the same site
        self.assertIn("Widget $19.99", self.call("open", "https://www.example.com/item"))
        _, handler = self.browser().contexts[-1].routes[-1]
        for url, nav, result in (("http://[2a01:4f8:aa:bb00::1]/", True, ("abort", "blockedbyclient")),
                                 ("https://shop.example.com/x", True, ("continue",)),
                                 ("https://cdn.other.net/app.js", False, ("continue",))):
            with self.subTest(url=url):
                route = tmb.FakeRoute(url, nav=nav)
                asyncio.run(handler(route))
                self.assertEqual(route.result, result)

    def test_same_site(self):
        for url in ("https://www.example.com/a", "https://example.com/", "https://m.example.com/", "about:blank",
                    "chrome-error://chromewebdata/"):
            self.assertTrue(core.same_site("https://www.example.com/item", url), url)
        for url in ("https://example.net/", "https://notexample.com/", "http://[2a01:4f8::1]/", "http://81.2.69.160/",
                    "https://example.com.evil.net/"):
            self.assertFalse(core.same_site("https://www.example.com/item", url), url)
        self.assertFalse(core.same_site("http://93.184.215.14/", "http://1.93.184.215.14/"))

    def test_reddit_network_policy_page_counts_as_blocked(self):
        self.assertTrue(core.detect_block(403, "Blocked", "You've been blocked by network security. To continue, "
                                                         "log in to your Reddit account."))
        self.assertTrue(core.detect_block(403, "reddit.com", "Your request has been blocked due to a network policy."))


# --- root: ra-homeline --------------------------------------------------------------------------------

class FakeBot:
    def __init__(self):
        self.calls = []

    def __call__(self, payload):
        self.calls.append(payload)
        return {"ok": True}


class RootBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.bot = FakeBot()
        self.state = self.dir / "browser"
        (self.state / rh.OUTBOX_NAME).mkdir(parents=True)
        for target, value in (("SECRETS_DIR", str(self.dir / "secrets")), ("PUBLIC_DIR", str(self.dir / "public")),
                              ("BROWSER_STATE", str(self.state)), ("DROPIN", str(self.dir / "dropin/60.conf")),
                              ("LAPTOP_DROPIN", str(self.dir / "ldrop/60.conf")),
                              ("is_root", lambda: True), ("invoke_bot", self.bot),
                              ("browser_uid", lambda: os.getuid()), ("reachable", lambda cfg: False)):
            p = mock.patch.object(rh, target, value)
            p.start()
            self.addCleanup(p.stop)
        for mod, k, v in ((rh.files, "journal", lambda tool, text: None),
                          (activity, "ACTIVITY_DIR", str(self.dir / "activity"))):
            p = mock.patch.object(mod, k, v)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"SUDO_USER": "agent"})
        env.start()
        self.addCleanup(env.stop)
        rh.write_private(os.path.join(rh.SECRETS_DIR, "approval.key"), KEY + "\n")

    def main(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            if stdin is not None:
                code = rh.run(list(argv), io.StringIO(stdin)) or 0
            else:
                code = rh.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def as_root(self):
        env = mock.patch.dict(os.environ, {"SUDO_USER": ""})
        env.start()
        self.addCleanup(env.stop)

    def events(self):
        return activity.read_local(activity.parse_since("1d"))


class SwitchTest(RootBase):
    def token(self, mode, iat=None, n=None, key=KEY):
        now = int(time.time())
        t = {"v": 1, "act": "switch", "mode": mode, "n": n or os.urandom(16).hex(), "iat": iat or now,
             "exp": now + 600, "u": OWNER_TG}
        t["sig"] = owner_decision.sign("homeline_switch", bytes.fromhex(key), t)
        return t

    def apply(self, token):
        code, out, _ = self.main("--approval", stdin=json.dumps(token))
        return code, json.loads(out.strip().splitlines()[-1])

    def test_on_off_by_the_owners_signed_command_only(self):
        self.assertEqual(rh.switch_state(), {})
        code, r = self.apply(self.token("on"))
        self.assertEqual(code, 0, r)
        self.assertTrue(r["text"].startswith("🏠 Home line on"))
        self.assertIn("Not set up yet", r["text"])
        sw = json.loads((self.dir / "public/switch.json").read_text())
        self.assertIs(sw["on"], True)
        self.assertEqual(oct((self.dir / "public/switch.json").stat().st_mode & 0o777), "0o644")
        tok = self.token("on")
        code, r = self.apply(dict(tok, mode="off"))  # changed after signing
        self.assertEqual(code, 3)
        code, r = self.apply(self.token("on", key="ee" * 32))
        self.assertEqual(code, 3)
        self.assertIn("signature", r["text"])
        code, _ = self.apply(tok)
        self.assertEqual(code, 0)
        code, r = self.apply(tok)  # replayed
        self.assertEqual(code, 3)
        self.assertIn("used already", r["text"])
        code, r = self.apply(self.token("on", iat=int(time.time()) - 100))  # older than the last change
        self.assertEqual(code, 3)
        self.assertIn("newer change", r["text"])
        ev = [e for e in self.events() if e["source"] == "homeline" and e["outcome"] == "done"]
        self.assertEqual([(e["action"], e["actor"]) for e in ev], [("on", "owner"), ("on", "owner")])

    def test_agent_may_switch_off_never_on(self):
        self.apply(self.token("on"))
        code, out, _ = self.main("--off")
        self.assertEqual(code, 0)
        self.assertIn("Only the owner can switch it on", out)
        self.assertIs(rh.switch_state()["on"], False)
        self.assertEqual([e["actor"] for e in self.events() if e["action"] == "off"], ["agent"])
        code, _, err = self.main("--setup", "ab", "100.64.0.2", "8787", "-")
        self.assertEqual(code, 3)
        self.assertIn("only for the owner", err)
        for cmd in ("--install", "--spool", "--transfer-key"):
            self.assertEqual(self.main(cmd)[0], 3, cmd)

    def test_status(self):
        code, out, _ = self.main("--status")
        self.assertEqual(code, 0)
        self.assertIn("Switch: off", out)
        self.assertIn("Set up: no", out)
        self.assertIn("Today: 0 of 5 automatic opens", out)


class SpoolApprovalTest(RootBase):
    URL = "https://www.reddit.com/search/?q=tent"

    def setUp(self):
        super().setUp()
        self.as_root()
        import email_approval
        import handler
        import telegram_bot
        self.ea, self.h, self.tb = email_approval, handler, telegram_bot
        self.api = support.FakeBotAPI()
        self.queued = []
        ssm = FakeSSM({f"{handler.SECRETS_PREFIX}/{email_approval.KEY_NAME}": KEY,
                       f"{handler.SECRETS_PREFIX}/telegram-webhook-secret": "s"})
        for mod, k, v in [(telegram_bot, "telegram_api", self.api), (handler, "ssm", ssm),
                          (handler, "queue_for_bridge", lambda body: self.queued.append(body)),
                          (handler, "CHAT_QUEUE_URL", "q"), (handler, "ALLOWED_USER_IDS", {OWNER_TG})]:
            p = mock.patch.object(mod, k, v)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": OWNER_TG})
        env.start()
        self.addCleanup(env.stop)

        def invoke(payload):
            self.bot.calls.append(payload)
            out = json.loads(json.dumps(handler.handler(json.loads(json.dumps(payload)), None)))
            if not out.get("ok"):
                raise rh.Refused(f"the Telegram bot didn't take it: {out.get('error')}")  # as approval.invoke_bot
            return out
        p = mock.patch.object(rh, "invoke_bot", invoke)
        p.start()
        self.addCleanup(p.stop)

    def spool(self, name, data):
        p = self.state / rh.OUTBOX_NAME / name
        p.write_text(json.dumps(data) if isinstance(data, dict) else data)
        return p

    def tap(self, data, text, entities=None):
        cq = {"id": "q1", "from": {"id": int(OWNER_TG)}, "data": data,
              "message": {"message_id": 5, "chat": {"id": 42}, "text": text, "entities": entities,
                          "reply_markup": support.approval_markup(data)}}
        self.h._secrets["telegram-webhook-secret"] = "s"
        return self.tb.handle_telegram({"body": json.dumps({"callback_query": cq})},
                                      {"x-telegram-bot-api-secret-token": "s"})

    def test_uses_go_to_the_activity_log_and_junk_is_dropped(self):
        self.spool("use-0123456789ab.json", {"kind": "use", "url": self.URL, "how": "auto", "outcome": "opened",
                                             "day_count": 3})
        self.spool("use-0123456789ac.json", "not json")
        self.spool("other.txt", "x")
        os.symlink("/etc/passwd", self.state / rh.OUTBOX_NAME / "use-0123456789ad.json")
        code, out, err = self.main("--spool")
        self.assertEqual(code, 0, err)
        self.assertIn("1 handled, 3 dropped", out)
        self.assertEqual(list((self.state / rh.OUTBOX_NAME).iterdir()), [])
        (ev,) = [e for e in self.events() if e["source"] == "homeline"]
        self.assertEqual((ev["action"], ev["outcome"], ev["actor"]), ("open", "done", "agent"))
        self.assertEqual(ev["subject"], "www.reddit.com via the home line (auto, reported by the browser)")
        self.assertEqual(ev["details"], {"how": "auto", "result": "opened", "today": 3, "reported_by": "browser"})

    def test_a_claimed_approval_is_checked_against_roots_record(self):
        """The browser's "how": "approved" is only believed when root's used-request record says the owner
        approved that request for that site; otherwise the log says "approved-unverified"."""
        self.spool("request-0123456789ab.json", {"kind": "request", "url": self.URL})
        self.assertEqual(self.main("--spool")[0], 0)
        (prop,) = [c["homeline_proposal"] for c in self.bot.calls if "homeline_proposal" in c]
        self.tap(f"homeline:a:{prop['id']}:{prop['hash']}", self.api.calls[-1][1]["text"])
        (body,) = self.queued
        self.assertEqual(self.main("--approval", stdin=json.dumps(body["homeline_approval"]))[0], 0)
        for i, rid in enumerate((prop["id"], "f" * 12)):  # the approved request, then one nobody approved
            self.spool(f"use-01234567890{i}.json", {"kind": "use", "url": self.URL, "how": "approved",
                                                    "outcome": "opened", "request": rid})
        self.assertEqual(self.main("--spool")[0], 0)
        uses = [e for e in self.events() if e["source"] == "homeline" and e["action"] == "open"
                and e["outcome"] == "done"]
        self.assertEqual([(e["request_id"], e["details"]["how"], e["details"]["reported_by"]) for e in uses],
                         [(prop["id"], "approved", "browser"), ("f" * 12, "approved-unverified", "browser")])

    def test_background_quota_notice_reports_once_without_opening_or_queuing_a_turn(self):
        with mock.patch.object(rh.approval, "quota_admission", return_value=(0, 10)):
            for suffix in ("ab", "ac"):
                self.spool(f"request-0123456789{suffix}.json", {"kind": "request", "url": self.URL})
                code, out, err = self.main("--spool")
                self.assertEqual(code, 0, err)
                self.assertIn("0 handled, 1 dropped", out)
        message, = [args for method, args in self.api.calls if method == "sendMessage"]
        self.assertEqual(str(message["chat_id"]), OWNER_TG)
        self.assertIn("Home line request limit is 0", message["text"])
        self.assertNotIn(self.URL, message["text"])
        self.assertEqual(self.queued, [])

    def test_request_tap_approve_grants_that_url_once(self):
        self.spool("request-0123456789ab.json", {"kind": "request", "url": self.URL})
        self.spool("request-0123456789ac.json", {"kind": "request", "url": self.URL})  # same URL: one card
        self.assertEqual(self.main("--spool")[0], 0)
        (prop,) = [c["homeline_proposal"] for c in self.bot.calls if "homeline_proposal" in c]
        method, shown = self.api.calls[-1]
        self.assertTrue(shown["text"].startswith("🏠 Open this page via the home line?\nSite:"))
        self.assertIn(f"URL: {self.URL}", shown["text"])
        self.assertNotIn("UTC", shown["text"])
        self.assertEqual([b["text"] for row in shown["reply_markup"]["inline_keyboard"] for b in row],
                         ["Approve", "Discard"])
        self.tap(f"homeline:a:{prop['id']}:{prop['hash']}", shown["text"], shown["entities"])
        (body,) = self.queued
        code, out, err = self.main("--approval", stdin=json.dumps(body["homeline_approval"]))
        self.assertEqual(code, 0, (out, err))
        result = json.loads(out)
        self.assertTrue(result["detailed"])
        visible, detail = result["text"].split("── Details ──")
        self.assertIn("✅ Home line approved", visible)
        self.assertIn("Until:", visible)
        self.assertIn(self.URL, detail)
        (g,) = json.loads((self.dir / "public/grants.json").read_text())
        self.assertEqual((g["id"], g["url"]), (prop["id"], self.URL))
        code, out, _ = self.main("--approval", stdin=json.dumps(body["homeline_approval"]))
        self.assertEqual(code, 3)  # each tap works once
        actions = [(e["action"], e["outcome"]) for e in self.events() if e["source"] == "homeline"]
        self.assertIn(("request", "proposed"), actions)
        self.assertIn(("open", "approved"), actions)

    def test_proposal_tap_and_approved_use_keep_separate_turns(self):
        from ra_common import trace
        with mock.patch.object(trace, "TRACE_DIR", str(self.dir / "actions")):
            self.spool("request-0123456789ab.json", {"kind": "request", "url": self.URL,
                                                    "trace_id": "t_aaaaaaaa"})
            self.assertEqual(self.main("--spool")[0], 0)
            (proposal,) = [c["homeline_proposal"] for c in self.bot.calls if "homeline_proposal" in c]
            self.tap(f"homeline:a:{proposal['id']}:{proposal['hash']}", self.api.calls[-1][1]["text"])
            payload = self.queued[-1]["homeline_approval"]
            with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
                self.assertEqual(self.main("--approval")[0], 0)
            self.spool("use-0123456789ac.json", {"kind": "use", "url": self.URL, "how": "approved",
                                                "request": proposal["id"], "outcome": "opened",
                                                "trace_id": "t_bbbbbbbb"})
            self.assertEqual(self.main("--spool")[0], 0)
            events = {e["action"]: e for p in pathlib.Path(trace.TRACE_DIR).glob("*.jsonl")
                      for e in map(json.loads, p.read_text().splitlines())}

        request, approve, use = (events[f"homeline.{kind}"] for kind in ("request", "approve", "use"))
        self.assertEqual([e["trace_id"] for e in (request, approve, use)], ["t_aaaaaaaa", None, "t_bbbbbbbb"])
        self.assertEqual({e["meta"]["request_id"] for e in (request, approve, use)}, {proposal["id"]})
        self.assertEqual(approve["meta"]["origin_trace_id"], request["trace_id"])
        self.assertEqual(use["meta"]["how"], "approved")
        self.assertNotIn(self.URL, json.dumps(events))

    def test_discard_and_foreign_preview(self):
        self.spool("request-0123456789ab.json", {"kind": "request", "url": self.URL})
        self.main("--spool")
        prop = [c["homeline_proposal"] for c in self.bot.calls if "homeline_proposal" in c][-1]
        self.tap(f"homeline:a:{prop['id']}:{prop['hash']}", "🏠 Open this page via the home line? bank.example")
        code, out, _ = self.main("--approval", stdin=json.dumps(self.queued[-1]["homeline_approval"]))
        self.assertEqual(code, 3)
        self.assertIn("isn't request", out)
        self.tap(f"homeline:d:{prop['id']}:{prop['hash']}", self.api.calls[0][1]["text"])
        code, out, _ = self.main("--approval", stdin=json.dumps(self.queued[-1]["homeline_approval"]))
        self.assertEqual(code, 0)
        self.assertIn("discarded", out)
        self.assertFalse((self.dir / "public/grants.json").exists())


class SetupInstallTest(RootBase):
    def test_setup_derives_the_same_token_and_seals_the_auth_key(self):
        self.as_root()
        code, peer, _ = self.main("--transfer-key")
        self.assertEqual(code, 0)
        private, public = sealed.keypair()
        key = sealed.shared(private, peer.strip(), rh.SETUP_DOMAIN)
        blob = sealed.seal(key, rh.SETUP_DOMAIN, rh.AUTH_LABEL, b"tskey-auth-abcdefghijkl")
        code, out, err = self.main("--setup", public, "100.64.0.2", "8787", blob)
        self.assertEqual(code, 0, err)
        cfg = rh.load_config()
        self.assertEqual((cfg["address"], cfg["port"], cfg["token"]),
                         ("100.64.0.2", 8787, sealed.derive(key, rh.TOKEN_PURPOSE)))
        for server, port, purpose in (("browser", 8787, rh.TOKEN_PURPOSE),
                                      ("laptop-browser", rh.LAPTOP_PORT, rh.LAPTOP_TOKEN_PURPOSE)):
            pairing = rh.path(f"{server}-pairing.json")
            self.assertEqual(os.stat(pairing).st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(rh.read_private(pairing)),
                             {"address": "100.64.0.2", "port": port, "token": sealed.derive(key, purpose)})
        self.assertEqual(rh.read_private(rh.path("tailscale-auth-key")), "tskey-auth-abcdefghijkl")
        self.assertEqual(oct(os.stat(rh.path("config.json")).st_mode & 0o777), "0o600")
        bad = sealed.seal(key, b"other-domain", rh.AUTH_LABEL, b"tskey-auth-abcdefghijkl")
        self.assertEqual(self.main("--setup", public, "100.64.0.2", "8787", bad)[0], 3)
        self.assertEqual(self.main("--setup", public, "192.168.1.2", "8787", "-")[0], 3)

    def test_disabled_browser_servers_do_not_read_home_line_config(self):
        self.as_root()
        with (mock.patch.object(rh.instance_switches, "load", return_value={"mcp": {"enabled": []}}),
              mock.patch.object(rh, "read_private") as read,
              mock.patch.object(rh, "join_tailnet") as join):
            code, out, err = self.main("--install")
        self.assertEqual(code, 0, err)
        self.assertIn("disabled", out)
        read.assert_not_called()
        join.assert_not_called()

    def test_single_browser_install_reads_only_its_pairing(self):
        self.as_root()
        rh.write_private(rh.path("config.json"), "legacy pairing that must not be opened")
        for server, other, unit, other_unit in (
            ("browser", "laptop-browser", rh.BROWSER_UNIT, rh.LAPTOP_UNIT),
            ("laptop-browser", "browser", rh.LAPTOP_UNIT, rh.BROWSER_UNIT),
        ):
            with self.subTest(server=server):
                pairing = rh.path(f"{server}-pairing.json")
                cfg = {"address": "100.64.0.2", "port": 8790, "token": TOKEN}
                rh.write_private(pairing, json.dumps(cfg))
                stale = rh.path(f"{other}.json")
                rh.write_private(stale, "stale credential")
                with (mock.patch.object(rh.instance_switches, "load", return_value={"mcp": {"enabled": [server]}}),
                      mock.patch.object(rh, "read_private", wraps=rh.read_private) as read,
                      mock.patch.object(rh, "join_tailnet", return_value=("100.64.0.7", "joined")),
                      mock.patch.object(rh.owner_tz, "installed", return_value="Asia/Tokyo"),
                      mock.patch.object(rh, "systemctl") as systemctl):
                    code, out, err = self.main("--install")
                self.assertEqual(code, 0, err)
                self.assertIn("Mac 100.64.0.2:8790", out)
                read.assert_called_once_with(pairing)
                self.assertEqual(json.loads(rh.read_private(rh.path(f"{server}.json"))), dict(cfg, tz="Asia/Tokyo"))
                self.assertFalse(os.path.exists(stale))
                systemctl.assert_any_call("try-restart", unit)
                self.assertNotIn(mock.call("try-restart", other_unit), systemctl.call_args_list)

    def test_single_browser_with_legacy_pairing_requires_explicit_repair(self):
        self.as_root()
        rh.write_private(rh.path("config.json"), "legacy pairing that must not be opened")
        for server in ("browser", "laptop-browser"):
            with self.subTest(server=server):
                with (mock.patch.object(rh.instance_switches, "load", return_value={"mcp": {"enabled": [server]}}),
                      mock.patch.object(rh, "read_private") as read,
                      mock.patch.object(rh, "join_tailnet") as join):
                    code, _, err = self.main("--install")
                self.assertEqual(code, 1)
                self.assertIn("Rerun make home-line-setup on the laptop", err)
                read.assert_not_called()
                join.assert_not_called()

    def test_install_joins_and_gives_the_browser_its_config(self):
        self.as_root()
        rh.write_private(rh.path("config.json"), json.dumps({"address": "100.64.0.2", "port": 8787, "token": TOKEN}))
        rh.write_private(rh.path("tailscale-auth-key"), "tskey-auth-abcdefghijkl")
        calls, state = [], {"s": "NeedsLogin"}

        def tailscale(*args, check=False, timeout=60):
            calls.append(args)
            if args[0] == "up":
                state["s"] = "Running"
            out = {"status": json.dumps({"BackendState": state["s"]}), "ip": "100.64.0.7\n"}.get(args[0], "")
            return types.SimpleNamespace(returncode=0, stdout=out, stderr="")
        systemctl = []
        with mock.patch.object(rh, "tailscale", tailscale), mock.patch.object(rh, "TAILSCALE", sys.executable), \
                mock.patch.object(rh, "systemctl", lambda *a: systemctl.append(a)):
            code, out, err = self.main("--install")
        self.assertEqual(code, 0, err)
        self.assertIn("host address: 100.64.0.7", out)
        up = [c for c in calls if c[0] == "up"][0]
        self.assertIn("--shields-up", up)
        self.assertIn("--accept-dns=false", up)
        self.assertIn("--advertise-tags=tag:ra-host", up)
        self.assertFalse(os.path.lexists(rh.path("tailscale-auth-key")))  # one-off: gone once joined
        dropin = (self.dir / "dropin/60.conf").read_text()
        self.assertIn("IPAddressAllow=100.64.0.2/32", dropin)
        self.assertIn(f"LoadCredential=home-line:{rh.path('browser.json')}", dropin)
        self.assertEqual(json.loads(rh.read_private(rh.path("browser.json")))["token"], TOKEN)
        self.assertIn(("try-restart", rh.BROWSER_UNIT), systemctl)
        os.unlink(rh.path("config.json"))
        with mock.patch.object(rh, "systemctl", lambda *a: None):
            code, out, _ = self.main("--install")
        self.assertIn("not set up", out)
        self.assertFalse((self.dir / "dropin/60.conf").exists())

    def test_dropin_is_the_browsers_only_way_to_the_mac(self):
        """The template denies the tailnet to every ra-mcp@ unit; this drop-in, for ra-mcp@browser only, lets exactly
        the Mac's address through and hands the credential to that unit's own user (not a user all servers share)."""
        self.assertIn('DROPIN = "/etc/systemd/system/ra-mcp@browser.service.d/60-home-line.conf"',
                      (ROOT / "host/bin/ra-homeline").read_text())  # RootBase points rh.DROPIN at a temp dir
        self.assertEqual(rh.BROWSER_USER, "ra-mcp-browser")  # mcp_runtime.run_user("browser"), the unit's User=
        for addr, allow in (("100.64.0.2", "IPAddressAllow=100.64.0.2/32"),
                            ("fd7a:115c:a1e0::5", "IPAddressAllow=fd7a:115c:a1e0::5/128")):
            text = rh.dropin_text({"address": addr})
            lines = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
            self.assertEqual(lines, ["[Service]", f"LoadCredential=home-line:{rh.path('browser.json')}", allow])
        template = (ROOT / "host/systemd/ra-mcp@.service").read_text()
        self.assertIn("IPAddressDeny=100.64.0.0/10 fd7a:115c:a1e0::/48", template)
        self.assertIn("User=ra-mcp-%i", template)


# --- the wake bot and the bridge ----------------------------------------------------------------------

class LambdaTest(unittest.TestCase):
    def setUp(self):
        import email_approval
        import handler
        import homeline
        self.h, self.hl = handler, homeline
        self.queued, self.sent, self.state = [], [], {"Name": "running"}
        support.LAMBDA_ACTIVITY.clear()
        ssm = FakeSSM({f"{handler.SECRETS_PREFIX}/{email_approval.KEY_NAME}": KEY})
        for k, v in (("ssm", ssm), ("CHAT_QUEUE_URL", "q"), ("ALLOWED_USER_IDS", {OWNER_TG}),
                     ("queue_for_bridge", lambda body: self.queued.append(body)),
                     ("send_to_bridge", lambda body: self.sent.append(body)),
                     ("instance", lambda: {"State": self.state})):
            p = mock.patch.object(handler, k, v)
            p.start()
            self.addCleanup(p.stop)

    def say(self, text):
        r = self.hl.cmd_homeline(text, 7, OWNER_TG)
        return json.loads(r["body"]).get("text") if r["body"].startswith("{") else None

    def test_on_off_are_signed_for_ra_homeline(self):
        self.assertIsNone(self.say("/homeline on"))
        tok = self.queued[-1]["homeline_approval"]
        self.assertEqual((tok["act"], tok["mode"], tok["u"]), ("switch", "on", OWNER_TG))
        rh.check_switch_token(tok, bytes.fromhex(KEY), int(time.time()))
        self.assertEqual(owner_decision.signing_input("homeline_switch", tok), rh.switch_signing_input(tok))
        self.say("/homeline off")
        self.assertEqual(self.queued[-1]["homeline_approval"]["mode"], "off")
        ev = [(e["source"], e["action"], e["outcome"]) for e in support.LAMBDA_ACTIVITY]
        self.assertEqual(ev, [("homeline", "on", "approved"), ("homeline", "off", "approved")])

    def test_only_the_owner_switches(self):
        with mock.patch.object(self.h, "ALLOWED_USER_IDS", {OWNER_TG, "7"}), \
                mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": f"{OWNER_TG},7"}):
            r = self.hl.cmd_homeline("/homeline on", 7, "7")
        self.assertIn("Not allowed", json.loads(r["body"])["text"])
        self.assertEqual(self.queued, [])
        ev = [(e["source"], e["action"], e["outcome"]) for e in support.LAMBDA_ACTIVITY]
        self.assertEqual(ev, [("homeline", "on", "refused")])

    def test_status_and_usage(self):
        self.assertIsNone(self.say("/homeline"))
        self.assertEqual(self.sent[-1]["homeline_status"], True)
        self.state["Name"] = "stopped"
        self.assertIn("unknown (agent host is stopped)", self.say("/homeline status"))
        self.assertIn("/homeline on | off | status", self.say("/homeline maybe"))
        self.assertEqual(self.queued, [])

    def test_routed_and_in_the_menu(self):
        import commands
        self.assertEqual(self.h.COMMANDS["homeline"][0], self.h.LAMBDA)
        self.assertIn("homeline", dict(commands.MENU))
        self.assertIn("/homeline", commands.HELP)


class BridgeTest(unittest.TestCase):
    def test_status_keeps_usage_and_waiting_visible_and_folds_only_endpoints(self):
        tg = support.FakeTelegram()
        out = ("Switch: on\nSet up: yes (Mac 192.0.2.1:9000)\nMac proxy: offline\n"
               "Laptop browser: reachable (Mac 192.0.2.1:9001)\nToday: 2 of 3 automatic opens\nWaiting approvals: 1")
        result = types.SimpleNamespace(returncode=0, stdout=out.encode(), stderr=b"")
        email_relay.run_homeline_status(notice_sender(tg), {"chat_id": 7}, mock.Mock(return_value=result))
        card = tg.sent[-1]["text"]
        visible = card.removesuffix(card.detail)
        for text in ("Switch: on", "Mac proxy: offline", "Laptop browser: reachable", "Today: 2", "Waiting approvals: 1"):
            self.assertIn(text, visible)
        self.assertNotIn("192.0.2.1", visible)
        self.assertIn("192.0.2.1:9001", card.detail)
        result.returncode, result.stderr = 1, ("x" * 400 + "tail <&>").encode()
        for status in (email_relay.run_sendas_status, email_relay.run_homeline_status):
            status(notice_sender(tg), {"chat_id": 7}, mock.Mock(return_value=result))
            card = tg.sent[-1]["text"]
            self.assertIn("… ", card.detail)
            self.assertIn("tail <&>", card.detail)
            self.assertNotIn("tail", card.removesuffix(card.detail))

    def test_relays_to_ra_homeline(self):
        calls, sent = [], []
        tg = types.SimpleNamespace(send=lambda chat_id, text, **_options: sent.append(text))

        def runner(argv, input, capture_output, timeout):
            calls.append(argv)
            out = b"Switch: on" if "--status" in argv else b'{"text": "\\ud83c\\udfe0 Home line on", "notified": false}'
            return types.SimpleNamespace(returncode=0, stdout=out, stderr=b"")

        email_relay.run_homeline_approval(notice_sender(tg), {"chat_id": 7, "homeline_approval": {"act": "switch"}}, runner)
        email_relay.run_homeline_status(notice_sender(tg), {"chat_id": 7, "homeline_status": True}, runner)
        self.assertEqual(calls, [["sudo", "-n", "/usr/local/bin/ra-homeline", "--approval"],
                                 ["sudo", "-n", "/usr/local/bin/ra-homeline", "--status"]])
        self.assertEqual(sent, ["🏠 Home line on", "🏠 Home line\nSwitch: on"])
        self.assertTrue(email_relay.wanted({"homeline_approval": {}}))
        self.assertTrue(email_relay.wanted({"homeline_status": True}))


if __name__ == "__main__":
    unittest.main()
