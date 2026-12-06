"""Offline tests for the browser's full-browser level (host/mcp/servers/browser/full_browser.py + browser_core,
docs/MCP.md "Full browser"): the retry order (headless -> full Chrome -> home line), one page at a time (busy),
start on demand and idle stop, the launch's isolation, the read-only copy, its metadata-only event, and root's
trace of it (ra-homeline --spool). Fake Playwright and display: no network, no Chromium, no Xvfb.
"""

import asyncio
import json
import os
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import support  # noqa: F401  (host/lib on sys.path, test isolation)
from support import ROOT

import browser_trace  # noqa: E402

import test_home_line as thl  # noqa: E402  (FakeLine, RootBase: ra-homeline in temp dirs)
import test_mcp_browser as tmb  # noqa: E402  (its fake Playwright)

import browser_core as core  # noqa: E402  (test_mcp_browser put the server's dir on sys.path)
import full_browser as fbm  # noqa: E402
import home_line as hl  # noqa: E402

rh = thl.rh
URL = "https://www.zillow.com/san-jose-ca/"


class FakeDisplay:
    instances = []

    def __init__(self, tmp):
        self.tmp, self.started, self.stopped = tmp, False, False
        FakeDisplay.instances.append(self)

    def start(self):
        self.started = True
        return self

    def env(self):
        return {"DISPLAY": ":90", "XAUTHORITY": f"{self.tmp}/Xauthority"}

    def stop(self):
        self.stopped = True


class FullBase(unittest.TestCase):
    """test_mcp_browser's session setup plus a FullBrowser on the same fakes; the headless page is blocked."""

    setUp_session, tearDown, call, _call, tab, page, _ready_tab, _prepare_block = (
        tmb.SessionTest.setUp, tmb.SessionTest.tearDown, tmb.SessionTest.call, tmb.SessionTest._call,
        tmb.SessionTest.tab, tmb.SessionTest.page, tmb.SessionTest._ready_tab, tmb.SessionTest._prepare_block)

    def setUp(self):
        self.setUp_session()
        quiet = mock.patch.object(fbm.core, "log", lambda msg: None)
        quiet.start()
        self.addCleanup(quiet.stop)
        bins = pathlib.Path(self.tmp.name) / "bin"
        bins.mkdir()
        for b in ("chrome", "Xvfb", "xauth"):
            (bins / b).write_bytes(b"ELF")
        self.full_pws, self.events, self.full_pages = [], [], {}
        FakeDisplay.instances = []

        async def launcher():
            pw = tmb.FakePlaywright()
            self.full_pws.append(pw)
            return pw
        self.fb = fbm.FullBrowser(bins / "chrome", launcher=launcher, proxy_starter=self.s.proxy_starter,
                                  clock=lambda: self.now[0], display=FakeDisplay, xvfb=str(bins / "Xvfb"),
                                  xauth=str(bins / "xauth"))
        self.fb.memory_kb = lambda: 1024 * 900  # 900 MB
        self.s.full = self.fb
        self.s.spool = lambda kind, **fields: self.events.append((kind, fields))
        asyncio.run(self._prepare_block())

    def full_browser(self):
        return self.full_pws[-1].browsers[-1]

    def full_page_is(self, title, text, status):
        """What the next full-browser page shows."""
        self.full_pages.update(title=title, text=text, status=status)

    def run_open(self, url=URL, *, trace_id=None):
        orig = tmb.FakeContext.new_page

        async def new_page(ctx):
            p = await orig(ctx)
            if ctx.kw.get("no_viewport") and self.full_pages:
                p.title, p.text, p.status = self.full_pages["title"], self.full_pages["text"], self.full_pages["status"]
            return p
        with mock.patch.object(tmb.FakeContext, "new_page", new_page):
            return self.call("open", url, trace_id=trace_id)

    def full_events(self):
        return [f for k, f in self.events if k == "full"]


class RetryOrderTest(FullBase):
    def test_blocked_headless_page_opens_in_the_full_browser(self):
        line = thl.FakeLine(hl.Decision("go", "auto", count=1))
        self.s.home_line = line
        out = self.run_open()
        self.assertTrue(out.startswith(core.UNTRUSTED), out)
        self.assertIn("Full browser used", out)
        self.assertIn("Widget $19.99", out)
        self.assertEqual(line.finished, [])  # the home line wasn't needed (not even asked)
        self.assertFalse(hasattr(line, "client"))
        ctx = self.full_browser().contexts[-1]
        self.assertTrue(ctx.closed)  # only text and links are kept
        self.assertEqual(ctx.kw["proxy"]["server"], "http://127.0.0.1:41234")
        self.assertIn("username", ctx.kw["proxy"])  # its own filtering proxy, with its own credentials
        self.assertEqual(ctx.kw["service_workers"], "block")
        self.assertFalse(ctx.kw["accept_downloads"])
        self.assertNotIn("viewport", ctx.kw)
        self.assertTrue(ctx.kw["no_viewport"])  # Chrome's own window size, as in the experiment
        (ev,) = self.full_events()
        self.assertEqual(ev, {"level": "fullbrowser", "host": "www.zillow.com", "result": "opened",
                              "block_kind": None, "load_ms": 0, "peak_mb": 900, "trace_id": None})
        self.assertNotIn("san-jose", json.dumps(self.events))  # the host name only, never the URL
        # the copy is read-only, like the home line's
        for fn, args in (("type", ("#q", "tent")), ("screenshot", ()), ("click", ("#buy",))):
            self.assertIn("opened once via the full browser", self.call(fn, *args))
        self.assertIn("The copy opened via the full browser", self.call("read"))
        self.assertIn("[1] Next page -> https://example.com/p2", self.call("list_links"))

    def test_launch_is_headed_on_the_private_display_with_its_sandbox(self):
        self.run_open()
        kw = self.full_browser().launch_kw
        self.assertIs(kw["headless"], False)
        self.assertIs(kw["chromium_sandbox"], True)
        self.assertEqual(kw["executable_path"], self.fb.chrome)
        self.assertEqual(kw["proxy"], {"server": "http://127.0.0.1:41234"})  # launch-wide: nobody's credentials
        self.assertEqual((kw["env"]["DISPLAY"], kw["env"]["PATH"]), (":90", "/usr/bin:/bin"))
        self.assertTrue(kw["env"]["XAUTHORITY"].endswith("/Xauthority"))
        self.assertFalse(set(kw["args"]) & set(core.SANDBOX_OFF_FLAGS))
        self.assertNotIn("--disable-gpu", kw["args"])
        self.assertIn("--disable-extensions", kw["args"])
        self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", kw["args"])
        self.assertFalse([a for a in kw["args"] if "user-agent" in a or "AutomationControlled" in a])  # no stealth
        self.assertTrue(FakeDisplay.instances[-1].started)

    def test_blocked_in_both_then_the_home_line(self):
        self.full_page_is("Access to this page has been denied", "Press & Hold to confirm you are a human", 403)
        line = thl.FakeLine(hl.Decision("go", "auto", count=1))
        self.s.home_line = line

        self.s.home_proxy_starter = lambda refusals, upstream, **kw: (tmb.FakeProxy(), 45678, {"username": "u", "password": "p"})
        out = self.run_open()
        self.assertIn("Home line used", out)  # the home line's page (the fake's default) opened
        self.assertEqual(line.finished, [(URL, "auto", "opened")])
        (ev,) = self.full_events()
        self.assertEqual((ev["result"], ev["block_kind"]), ("blocked", "block-page"))
        self.assertEqual(self.tab().copy_via, core.VIA_HOME)

    def test_blocked_in_both_without_the_home_line(self):
        self.full_page_is("Access to this page has been denied", "Press & Hold to confirm you are a human", 403)
        out = self.run_open()
        self.assertTrue(out.startswith("Blocked by site: www.zillow.com"), out)
        self.assertIn("again in the full browser", out)
        self.assertIsNone(self.tab().copy_links)
        self.s.home_line = thl.FakeLine(hl.Decision("off"))  # switch off: the same answer
        self.assertIn("again in the full browser", self.run_open())

    def test_not_installed_is_exactly_todays_block(self):
        os.unlink(self.fb.chrome)
        out = self.run_open()
        self.assertEqual(out, core.blocked_message(URL, "bot check or block page (Just a moment...)"))
        self.assertEqual((self.full_pws, self.full_events()), ([], []))

    def test_a_page_that_isnt_blocked_never_starts_it(self):
        page = self.page()
        page.title, page.text, page.status = "Shop", "Widget $19.99 in stock", 200
        self.assertIn("Widget", self.call("open", "https://example.com/"))
        self.assertEqual((self.full_pws, FakeDisplay.instances), ([], []))

    def test_a_failed_load_says_so_and_goes_on(self):
        async def boom(ctx, url, wait_until=None, timeout=None):
            raise RuntimeError("Page.goto: Timeout 30000ms exceeded.\nCall log: ...")
        orig = tmb.FakeContext.new_page

        async def new_page(ctx):
            p = await orig(ctx)
            if ctx.kw.get("no_viewport"):
                p.goto = lambda url, wait_until=None, timeout=None: boom(ctx, url)
            return p
        with mock.patch.object(tmb.FakeContext, "new_page", new_page):
            out = self.call("open", URL)
        self.assertTrue(out.startswith("Blocked by site:"), out)
        self.assertIn("Full browser tried but failed: Page.goto: Timeout 30000ms exceeded.", out)
        self.assertEqual(self.full_events()[-1]["result"], "failed")
        self.assertFalse(self.fb.slot.locked())

    def test_sandbox_off_refuses_and_stops_it(self):
        def check():
            # the headless tab's own check passed earlier; the full browser's renderers fail it
            return "renderer 42 has no seccomp filter" if self.full_pws else None
        self.s.sandbox_check = check
        out = self.run_open(trace_id="t_aabbccdd")
        self.assertTrue(out.startswith("The browser is off: Chromium's own sandbox isn't active"), out)
        self.assertIsNone(self.fb.browser)
        self.assertTrue(FakeDisplay.instances[-1].stopped)
        self.assertEqual(self.full_events()[-1]["result"], "failed")
        self.assertEqual([f for k, f in self.events if k == "call"],
                         [{"tool": "browser_open", "reason": "sandbox_policy", "trace_id": "t_aabbccdd"}])

    def test_no_usable_sandbox_at_full_chrome_launch_records_a_refusal(self):
        async def launch(**kwargs):
            raise RuntimeError("BrowserType.launch: No usable sandbox! Synthetic launch details")

        async def launcher():
            pw = tmb.FakePlaywright()
            pw.launch = launch
            return pw

        self.fb.launcher = launcher
        out = self.run_open(trace_id="t_aabbccdd")
        self.assertIn("Full browser tried but failed", out)
        self.assertIsNone(self.fb.browser)
        self.assertTrue(FakeDisplay.instances[-1].stopped)
        self.assertEqual(self.full_events()[-1]["result"], "failed")
        self.assertEqual([f for k, f in self.events if k == "call"],
                         [{"tool": "browser_open", "reason": "sandbox_policy", "trace_id": "t_aabbccdd"}])


class TimeoutTest(FullBase):
    """Some bot checks stall a headless browser (bestbuy.com in the experiment): a headless navigation timeout
    gets the full-browser retry, not the home line."""

    def setUp(self):
        super().setUp()

        async def stall(url, wait_until=None, timeout=None):
            raise RuntimeError("Page.goto: Timeout 30000ms exceeded.\nCall log: ...")
        self.page().goto = stall
        self.line = thl.FakeLine(hl.Decision("go", "auto", count=1))
        self.s.home_line = self.line

    def test_timeout_then_the_full_browser_opens_it(self):
        out = self.run_open("https://www.bestbuy.com/site/searchpage.jsp?st=airpods")
        self.assertIn("Full browser used", out)
        self.assertEqual(self.full_events()[-1]["result"], "opened")
        self.assertEqual(self.line.finished, [])

    def test_timeout_and_blocked_in_the_full_browser_skips_the_home_line(self):
        self.full_page_is("Access Denied", "You don't have permission to access this page.", 403)
        out = self.run_open("https://www.bestbuy.com/site/searchpage.jsp?st=airpods")
        self.assertTrue(out.startswith("Blocked by site: www.bestbuy.com didn't load in the headless browser within "
                                       "30 seconds and showed a"), out)
        self.assertEqual((self.line.finished, self.line.sessions), ([], 0))

    def test_timeout_without_the_full_browser_is_todays_answer(self):
        os.unlink(self.fb.chrome)
        self.assertEqual(self.run_open(), "The page didn't load within 30 seconds.")


class LimitTest(FullBase):
    def test_one_page_at_a_time_then_busy(self):
        line = thl.FakeLine(hl.Decision("off"))
        self.s.home_line = line

        async def scenario():
            await self.fb.slot.acquire()  # another conversation's page holds the slot
            with mock.patch.object(fbm, "SLOT_WAIT_SEC", 0.05):
                return await self.s.call("", "open", URL)
        out = asyncio.run(scenario())
        self.assertTrue(out.startswith("Blocked by site:"), out)
        self.assertIn(core.FULL_BUSY, out)
        self.assertEqual(self.full_pws, [])
        self.assertEqual(self.full_events(), [{"level": "fullbrowser", "host": "www.zillow.com", "result": "busy",
                                               "block_kind": None, "load_ms": None, "peak_mb": None, "trace_id": None}])

    def test_a_waiting_page_gets_the_slot_when_it_frees(self):
        async def scenario():
            await self.fb.slot.acquire()
            asyncio.get_running_loop().call_later(0.05, self.fb.release)
            return await self.s.call("", "open", URL)
        self.assertIn("Full browser used", asyncio.run(scenario()))

    def test_a_call_cut_off_by_the_tool_timeout_frees_the_slot_and_the_sampler(self):
        samplers = []
        orig = self.fb.start_sampler

        def start_sampler():
            samplers.append(orig())
            return samplers[-1]
        self.fb.start_sampler = start_sampler

        async def hang(*a, **kw):
            await asyncio.sleep(3600)

        async def scenario():
            with mock.patch.object(core.Tab, "_load_copy", hang), mock.patch.object(core, "TOOL_TIMEOUT_SEC", 0.2):
                out = await self.s.call("", "open", URL)
            await asyncio.sleep(0)
            return out, samplers[0].task
        out, task = asyncio.run(scenario())
        self.assertIn("Timed out after", out)
        self.assertFalse(self.fb.slot.locked())
        self.assertTrue(task.cancelled() or task.done())

    def test_started_on_demand_and_stopped_when_idle(self):
        self.run_open()
        self.assertIsNotNone(self.fb.browser)
        display = FakeDisplay.instances[-1]
        self.now[0] += fbm.IDLE_STOP_SEC - 1
        self.assertFalse(asyncio.run(self.fb.idle_tick()))
        self.assertIsNotNone(self.fb.browser)
        self.now[0] += 1
        self.assertTrue(asyncio.run(self.fb.idle_tick()))
        self.assertIsNone(self.fb.browser)
        self.assertTrue(display.stopped and self.full_pws[-1].stopped)
        self.run_open()  # the next blocked page starts it again
        self.assertEqual(len(FakeDisplay.instances), 2)

    def test_reused_while_running(self):
        self.run_open()
        page = self.page()
        page.title, page.text, page.status = "Just a moment...", "Checking your browser", 403
        self.run_open()
        self.assertEqual((len(self.full_pws), len(FakeDisplay.instances)), (1, 1))
        self.assertEqual(len(self.full_browser().contexts), 2)


class DisplayAndMemoryTest(unittest.TestCase):
    def test_xvfb_is_private(self):
        x = fbm.Xvfb("/tmp/t")
        argv = x.argv(90)
        self.assertEqual(argv[:2], [fbm.XVFB, ":90"])
        for flag in (["-nolisten", "tcp"], ["-nolisten", "local"], ["-auth", "/tmp/t/Xauthority"]):
            self.assertIn(" ".join(flag), " ".join(argv))

    def test_xvfb_skips_taken_displays_and_writes_a_cookie(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        root = tmp / "root"
        (root / ".X11-unix").mkdir(parents=True)
        (root / ".X90-lock").write_text("1")
        calls = []

        class Proc:
            def poll(self):
                return None

        def popen(argv, **kw):
            calls.append(argv)
            (root / f".X11-unix/X{argv[1][1:]}").write_text("")
            return Proc()
        runs = []
        with mock.patch.object(fbm.subprocess, "Popen", popen), \
                mock.patch.object(fbm.subprocess, "run", lambda argv, **kw: runs.append(argv)):
            x = fbm.Xvfb(tmp, tmp_root=root).start()
        self.assertEqual(x.display, ":91")
        self.assertEqual(oct((tmp / "Xauthority").stat().st_mode & 0o777), "0o600")
        self.assertEqual(runs[0][:6], [fbm.XAUTH, "-q", "-f", str(tmp / "Xauthority"), "add", ":91"])
        self.assertRegex(runs[0][-1], r"^[0-9a-f]{32}$")
        self.assertEqual(x.env(), {"DISPLAY": ":91", "XAUTHORITY": str(tmp / "Xauthority")})

    def test_memory_of_a_process_tree(self):
        proc = pathlib.Path(tempfile.mkdtemp())

        def add(pid, ppid, argv, pss=None, rss=None):
            d = proc / str(pid)
            d.mkdir()
            (d / "stat").write_text(f"{pid} (x y) S {ppid} 0 0")
            (d / "cmdline").write_bytes("\0".join(argv).encode() + b"\0")
            if pss is not None:
                (d / "smaps_rollup").write_text(f"Rss: 1 kB\nPss:   {pss} kB\n")
            (d / "status").write_text(f"VmRSS:\t{rss or 0} kB\n")
        add(10, 1, ["python3", "server.py"])
        add(11, 10, ["/opt/dl/c/chrome", "--headless=false"], pss=300000)
        add(12, 11, ["/opt/dl/c/chrome --type=renderer --lang=en"], rss=200000)  # setproctitle, no smaps access
        add(13, 10, ["/usr/bin/Xvfb", ":90"], pss=15000)
        add(14, 10, ["/opt/dl/s/chrome-headless-shell"], pss=120000)  # the headless browser: not counted
        add(15, 1, ["/opt/dl/c/chrome"], pss=999999)  # not this server's
        got = fbm.tree_kb(10, lambda a: a.startswith("/opt/dl/c/") or a == "/usr/bin/Xvfb", proc)
        self.assertEqual(got, 300000 + 200000 + 15000)


class RootTraceTest(thl.RootBase):
    def setUp(self):
        super().setUp()
        self.as_root()
        from ra_common import trace
        self.addCleanup(trace.TRACE.clear)
        patcher = mock.patch.object(trace, "TRACE_DIR", str(self.dir / "actions"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def actions(self):
        from ra_common import trace
        out = []
        for p in pathlib.Path(trace.TRACE_DIR).glob("*.jsonl"):
            out += [json.loads(ln) for ln in p.read_text().splitlines()]
        return [e for e in out if e["action"].startswith("browser.")]

    def test_spool_turns_full_browser_events_into_metadata_traces(self):
        hl.spool_event(self.state, "full", level="fullbrowser", host="www.zillow.com", result="opened",
                       block_kind=None, load_ms=9213, peak_mb=1005, trace_id="t_11111111")
        hl.spool_event(self.state, "full", level="fullbrowser", host="www.zocdoc.com", result="blocked",
                       block_kind="datadome", load_ms=1481, peak_mb=553)
        hl.spool_event(self.state, "full", host="https://x/?q=secret", result="pwned", block_kind="unapproved",
                       load_ms=-5, peak_mb="lots", trace_id=["bad"])
        code, out, err = self.main("--spool")
        self.assertEqual(code, 0, err)
        self.assertIn("3 handled, 0 dropped", out)
        got = [(e["outcome"], e["meta"]["domain"], e["meta"]["result"], e["meta"]["block_kind"], e["meta"]["load_ms"],
                e["meta"]["peak_mb"], e["meta"]["level"]) for e in self.actions()]
        self.assertEqual(sorted(got, key=str), sorted([
            ("ok", "www.zillow.com", "opened", None, 9213, 1005, "fullbrowser"),
            ("error", "www.zocdoc.com", "blocked", "datadome", 1481, 553, "fullbrowser"),
            ("error", None, "failed", None, None, None, "fullbrowser")], key=str))
        self.assertEqual({e["meta"]["result"]: e["trace_id"] for e in self.actions()},
                         {"opened": "t_11111111", "blocked": None, "failed": None})
        self.assertNotIn("secret", json.dumps(self.actions()))
        self.assertEqual([e for e in self.events() if e["source"] == "homeline" and e["action"] == "open"], [])

    def test_concurrent_policy_refusals_keep_only_request_metadata(self):
        browser = core.Browser("unused", self.dir,
                               spool=lambda kind, **fields: hl.spool_event(self.state, kind, **fields))

        async def run():
            await asyncio.gather(*(invoke(sid, tid) for sid, tid in
                                   (("a", "t_aabbccdd"), ("b", "t_eeff0011"), ("a", None), ("b", "bad-id"))))
            self.assertIsNone(browser_trace.current_trace_id())

        async def invoke(sid, tid):
            headers = {"mcp-session-id": sid}
            if tid is not None:
                headers[browser_trace.TRACE_HEADER] = tid
            ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers=headers)))
            # This refuses before DNS or Chromium.
            answer = await browser_trace.call(ctx, browser, "open", "file:///synthetic/trace-private-path")
            self.assertIn("Only http:// and https://", answer)

        asyncio.run(run())
        hl.spool_event(self.state, "call", tool="browser_open", reason="not-allowlisted",
                       trace_id="t_11111111")
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": "t_22222222"}):
            code, out, err = self.main("--spool-browser")
        self.assertEqual(code, 0, err)
        self.assertIn("4 handled, 1 dropped", out)
        events = self.actions()
        self.assertCountEqual([e["trace_id"] for e in events], ["t_aabbccdd", "t_eeff0011", None, None])
        for event in events:
            self.assertEqual((event["action"], event["outcome"], event["reason"]),
                             ("browser.call", "refused", "url_policy"))
            self.assertEqual(event["meta"], {"tool": "browser_open", "reported_by": "browser"})

    def test_path_unit_watches_the_outbox_the_browser_writes(self):
        self.assertEqual(hl.OUTBOX_NAME, rh.OUTBOX_NAME)
        path = (ROOT / "host/systemd/remote-agent-home-line.path").read_text()
        self.assertIn(f"DirectoryNotEmpty=/var/lib/ra-mcp/browser/{hl.OUTBOX_NAME}", path)
        self.assertIn("full-browser retry", path)
        self.assertEqual(hl.REFUSAL_OUTBOX, rh.REFUSAL_OUTBOX)
        self.assertNotIn(hl.REFUSAL_OUTBOX, path)
        unit = ROOT / "host/systemd/remote-agent-browser-refusals"
        self.assertIn("OnCalendar=minutely", unit.with_suffix(".timer").read_text())
        service = unit.with_suffix(".service").read_text()
        self.assertIn("ConditionPathExists=@RA_ROOT@/systemd/remote-agent-browser-refusals.service", service)
        self.assertIn("--spool-browser", service)

    def test_root_spool_keeps_only_allowed_sandbox_metadata(self):
        hl.spool_event(self.state, "call", tool="browser_open", reason="sandbox_policy",
                       trace_id="t_aabbccdd", detail="renderer 42 has no seccomp filter", url=URL)
        code, out, err = self.main("--spool-browser")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "")
        event, = self.actions()
        self.assertEqual((event["action"], event["outcome"], event["reason"], event["trace_id"]),
                         ("browser.call", "refused", "sandbox_policy", "t_aabbccdd"))
        self.assertEqual(event["meta"], {"tool": "browser_open", "reported_by": "browser"})

    def test_refusal_burst_does_not_consume_approval_queue(self):
        for _ in range(rh.MAX_SPOOL + 10):
            hl.spool_event(self.state, "call", tool="browser_open", reason="url_policy")
        self.assertFalse(list((self.state / rh.OUTBOX_NAME).iterdir()))
        rid = hl.spool_event(self.state, "request", url=URL)
        code, out, err = self.main("--spool")
        self.assertEqual(code, 0, err)
        self.assertIn("1 handled, 0 dropped", out)
        self.assertEqual([c["homeline_proposal"]["id"] for c in self.bot.calls], [rid])
        self.assertEqual(len(list((self.state / rh.REFUSAL_OUTBOX).iterdir())), rh.MAX_SPOOL + 10)
        code, out, err = self.main("--spool-browser")
        self.assertEqual(code, 0, err)
        self.assertIn(f"{rh.MAX_SPOOL} handled, 10 dropped", out)
        self.assertEqual(len(self.actions()), rh.MAX_SPOOL)

    def test_approval_published_while_outbox_is_drained(self):
        hl.spool_event(self.state, "use", url=URL, how="auto", outcome="opened", day_count=1)
        replace = os.replace
        drained = []

        def drain_before_publish(src, dst):
            if dst.parent == self.state / hl.OUTBOX_NAME:
                drained.append(self.main("--spool"))
            return replace(src, dst)

        with mock.patch.object(os, "replace", side_effect=drain_before_publish):
            rid = hl.spool_event(self.state, "request", url=URL)
        ((code, out, err),) = drained
        self.assertEqual(code, 0, err)
        self.assertIn("1 handled, 0 dropped", out)
        self.assertEqual(self.main("--spool")[0], 0)
        self.assertEqual([c["homeline_proposal"]["id"] for c in self.bot.calls], [rid])


if __name__ == "__main__":
    unittest.main()
