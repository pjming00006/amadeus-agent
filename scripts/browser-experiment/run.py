#!/usr/bin/env python3
"""Browser experiment: does a genuine full Chromium get through pages that block the browser MCP's Chrome Headless
Shell? README.md next to this file has the how and the why.

  run.py run [--configs A,B,C] [--pages id,id] [--out results/]   visit every page once per config, write JSON
  run.py report results/*.json [--out results/REPORT.md]         Markdown summary of one or more result files

Run it on the host as the agent user, with the browser MCP's Python (it has the pinned Playwright):
  "$(ls -d /opt/ra-mcp/servers/browser/*/venv | head -1)/bin/python" -I scripts/browser-experiment/run.py run

Configs:
  A  Chrome Headless Shell, exactly as the browser MCP runs it (same binary, flags, context options, proxy)
  B  full Chrome for Testing, same version, headless (Chrome's new headless mode: the only one full Chrome has)
  C  full Chrome headed on a private Xvfb display (1920x1080x24), Chrome's own window size, the host's fonts
  (D = C through the home line is not here: the home line's credential is the browser unit's alone, by design.)
B and C need agent_settings.browser_experiment = "on" and a deploy (host/lib/browser_experiment.py).

Honest browser only: no stealth flags or plugins, nothing spoofed (user agent, WebGL, navigator, TLS), no CAPTCHA
solving, no clicks, no typing, no logins, one visit per page per config, a few seconds between pages, no retries.
A blocked page is looked at once more after BLOCKED_WAIT_SEC of plain waiting (a non-interactive challenge may
clear itself in a real browser); that is the same visit, no new request from us.

Every request goes through the MCP's filtering proxy (sandbox_net: public addresses, ports 80/443 only) and its
request filter, and Chromium's own sandbox must be on (browser_core.sandbox_problem), else the config stops.

The results are metadata only: status, blocked or not (fixed kind codes, marker names, the matched block phrase),
timings, memory, fingerprint values. No page text, no URLs beyond the fixed list below.
"""

import sys
sys.dont_write_bytecode = True  # no __pycache__ in host/ from a run

import argparse
import asyncio
import collections
import datetime
import json
import os
import pathlib
import random
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.parse

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import classify  # noqa: E402  (puts host/lib and the browser server's dir on sys.path)
import browser_core  # noqa: E402
import browser_experiment  # noqa: E402
from mcp_host import mcp_runtime  # noqa: E402

ROOT = classify.ROOT
SERVER_JSON = ROOT / "host/mcp/servers/browser/server.json"
RESULTS = HERE / "results"
PACE_SEC = (4.0, 7.0)  # human pacing between pages
SELF_CHECK_WAIT_SEC = 6  # self-check pages compute their verdicts in JS after load
BLOCKED_WAIT_SEC = 10  # one more look at a blocked page after plain waiting (no interaction, no reload)
SAMPLE_SEC = 0.5
SCREEN = "1920x1080x24"

PAGES = [
    {"id": "sannysoft", "kind": "self-check", "url": "https://bot.sannysoft.com/"},
    {"id": "browserleaks-webgl", "kind": "self-check", "url": "https://browserleaks.com/webgl"},
    {"id": "creepjs", "kind": "self-check", "url": "https://abrahamjuliot.github.io/creepjs/"},
    {"id": "zocdoc", "kind": "target", "defense": "DataDome",
     "url": "https://www.zocdoc.com/search?address=San%20Jose%2C%20CA&dr_specialty=153"},
    {"id": "reddit", "kind": "target", "defense": "Reddit network security (403 from AWS)",
     "url": "https://www.reddit.com/r/personalfinance/"},
    {"id": "costco", "kind": "target", "defense": "Akamai (opened directly on 2026-12-02)",
     "url": "https://www.costco.com/CatalogSearch?dept=All&keyword=airpods"},
    {"id": "bestbuy", "kind": "target", "defense": "Akamai",
     "url": "https://www.bestbuy.com/site/searchpage.jsp?st=airpods"},
    {"id": "zillow", "kind": "target", "defense": "PerimeterX",
     "url": "https://www.zillow.com/san-jose-ca/"},
]

CONFIGS = {
    "A": {"label": "Chrome Headless Shell (the browser MCP today)", "binary": "headless-shell", "headless": True,
          "display": False, "args": list(browser_core.CHROMIUM_ARGS)},
    # Full Chrome without the MCP's --disable-gpu: a desktop Chrome on a machine without a GPU falls back to
    # software WebGL by itself; turning WebGL off is a headless-shell habit, not what a genuine browser does.
    "B": {"label": "full Chrome, new headless mode", "binary": "chrome", "headless": True, "display": False,
          "args": [a for a in browser_core.CHROMIUM_ARGS if a != "--disable-gpu"]},
    "C": {"label": "full Chrome, headed under Xvfb", "binary": "chrome", "headless": False, "display": True,
          "args": [a for a in browser_core.CHROMIUM_ARGS if a != "--disable-gpu"]},
}

# Read-only look at the browser's own properties (what the self-check pages score). Fonts: the usual
# width test against the generic families, over a fixed list; only the count leaves the page.
FP_JS = r"""() => {
  const out = {};
  const n = navigator;
  out.webdriver = n.webdriver;
  out.ua_headless = /Headless/.test(n.userAgent);
  out.ua_brands = (n.userAgentData && n.userAgentData.brands || []).map(b => b.brand);
  out.ua_version = (n.userAgent.match(/Chrome\/([\d.]+)/) || [])[1] || null;
  out.platform = n.platform;
  out.plugins = n.plugins ? n.plugins.length : null;
  out.mime_types = n.mimeTypes ? n.mimeTypes.length : null;
  out.languages = Array.from(n.languages || []);
  out.window_chrome = typeof window.chrome;
  out.hardware_concurrency = n.hardwareConcurrency;
  out.device_memory = n.deviceMemory || null;
  out.screen = [screen.width, screen.height, screen.colorDepth];
  out.outer = [window.outerWidth, window.outerHeight];
  out.inner = [window.innerWidth, window.innerHeight];
  out.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  out.notification_permission = typeof Notification !== "undefined" ? Notification.permission : null;
  try {
    const gl = document.createElement("canvas").getContext("webgl");
    if (!gl) { out.webgl = "none"; } else {
      const ext = gl.getExtension("WEBGL_debug_renderer_info");
      out.webgl_vendor = ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR);
      out.webgl_renderer = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
    }
  } catch (e) { out.webgl = "error"; }
  const fonts = ["Arial", "Helvetica", "Times New Roman", "Courier New", "Verdana", "Georgia", "Tahoma",
    "Trebuchet MS", "Impact", "Comic Sans MS", "Arial Black", "Lucida Console", "Palatino", "Garamond",
    "Bookman", "Segoe UI", "Calibri", "Cambria", "Helvetica Neue", "Menlo", "Monaco", "Gill Sans", "Futura",
    "Optima", "Liberation Sans", "Liberation Serif", "Liberation Mono", "DejaVu Sans", "DejaVu Serif",
    "DejaVu Sans Mono", "Noto Sans", "Noto Serif", "Noto Sans Mono", "Noto Sans Arabic", "Noto Sans Hebrew",
    "Noto Sans Devanagari", "Noto Sans Thai", "Noto Sans Symbols", "Noto Color Emoji", "Noto Sans CJK SC",
    "WenQuanYi Zen Hei", "Roboto", "Ubuntu", "Open Sans", "Cantarell", "Lato", "Montserrat", "Source Sans Pro",
    "Droid Sans", "Apple Color Emoji"];
  const c = document.createElement("canvas").getContext("2d");
  const s = "mmmmmmmmmmlli1WQ@#";
  const base = {};
  for (const g of ["monospace", "serif", "sans-serif"]) { c.font = "72px " + g; base[g] = c.measureText(s).width; }
  let found = 0;
  for (const f of fonts) {
    for (const g of Object.keys(base)) {
      c.font = `72px "${f}", ${g}`;
      if (c.measureText(s).width !== base[g]) { found++; break; }
    }
  }
  out.fonts_found = found;
  out.fonts_tested = fonts.length;
  return out;
}"""
# Verdict counts only (the pages' own pass/fail cells and percentages).
SANNYSOFT_JS = """() => ({failed: document.querySelectorAll('td.failed').length,
  passed: document.querySelectorAll('td.passed').length, warn: document.querySelectorAll('td.warn').length})"""
CREEP_RE = re.compile(r"(\d+(?:\.\d+)?)%\s*(like headless|headless|stealth)", re.I)


def log(msg):
    print(f"[browser-experiment] {msg}", file=sys.stderr, flush=True)


# --- binaries and the display ----------------------------------------------------------------------

def headless_shell():
    sha = json.loads(SERVER_JSON.read_text())["downloads"]["chromium"][mcp_runtime.arch()]["sha256"]
    return mcp_runtime.download_dir(sha) / "chrome-headless-shell"


def binary_for(cfg):
    if cfg["binary"] == "headless-shell":
        return headless_shell()
    return browser_experiment.chrome_binary()


def unavailable(cfg):
    """Why a config can't run here, or None."""
    exe = binary_for(cfg)
    if not exe.is_file():
        if cfg["binary"] == "chrome":
            return ("full Chrome isn't installed: set agent_settings.browser_experiment = \"on\" and deploy "
                    "(scripts/browser-experiment/README.md)")
        return f"{exe} is missing (is the browser MCP installed?)"
    if cfg["display"] and not (shutil.which("Xvfb") and shutil.which("xauth")):
        return "Xvfb isn't installed (browser_experiment = \"on\" installs it)"
    return None


class Xvfb:
    """A private virtual display: the first free :N from 90, a random MIT cookie (only this run's Chrome gets
    the Xauthority file), no TCP."""

    def __init__(self, tmp):
        self.tmp, self.proc, self.display = pathlib.Path(tmp), None, None
        self.auth = self.tmp / "Xauthority"

    def start(self):
        self.auth.touch(mode=0o600)
        for n in range(90, 140):
            if pathlib.Path(f"/tmp/.X{n}-lock").exists() or pathlib.Path(f"/tmp/.X11-unix/X{n}").exists():
                continue
            subprocess.run(["xauth", "-q", "-f", str(self.auth), "add", f":{n}", ".", secrets.token_hex(16)],
                           check=True)
            proc = subprocess.Popen(["Xvfb", f":{n}", "-screen", "0", SCREEN, "-nolisten", "tcp",
                                     "-auth", str(self.auth)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and proc.poll() is None:
                if pathlib.Path(f"/tmp/.X11-unix/X{n}").exists():
                    self.proc, self.display = proc, f":{n}"
                    return self
                time.sleep(0.1)
            proc.kill()
            proc.wait()
        raise RuntimeError("Xvfb didn't start on any display from :90 to :139")

    def env(self):
        return {"DISPLAY": self.display, "XAUTHORITY": str(self.auth)}

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


# --- memory --------------------------------------------------------------------------------------

def descendants(root):
    children = collections.defaultdict(list)
    for d in pathlib.Path("/proc").iterdir():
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


def pss_kb(pid):
    """A process's proportional memory (kB): shared pages split between the processes that share them, so the
    sum over Chromium's processes is what it really takes. VmRSS when smaps_rollup can't be read."""
    try:
        m = re.search(r"^Pss:\s*(\d+)", pathlib.Path(f"/proc/{pid}/smaps_rollup").read_text(), re.M)
        if m:
            return int(m.group(1))
    except OSError:
        pass
    try:
        m = re.search(r"^VmRSS:\s*(\d+)", pathlib.Path(f"/proc/{pid}/status").read_text(), re.M)
    except OSError:
        return 0
    return int(m.group(1)) if m else 0


def mem_by_group(root):
    """PSS in kB of root's descendants, by group: chrome (every Chromium process), xvfb, driver (Playwright's
    Node)."""
    out = {"chrome": 0, "xvfb": 0, "driver": 0}
    for pid in descendants(root):
        try:
            name = pathlib.Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            continue
        group = "xvfb" if name.startswith("Xvfb") else "driver" if name.startswith("node") else "chrome"
        out[group] += pss_kb(pid)
    return out


class Sampler:
    def __init__(self):
        self.peak, self.task = {}, None

    def reset(self):
        self.peak = {"chrome": 0, "xvfb": 0, "driver": 0}

    async def _loop(self):
        while True:
            now = await asyncio.to_thread(mem_by_group, os.getpid())
            for k, v in now.items():
                self.peak[k] = max(self.peak.get(k, 0), v)
            await asyncio.sleep(SAMPLE_SEC)

    def start(self):
        self.reset()
        self.task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass


def mb(kb):
    return round(kb / 1024, 1)


# --- one visit -----------------------------------------------------------------------------------

async def route(r):
    req = r.request
    try:
        why = browser_core.request_refusal(req.url, req.resource_type, req.is_navigation_request(), req.method)
    except Exception:  # noqa: BLE001 (a malformed URL: refuse it)
        why = "malformed URL"
    if why:
        await r.abort("blockedbyclient")
    else:
        await r.continue_()


class SandboxOff(Exception):
    pass


async def sandbox_check(page):
    """Before a context's first navigation, as the MCP does (Browser.check_sandbox): every renderer must have
    Chromium's seccomp filter and its own PID namespace, no sandbox-off flag anywhere. SandboxOff otherwise."""
    await page.evaluate("1")
    deadline = time.monotonic() + browser_core.SANDBOX_WAIT_SEC
    while True:
        why = await asyncio.to_thread(browser_core.sandbox_problem, os.getpid())
        if why != browser_core.NO_RENDERER or time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.25)
    if why:
        raise SandboxOff(why)
    return "on"


async def look(page, status):
    data = await page.evaluate(browser_core.TEXT_JS, [[k, v] for k, v in
                                                     {**browser_core.BLOCK_MARKERS,
                                                      **browser_core.WEAK_MARKERS}.items()])
    html = await page.content()
    verdict = classify.classify(status, html, data.get("markers", []), data.get("title", ""), data.get("text", ""))
    verdict["host"] = urllib.parse.urlsplit(data.get("url") or page.url).hostname
    return verdict


async def visit(browser, cfg, p, sampler):
    rec = {"page": p["id"], "kind": p["kind"], "url": p["url"]}
    refusals = collections.deque(maxlen=50)
    proxy, port, creds = browser_core.start_proxy(refusals, browser_core.PROXY_CONNECTIONS)
    opts = dict(browser_core.CONTEXT_OPTIONS)
    if cfg["display"]:  # Chrome's own window size, not Playwright's emulated viewport
        opts.pop("viewport", None)
        opts["no_viewport"] = True
    context = page = None
    sampler.reset()
    t0 = time.monotonic()
    try:
        context = await browser.new_context(proxy={"server": f"http://127.0.0.1:{port}", **creds}, **opts)
        browser_core.limits(context)
        await context.route("**/*", route)
        page = await context.new_page()
        rec["sandbox"] = await sandbox_check(page)
        resp = None
        try:
            resp = await page.goto(p["url"], wait_until="load", timeout=browser_core.PAGE_TIMEOUT_MS)
            rec["load_ms"] = round((time.monotonic() - t0) * 1000)
        except Exception as e:  # noqa: BLE001 (timeouts, resets: recorded, the page may still have content)
            rec["error"] = f"{type(e).__name__}: {str(e).splitlines()[0][:160]}"
        rec["status"] = resp.status if resp is not None else None
        try:
            await page.wait_for_load_state("networkidle", timeout=browser_core.SETTLE_MS)
        except Exception:  # noqa: BLE001 (busy pages never go idle)
            pass
        rec["settled_ms"] = round((time.monotonic() - t0) * 1000)
        first = await look(page, rec["status"])
        rec.update(blocked=first["blocked"], block_kind=first["kind"], markers=first["markers"],
                   phrase=first["phrase"], final_host=first["host"], text_chars=first["text_chars"])
        if first["blocked"]:
            await asyncio.sleep(BLOCKED_WAIT_SEC)
            later = await look(page, rec["status"])
            rec["after_wait"] = {"blocked": later["blocked"], "kind": later["kind"], "markers": later["markers"],
                                 "text_chars": later["text_chars"]}
        if p["kind"] == "self-check":
            await asyncio.sleep(SELF_CHECK_WAIT_SEC)
            rec["fingerprint"] = await page.evaluate(FP_JS)
            if p["id"] == "sannysoft":
                rec["sannysoft"] = await page.evaluate(SANNYSOFT_JS)
            if p["id"] == "creepjs":
                text = await page.evaluate("() => document.body ? document.body.innerText : ''")
                rec["creepjs"] = {m.group(2).lower(): float(m.group(1)) for m in CREEP_RE.finditer(text)}
    except SandboxOff:
        raise
    except Exception as e:  # noqa: BLE001
        rec.setdefault("error", f"{type(e).__name__}: {str(e).splitlines()[0][:160] if str(e) else ''}")
    finally:
        rec["peak_pss_mb"] = {k: mb(v) for k, v in sampler.peak.items()}
        rec["proxy_refusals"] = len(refusals)
        if context is not None:
            try:
                await context.close()
            except Exception:  # noqa: BLE001
                pass
        proxy.stop()
    return rec


async def run_config(pw, name, pages, sampler):
    cfg = CONFIGS[name]
    out = {"config": name, "label": cfg["label"], "args": cfg["args"], "headless": cfg["headless"]}
    why = unavailable(cfg)
    if why:
        out["skipped"] = why
        log(f"{name}: skipped: {why}")
        return out
    home = tempfile.mkdtemp(prefix="ra-browser-exp-")
    env = {"HOME": home, "XDG_CONFIG_HOME": home, "XDG_CACHE_HOME": home, "PATH": "/usr/bin:/bin",
           "LANG": "C.UTF-8", "TMPDIR": home}
    xvfb = Xvfb(home).start() if cfg["display"] else None
    if xvfb:
        env.update(xvfb.env())
        out["screen"] = SCREEN
    fallback, fport, _ = browser_core.start_proxy(collections.deque(maxlen=5),
                                                  browser_core.FALLBACK_PROXY_CONNECTIONS)
    browser = None
    sampler.start()
    try:
        t0 = time.monotonic()
        browser = await pw.chromium.launch(executable_path=str(binary_for(cfg)), headless=cfg["headless"],
                                           chromium_sandbox=True, args=browser_core.launch_args(cfg["args"]),
                                           proxy={"server": f"http://127.0.0.1:{fport}"}, env=env,
                                           timeout=browser_core.PAGE_TIMEOUT_MS)
        out["launch_ms"] = round((time.monotonic() - t0) * 1000)
        out["browser_version"] = browser.version
        await asyncio.sleep(1)
        out["idle_pss_mb"] = {k: mb(v) for k, v in mem_by_group(os.getpid()).items()}
        out["pages"] = []
        for i, p in enumerate(pages):
            if i:
                await asyncio.sleep(random.uniform(*PACE_SEC))
            log(f"{name}: {p['id']}")
            try:
                rec = await visit(browser, cfg, p, sampler)
            except SandboxOff as e:
                out["sandbox"] = out["stopped"] = f"Chromium's sandbox is off: {e}"
                log(f"{name}: stopped: {out['stopped']}")
                break
            out["sandbox"] = "on"
            out["pages"].append(rec)
            log(f"{name}: {p['id']}: status={rec.get('status')} blocked={rec.get('blocked')} "
                f"kind={rec.get('block_kind')} error={rec.get('error')}")
    finally:
        await sampler.stop()
        if browser is not None:
            await browser.close()
        fallback.stop()
        if xvfb:
            xvfb.stop()
        shutil.rmtree(home, ignore_errors=True)
    return out


def host_facts():
    try:
        fonts = len(subprocess.run(["fc-list"], capture_output=True, text=True, timeout=20).stdout.splitlines())
    except (OSError, subprocess.SubprocessError):
        fonts = None
    mem = {}
    for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        if k in ("MemTotal", "MemAvailable"):
            mem[k] = mb(int(v.split()[0]))
    return {"arch": mcp_runtime.arch(), "fontconfig_fonts": fonts, "memory_mb": mem,
            "home_line": "not used (D is not part of this runner)"}


async def run(configs, pages):
    from importlib import metadata
    from playwright.async_api import async_playwright  # the browser MCP's venv
    started = datetime.datetime.now(datetime.timezone.utc)
    result = {"started": started.isoformat(timespec="seconds"),
              "playwright": metadata.version("playwright"), "host": host_facts(),
              "pages": pages, "configs": []}
    sampler = Sampler()
    async with async_playwright() as pw:
        for i, name in enumerate(configs):
            if i:
                await asyncio.sleep(random.uniform(*PACE_SEC))
            result["configs"].append(await run_config(pw, name, pages, sampler))
    result["finished"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    return result


def trace(result):
    """One metadata-only action event for the run (lib/tracing/tracing.py; counts, no URLs)."""
    try:
        from tracing import tracing
    except ImportError:
        return
    visits = [p for c in result["configs"] for p in c.get("pages", [])]
    tracing.write_action("browser-experiment", "browser_experiment.run", "ok",
                         configs=len(result["configs"]), visits=len(visits),
                         blocked=sum(1 for p in visits if p.get("blocked")),
                         skipped=sum(1 for c in result["configs"] if c.get("skipped")))


# --- report --------------------------------------------------------------------------------------

def verdict(p):
    if p is None:
        return "not run"
    if p.get("blocked"):
        kind = p.get("block_kind") or "block"
        cleared = " (cleared after waiting)" if p.get("after_wait", {}).get("blocked") is False else ""
        return f"blocked: {kind}, HTTP {p.get('status')}{cleared}"
    if p.get("error") and p.get("status") is None:
        shown = "some content shown" if p.get("text_chars") else "nothing shown"
        what = "timed out after 30 s" if p["error"].startswith("TimeoutError") else f"error ({p['error'].split(':')[0]})"
        return f"{what}, {shown}, not flagged as blocked"
    return f"opened, HTTP {p.get('status')}"


def report(results):
    configs = {}
    for r in results:
        for c in r["configs"]:
            configs[c["config"]] = (r, c)
    names = sorted(configs)
    lines = ["# Browser experiment results", ""]
    lines += [f"Runs: {', '.join(sorted({r['started'] for r in results}))} (UTC). Playwright "
              f"{results[0].get('playwright')}, {results[0]['host']['arch']}, "
              f"{results[0]['host']['fontconfig_fonts']} fontconfig fonts at run time.", ""]
    lines += ["## Configs", ""]
    for n in names:
        r, c = configs[n]
        if c.get("skipped"):
            lines.append(f"- **{n}** ({c['label']}): skipped: {c['skipped']}")
        else:
            idle = c.get("idle_pss_mb", {})
            lines.append(f"- **{n}** ({c['label']}): Chrome {c.get('browser_version')}, launch {c.get('launch_ms')} ms, "
                         f"idle {idle.get('chrome')} MB (+ Xvfb {idle.get('xvfb')} MB), sandbox {c.get('sandbox')}"
                         + (f", stopped: {c['stopped']}" if c.get("stopped") else ""))
    pages = results[0]["pages"]
    lines += ["", "## Pages", ""]
    for p in pages:
        lines.append(f"**{p['id']}** ({p.get('defense') or p['kind']})")
        for n in names:
            c = configs[n][1]
            rec = next((x for x in c.get("pages", []) if x["page"] == p["id"]), None)
            if c.get("skipped"):
                continue
            extra = ""
            if rec:
                extra = f" · load {rec.get('load_ms', '-')} ms · peak {rec.get('peak_pss_mb', {}).get('chrome')} MB"
            lines.append(f"- {n}: {verdict(rec)}{extra}")
        lines.append("")
    lines += ["## Fingerprints (self-check pages)", ""]
    for n in names:
        c = configs[n][1]
        fps = [x for x in c.get("pages", []) if x.get("fingerprint")]
        if not fps:
            continue
        fp = fps[0]["fingerprint"]
        sanny = next((x.get("sannysoft") for x in fps if x.get("sannysoft")), None)
        creep = next((x.get("creepjs") for x in fps if x.get("creepjs")), None)
        lines.append(f"**{n}**")
        lines.append(f"- webdriver: {fp.get('webdriver')} · Headless in UA: {fp.get('ua_headless')} · "
                     f"brands: {', '.join(fp.get('ua_brands') or []) or '-'}")
        lines.append(f"- WebGL: {fp.get('webgl_vendor') or fp.get('webgl')} / {fp.get('webgl_renderer') or '-'}")
        lines.append(f"- fonts: {fp.get('fonts_found')} of {fp.get('fonts_tested')} · plugins: {fp.get('plugins')} · "
                     f"window.chrome: {fp.get('window_chrome')}")
        lines.append(f"- screen {fp.get('screen')}, outer {fp.get('outer')}, inner {fp.get('inner')}, "
                     f"timezone {fp.get('timezone')}")
        if sanny:
            lines.append(f"- sannysoft: {sanny.get('failed')} failed, {sanny.get('warn')} warn, "
                         f"{sanny.get('passed')} passed")
        if creep:
            lines.append("- creepjs: " + ", ".join(f"{v:g}% {k}" for k, v in sorted(creep.items())))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="run.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--configs", default="A,B,C")
    r.add_argument("--pages", default="")
    r.add_argument("--out", default=str(RESULTS))
    rp = sub.add_parser("report")
    rp.add_argument("files", nargs="+")
    rp.add_argument("--out", default="")
    a = ap.parse_args(argv)
    if a.cmd == "report":
        text = report([json.loads(pathlib.Path(f).read_text()) for f in a.files])
        if a.out:
            pathlib.Path(a.out).write_text(text)
            print(f"Wrote {a.out}")
        else:
            print(text, end="")
        return 0
    configs = [c.strip().upper() for c in a.configs.split(",") if c.strip()]
    bad = [c for c in configs if c not in CONFIGS]
    if bad:
        ap.error(f"unknown config {bad[0]} (A, B or C)")
    pages = PAGES
    if a.pages:
        want = {p.strip() for p in a.pages.split(",")}
        pages = [p for p in PAGES if p["id"] in want]
        if not pages:
            ap.error("no known page in --pages")
    result = asyncio.run(run(configs, pages))
    trace(result)
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = result["started"][:16].replace(":", "").replace("T", "-")
    ran = "".join(c["config"] for c in result["configs"] if not c.get("skipped")) or "none"
    path = out / f"{stamp}-{ran}.json"
    path.write_text(json.dumps(result, indent=1) + "\n")
    print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
