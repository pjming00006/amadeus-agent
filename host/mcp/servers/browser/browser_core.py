"""The browser MCP server's logic (docs/MCP.md, "Browser"): one headless Chromium, a private tab per MCP session,
read and navigate only.

server.py wires these into MCP tools; this module has the safety rules, the Browser and its Tabs, so the offline
tests (tests/test_mcp_browser.py) can run it against a fake Playwright.

Sessions: one Chromium process; each MCP session (one per agent CLI process: a chat turn, a dev job, a Remote
Control session) gets its own Tab: a BrowserContext of its own (cookies, storage), its own filtering proxy, page,
read cursor, links list and screenshot names, so sessions never see each other's pages. Calls within a session
run one at a time; sessions run side by side. At most MAX_CONTEXTS tabs; a new session past that takes the slot
of the tab idle longest if it has been idle EVICT_IDLE_SEC, else gets "The browser is busy". browser_close and
IDLE_CLOSE_SEC without calls close only that session's tab; Chromium stops when the last tab is gone.

Safety, in layers:
- Every request Chromium makes goes through a sandbox_net.Proxy (host/lib, copied into the build by
  server.json "host_lib"), one per tab, on 127.0.0.1 with that tab's random credentials: it resolves the
  host itself and connects only to public addresses on ports 80/443, to the address it checked (no DNS rebinding), redirects and subrequests
  included. Playwright's proxy setup also sends loopback through it (<-loopback>), so localhost is refused.
  Each holds at most PROXY_CONNECTIONS at once and closes tunnels idle for PROXY_IDLE_SEC (Chromium's
  pooled keep-alive sockets would fill it otherwise); when it's full, the tools say so (proxy_full()).
- check_url() refuses anything but http(s) URLs to public-looking hosts before navigating, and
  browser_open resolves the host first for a clear message; request_refusal() aborts
  non-http(s) and private-literal subrequests, media, and non-GET navigations to checkout/login URLs.
- Chromium's own sandbox is on (chromium_sandbox=True): renderers run in their own user, PID and network
  namespaces (no files, no loopback, no network of their own) under seccomp-bpf. The unit allows exactly that
  (server.json "chromium_sandbox": an AppArmor userns profile for the pinned binary plus RestrictNamespaces=
  user pid net, chroot, seccomp; lib/mcp_host/mcp_apparmor.py). sandbox_problem() checks every start that it really is
  on (renderers in nested namespaces with a seccomp filter, no sandbox-off flag anywhere) before a new
  context's first page; otherwise the browser (every tab) closes and every tool refuses (SANDBOX_OFF),
  loudly in the journal.
- A fresh, non-persistent context per tab: no cookies kept or shared, downloads refused, service
  workers blocked, no extensions. Chromium's sandbox is checked again for every new context.
- The pure rules (URLs, fields, clicks, bot checks, page text) live in host/lib/web_rules.py (copied into the build
  by server.json "host_lib"), shared with the laptop browser; they're imported here under their old names.
- field_refusal() / click_refusal(): no typing into password, card or login fields, no clicks on
  buy/checkout/sign-in controls, no submitting a form that asks for a password or card.
- Everything a page says is returned between random boundary markers, labeled untrusted.
- detect_block(): bot checks (Cloudflare, CAPTCHAs, network-policy and bare 403s) come back as "blocked by site".
  browser_open then retries that one page, in this order, each at most once (_retry_blocked; a headless
  navigation that timed out, as some bot checks stall a headless browser, gets step 1 only):
  1. the full browser (full_browser.py, when installed): full Chrome headed on a private Xvfb display, on this
     host's address, one page at a time, with the same proxy, request filter and sandbox check (_via_full_browser);
  2. if that is blocked too, busy or failed: the home line, when set up and on (home_line.py), through the
     owner's Mac within its budgets (_via_home_line).
  Each says so in its result. Both copies are read-only: their text and links are kept, the live page isn't (no
  clicks on it, no typing, no screenshots). Their load stays on the asked site (same_site()): navigations to
  another host are aborted, and a page whose redirects went elsewhere is dropped, so a site can't steer the
  owner's home connection to the home's own devices (the Mac's proxy refuses those addresses too,
  laptop/home-proxy/home_proxy.py). Each full-browser retry is one metadata-only event for root (spool: level,
  result, block kind, load ms, peak MB, host name), which ra-homeline --spool turns into a trace action event.

Stdlib only (Playwright is passed in: Browser(launcher=...)).
"""

import asyncio
import collections
import hashlib
import os
import pathlib
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.parse

import sandbox_net  # host/lib/sandbox_net.py, copied next to this file by the install
from browser_trace import current_trace_id
from web_rules import (  # noqa: F401  (shared rules, host/lib/web_rules.py; tests use them as core.*)
    CHUNK, MAX_CHUNK, MAX_TEXT, MAX_LINKS, MAX_TYPE, UNTRUSTED, BLOCK_MARKERS, WEAK_MARKERS, TEXT_JS, LINKS_JS,
    FIELD_JS, CLICK_JS, Refused, check_url, resolve_navigation, request_refusal, luhn_card, TYPE_HISTORY, split_card,
    field_refusal, same_site, click_refusal, detect_block, BLOCKED_PREFIX, blocked_message, blocked_twice_message,
    clean_line, Snapshot, clamp_chars, render, parse_cursor, render_links,
)

PAGE_TIMEOUT_MS = 30_000  # navigation
ACTION_TIMEOUT_MS = 15_000  # clicks, typing, screenshots
SETTLE_MS = 4_000  # best-effort wait for JS rendering after a load (network idle)
TOOL_TIMEOUT_SEC = 120  # a whole tool call, whatever hangs (headless + full browser + home line loads: ~35 s each)
IDLE_CLOSE_SEC = 300  # a tab closes after this long without a call (Chromium stops with the last one)
IDLE_POLL_SEC = 30
MAX_SCREENSHOTS = 20  # per session; older ones are deleted
MAX_SCREENSHOTS_TOTAL = 40  # all sessions together
MAX_SCREENSHOT_HEIGHT = 6_000
MAX_CONTEXTS = 3  # tabs (MCP sessions) open at once: memory (server.json memory_max)
EVICT_IDLE_SEC = 60  # a new session past MAX_CONTEXTS may take the slot of a tab idle at least this long
PROXY_CONNECTIONS = 128  # per tab: ad-heavy pages open ~40 hosts each; Chromium keeps them pooled
FALLBACK_PROXY_CONNECTIONS = 8  # the launch-wide proxy, which no context has the credentials for
PROXY_IDLE_SEC = 60  # the proxy closes a tunnel with no bytes either way for this long, freeing its slot
HOME_PROXY_CONNECTIONS = 48  # one home-line page load (the Mac caps it too)
VIEWPORT = {"width": 1280, "height": 900}

CHROMIUM_ARGS = [
    "--disable-gpu", "--disable-dev-shm-usage", "--disable-extensions",
    "--disable-component-extensions-with-background-pages", "--disable-background-networking",
    "--disable-component-update", "--disable-sync", "--disable-default-apps", "--disable-breakpad",
    "--no-first-run", "--no-default-browser-check", "--no-pings", "--password-store=basic",
    "--disable-quic",  # the proxy carries TCP only
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",  # no WebRTC around the proxy
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--renderer-process-limit=2", "--js-flags=--max-old-space-size=256",
]

# Flags that switch Chromium's sandbox (or the process split it relies on) off: never passed, and a launched
# process tree that has one fails sandbox_problem().
SANDBOX_OFF_FLAGS = ("--no-sandbox", "--disable-setuid-sandbox", "--disable-namespace-sandbox",
                     "--disable-seccomp-filter-sandbox", "--no-zygote", "--single-process", "--in-process-gpu",
                     "--disable-gpu-sandbox")
SANDBOX_WAIT_SEC = 5  # how long sandbox_problem() may wait for the first renderer after a start
NO_USABLE_SANDBOX = "No usable sandbox"  # Chromium launch error
SANDBOX_OFF = ("The browser is off: Chromium's own sandbox isn't active ({why}), so it won't open pages without "
               "it. Tell the owner (docs/MCP.md, Browser, \"Chromium sandbox\"); don't work around it with "
               "another tool that renders pages.")
NO_RENDERER = "no renderer process found"

CONTEXT_OPTIONS = {"accept_downloads": False, "service_workers": "block", "viewport": VIEWPORT, "locale": "en-US",
                   "java_script_enabled": True, "ignore_https_errors": False, "permissions": []}

def redirect_chain(resp):
    """The URLs of a Playwright response's redirect chain, first request first (none without a response)."""
    req, urls = getattr(resp, "request", None) if resp is not None else None, []
    while req is not None and len(urls) < 30:
        urls.append(str(req.url))
        req = getattr(req, "redirected_from", None)
    return urls[::-1]


def log(msg):
    print(f"[browser] {sandbox_net.printable(msg, 500)}", file=sys.stderr, flush=True)


VIA_HOME, VIA_FULL = "the home line", "the full browser"
SLOW = object()  # browser_open's headless navigation timed out
SLOW_MESSAGE = f"The page didn't load within {PAGE_TIMEOUT_MS // 1000} seconds."
VIEW_ONLY = ("This page was opened once via {via}; only its text and links were kept (browser_read, "
             "browser_links, or browser_click with a link number, which opens that link directly). Open "
             "another URL to do more.")
FULL_USED = ("Full browser used: the headless browser didn't get this page, so it was opened once in a full "
             "Chrome on this host (same address and rules; no bot check was solved or worked around). Only its "
             "text and links were kept. Tell the owner if it matters which browser got the page.")
FULL_BUSY = "Full browser busy (another conversation's page is using it), so it wasn't tried."

# detect_block()'s reasons -> fixed codes for traces and the experiment's results (a reason can quote a page
# title; these never do). Anything else is "block-page" (a generic challenge or block page).
BLOCK_KINDS = {
    "Cloudflare bot check": "cloudflare", "PerimeterX bot check": "perimeterx", "DataDome bot check": "datadome",
    "Imperva bot check": "imperva", "Akamai bot check": "akamai", "Amazon CAPTCHA": "amazon-captcha",
    "CAPTCHA": "captcha", "rate limit (HTTP 429)": "rate-limit", "block page (HTTP 403)": "bare-403",
}


def block_kind(reason):
    return (BLOCK_KINDS.get(reason) or "block-page") if reason else None


async def stop_sampler(sampler):
    """A full_browser.Sampler's peak (kB), or None without one."""
    return await sampler.stop() if sampler is not None else None


def blocked_full_message(url, reason, timed_out=False):
    host = urllib.parse.urlsplit(url).hostname or url
    first = (f"didn't load in the headless browser within {PAGE_TIMEOUT_MS // 1000} seconds and showed a {reason}"
             if timed_out else f"showed a {reason} in the headless browser and again")
    return (f"{BLOCKED_PREFIX} {host} {first} in the full browser on this host. Not worked around. Try another "
            "source: web search, the site's own API or feed, or a different site.")


# --- Chromium's sandbox -----------------------------------------------------------------------

def _proc_entry(d):
    """(ppid, seccomp mode, NSpid depth, argv) of one /proc/<pid>, or None if it's gone or unreadable."""
    try:
        status = (d / "status").read_text()
        argv = (d / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    try:
        ppid = int(fields.get("PPid", "0").strip())
        seccomp = int(fields.get("Seccomp", "-1").strip())
    except ValueError:
        return None
    depth = len(fields.get("NSpid", "").split())
    # Chromium rewrites its children's command lines into one space-separated string (setproctitle): split
    # every argument on whitespace too (a flag found inside another argument only ever fails closed).
    return ppid, seccomp, depth, [w for a in argv for w in a.decode(errors="replace").split()]


def sandbox_problem(root_pid, proc="/proc"):
    """Why Chromium's sandbox isn't active in the processes under root_pid (this server: Playwright's driver,
    Chromium and its children), or None. Reads /proc only: Seccomp and NSpid in status need no ptrace access,
    and the unit's ProtectProc=invisible still shows Chromium's children (their user namespaces belong to the
    unit's user). If they ever weren't visible, this finds no renderer and fails closed. Checks:
    - no process in the tree was started with a sandbox-off flag (SANDBOX_OFF_FLAGS);
    - there is at least one renderer (--type=renderer) and every renderer has a seccomp filter (Seccomp: 2)
      and sits in a PID namespace of its own (NSpid has 2+ entries): the namespace sandbox plus seccomp-bpf.
    NO_RENDERER while no renderer runs yet (the caller waits a moment and asks again)."""
    proc = pathlib.Path(proc)
    entries = {}
    for d in proc.iterdir():
        if d.name.isdigit():
            e = _proc_entry(d)
            if e is not None:
                entries[int(d.name)] = e
    children = collections.defaultdict(list)
    for pid, (ppid, *_rest) in entries.items():
        children[ppid].append(pid)
    tree, todo = [], list(children.get(root_pid, []))
    while todo:
        pid = todo.pop()
        tree.append(pid)
        todo += children.get(pid, [])
    renderers = 0
    for pid in tree:
        _, seccomp, depth, argv = entries[pid]
        off = [a for a in argv[1:] if a.split("=", 1)[0] in SANDBOX_OFF_FLAGS]
        if off:
            return f"process {pid} was started with {off[0]}"
        if "--type=renderer" in argv:
            renderers += 1
            if seccomp != 2:
                return f"renderer {pid} has no seccomp filter"
            if depth < 2:
                return f"renderer {pid} is not in a PID namespace of its own"
    return None if renderers else NO_RENDERER


class SandboxRefused(Refused):
    """Chromium cannot be run with its required sandbox."""


def launch_args(args=CHROMIUM_ARGS):
    """The Chromium flags to launch with; refuses one that turns its sandbox off."""
    off = [a for a in args if a.split("=", 1)[0] in SANDBOX_OFF_FLAGS]
    if off:
        raise SandboxRefused(SANDBOX_OFF.format(why=f"{off[0]} is in the launch flags"))
    return list(args)



# --- the browser and its per-session tabs ------------------------------------------------------

async def default_launcher():
    from playwright.async_api import async_playwright  # only on the host (requirements.txt)
    return await async_playwright().start()


def start_proxy(refusals, max_connections=PROXY_CONNECTIONS, upstream=None, label="proxy",
                resolver=sandbox_net.resolve, *, on_decision=None):
    """A sandbox_net filtering proxy on 127.0.0.1:<free port> that takes only its own random credentials (any
    other local process, or a context without them, gets a 407). Logs refusals (each time it fills up again,
    too). upstream: home_line.HomeLine.connector() for a home-line load. Returns (proxy, port, credentials) for
    Playwright's proxy option. resolver: tests only."""
    auth = (f"ra-{secrets.token_hex(8)}", secrets.token_urlsafe(24))
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(64)

    def note(line):
        if " REFUSE " in line:
            refusals.append(line)
            log(f"{label} {line}")
    proxy = sandbox_net.Proxy(listener=listener, log=note, max_connections=max_connections, resolver=resolver,
                              idle_timeout=PROXY_IDLE_SEC, log_each_busy=True, upstream=upstream, auth=auth,
                              on_decision=on_decision).start()
    return proxy, listener.getsockname()[1], {"username": auth[0], "password": auth[1]}


def start_home_proxy(refusals, upstream, resolver=sandbox_net.resolve, *, on_decision=None):
    """The proxy for one home-line page load: the same public-address check, then every connection goes through
    the Mac (upstream: home_line.HomeLine.connector()). Fewer slots: one page only."""
    return start_proxy(refusals, HOME_PROXY_CONNECTIONS, upstream, "home-line proxy", resolver,
                       on_decision=on_decision)


def limits(context):
    context.set_default_timeout(ACTION_TIMEOUT_MS)
    context.set_default_navigation_timeout(PAGE_TIMEOUT_MS)


def session_tag(key):
    """A short, stable name for an MCP session in logs and screenshot names (not the session id itself)."""
    return hashlib.sha256(str(key).encode()).hexdigest()[:8]


BUSY = ("The browser is busy: {n} other conversations have a page open in it right now, the most it runs at once. "
        "Try again in a minute or two, or use another source.")


class Browser:
    """One Chromium for the whole server; each MCP session (client) gets its own Tab: a context of its own
    (cookies, storage, proxy, page, cursor, links, screenshot names). Calls in one session run one at a time;
    sessions run side by side. At most MAX_CONTEXTS tabs: a new session then takes the slot of the tab idle the
    longest if it has been idle EVICT_IDLE_SEC, else gets BUSY. A tab closes after IDLE_CLOSE_SEC without calls;
    Chromium stops when the last tab closes."""

    def __init__(self, chromium, outbox, launcher=default_launcher, proxy_starter=start_proxy,
                 clock=time.monotonic, resolver=resolve_navigation, home_line=None, home_proxy_starter=start_home_proxy,
                 sandbox_check=None, full=None, spool=None):
        self.chromium = chromium
        # sandbox_problem() for this process's tree; tests pass their own.
        self.sandbox_check = sandbox_check or (lambda: sandbox_problem(os.getpid()))
        self.outbox = pathlib.Path(outbox) if outbox else pathlib.Path(tempfile.gettempdir()) / "ra-browser-shots"
        self.launcher = launcher
        self.proxy_starter = proxy_starter
        self.clock = clock
        self.resolver = resolver
        self.home_line = home_line  # home_line.HomeLine, or None when it isn't set up
        self.home_proxy_starter = home_proxy_starter
        self.full = full  # full_browser.FullBrowser, or None (not wired up)
        self.spool = spool or (lambda kind, **fields: None)  # home_line.spool_event for this unit's state dir
        self.start_lock = asyncio.Lock()  # Chromium start/stop and the tabs dict; taken after a tab's lock, never before
        self.tabs = {}  # MCP session key -> Tab
        self.pw = self.browser = self.proxy = self.home = None
        self.launch_refusals = collections.deque(maxlen=20)
        self.idle_task = None

    # Chromium

    def connected(self):
        return self.browser is not None and self.browser.is_connected()

    async def ensure_browser(self, keep):
        """The running Chromium, started if needed (keep: the tab asking, which stays registered; a Chromium
        that went away takes every other tab with it). Caller holds start_lock."""
        if self.connected():
            return self.browser
        for tab in [t for t in self.tabs.values() if t is not keep]:
            await self._drop(tab)
        await self._stop_chromium()
        args = launch_args()
        self.home = tempfile.mkdtemp(prefix="ra-browser-home-")  # PrivateTmp: gone with the service
        # The launch-wide proxy is only the default for a context without its own: nobody has its credentials,
        # so such a context gets nothing at all. Every tab's context has its own proxy (Tab.ensure).
        self.proxy, port, _creds = self.proxy_starter(self.launch_refusals, FALLBACK_PROXY_CONNECTIONS)
        env = {"HOME": self.home, "XDG_CONFIG_HOME": self.home, "XDG_CACHE_HOME": self.home,
               "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TMPDIR": self.home}
        try:
            self.pw = await self.launcher()
            self.browser = await self.pw.chromium.launch(
                executable_path=self.chromium, headless=True, chromium_sandbox=True, args=args,
                proxy={"server": f"http://127.0.0.1:{port}"}, env=env, downloads_path=None,
                timeout=PAGE_TIMEOUT_MS)
        except BaseException:
            await self._stop_chromium()
            raise
        log("Chromium started")
        return self.browser

    def watch_idle(self):
        if self.idle_task is None or self.idle_task.done():
            self.idle_task = asyncio.get_running_loop().create_task(self._idle_loop())

    async def check_sandbox(self, page):
        """Before a new context's first page: Chromium's sandbox must be on (sandbox_problem()), else Chromium
        (every tab) is closed and the call refused. Caller holds start_lock."""
        await page.evaluate("1")  # the tab's renderer is running
        deadline = self.clock() + SANDBOX_WAIT_SEC
        while True:
            why = await asyncio.to_thread(self.sandbox_check)
            if why != NO_RENDERER or self.clock() >= deadline:
                break
            await asyncio.sleep(0.25)
        if why:
            log(f"SANDBOX OFF: {why}. Chromium closed; every tool refuses until it's fixed (docs/MCP.md)")
            await self._stop_browser()
            raise SandboxRefused(SANDBOX_OFF.format(why=why))

    async def _drop(self, tab):
        """Forget one tab and close its context. Caller holds start_lock."""
        tab.gone = True
        if self.tabs.get(tab.key) is tab:
            del self.tabs[tab.key]
        await tab.close_context()

    async def _stop_browser(self):
        """Close every tab and Chromium. Caller holds start_lock."""
        for tab in list(self.tabs.values()):
            await self._drop(tab)
        await self._stop_chromium()

    async def _stop_chromium(self):
        for obj, how in ((self.browser, "close"), (self.pw, "stop")):
            if obj is not None:
                try:
                    await getattr(obj, how)()
                except Exception as e:  # noqa: BLE001 (already gone: nothing to clean up)
                    log(f"closing: {e}")
        if self.proxy is not None:
            self.proxy.stop()
        if self.home:
            shutil.rmtree(self.home, ignore_errors=True)
        was_open = self.browser is not None
        self.pw = self.browser = self.proxy = self.home = None
        if was_open:
            log("Chromium stopped")

    # tabs

    async def _tab(self, key, create):
        """This session's tab; with create, a new one if it has none (BUSY when MAX_CONTEXTS are open and none
        has been idle EVICT_IDLE_SEC: that one's slot is taken, its page closed)."""
        async with self.start_lock:
            tab = self.tabs.get(key)
            if tab is not None or not create:
                return tab
            if len(self.tabs) >= MAX_CONTEXTS:
                now = self.clock()
                idle = [t for t in self.tabs.values()
                        if not t.lock.locked() and now - t.last_used >= EVICT_IDLE_SEC]
                if not idle:
                    raise Refused(BUSY.format(n=len(self.tabs)))
                victim = min(idle, key=lambda t: t.last_used)
                log(f"session {victim.tag}: page closed after {int(now - victim.last_used)} s idle, "
                    f"its slot went to session {session_tag(key)} ({MAX_CONTEXTS} at most)")
                await self._drop(victim)
            tab = self.tabs[key] = Tab(self, key)
            return tab

    async def discard(self, tab):
        """Close one tab (caller holds its lock, or it is idle and unlocked); Chromium too if it was the last."""
        tab.gone = True
        await tab.close_context()
        async with self.start_lock:
            if self.tabs.get(tab.key) is tab:
                del self.tabs[tab.key]
            if not self.tabs:
                await self._stop_browser()

    async def _idle_loop(self):
        while True:
            await asyncio.sleep(IDLE_POLL_SEC)
            if self.browser is None and not self.tabs:
                return
            for tab in list(self.tabs.values()):
                if self.clock() - tab.last_used >= IDLE_CLOSE_SEC and not tab.lock.locked():
                    async with tab.lock:
                        if not tab.gone:
                            log(f"session {tab.tag}: page closed after {IDLE_CLOSE_SEC // 60} idle minutes")
                            await self.discard(tab)
            if self.browser is not None and not self.tabs and not self.start_lock.locked():
                async with self.start_lock:
                    if not self.tabs:
                        await self._stop_browser()

    # tool calls

    async def call(self, client, tool, *args):
        """One tool call (tool: a Tab method in TOOL_METHODS) for MCP session `client`: serialized per session,
        time-limited, every failure turned into a message, one metadata-only journal line (tool, session tag,
        outcome, duration, open tabs; never the URL or text)."""
        if tool not in TOOL_METHODS:
            raise ValueError(tool)
        key = str(client or LOCAL)[:200]
        started = time.monotonic()
        out, outcome = await self._call(key, tool, args)
        log(f"call {TOOL_METHODS[tool]} session={session_tag(key)} outcome={outcome} "
            f"ms={int((time.monotonic() - started) * 1000)} tabs={len(self.tabs)}")
        return out

    async def _call(self, key, tool, args):
        for _ in range(3):
            try:
                tab = await self._tab(key, create=tool == "open")
            except Refused as e:
                return str(e), "busy"
            if tab is None:
                if tool == "close_tool":
                    return NOTHING_OPEN, "ok"
                tab = Tab(self, key)  # not kept: its tools say no page is open
            async with tab.lock:
                if tab.gone:  # closed for idleness or its slot taken while this call waited: start afresh
                    continue
                result = await self._run(tab, tool, args)
                if tab.page is None and not tab.gone:  # nothing opened (refused URL, failed start): no slot kept
                    await self.discard(tab)
                return result
        return "The browser was closing this conversation's page; try again.", "error"

    async def _run(self, tab, tool, args):
        tab.last_used = self.clock()
        tab.busy_mark = tab.proxy_busy()
        with tab.policy_lock:
            tab.policy_reasons = set()
        try:
            return await asyncio.wait_for(getattr(tab, tool)(*args), TOOL_TIMEOUT_SEC), "ok"
        except SandboxRefused as e:
            tab._policy_refusal("sandbox_policy")
            return str(e), "refused"
        except Refused as e:
            return str(e), "refused"
        except asyncio.TimeoutError:
            return (f"Timed out after {TOOL_TIMEOUT_SEC} seconds. The page may be too slow or heavy; try again "
                    "later or another source."), "timeout"
        except Exception as e:  # noqa: BLE001 (Playwright errors: report, reset what died)
            msg = clean_line(str(e).split("\n", 1)[0], 300)
            if self.browser is None:  # Chromium didn't start
                await self.discard(tab)
                if NO_USABLE_SANDBOX in str(e):  # Chromium's own check (AppArmor profile or unit missing)
                    tab._policy_refusal("sandbox_policy")
                    log("SANDBOX OFF: Chromium found no usable sandbox (is the AppArmor profile loaded?)")
                    return SANDBOX_OFF.format(why="Chromium found no usable sandbox at launch"), "refused"
                return f"Couldn't start the browser: {msg}", "error"
            if not self.connected():  # Chromium itself went away: every tab with it
                async with self.start_lock:
                    await self._stop_browser()
                return (f"The browser stopped ({msg}); probably out of memory on a heavy page. It starts again "
                        "on the next call."), "crash"
            if tab.page is None or tab.page.is_closed() or re.search(r"crash|closed|disconnected", msg, re.I):
                await self.discard(tab)
                return (f"The browser stopped ({msg}); probably out of memory on a heavy page. It starts again "
                        "on the next call."), "crash"
            if tab.proxy_full():
                return tab.full_message().replace("The page didn't load", f"Browser error ({msg})", 1), "error"
            return f"Browser error: {msg}", "error"
        finally:
            with tab.policy_lock:
                reasons, tab.policy_reasons = tab.policy_reasons, None
            for reason in sorted(reasons):
                try:
                    self.spool("call", tool=TOOL_METHODS[tool], reason=reason, trace_id=current_trace_id())
                except OSError as e:
                    log(f"browser policy: event not written: {e}")
            tab.last_used = self.clock()


LOCAL = "local"  # the session key when a call has none (tests, a client without an MCP session id)
NOTHING_OPEN = "No browser page was open in this conversation."
# Browser.call's tool names -> the MCP tool, for the journal line
TOOL_METHODS = {"open": "browser_open", "read": "browser_read", "list_links": "browser_links",
                "click": "browser_click", "type": "browser_type", "screenshot": "browser_screenshot",
                "close_tool": "browser_close"}


class Tab:
    """One MCP session's part of the browser: its own context (cookies, storage, cache), its own filtering proxy
    and refusals, one page, the read cursor, the links list, typed-text history and screenshot names. Other
    sessions never see any of it."""

    def __init__(self, owner, key):
        self.owner, self.key, self.tag = owner, key, session_tag(key)
        self.lock = asyncio.Lock()
        self.context = self.page = self.proxy = None
        self.gone = False  # closed (idle, evicted, browser_close, crash): a waiting call starts a new tab
        self.snap = None
        self.links = {}
        self.snap_ids = 0
        self.last_used = owner.clock()
        self.adopt_popups = False
        self.refusals = collections.deque(maxlen=20)
        self.policy_lock = threading.Lock()  # proxy decisions arrive on worker threads
        self.policy_reasons = None  # set only while this tab has an active tool call
        self.busy_mark = 0  # the proxy's busy count when this tool call started
        self.copy_links = None  # the current page is a kept copy (home line, full browser): its links, no live page
        self.copy_via = None  # VIA_HOME | VIA_FULL
        self.typed = {}  # (page url, field) -> texts typed there, for split_card()

    # lifecycle

    async def ensure(self):
        if self.page is not None and not self.page.is_closed():
            return self.page
        await self.close_context()
        o = self.owner
        async with o.start_lock:
            browser = await o.ensure_browser(self)
            self.proxy, port, creds = o.proxy_starter(self.refusals, PROXY_CONNECTIONS,
                                                     on_decision=self._proxy_decision)
            self.busy_mark = 0
            self.context = await browser.new_context(proxy={"server": f"http://127.0.0.1:{port}", **creds},
                                                     **CONTEXT_OPTIONS)
            limits(self.context)
            await self.context.route("**/*", self._route)
            self.context.on("page", self._on_page)
            self.page = await self.context.new_page()
            await o.check_sandbox(self.page)
            log(f"session {self.tag}: new browser context, Chromium's sandbox is on (renderers: own namespaces "
                f"+ seccomp-bpf); {len(o.tabs)} of {MAX_CONTEXTS} open")
        o.watch_idle()
        return self.page

    async def close_context(self):
        if self.context is not None:
            try:
                await self.context.close()
            except Exception as e:  # noqa: BLE001 (already gone with Chromium)
                log(f"closing session {self.tag}'s context: {e}")
        if self.proxy is not None:
            self.proxy.stop()
        self.context = self.page = self.proxy = None
        self.snap, self.links, self.copy_links, self.copy_via, self.typed = None, {}, None, None, {}

    def _policy_refusal(self, reason):
        # A page may issue many blocked subrequests. Record each reason once per active call.
        with self.policy_lock:
            if self.policy_reasons is not None:
                self.policy_reasons.add(reason)

    def _proxy_decision(self, allowed, _host, reason):
        if not allowed and reason in ("not_public", "not_listed"):
            self._policy_refusal("proxy_policy")

    async def _route(self, route):
        req = route.request
        try:
            why = request_refusal(req.url, req.resource_type, req.is_navigation_request(), req.method)
        except Exception:  # noqa: BLE001 (a malformed URL: refuse it)
            why = "malformed URL"
        if why:
            if req.resource_type != "media" or why != "audio and video aren't loaded":
                self._policy_refusal("request_policy")
            if req.resource_type != "media":
                self.refusals.append(f"{req.method} {req.url[:200]}: {why}")
            await route.abort("blockedbyclient")
        else:
            await route.continue_()

    async def _copy_route(self, route, asked, label):
        """A copy's (home line, full browser) route handler: _route's rules, and no navigation off the asked
        site (links, scripts, meta refresh, frames). HTTP redirects don't come through here (Playwright routes
        only a redirect chain's first request): _load_copy checks those afterwards."""
        req = route.request
        try:
            leaves = req.is_navigation_request() and not same_site(asked, req.url)
        except Exception:  # noqa: BLE001 (a malformed URL: refuse it)
            leaves = True
        if leaves:
            self._policy_refusal("copy_navigation")
            self.refusals.append(f"{req.method} {req.url[:200]}: another host than the page asked for ({label})")
            await route.abort("blockedbyclient")
            return
        await self._route(route)

    def _on_page(self, page):
        """A popup or new tab in this context: it becomes the page during a click, otherwise it's closed."""
        if self.adopt_popups and page is not self.page:
            old, self.page = self.page, page
            if old is not None:
                asyncio.get_running_loop().create_task(old.close())
        elif page is not self.page and self.page is not None:
            asyncio.get_running_loop().create_task(page.close())

    # page helpers

    async def _settle(self):
        try:
            await self.page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
        except Exception:  # noqa: BLE001 (busy pages never go idle: use what rendered)
            pass

    async def _snapshot(self, status=None, page=None):
        page = page or self.page
        data = await page.evaluate(TEXT_JS, [[k, v] for k, v in {**BLOCK_MARKERS, **WEAK_MARKERS}.items()])
        self.snap_ids += 1
        self.snap = Snapshot(self.snap_ids, data.get("url") or page.url, data.get("title", ""), status,
                             data.get("text", ""))
        self.links = {}
        return self.snap, data.get("markers", [])

    def proxy_busy(self):
        return getattr(self.proxy, "busy", 0) if self.proxy is not None else 0

    def proxy_full(self):
        """True if this tab's proxy refused a connection for being full during this tool call."""
        return self.proxy_busy() > self.busy_mark

    def full_message(self):
        return (f"The page didn't load: this conversation's browser proxy reached its limit of {PROXY_CONNECTIONS} "
                "open connections, so new ones were refused (not the site blocking us). Try again in a minute, "
                "or call browser_close and retry for a fresh browser page.")

    def _blocked_note(self):
        recent = [r for r in self.refusals if "REFUSE" in r or ":" in r]
        return f" Recently refused: {clean_line(recent[-1], 200)}." if recent else ""

    async def _show(self, status=None, max_chars=CHUNK, note=""):
        snap, markers = await self._snapshot(status)
        block = detect_block(status, snap.title, snap.text, markers)
        if block:
            return blocked_message(snap.url, block)
        if snap.url.startswith("chrome-error://"):
            if self.proxy_full():
                return self.full_message()
            return f"The page didn't load (the connection failed or was refused).{self._blocked_note()}"
        if self.proxy_full():
            note = (f"{note} " if note else "") + (
                "Some of the page's requests were refused: the browser's proxy connection limit was reached, "
                "so parts may be missing. browser_close and retry if it matters.")
        return render(snap, 0, max_chars, note)

    # tools

    async def open(self, url, max_chars=CHUNK):
        try:
            url = check_url(url)
        except (Refused, ValueError):
            self._policy_refusal("url_policy")
            raise
        why, denied = await asyncio.to_thread(self.owner.resolver, url)
        if why:
            if denied:
                self._policy_refusal("resolve_policy")
            raise Refused(f"Refused: {why}")
        page = await self.ensure()
        self.refusals.clear()
        self.copy_links, self.copy_via, self.typed = None, None, {}
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        except Exception as e:  # noqa: BLE001
            msg = clean_line(str(e).split("\n", 1)[0], 300)
            if self.proxy_full():
                raise Refused(self.full_message()) from None
            if re.search(r"ERR_(TUNNEL_CONNECTION_FAILED|BLOCKED_BY_CLIENT|PROXY_CONNECTION_FAILED)", msg):
                raise Refused(f"The page didn't load (the connection failed or was refused)."
                              f"{self._blocked_note()}") from None
            if "Timeout" in msg:
                resp = SLOW
            elif "ERR_ABORTED" in msg or "Download" in msg:
                raise Refused("The page didn't open (downloads are disabled; it may be a file, not a page).") from None
            else:
                raise
        if resp is SLOW:  # some bot checks stall a headless browser instead of showing a page: the full browser once
            out = await self._via_full_browser(url, SLOW_MESSAGE, max_chars)
            if out.startswith(UNTRUSTED):
                return out
            raise Refused(out)
        await self._settle()
        out = await self._show(resp.status if resp is not None else None, max_chars)
        if out.startswith(BLOCKED_PREFIX):
            return await self._retry_blocked(url, out, max_chars)
        return out

    async def _retry_blocked(self, url, blocked, max_chars):
        """A page the headless shell got blocked on: the full browser once, then (blocked again, busy or failed)
        the home line once. Each level adds its own line to the answer."""
        full = await self._via_full_browser(url, blocked, max_chars)
        if full.startswith(UNTRUSTED):  # opened
            return full
        if self.owner.home_line is not None:
            return await self._via_home_line(url, full, max_chars)
        return full

    # the full browser (full_browser.py): full Chrome headed on Xvfb, on this host

    async def _via_full_browser(self, url, blocked, max_chars):
        """The page opened once in the full browser (rendered copy), or the blocked answer with what happened."""
        fb = self.owner.full
        if fb is None:
            return blocked
        why = fb.unavailable()
        if why:
            fb.note_unavailable(why)
            return blocked
        host = urllib.parse.urlsplit(url).hostname or ""
        if not await fb.acquire():
            self._trace_full(host, "busy")
            return f"{blocked}\n{FULL_BUSY}"
        log(f"full browser: open of {host} (session {self.tag})")
        sampler = None
        browser = None
        try:
            started = self.owner.clock()
            try:
                browser = await fb.ensure()
                sampler = fb.start_sampler()
                proxy = self.owner.proxy_starter(self.refusals, PROXY_CONNECTIONS, on_decision=self._proxy_decision)
                snap, links, block = await self._load_copy(browser, proxy, url, VIA_FULL, fb.CONTEXT_OPTIONS,
                                                           check_sandbox=True, wait_until=fb.WAIT_UNTIL)
            except SandboxRefused:
                await fb.stop()
                self._trace_full(host, "failed", peak=await stop_sampler(sampler))
                raise
            except Refused as e:
                self._trace_full(host, "failed", peak=await stop_sampler(sampler))
                return f"{blocked}\nFull browser tried but failed: {e}. Not retried again."
            except Exception as e:  # noqa: BLE001 (Chrome didn't start, the load failed or timed out)
                if browser is None and NO_USABLE_SANDBOX in str(e):
                    self._policy_refusal("sandbox_policy")
                if fb.browser is not None and not fb.connected():
                    await fb.stop()
                self._trace_full(host, "failed", peak=await stop_sampler(sampler))
                return (f"{blocked}\nFull browser tried but failed: "
                        f"{clean_line(str(e).split(chr(10), 1)[0], 200)}. Not retried again.")
            ms = int((self.owner.clock() - started) * 1000)
            peak = await stop_sampler(sampler)
        finally:
            if sampler is not None and sampler.task is not None:  # the call was cancelled (TOOL_TIMEOUT_SEC)
                sampler.task.cancel()
            fb.release()
        if block:
            self._trace_full(host, "blocked", block_kind(block), ms, peak)
            return blocked_full_message(snap.url, block, timed_out=blocked is SLOW_MESSAGE)
        self._trace_full(host, "opened", None, ms, peak)
        self.copy_links, self.copy_via, self.links = links, VIA_FULL, {}
        return render(snap, 0, max_chars, FULL_USED)

    def _trace_full(self, host, result, kind=None, ms=None, peak=None):
        """One metadata-only event for root (ra-homeline --spool -> trace action browser.full_browser)."""
        try:
            self.owner.spool("full", level="fullbrowser", host=host[:253], result=result, block_kind=kind,
                             load_ms=ms, peak_mb=round(peak / 1024) if peak else None,
                             trace_id=current_trace_id())
        except OSError as e:
            log(f"full browser: event not written: {e}")
        log(f"full browser: result={result} kind={kind} ms={ms} peak_mb={round(peak / 1024) if peak else None} "
            f"(session {self.tag})")

    # the home line (home_line.py): one more try of a blocked page through the owner's Mac

    async def _via_home_line(self, url, blocked, max_chars):
        hl = self.owner.home_line
        decision = await asyncio.to_thread(hl.decide, url, self.key)  # the budget: per session + global per day
        if decision.kind == "off":
            return blocked
        if decision.kind != "go":
            return f"{blocked}\n{decision.note}"
        log(f"home line: {decision.how} open of {urllib.parse.urlsplit(url).hostname} (session {self.tag})")
        try:
            await asyncio.to_thread(hl.open_session)
            proxy = self.owner.home_proxy_starter(self.refusals, hl.connector(), on_decision=self._proxy_decision)
            snap, links, block = await self._load_copy(self.owner.browser, proxy, url, VIA_HOME, CONTEXT_OPTIONS)
        except Exception as e:  # noqa: BLE001 (the Mac refused, went away, or the load failed)
            await asyncio.to_thread(hl.finish, url, decision, "failed")
            return (f"{blocked}\nHome line tried ({decision.how}) but failed: "
                    f"{clean_line(str(e).split(chr(10), 1)[0], 200)}. Not retried again.")
        if block:
            await asyncio.to_thread(hl.finish, url, decision, "blocked")
            return blocked_twice_message(snap.url, block, decision.used_note())
        await asyncio.to_thread(hl.finish, url, decision, "opened")
        self.copy_links, self.copy_via, self.links = links, VIA_HOME, {}
        return render(snap, 0, max_chars, decision.used_note())

    # a kept copy: one load in a fresh context, closed again (home line, full browser)

    async def _load_copy(self, browser, proxy, url, label, options, check_sandbox=False,
                         wait_until="domcontentloaded"):
        """(snapshot, links, block reason) of url loaded in a fresh context of browser through proxy (start_proxy's
        (proxy, port, credentials)). The context is closed again: only the text and links stay (in this tab). It
        isn't one of the MAX_CONTEXTS: it lives only during this call. check_sandbox: Chromium's sandbox check
        before the page loads (a browser this tab's own context didn't check). wait_until: Playwright's goto
        event (the full browser waits for "load", as the experiment did: a challenge script may let the page
        through before then)."""
        proxy, port, creds = proxy
        context = None
        try:
            context = await browser.new_context(proxy={"server": f"http://127.0.0.1:{port}", **creds}, **options)
            limits(context)
            await context.route("**/*", lambda route: self._copy_route(route, url, label))
            page = await context.new_page()
            context.on("page", lambda p: p is page or asyncio.get_running_loop().create_task(p.close()))
            if check_sandbox:
                async with self.owner.start_lock:
                    await self.owner.check_sandbox(page)
            resp = await page.goto(url, wait_until=wait_until, timeout=PAGE_TIMEOUT_MS)
            try:
                await page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
            except Exception:  # noqa: BLE001 (busy pages never go idle)
                pass
            snap, markers = await self._snapshot(resp.status if resp is not None else None, page)
            elsewhere = [u for u in [*redirect_chain(resp), snap.url] if not same_site(url, u)]
            if elsewhere:
                self._policy_refusal("copy_navigation")
                host = urllib.parse.urlsplit(elsewhere[0]).hostname or elsewhere[0]
                raise Refused(f"it redirected to another host ({clean_line(host, 100)}), which {label} "
                              "doesn't follow; the page was dropped")
            block = detect_block(snap.status, snap.title, snap.text, markers)
            links = [] if block else await page.evaluate(LINKS_JS, MAX_LINKS)
            return snap, links, block
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception as e:  # noqa: BLE001
                    log(f"closing the {label} context: {e}")
            proxy.stop()

    def _need_page(self):
        if self.page is None or self.page.is_closed():
            raise Refused("No page is open: call browser_open first.")
        return self.page

    async def read(self, cursor="", max_chars=CHUNK):
        self._need_page()
        if not str(cursor or "").strip() and self.copy_links is not None and self.snap is not None:
            return render(self.snap, 0, max_chars, f"The copy opened via {self.copy_via} (it isn't reloaded).")
        if not str(cursor or "").strip():
            return await self._show(self.snap.status if self.snap else None, max_chars,
                                    "Fresh copy of the current page (it may have changed since it loaded).")
        sid, offset = parse_cursor(cursor)
        if self.snap is None or sid != self.snap.id:
            raise Refused("That cursor belongs to an earlier page. Call browser_read without a cursor to read the current page.")
        return render(self.snap, offset, max_chars)

    async def list_links(self, max_links=150):
        page = self._need_page()
        n = max(1, min(MAX_LINKS, int(max_links or 150)))
        if self.copy_links is not None and self.snap is not None:
            links = self.copy_links[:n]
            self.links = {int(i): href for i, _text, href in links}
            return render_links(self.snap.url, links, secrets.token_hex(4))
        links = await page.evaluate(LINKS_JS, n)
        self.links = {int(i): href for i, _text, href in links}
        return render_links(page.url, links, secrets.token_hex(4))

    async def _after_action(self, before_url, max_chars, what):
        try:
            await self.page.wait_for_load_state("domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        except Exception:  # noqa: BLE001
            pass
        await self._settle()
        moved = self.page.url != before_url
        note = f"{what}; {'now on a new page' if moved else 'same page (its content may have changed)'}."
        return await self._show(None, max_chars, note)

    async def click(self, target, max_chars=CHUNK):
        page = self._need_page()
        target = str(target or "").strip()
        if not target:
            raise Refused("Give a link number from browser_links or a CSS selector.")
        if self.copy_links is not None:
            if not (target.isdigit() and int(target) in self.links):
                self._policy_refusal("view_only")
                raise Refused(VIEW_ONLY.format(via=self.copy_via))
            why = click_refusal({"href": self.links[int(target)]})
            if why:
                self._policy_refusal("click_policy")
                raise Refused(f"Not clicking link [{target}]: {why}.")
            return await self.open(self.links[int(target)], max_chars)
        if target.isdigit():
            n = int(target)
            if n not in self.links:
                raise Refused(f"No link [{n}]: call browser_links on this page first.")
            loc = page.locator(f'[data-ra-link="{n}"]').first
            if await loc.count() == 0:  # the page re-rendered: open the link's address instead
                href = self.links[n]
                why = click_refusal({"href": href})
                if why:
                    self._policy_refusal("click_policy")
                    raise Refused(f"Not clicking link [{n}]: {why}.")
                return await self.open(href, max_chars)
        else:
            if len(target) > 500:
                raise Refused("That selector is too long.")
            loc = page.locator(target).first
            if await loc.count() == 0:
                raise Refused(f"Nothing on the page matches {clean_line(target, 100)!r}.")
        info = await loc.evaluate(CLICK_JS)
        why = click_refusal(info)
        if why:
            self._policy_refusal("click_policy")
            raise Refused(f"Not clicking: {why}. This browser only reads and navigates.")
        before = page.url
        self.adopt_popups = True
        try:
            await loc.click(timeout=ACTION_TIMEOUT_MS)
            await asyncio.sleep(0.5)  # a popup's "page" event arrives after the click resolves
        finally:
            self.adopt_popups = False
        return await self._after_action(before, max_chars, "Clicked")

    async def type(self, selector, text, submit=False, max_chars=CHUNK):
        page = self._need_page()
        if self.copy_links is not None:
            self._policy_refusal("view_only")
            raise Refused(VIEW_ONLY.format(via=self.copy_via))
        selector, text = str(selector or "").strip(), str(text or "")
        if not selector or len(selector) > 500:
            raise Refused("Give a CSS selector for the search box or filter field.")
        if len(text) > MAX_TYPE:
            raise Refused(f"At most {MAX_TYPE} characters can be typed.")
        loc = page.locator(selector).first
        if await loc.count() == 0:
            raise Refused(f"Nothing on the page matches {clean_line(selector, 100)!r}.")
        info = await loc.evaluate(FIELD_JS)
        why = field_refusal(info, text)
        field = (page.url, str(info.get("field") or selector))
        if not why and split_card(self.typed.get(field, ()), text):
            why = "together with what was typed into this field before, it looks like a payment card number"
        if why:
            self._policy_refusal("field_policy")
            raise Refused(f"Not typing there: {why}. This browser only reads and navigates (no logins, no payments).")
        self.typed[field] = [*self.typed.get(field, ()), text][-TYPE_HISTORY:]
        await loc.fill(text, timeout=ACTION_TIMEOUT_MS)
        if not submit:
            return f"Typed {len(text)} characters into {clean_line(selector, 100)}. Not submitted (submit=true presses Enter)."
        before = page.url
        self.adopt_popups = True
        try:
            await loc.press("Enter", timeout=ACTION_TIMEOUT_MS)
            await asyncio.sleep(0.5)
        finally:
            self.adopt_popups = False
        return await self._after_action(before, max_chars, "Typed and pressed Enter")

    async def screenshot(self, full_page=False):
        page = self._need_page()
        if self.copy_links is not None:
            self._policy_refusal("view_only")
            raise Refused(VIEW_ONLY.format(via=self.copy_via))
        outbox = self.owner.outbox
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"browser-{self.tag}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}.png"
        kwargs = {"path": str(path), "timeout": ACTION_TIMEOUT_MS}
        if full_page:
            height = await page.evaluate("() => document.documentElement.scrollHeight")
            kwargs.update(full_page=True, clip={"x": 0, "y": 0, "width": VIEWPORT["width"],
                                                "height": max(1, min(int(height or 1), MAX_SCREENSHOT_HEIGHT))})
        await page.screenshot(**kwargs)
        os.chmod(path, 0o644)  # the agent user reads it (tg-send)

        def by_age(paths):
            return sorted(paths, key=lambda p: p.stat().st_mtime)
        for old in by_age(outbox.glob(f"browser-{self.tag}-*.png"))[:-MAX_SCREENSHOTS]:
            old.unlink(missing_ok=True)
        for old in by_age(outbox.glob("browser-*.png"))[:-MAX_SCREENSHOTS_TOTAL]:
            old.unlink(missing_ok=True)
        size = path.stat().st_size
        return (f"Screenshot saved: {path} ({size // 1024} KB, {'top of the page, up to 6,000 px' if full_page else 'visible part'} "
                f"of {clean_line(page.url, 300)}). It shows untrusted third-party content. Send it with tg-send "
                f"only if the owner asked for it. Only this conversation's last {MAX_SCREENSHOTS} screenshots are "
                "kept.")

    async def close_tool(self):
        if self.page is None:
            return NOTHING_OPEN
        await self.owner.discard(self)
        return "Closed this conversation's browser page: its cookies and page state are gone."
