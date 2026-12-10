"""Offline tests for the laptop browser's host side (docs/architecture/laptop-browser.md): the laptop-browser MCP
server's refusals, set-up and offline answers, session handling against a fake daemon, the metadata-only outbox,
its registry entry, and root's part in ra-homeline (setup token, credential + drop-in, --spool-laptop).

Run: make test   (or: python -m unittest discover -s tests)
"""

import asyncio
import base64
import json
import os
import pathlib
import sys
import tempfile
import time
import tomllib
import types
import unittest
from unittest import mock

from support import notice_sender
import support  # noqa: F401  (host/lib on sys.path, test isolation)
from support import ROOT

import browser_trace  # noqa: E402

sys.path.insert(0, str(ROOT / "host/mcp/servers/laptop-browser"))
import laptop_core as lc  # noqa: E402

import test_home_line as thl  # noqa: E402  (RootBase: ra-homeline in temp dirs)
import owner_decision  # noqa: E402 (Lambda path added by test_home_line)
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
        self.on = [True]  # the owner's switch (/laptop on)
        self.lb = lc.LaptopBrowser(CFG, self.dir / "state", self.dir / "outbox", client=self.daemon,
                                   clock=lambda: self.now[0], switch=lambda: self.on[0])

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
    async def call(self, method, trace_id, *args):
        headers = {"mcp-session-id": "k", browser_trace.TRACE_HEADER: trace_id}
        ctx = types.SimpleNamespace(request_context=types.SimpleNamespace(
            request=types.SimpleNamespace(headers=headers)))
        return await browser_trace.call(ctx, self.lb, method, *args)

    def test_session_start_and_calls_use_request_ids_end_has_no_turn(self):
        async def run():
            await self.call("open", "t_aaaaaaaa", PAGE["url"])
            await self.call("read", "t_bbbbbbbb")
            await self.call("close", "t_cccccccc")

        asyncio.run(run())
        calls = self.calls()
        self.assertEqual([e["trace_id"] for e in calls], ["t_aaaaaaaa", "t_bbbbbbbb", "t_cccccccc"])
        start, end = [e for e in self.events() if e["kind"] == "session"]
        self.assertEqual(start["trace_id"], "t_aaaaaaaa")
        self.assertNotIn("trace_id", end)
        self.assertEqual({e["session_id"] for e in calls}, {start["id"], end["id"]})

    def test_open_read_links_and_the_untrusted_frame(self):
        out = self.lb.open("k", "https://www.zocdoc.com/search?q=dermatologist", max_chars=500)
        self.assertTrue(out.startswith(lc.web_rules.UNTRUSTED))
        self.assertIn("laptop agent Chrome", out)
        state = lc.site_ladder.load(self.dir / "state" / lc.site_ladder.LAPTOP_FILE, laptop=True)
        self.assertEqual(state["sites"], {"zocdoc.com": {"result": "ok", "updated": int(self.now[0])}})
        self.assertNotIn("site-ladder record", out)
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
        state = lc.site_ladder.load(self.dir / "state" / lc.site_ladder.LAPTOP_FILE, laptop=True)
        self.assertEqual(state["sites"]["zocdoc.com"]["result"], "blocked")
        self.assertEqual([c[0] for c in self.daemon.calls].count("/open"), 1)
        self.assertEqual(self.calls()[-1]["outcome"], "blocked")

    def test_failed_opens_and_unrelated_reads_do_not_train_the_ladder(self):
        ladder = self.dir / "state" / lc.site_ladder.LAPTOP_FILE
        self.daemon.answers["/open"] = (200, dict(PAGE, status=500))
        self.lb.open("k", PAGE["url"])
        self.lb.read("k")
        self.assertFalse(ladder.exists())

    def test_mac_input_refusal_is_traced_with_a_fixed_reason(self):
        self.lb.open("k", PAGE["url"])
        self.daemon.answers["/click"] = (409, {"code": "hit_target", "error": "page content"})
        self.lb.click("k", "#a")
        self.assertEqual(self.calls()[-1]["reason"], "hit_target")
        self.assertNotIn("page content", json.dumps(self.calls()))

    def test_an_expired_daemon_session_is_reopened_once(self):
        async def run():
            await self.call("open", "t_aaaaaaaa", PAGE["url"])
            self.daemon.answers["/read"] = [(401, {"error": "expired", "code": "session"}), (200, dict(PAGE))]
            self.assertTrue((await self.call("read", "t_bbbbbbbb")).startswith(lc.web_rules.UNTRUSTED))
            await self.call("close", "t_cccccccc")

        asyncio.run(run())
        self.assertEqual([c[0] for c in self.daemon.calls], ["/session", "/open", "/read", "/session", "/read", "/close"])
        start, end = [e for e in self.events() if e["kind"] == "session"]
        self.assertEqual((start["phase"], start["trace_id"], end["phase"], end["calls"]),
                         ("start", "t_aaaaaaaa", "end", 2))
        self.assertNotIn("trace_id", end)
        calls = self.calls()
        self.assertEqual([e["trace_id"] for e in calls], ["t_aaaaaaaa", "t_bbbbbbbb", "t_cccccccc"])
        self.assertEqual({e["session_id"] for e in calls}, {start["id"], end["id"]})

    def test_close_after_disconnect_still_emits_unlinked_totals(self):
        async def run():
            await self.call("open", "t_aaaaaaaa", PAGE["url"])
            self.daemon.up = False
            self.assertEqual(await self.call("read", "t_bbbbbbbb"), lc.OFFLINE)
            await self.call("close", "t_cccccccc")

        asyncio.run(run())
        start, end = [e for e in self.events() if e["kind"] == "session"]
        self.assertEqual((start["phase"], start["trace_id"], end["phase"], end["calls"], end["opens"]),
                         ("start", "t_aaaaaaaa", "end", 2, 1))
        self.assertNotIn("trace_id", end)
        self.assertEqual({e["session_id"] for e in self.calls()}, {start["id"], end["id"]})
        self.assertNotIn("/close", [c[0] for c in self.daemon.calls])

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


class SwitchTest(Base):
    """The owner's switch (/laptop on|off): off refuses every tool at once and nothing reaches the Mac."""

    def test_off_refuses_every_tool_without_contacting_the_mac(self):
        self.on[0] = False
        outs = [self.lb.open("k", "https://www.zocdoc.com/"), self.lb.read("k"), self.lb.links("k"),
                self.lb.click("k", "1"), self.lb.type("k", "#q", "x"), self.lb.screenshot("k"), self.lb.close("k")]
        self.assertEqual(outs, [lc.SWITCHED_OFF] * 7)
        self.assertIn("switched off by the owner (/laptop on in Telegram)", lc.SWITCHED_OFF)
        self.assertEqual(self.daemon.calls, [])
        self.assertEqual({e["outcome"] for e in self.calls()}, {"switched_off"})
        self.assertEqual([e["tool"] for e in self.calls()][-1], "laptop_close")
        for outcome in {e["outcome"] for e in self.calls()}:
            self.assertIn(outcome, rh.LAPTOP_RESULTS)

    def test_switching_off_mid_session_drops_it_without_a_close_to_the_mac(self):
        self.assertIn("Dr. A", self.lb.open("k", "https://www.zocdoc.com/"))
        n = len(self.daemon.calls)
        self.on[0] = False
        self.assertEqual(self.lb.read("k"), lc.SWITCHED_OFF)
        self.assertEqual(len(self.daemon.calls), n)  # no /read, no /close
        self.assertEqual(self.lb.sessions, {})
        ends = [e for e in self.events() if e["kind"] == "session" and e["phase"] == "end"]
        self.assertEqual([e["why"] for e in ends], ["switched_off"])
        self.now[0] += lc.IDLE_CLOSE_SEC + 1
        self.assertEqual(self.lb.close_idle(), [])

    def test_idle_close_while_off_doesnt_contact_the_mac(self):
        self.lb.open("k", "https://www.zocdoc.com/")
        n = len(self.daemon.calls)
        self.on[0] = False
        self.now[0] += lc.IDLE_CLOSE_SEC + 1
        self.assertEqual(self.lb.close_idle(), ["k"])
        self.assertEqual(len(self.daemon.calls), n)

    def test_on_again_works_as_before(self):
        self.on[0] = False
        self.lb.open("k", "https://www.zocdoc.com/")
        self.on[0] = True
        self.assertIn("Dr. A", self.lb.open("k", "https://www.zocdoc.com/"))
        self.assertEqual([c[0] for c in self.daemon.calls], ["/session", "/open"])

    def test_not_set_up_still_says_so_first(self):
        lb = lc.LaptopBrowser(None, self.dir / "state", self.dir / "outbox", switch=lambda: False)
        self.assertEqual(lb.open("k", "https://example.com/"), lc.NOT_SET_UP)

    def test_switch_file_must_be_the_owners_and_say_on(self):
        p = self.dir / "laptop-switch.json"
        me = os.getuid()
        self.assertFalse(lc.switch_on(str(p), me))  # missing: off
        p.write_text(json.dumps({"on": True}))
        os.chmod(p, 0o644)
        self.assertTrue(lc.switch_on(str(p), me))
        self.assertFalse(lc.switch_on(str(p), me + 1))  # not root's (owner's) file
        os.chmod(p, 0o666)
        self.assertFalse(lc.switch_on(str(p), me))  # others could write it
        os.chmod(p, 0o644)
        for data in ({"on": False}, {"on": "true"}, [True]):
            p.write_text(json.dumps(data))
            self.assertFalse(lc.switch_on(str(p), me), data)
        p.write_text("not json")
        self.assertFalse(lc.switch_on(str(p), me))
        link = self.dir / "link.json"
        q = self.dir / "real.json"
        q.write_text(json.dumps({"on": True}))
        os.chmod(q, 0o644)
        link.symlink_to(q)
        self.assertFalse(lc.switch_on(str(link), me))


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


class LoopbackAuthTest(unittest.IsolatedAsyncioTestCase):
    async def test_every_http_method_requires_the_bearer(self):
        import laptop_mcp_auth as auth
        app = mock.AsyncMock()
        refused = mock.Mock()
        handle = auth.require_bearer(app, "a" * 64, refused)
        valid = (b"authorization", b"Bearer " + b"a" * 64)
        for method in ("POST", "GET", "DELETE"):
            for headers in ([], [(b"authorization", b"Bearer wrong")], [valid, valid]):
                with self.subTest(method=method, headers=headers):
                    send = mock.AsyncMock()
                    await handle({"type": "http", "method": method, "headers": headers}, None, send)
                    self.assertEqual(send.call_args_list[0].args[0]["status"], 401)
                    app.assert_not_awaited()
        scope = {"type": "http", "method": "POST", "headers": [valid]}
        await handle(scope, None, None)
        app.assert_awaited_once_with(scope, None, None)
        self.assertEqual(refused.call_count, 9)

    def test_install_and_provider_headers(self):
        import laptop_mcp_auth as auth
        from mcp_host import mcp_registry as reg, mcp_runtime as rt, mcp_sync as sync

        server = next(s for s in reg.load(ROOT / "host") if s["name"] == auth.NAME)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(auth, "TOKEN_FILE", pathlib.Path(d) / "token"), \
                mock.patch.object(auth.grp, "getgrnam") as grp, mock.patch.object(auth.os, "fchown") as chown:
            grp.return_value.gr_gid = 123
            self.assertTrue(auth.install_token())
            chown.assert_called_once_with(mock.ANY, 0, 123)
            self.assertEqual(auth.TOKEN_FILE.stat().st_mode & 0o777, 0o640)
            token = auth.read_token(auth.TOKEN_FILE)
            self.assertFalse(auth.install_token())
            self.assertIn(f"LoadCredential={auth.CREDENTIAL}:{auth.TOKEN_FILE}", rt.dropin_text(server, ROOT / "host"))
            self.assertNotIn(token, rt.dropin_text(server, ROOT / "host"))
            desired = sync.desired([server], "codex", "main")[0]
            self.assertEqual(desired["headers"], {})
            desired["headers"] = auth.client_headers(desired)
            for provider in ("claude", "codex", "local"):
                mod = sync.load_provider(provider, ROOT / "host")
                if provider == "claude":
                    headers = mod.entry(desired)["headers"]
                    self.assertEqual(headers.pop("x-ra-trace-id"), "${RA_TRACE_ID:-untracked}")
                else:
                    headers = tomllib.loads(mod.table(desired))["mcp_servers"][auth.NAME]["http_headers"]
                self.assertEqual(headers, {"Authorization": f"Bearer {token}"})

            config = pathlib.Path(d) / "config"
            config.touch(mode=0o644)
            sync.write_text(config, "config with bearer", private=True)
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)

    def test_auth_refusal_is_rate_limited_metadata_only(self):
        with tempfile.TemporaryDirectory() as d:
            browser = lc.LaptopBrowser(None, d, None, clock=lambda: 10)
            browser.auth_refused()
            browser.auth_refused()
            events = [json.loads(p.read_text()) for p in (pathlib.Path(d) / lc.OUTBOX_NAME).iterdir()]
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["tool"], events[0]["outcome"], events[0]["reason"]),
                         ("mcp_auth", "refused", "mcp_auth"))


class RegistryTest(unittest.TestCase):
    def test_server_runs_and_the_owners_switch_gates_it(self):
        """The server is enabled (its tools are announced); /laptop on|off decides whether they do anything, and
        the switch file it reads is the one ra-homeline writes."""
        import mcp_host.mcp_registry as reg
        s = json.loads((ROOT / "host/mcp/servers/laptop-browser/server.json").read_text())
        self.assertIs(s["enabled"], True)
        self.assertEqual(lc.SWITCH_FILE, f"/var/lib/ra-homeline/{rh.LAPTOP_SWITCH}")
        self.assertIn('PUBLIC_DIR = "/var/lib/ra-homeline"', (ROOT / "host/bin/ra-homeline").read_text())
        self.assertEqual(set(s["host_lib"]), {"browser_trace.py", "host_config.py", "laptop_mcp_auth.py", "sandbox_net.py",
                                              "site_ladder.py", "trace_id.py", "web_rules.py"})
        self.assertEqual(set(s["tools"]["allow"]), set(rh.LAPTOP_TOOLS))
        self.assertEqual(reg.validate(s, ROOT / "host/mcp/servers/laptop-browser", ROOT / "host"), [])
        server = (ROOT / "host/mcp/servers/laptop-browser/server.py").read_text()
        for tool in s["tools"]["allow"]:
            self.assertIn(f'name="{tool}"', server)
        self.assertEqual(lc.OUTBOX_NAME, rh.LAPTOP_OUTBOX)
        self.assertEqual(rh.LAPTOP_USER, "ra-mcp-laptop-browser")


# --- root: ra-homeline's laptop part ---------------------------------------------------------------

class RootLaptopBase(thl.RootBase):
    def setUp(self):
        super().setUp()
        self.as_root()
        from ra_common import trace
        self.addCleanup(trace.TRACE.clear)  # rh.main leaves its run's event behind for the next tool
        trace_path = mock.patch.object(trace, "TRACE_DIR", str(self.dir / "actions"))
        trace_path.start()
        self.addCleanup(trace_path.stop)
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


class RootLaptopTest(RootLaptopBase):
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
                                              "outcome": "blocked", "trace_id": "t_aaaaaaaa",
                                              "session_id": "aaaaaaaaaaaa"})
        self.spool("call-0123456789ac.json", {"kind": "call", "tool": "rm -rf", "domain": "https://x/?q=secret",
                                              "outcome": "pwned", "trace_id": "bad-id", "session_id": "bad-id"})
        self.spool("session-0123456789ad.json", {"kind": "session", "phase": "start", "id": "aaaaaaaaaaaa",
                                                 "trace_id": "t_aaaaaaaa"})
        self.spool("session-0123456789ae.json", {"kind": "session", "phase": "end", "id": "aaaaaaaaaaaa", "opens": 2,
                                                 "trace_id": "t_bbbbbbbb", "calls": 5, "blocked": 1, "refused": 0, "seconds": 90,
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
        self.assertEqual([(e["trace_id"], e["meta"]["session_id"]) for e in calls],
                         [("t_aaaaaaaa", "aaaaaaaaaaaa"), (None, None)])
        self.assertNotIn("secret", json.dumps(self.actions()))
        sess = [e for e in self.actions() if e["action"] == "laptop_browser.session"]
        self.assertEqual([e["meta"]["phase"] for e in sess], ["start", "end"])
        self.assertEqual([(e["trace_id"], e["meta"]["session_id"]) for e in sess],
                         [("t_aaaaaaaa", "aaaaaaaaaaaa"), (None, "aaaaaaaaaaaa")])
        self.assertEqual(sess[1]["meta"]["sites"], ["example.com", "zocdoc.com"])
        ev = [e for e in self.events() if e["action"] == "laptop-session"]
        self.assertEqual([(e["source"], e["outcome"], e["actor"]) for e in ev],
                         [("homeline", "started", "agent"), ("homeline", "done", "agent")])
        self.assertIn("2 page(s) on example.com, zocdoc.com, 5 calls", ev[1]["subject"])
        self.assertEqual(ev[1]["request_id"], "aaaaaaaaaaaa")

    def test_spool_keeps_only_allowlisted_reason_codes(self):
        for event_id, reason in (("0123456789aa", "focus_target"), ("0123456789ab", "page content")):
            self.spool(f"call-{event_id}.json", {"kind": "call", "tool": "laptop_type", "domain": "zocdoc.com",
                                                "outcome": "refused", "reason": reason})
        self.assertEqual(self.main("--spool-laptop")[0], 0)
        events = [e for e in self.actions() if e["action"] == "laptop_browser.call"]
        self.assertCountEqual([e["reason"] for e in events], ["focus_target", None])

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


class RootSwitchTest(RootLaptopBase):
    """ra-homeline's side of /laptop on|off: the owner's signed command only; the agent may only switch off."""

    def token(self, mode, act="laptop", key=thl.KEY):
        now = int(time.time())
        t = {"v": 1, "act": act, "mode": mode, "n": os.urandom(16).hex(), "iat": now, "exp": now + 600,
             "u": thl.OWNER_TG}
        t["sig"] = owner_decision.sign("laptop_switch" if act == "laptop" else "homeline_switch", bytes.fromhex(key), t)
        return t

    def apply(self, token):
        code, out, _ = self.main("--approval", stdin=json.dumps(token))
        return code, json.loads(out.strip().splitlines()[-1])

    def public(self, name):
        p = self.dir / "public" / name
        return json.loads(p.read_text()) if p.exists() else None

    def test_on_off_by_the_owners_signed_command_only(self):
        self.assertIsNone(self.public(rh.LAPTOP_SWITCH))  # missing = off: the default after deploy
        code, r = self.apply(self.token("on"))
        self.assertEqual(code, 0, r)
        self.assertTrue(r["text"].startswith("💻 Laptop browser on"), r)
        self.assertIs(self.public(rh.LAPTOP_SWITCH)["on"], True)
        self.assertIsNone(self.public("switch.json"))  # the home line's switch is untouched
        self.assertEqual(oct((self.dir / "public" / rh.LAPTOP_SWITCH).stat().st_mode & 0o777), "0o644")
        tok = self.token("off")
        self.assertEqual(self.apply(dict(tok, act="switch"))[0], 3)  # a /laptop token isn't a /homeline one
        self.assertEqual(self.apply(dict(tok, mode="on"))[0], 3)
        code, r = self.apply(self.token("on", key="ee" * 32))
        self.assertEqual(code, 3)
        self.assertIn("signature", r["text"])
        self.assertEqual(self.apply(tok)[0], 0)
        self.assertIs(self.public(rh.LAPTOP_SWITCH)["on"], False)
        code, r = self.apply(tok)
        self.assertEqual(code, 3)
        self.assertIn("/laptop command was used already", r["text"])
        ev = [(e["action"], e["outcome"], e["actor"]) for e in self.events()
              if e["source"] == "homeline" and e["outcome"] == "done"]
        self.assertEqual(ev, [("laptop-on", "done", "owner"), ("laptop-off", "done", "owner")])
        self.assertEqual([e["subject"] for e in self.events() if e["action"] == "laptop-off"],
                         ["laptop browser switched off"])
        self.assertEqual(rh.TRACE["action"], "laptop_browser.off")  # main() writes this run's event

    def test_agent_may_switch_off_never_on(self):
        self.apply(self.token("on"))
        env = mock.patch.dict(os.environ, {"SUDO_USER": "agent"})
        env.start()
        self.addCleanup(env.stop)
        code, out, _ = self.main("--laptop-off")
        self.assertEqual(code, 0)
        self.assertIn("Only the owner can switch it on (/laptop on)", out)
        self.assertIs(self.public(rh.LAPTOP_SWITCH)["on"], False)
        self.assertEqual([e["actor"] for e in self.events() if e["action"] == "laptop-off"], ["agent"])
        self.assertEqual([e["meta"].get("via") for e in self.actions() if e["action"] == "laptop_browser.off"][-1:],
                         ["cli"])
        self.assertEqual(self.main("--laptop-on")[0], 3)  # no such verb

    def test_status_switch_reachability_and_todays_opens(self):
        code, out, _ = self.main("--laptop-status")
        self.assertEqual(code, 0)
        self.assertIn("Switch: off (/laptop on | off)", out)
        self.assertIn("Set up: no", out)
        self.assertIn("Today: 0 page opens", out)
        rh.write_private(rh.path("config.json"), json.dumps(
            {"address": "100.64.0.2", "port": 8787, "token": thl.TOKEN, "laptop_token": "b" * 40}))
        self.apply(self.token("on"))
        for i, outcome in enumerate(("ok", "blocked", "offline")):
            self.spool(f"call-01234567890{i}.json", {"kind": "call", "tool": "laptop_open", "domain": "zocdoc.com",
                                                    "outcome": outcome})
        self.spool("call-0123456789a0.json", {"kind": "call", "tool": "laptop_read", "outcome": "ok"})
        self.assertEqual(self.main("--spool-laptop")[0], 0)
        code, out, _ = self.main("--laptop-status")
        self.assertIn("Switch: on since", out)
        self.assertIn("Mac agent browser: offline (Mac 100.64.0.2:8788)", out)
        self.assertIn("Today: 2 page opens", out)
        self.assertIn("laptop_browser.status", [e["action"] for e in self.actions()])


class LaptopLambdaTest(thl.LambdaTest):
    def say(self, text):
        r = self.hl.cmd_laptop(text, 7, thl.OWNER_TG)
        return json.loads(r["body"]).get("text") if r["body"].startswith("{") else None

    def test_on_off_are_signed_for_ra_homeline(self):
        self.assertIsNone(self.say("/laptop on"))
        tok = self.queued[-1]["homeline_approval"]
        self.assertEqual((tok["act"], tok["mode"], tok["u"]), ("laptop", "on", thl.OWNER_TG))
        rh.check_switch_token(tok, bytes.fromhex(thl.KEY), int(time.time()))
        self.assertEqual(owner_decision.signing_input("laptop_switch", tok), rh.switch_signing_input(tok))
        self.assertIn(rh.LAPTOP_SWITCH_DOMAIN.encode(), rh.switch_signing_input(tok))
        self.say("/laptop off")
        self.assertEqual(self.queued[-1]["homeline_approval"]["mode"], "off")
        ev = [(e["source"], e["action"], e["outcome"]) for e in support.LAMBDA_ACTIVITY]
        self.assertEqual(ev, [("homeline", "laptop-on", "approved"), ("homeline", "laptop-off", "approved")])

    def test_only_the_owner_switches(self):
        with mock.patch.object(self.h, "ALLOWED_USER_IDS", {thl.OWNER_TG, "7"}), \
                mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": f"{thl.OWNER_TG},7"}):
            r = self.hl.cmd_laptop("/laptop on", 7, "7")
        self.assertIn("Only the owner can switch the laptop browser", json.loads(r["body"])["text"])
        self.assertEqual(self.queued, [])
        ev = [(e["source"], e["action"], e["outcome"]) for e in support.LAMBDA_ACTIVITY]
        self.assertEqual(ev, [("homeline", "laptop-on", "refused")])

    def test_status_and_usage(self):
        self.assertIsNone(self.say("/laptop"))
        self.assertEqual((self.sent[-1]["homeline_status"], self.sent[-1]["laptop"]), (True, True))
        self.state["Name"] = "stopped"
        out = self.say("/laptop status")
        self.assertIn("Laptop browser", out)
        self.assertIn("unknown (agent host is stopped)", out)
        self.assertIn("/laptop on | off | status", self.say("/laptop maybe"))
        self.assertEqual(self.queued, [])

    def test_routed_and_in_the_menu(self):
        import commands
        self.assertEqual(self.h.COMMANDS["laptop"], (self.h.LAMBDA, self.h.cmd_laptop))
        self.assertIn("laptop", dict(commands.MENU))
        self.assertIn("/laptop on | off | status", commands.HELP)

    def test_homeline_status_has_no_laptop_flag(self):
        self.hl.cmd_homeline("/homeline status", 7, thl.OWNER_TG)
        self.assertNotIn("laptop", self.sent[-1])


class LaptopBridgeTest(unittest.TestCase):
    def test_status_goes_to_laptop_status(self):
        calls, sent = [], []
        tg = types.SimpleNamespace(send=lambda chat_id, text, **_options: sent.append(text))

        def runner(argv, input, capture_output, timeout):
            calls.append(argv)
            return types.SimpleNamespace(returncode=0, stdout=b"Switch: off", stderr=b"")

        thl.email_relay.run_homeline_status(notice_sender(tg), {"chat_id": 7, "homeline_status": True, "laptop": True}, runner)
        self.assertEqual(calls, [["sudo", "-n", "/usr/local/bin/ra-homeline", "--laptop-status"]])
        self.assertEqual(sent, ["💻 Laptop browser\nSwitch: off"])


if __name__ == "__main__":
    unittest.main()
