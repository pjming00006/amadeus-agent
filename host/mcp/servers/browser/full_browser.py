"""The browser's full-browser level (docs/MCP.md, "Full browser"): full Chrome for Testing, headed on a private
Xvfb display, for one page that the headless shell got blocked on.

Why: on 2026-12-04 the same Chrome version, headed under Xvfb, opened zillow.com (PerimeterX) and bestbuy.com
(Akamai) where Chrome Headless Shell got a 403 or a timeout (scripts/browser-experiment/results/REPORT.md). It
is an honest browser: no stealth flags, nothing spoofed, no CAPTCHA solving. It doesn't get through DataDome
(zocdoc.com) or reddit.com's network block; those need the laptop level.

What this module does (browser_core.Tab does the page load and its rules):
- Starts on demand, inside the browser's own unit and as its user: a private Xvfb display (the first free :N
  from 90 in the unit's private /tmp, a random MIT-MAGIC-COOKIE in an Xauthority file only this process has, no
  TCP and no abstract socket: -nolisten tcp -nolisten local), then full Chrome on it with Chromium's own sandbox
  (chromium_sandbox=True, launch_args() refuses sandbox-off flags; browser_core checks the renderers before
  each page). Its traffic goes only through browser_core's filtering proxies (a launch-wide one nobody has the
  credentials for, and one per page).
- At most one page at a time (SLOT_WAIT_SEC for the slot, then "busy"): memory (server.json memory_max).
- Stops Chrome and Xvfb after IDLE_STOP_SEC without a page.
- Measures the page's peak memory (PSS of this Chrome's processes and Xvfb) for the trace.

Stdlib only (Playwright is passed in, like browser_core).
"""

import asyncio
import collections
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import tempfile
import time

import browser_core as core

IDLE_STOP_SEC = 300  # Chrome and Xvfb stop after this long without a page
IDLE_POLL_SEC = 30
SLOT_WAIT_SEC = 20  # a second blocked page waits this long for the one slot, then gets "busy"
SAMPLE_SEC = 0.5
SCREEN = "1920x1080x24"
DISPLAYS = range(90, 140)
XVFB, XAUTH = "/usr/bin/Xvfb", "/usr/bin/xauth"
XVFB_START_SEC = 10
# The headless shell's flags without --disable-gpu: a desktop Chrome without a GPU falls back to software
# WebGL by itself (the experiment's config C). Everything else (no extensions, no QUIC, WebRTC only through the
# proxy, renderer limit, JS heap cap) is the same.
CHROME_ARGS = [a for a in core.CHROMIUM_ARGS if a != "--disable-gpu"]
# browser_core.CONTEXT_OPTIONS with Chrome's own window size instead of an emulated viewport.
CONTEXT_OPTIONS = {**{k: v for k, v in core.CONTEXT_OPTIONS.items() if k != "viewport"}, "no_viewport": True}
BUSY = "busy"


# --- memory: PSS of a process tree ------------------------------------------------------------------

def descendants(root, proc="/proc"):
    children = collections.defaultdict(list)
    for d in pathlib.Path(proc).iterdir():
        if d.name.isdigit():
            try:
                ppid = int((d / "stat").read_text().rsplit(")", 1)[1].split()[1])
            except (OSError, IndexError, ValueError):
                continue
            children[ppid].append(int(d.name))
    out, todo = [], list(children.get(root, []))
    while todo:
        pid = todo.pop()
        out.append(pid)
        todo += children.get(pid, [])
    return out


def pss_kb(pid, proc="/proc"):
    """A process's proportional memory (kB): shared pages split between the processes sharing them, so a sum is
    what they really take. VmRSS when smaps_rollup can't be read (Chromium's sandboxed children)."""
    try:
        m = re.search(r"^Pss:\s*(\d+)", (pathlib.Path(proc) / str(pid) / "smaps_rollup").read_text(), re.M)
        if m:
            return int(m.group(1))
    except OSError:
        pass
    try:
        m = re.search(r"^VmRSS:\s*(\d+)", (pathlib.Path(proc) / str(pid) / "status").read_text(), re.M)
    except OSError:
        return 0
    return int(m.group(1)) if m else 0


def tree_kb(root, match, proc="/proc"):
    """PSS (kB) of root's descendants whose command line's first word passes match(argv0)."""
    total = 0
    for pid in descendants(root, proc):
        try:
            argv0 = (pathlib.Path(proc) / str(pid) / "cmdline").read_bytes().split(b"\0", 1)[0].decode(
                errors="replace").split(" ", 1)[0]
        except OSError:
            continue
        if match(argv0):
            total += pss_kb(pid, proc)
    return total


class Sampler:
    """Peak of measure() (kB), sampled every SAMPLE_SEC while running."""

    def __init__(self, measure):
        self.measure, self.peak, self.task = measure, 0, None

    async def _loop(self):
        while True:
            self.peak = max(self.peak, await asyncio.to_thread(self.measure))
            await asyncio.sleep(SAMPLE_SEC)

    def start(self):
        self.peak = 0
        self.task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 (a failed sample: keep the peak so far)
                pass
            self.task = None
            try:  # one last look: a fast page may end before the first sample
                self.peak = max(self.peak, await asyncio.to_thread(self.measure))
            except Exception:  # noqa: BLE001
                pass
        return self.peak


# --- the display -------------------------------------------------------------------------------------

class Xvfb:
    """A private virtual display: the first free :N in DISPLAYS, a random MIT cookie in tmp/Xauthority (0600),
    no TCP, no abstract socket (only /tmp/.X11-unix/X<N>, in the unit's private /tmp)."""

    def __init__(self, tmp, xvfb=XVFB, xauth=XAUTH, tmp_root="/tmp"):
        self.tmp, self.xvfb, self.xauth, self.root = pathlib.Path(tmp), xvfb, xauth, pathlib.Path(tmp_root)
        self.proc = self.display = None
        self.auth = self.tmp / "Xauthority"

    def argv(self, n):
        return [self.xvfb, f":{n}", "-screen", "0", SCREEN, "-nolisten", "tcp", "-nolisten", "local",
                "-auth", str(self.auth)]

    def start(self):
        self.auth.touch(mode=0o600)
        for n in DISPLAYS:
            if (self.root / f".X{n}-lock").exists() or (self.root / f".X11-unix/X{n}").exists():
                continue
            subprocess.run([self.xauth, "-q", "-f", str(self.auth), "add", f":{n}", ".", secrets.token_hex(16)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            proc = subprocess.Popen(self.argv(n), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + XVFB_START_SEC
            while time.monotonic() < deadline and proc.poll() is None:
                if (self.root / f".X11-unix/X{n}").exists():
                    self.proc, self.display = proc, f":{n}"
                    return self
                time.sleep(0.1)
            proc.kill()
            proc.wait()
        raise RuntimeError(f"Xvfb didn't start on any display from :{DISPLAYS[0]} to :{DISPLAYS[-1]}")

    def env(self):
        return {"DISPLAY": self.display, "XAUTHORITY": str(self.auth)}

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = self.display = None


# --- the full browser --------------------------------------------------------------------------------

class FullBrowser:
    """Full Chrome headed on Xvfb, started for a blocked page and stopped IDLE_STOP_SEC after the last one. One
    page at a time: Tab takes the slot (acquire/release) around its whole load."""

    def __init__(self, chrome, launcher=core.default_launcher, proxy_starter=core.start_proxy,
                 clock=time.monotonic, display=Xvfb, xvfb=XVFB, xauth=XAUTH):
        self.chrome = str(chrome) if chrome else ""
        self.launcher, self.proxy_starter, self.clock = launcher, proxy_starter, clock
        self.display_factory, self.xvfb_bin, self.xauth_bin = display, xvfb, xauth
        self.slot = asyncio.Lock()
        self.pw = self.browser = self.proxy = self.home = self.xvfb = None
        self.launch_refusals = collections.deque(maxlen=20)
        self.last_used = clock()
        self.idle_task = None
        self.warned = False

    def unavailable(self):
        """Why this level can't run here (not installed), or None."""
        if not self.chrome or not os.path.isfile(self.chrome):
            return "full Chrome isn't installed"
        for b in (self.xvfb_bin, self.xauth_bin):
            if not os.path.isfile(b):
                return f"{os.path.basename(b)} isn't installed"
        return None

    def note_unavailable(self, why):
        if not self.warned:
            core.log(f"full browser unavailable: {why}")
            self.warned = True

    async def acquire(self):
        """Take the one page slot, waiting up to SLOT_WAIT_SEC; False if another page still has it."""
        try:
            await asyncio.wait_for(self.slot.acquire(), SLOT_WAIT_SEC)
        except asyncio.TimeoutError:
            return False
        return True

    def release(self):
        self.last_used = self.clock()
        self.slot.release()

    def connected(self):
        return self.browser is not None and self.browser.is_connected()

    async def ensure(self):
        """The running full Chrome, started (Xvfb first) if needed. Caller holds the slot."""
        if self.connected():
            return self.browser
        await self.stop()
        args = core.launch_args(CHROME_ARGS)
        self.home = tempfile.mkdtemp(prefix="ra-browser-full-")  # PrivateTmp: gone with the service
        try:
            self.xvfb = await asyncio.to_thread(self.display_factory(self.home).start)
            self.proxy, port, _creds = self.proxy_starter(self.launch_refusals, core.FALLBACK_PROXY_CONNECTIONS)
            env = {"HOME": self.home, "XDG_CONFIG_HOME": self.home, "XDG_CACHE_HOME": self.home,
                   "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TMPDIR": self.home, **self.xvfb.env()}
            self.pw = await self.launcher()
            self.browser = await self.pw.chromium.launch(
                executable_path=self.chrome, headless=False, chromium_sandbox=True, args=args,
                proxy={"server": f"http://127.0.0.1:{port}"}, env=env, downloads_path=None,
                timeout=core.PAGE_TIMEOUT_MS)
        except BaseException:
            await self.stop()
            raise
        core.log("full browser started (full Chrome on a private Xvfb display)")
        self.watch_idle()
        return self.browser

    async def stop(self):
        """Close Chrome and Xvfb (caller holds the slot, or nothing runs)."""
        for obj, how in ((self.browser, "close"), (self.pw, "stop")):
            if obj is not None:
                try:
                    await getattr(obj, how)()
                except Exception as e:  # noqa: BLE001 (already gone)
                    core.log(f"closing the full browser: {e}")
        if self.proxy is not None:
            self.proxy.stop()
        if self.xvfb is not None:
            await asyncio.to_thread(self.xvfb.stop)
        if self.home:
            shutil.rmtree(self.home, ignore_errors=True)
        was_open = self.browser is not None
        self.pw = self.browser = self.proxy = self.home = self.xvfb = None
        if was_open:
            core.log("full browser stopped")

    def watch_idle(self):
        if self.idle_task is None or self.idle_task.done():
            self.idle_task = asyncio.get_running_loop().create_task(self._idle_loop())

    async def idle_tick(self):
        """Stop Chrome and Xvfb if no page used them for IDLE_STOP_SEC. True when nothing runs any more."""
        if self.browser is None and self.xvfb is None:
            return True
        if not self.slot.locked() and self.clock() - self.last_used >= IDLE_STOP_SEC:
            async with self.slot:
                if self.clock() - self.last_used >= IDLE_STOP_SEC:
                    core.log(f"full browser: stopping after {IDLE_STOP_SEC // 60} idle minutes")
                    await self.stop()
                    return True
        return False

    async def _idle_loop(self):
        while True:
            await asyncio.sleep(IDLE_POLL_SEC)
            if await self.idle_tick():
                return

    CONTEXT_OPTIONS = CONTEXT_OPTIONS
    WAIT_UNTIL = "load"  # the whole page, as in the experiment (zillow opened after ~9 s)

    def start_sampler(self):
        """Peak memory of this Chrome and Xvfb during one page (Sampler, started)."""
        s = Sampler(self.memory_kb)
        s.start()
        return s

    def memory_kb(self):
        """PSS (kB) of this full Chrome's processes and Xvfb (this server's children)."""
        prefix = str(pathlib.Path(self.chrome).parent) + "/"
        return tree_kb(os.getpid(), lambda a: a.startswith(prefix) or a == self.chrome or a == self.xvfb_bin)
