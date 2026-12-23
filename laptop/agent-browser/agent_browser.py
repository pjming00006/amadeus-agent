#!/bin/sh
# Direct execution checks .venv first. Python reads this shell block as a string.
""":"
exec "$(dirname "$0")/../../scripts/dev-python.sh" --run "$0" "$@"
":"""
__doc__ = """Agent browser: a separate Chrome on the owner's Mac that host agents drive at the DOM level
(docs/architecture/laptop-browser.md, docs/setup/laptop-browser.md).

Some sites block the host's headless browser even through the home line: they look at the browser's
fingerprint, not just its IP. This daemon runs a real Google Chrome on the owner's Mac, with its own profile, for
the host's laptop-browser MCP server (host/mcp/servers/laptop-browser) to read pages through. It runs as a launchd
agent (`make agent-browser-install`) from a copy in APP_DIR, with Python's standard library only:

  agent_browser.py serve [--config P]   the daemon (launchd runs this)
  agent_browser.py configure --listen IP --port N --peer IP [--token-stdin]
                                         write the config (make home-line-setup; the token comes on stdin)
  agent_browser.py show [--config P]     the config without the token, profile checks, the log's last lines

The agent's Chrome:
- Its own profile (PROFILE, a dedicated --user-data-dir), never one of the owner's. Chrome 136+ ignores remote
  debugging on the default profile, so this is also what makes CDP work. Sync is off (--disable-sync); a profile
  signed in to a Google account is refused at every session start (signed_in()), and Google's sign-in pages are
  refused as destinations. Logins by hand, for one site, are the owner's business; the agent never types into
  login, password, card or personal-data fields.
- Remote debugging on 127.0.0.1 only, on a port picked per start (not 0, not a pipe: Chrome marks those as
  automation, navigator.webdriver), without --remote-allow-origins (pages can't open the DevTools socket), never
  --enable-automation or --headless. Only this daemon talks to it.
- All of its traffic goes through a filtering proxy in this daemon (sandbox_net.Proxy, the host's own rules,
  copied next to this file): public addresses on ports 80/443 only, loopback forced through it too
  (<-loopback>), WebRTC without non-proxied UDP, and not the owner's own home (home_proxy's checks: the home's
  public IPv4, this Mac's IPv6 prefixes). So a page can't reach the router, a NAS, this Mac or the tailnet.
- One background tab. No full-screen screenshots, no OS-level mouse or keyboard: clicks and keys go to that tab
  through CDP (Input.dispatch*), screenshots are of that tab only.

What it accepts from the host (checked in this order; everything else is refused and logged):
- Only on this Mac's Tailscale address and only from the host's (config "listen" / "peers"), like the home proxy.
- Every request carries the token (Bearer, constant-time compare), derived at `make home-line-setup`.
- POST /session opens a window (WINDOW_SEC) for one host session at a time (X-Session header on later calls);
  another session gets "busy" until the first closes or idles (TAKEOVER_SEC).
- Caps: MAX_CALLS_PER_HOUR calls, MAX_OPENS_PER_HOUR page opens, MAX_OPENS_PER_SITE per site per hour, and at
  least MIN_GAP_SEC between actions (human pacing: it waits, it doesn't refuse).
- The same page rules as the host's browser (host/lib/web_rules.py, copied next to this file): public http(s)
  URLs only; no clicks on buy, checkout, sign-in or sign-up controls; no typing into password, card, login or
  personal-data fields. Phase 1 adds (click_refusal / field_refusal here): nothing that sends, submits, posts,
  deletes or books; no submit buttons except a search form's; no message boxes (textarea, rich text); no forms
  with many fields. Those would need the owner's Approve tap; phase 1 refuses them.
- Bot checks and CAPTCHAs come back as "blocked" (web_rules.detect_block): never solved, never retried here.
Every decision is one line in the log file (LOG, rotated at LOG_MAX), with the site's host name only.

Uses the checkout's .venv Python (.python-version), stdlib only.
"""

import argparse
import base64
import collections
import hashlib
import hmac
import http.server
import json
import os
import random
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager, suppress
from typing import NamedTuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(HERE, "..", "..", "host", "lib"))  # running from the repo (tests)
sys.path.insert(2, os.path.join(HERE, "..", "home-proxy"))
import home_proxy  # noqa: E402  (copied next to this file by the install: tailnet_ip, FileLog, home checks)
import sandbox_net  # noqa: E402
import web_rules  # noqa: E402

APP_DIR = os.path.expanduser("~/Library/Application Support/remote-agent-agent-browser")
CONFIG = os.path.join(APP_DIR, "config.json")
PROFILE = os.path.join(APP_DIR, "chrome-profile")
LOG = os.path.expanduser("~/Library/Logs/remote-agent-agent-browser.log")
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
WINDOW_SEC = 600
TAKEOVER_SEC = 180  # a session idle this long may be replaced by another one
IDLE_STOP_SEC = 900  # Chrome quits after this long without calls
MAX_CALLS_PER_HOUR = 240
MAX_OPENS_PER_HOUR = 40
MAX_OPENS_PER_SITE = 12
MIN_GAP_SEC = 1.5
MAX_BODY = 16 * 1024
MAX_TYPE = 200
MAX_SELECTOR = 300
MAX_TEXT = web_rules.MAX_TEXT
MAX_SCREENSHOT = 6 * 1024 * 1024
PAGE_TIMEOUT = 30
SETTLE_SEC = 2.5
CDP_TIMEOUT = 20
START_TIMEOUT = 20
PROXY_CONNECTIONS = 128
PROXY_IDLE_SEC = 60
VIEWPORT = (1280, 900)
SIGNIN_HOSTS = ("accounts.google.com", "myaccount.google.com", "signin.google.com", "accounts.youtube.com")

# Phase 1: anything that sends, submits, posts, deletes or books waits for an approval flow that isn't built yet.
SEND_ACTION_RE = web_rules.re.compile(
    r"\b(send|submit|post|publish|reply|comment|review|delete|remove|trash|unsubscribe|"
    r"cancel\s+(my\s+|your\s+|this\s+)?(subscription|order|booking|appointment|reservation|account)|"
    r"confirm|book(\s+(it|now|appointment|online))?|request\s+(an\s+)?appointment|schedule|upload|share|"
    r"apply\s+(now|for|to)|save|transfer|withdraw|message|invite|follow|like|vote)\b", web_rules.re.I)
FORM_JS = """(el) => {
  const f = el.form || el.closest("form");
  const fields = f ? f.querySelectorAll('input:not([type=hidden]):not([type=submit]):not([type=button])' +
    ':not([type=checkbox]):not([type=radio]):not([type=image]):not([type=reset]), textarea, select').length : 0;
  const search = !!f && (f.getAttribute("role") === "search" || !!f.querySelector("input[type=search]") ||
    /search|find|results|query/i.test(f.getAttribute("action") || ""));
  return {has_form: !!f, form_fields: fields, form_textarea: !!(f && f.querySelector("textarea")), form_search: search,
          role: (el.getAttribute("role") || "").toLowerCase()};
}"""


class Refused(Exception):
    """A request this daemon won't do: (HTTP status, message for the agent)."""

    def __init__(self, message, status=403, code="refused"):
        super().__init__(message)
        self.status, self.code = status, code


# --- the extra phase-1 rules -----------------------------------------------------------------

def click_refusal(info):
    """Why a click is refused here (web_rules' rules, then phase 1's), or None. info: CLICK_JS + FORM_JS."""
    why = web_rules.click_refusal(info)
    if why:
        return why
    words = " ".join(str(info.get(k) or "") for k in ("text", "aria_label", "title", "id", "name"))
    words = web_rules.re.sub(r"[_-]+", " ", words)
    if SEND_ACTION_RE.search(words):
        return ("it looks like it sends, submits, deletes or books something "
                f"({sandbox_net.printable(words.strip(), 80)}); that needs the owner's approval, not built yet")
    if info.get("is_submit") and not info.get("form_search"):
        return "it submits a form that isn't a search form (only search forms for now)"
    return None


def field_refusal(info, text=""):
    """Why typing into this field is refused here, or None. info: FIELD_JS + FORM_JS."""
    why = web_rules.field_refusal(info, text)
    if why:
        return why
    if info.get("tag") == "textarea" or info.get("editable") or (info.get("role") == "textbox" and info.get("tag") != "input"):
        return "it is a message or text box (composing messages, posts or reviews isn't allowed)"
    if info.get("form_textarea") and not info.get("form_search"):
        return "its form has a message box (composing messages isn't allowed)"
    if (info.get("form_fields") or 0) > 4 and not info.get("form_search"):
        return "its form has many fields (likely personal details); only search and filter fields"
    return None


def check_url(url):
    """web_rules.check_url plus Google's sign-in hosts (the agent profile stays signed out)."""
    try:
        url = web_rules.check_url(url)
    except web_rules.Refused as e:
        raise Refused(str(e), 400) from None
    host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    if any(host == h or host.endswith("." + h) for h in SIGNIN_HOSTS):
        raise Refused("Google sign-in pages are refused: the agent browser stays signed out of Google.")
    return url


def site_of(url):
    return web_rules.site_host(urllib.parse.urlsplit(url or "").hostname or "")[:253]


def signed_in(profile=PROFILE):
    """Is the agent profile signed in to a Google account? (Local State's profile info cache.) Unreadable or
    missing: no (a fresh profile has no Local State yet)."""
    try:
        with open(os.path.join(profile, "Local State"), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return False
    cache = ((state.get("profile") or {}).get("info_cache") or {}) if isinstance(state, dict) else {}
    for info in cache.values() if isinstance(cache, dict) else []:
        if isinstance(info, dict) and (info.get("user_name") or info.get("gaia_id")):
            return True
    return False


# --- a minimal WebSocket client (RFC 6455) for Chrome's DevTools socket ------------------------

class WebSocket:
    """Text frames to and from a ws://127.0.0.1:<port>/... endpoint. Client frames are masked, as required."""

    def __init__(self, url, timeout=CDP_TIMEOUT, connect=socket.create_connection):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "ws" or parts.hostname not in ("127.0.0.1", "localhost") or not parts.port:
            raise OSError(f"refusing a DevTools address that isn't local: {sandbox_net.printable(url, 100)}")
        self.sock = connect(("127.0.0.1", parts.port), timeout=timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{parts.port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
                           ).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk or len(head) > 16384:
                raise OSError("DevTools closed the handshake")
            head += chunk
        head, _, self.buf = head.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise OSError(f"DevTools refused the WebSocket ({sandbox_net.printable(lines[0], 80)})")
        want = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        accept = next((ln.split(":", 1)[1].strip() for ln in lines[1:] if ln.lower().startswith("sec-websocket-accept:")), "")
        if accept.encode() != want:
            raise OSError("DevTools sent a bad WebSocket accept key")
        self.send_lock = threading.Lock()

    @staticmethod
    def frame(opcode, payload, mask=None):
        mask = secrets.token_bytes(4) if mask is None else mask
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

    def send(self, text, opcode=1):
        with self.send_lock:
            self.sock.sendall(self.frame(opcode, text.encode() if isinstance(text, str) else text))

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self.buf)))
            if not chunk:
                raise OSError("DevTools closed the connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        """The next text message (fragments joined; pings answered). OSError when closed."""
        parts = []
        while True:
            b0, b1 = self._read(2)
            opcode, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else None
            payload = self._read(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 8:
                raise OSError("DevTools closed the connection")
            if opcode == 9:
                self.send(payload, 10)
                continue
            if opcode == 10:
                continue
            parts.append(payload)
            if b0 & 0x80:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class CDP:
    """Chrome DevTools Protocol over one browser-level WebSocket: call() waits for its answer; events are kept
    per session (the latest EVENTS_KEPT) for the tab's waits."""

    EVENTS_KEPT = 200

    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0
        self.lock = threading.Condition()
        self.results = {}
        self.events = collections.deque(maxlen=self.EVENTS_KEPT)  # (sequence number, event)
        self.seq = 0
        self.closed = False
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        try:
            while True:
                msg = json.loads(self.ws.recv())
                with self.lock:
                    if "id" in msg:
                        self.results[msg["id"]] = msg
                    elif "method" in msg:
                        self.seq += 1
                        self.events.append((self.seq, msg))
                    self.lock.notify_all()
        except (OSError, ValueError):
            with self.lock:
                self.closed = True
                self.lock.notify_all()

    def call(self, method, params=None, session=None, timeout=CDP_TIMEOUT):
        with self.lock:
            self.next_id += 1
            mid = self.next_id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self.ws.send(json.dumps(msg))
        deadline = time.monotonic() + timeout
        with self.lock:
            while mid not in self.results:
                left = deadline - time.monotonic()
                if self.closed or left <= 0:
                    raise OSError(f"Chrome didn't answer {method}" + (" (it closed)" if self.closed else ""))
                self.lock.wait(left)
            msg = self.results.pop(mid)
        if "error" in msg:
            raise OSError(f"{method}: {sandbox_net.printable((msg['error'] or {}).get('message'), 200)}")
        return msg.get("result") or {}

    def mark(self):
        """The sequence number of the latest event: wait for events after it (events_after)."""
        with self.lock:
            return self.seq

    def events_after(self, since):
        """Events newer than mark() `since` (call with self.lock held)."""
        return [ev for n, ev in self.events if n > since]

    def close(self):
        self.ws.close()


# --- Chrome ----------------------------------------------------------------------------------

class CheckedElement(NamedTuple):
    object_id: str
    context_id: int
    frame_id: str
    group: str


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def chrome_args(chrome, profile, debug_port, proxy_port):
    """Chrome's command line: its own profile, debugging on 127.0.0.1 only, all traffic through our proxy."""
    return [chrome, f"--user-data-dir={profile}", f"--remote-debugging-port={debug_port}",
            "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-features=SigninInterception",
            f"--proxy-server=http://127.0.0.1:{proxy_port}", "--proxy-bypass-list=<-loopback>",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            f"--window-size={VIEWPORT[0]},{VIEWPORT[1]}", "--window-position=60,60", "about:blank"]


class Chrome:
    """The agent's Chrome process, its proxy and its one tab. start() launches it; stop() quits it."""

    def __init__(self, chrome=CHROME, profile=PROFILE, log=None, home_guard=None, launcher=subprocess.Popen):
        self.chrome, self.profile = chrome, profile
        self.log = log or (lambda line: None)
        self.home_guard = home_guard
        self.launcher = launcher
        self.proc = self.cdp = self.proxy = None
        self.session = self.target = None
        self.refusals = collections.deque(maxlen=20)

    def running(self):
        return self.proc is not None and self.proc.poll() is None and self.cdp is not None and not self.cdp.closed

    def resolver(self, host, port):
        addrs = sandbox_net.resolve(host, port)
        if self.home_guard is not None:
            why = self.home_guard.home_refusal(addrs)
            if why:
                raise PermissionError(why)
        return addrs

    def start(self):
        if self.running():
            return
        self.stop()
        if not os.path.exists(self.chrome):
            raise Refused(f"Google Chrome isn't installed at {self.chrome} on the owner's Mac.", 503, "no_chrome")
        os.makedirs(self.profile, mode=0o700, exist_ok=True)
        if signed_in(self.profile):
            raise Refused("The agent browser's profile is signed in to a Google account, so it won't run (it must "
                          "stay signed out). The owner signs it out, or resets it: make agent-browser-reset.",
                          409, "signed_in")
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(64)

        def note(line):
            if " REFUSE " in line:
                self.refusals.append(line)
                self.log(f"proxy {line}")
        self.proxy = sandbox_net.Proxy(listener=listener, log=note, resolver=self.resolver,
                                       max_connections=PROXY_CONNECTIONS, idle_timeout=PROXY_IDLE_SEC,
                                       log_each_busy=True).start()
        debug_port = free_port()
        args = chrome_args(self.chrome, self.profile, debug_port, listener.getsockname()[1])
        self.proc = self.launcher(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = self._devtools_url(debug_port)
        self.cdp = CDP(WebSocket(ws_url))
        self.cdp.call("Browser.setDownloadBehavior", {"behavior": "deny"})
        targets = self.cdp.call("Target.getTargets").get("targetInfos") or []
        page = next((t for t in targets if t.get("type") == "page"), None)
        self.target = page["targetId"] if page else self.cdp.call(
            "Target.createTarget", {"url": "about:blank", "background": True})["targetId"]
        self.session = self.cdp.call("Target.attachToTarget", {"targetId": self.target, "flatten": True})["sessionId"]
        for domain in ("Page", "Network", "Runtime"):
            self.cdp.call(f"{domain}.enable", session=self.session)
        self.log(f"chrome started (pid {self.proc.pid}, debugging on 127.0.0.1 only)")

    def _devtools_url(self, port):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=2) as r:
                    url = json.loads(r.read(65536)).get("webSocketDebuggerUrl") or ""
                if url.startswith(f"ws://127.0.0.1:{port}/devtools/browser/"):
                    return url
            except (OSError, ValueError):
                pass
            time.sleep(0.3)
        self.stop()
        raise Refused("Chrome didn't start its debugging socket (is the agent profile in use by another Chrome?).",
                      503, "chrome_start")

    def stop(self):
        if self.cdp is not None:
            try:
                self.cdp.call("Browser.close", timeout=5)
            except OSError:
                pass
            self.cdp.close()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.proxy is not None:
            self.proxy.stop()
        self.proc = self.cdp = self.proxy = self.session = self.target = None

    # --- page actions (the caller holds the daemon's lock) -------------------------------------

    def call(self, method, params=None, timeout=CDP_TIMEOUT):
        return self.cdp.call(method, params, session=self.session, timeout=timeout)

    def evaluate(self, expression, timeout=CDP_TIMEOUT):
        r = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True},
                      timeout)
        if r.get("exceptionDetails"):
            raise Refused("The page's script failed for that element.", 400, "script")
        return (r.get("result") or {}).get("value")

    def wait_load(self, since, timeout=PAGE_TIMEOUT):
        """Wait for the tab's load event after `since` (cdp.mark()); the main document's HTTP status or None."""
        deadline = time.monotonic() + timeout
        with self.cdp.lock:
            while True:
                loaded = any(ev.get("sessionId") == self.session and ev.get("method") == "Page.loadEventFired"
                             for ev in self.cdp.events_after(since))
                left = deadline - time.monotonic()
                if loaded or left <= 0 or self.cdp.closed:
                    break
                self.cdp.lock.wait(min(left, 1))
        time.sleep(SETTLE_SEC)
        frame = self.call("Page.getFrameTree")["frameTree"]["frame"]
        with self.cdp.lock:
            for ev in reversed(self.cdp.events_after(since)):
                if ev.get("sessionId") != self.session or ev.get("method") != "Network.responseReceived":
                    continue
                params = ev["params"]
                if (params.get("type") == "Document" and params.get("frameId") == frame["id"]
                        and params.get("loaderId") == frame["loaderId"]):
                    status = (params.get("response") or {}).get("status")
                    return int(status) if isinstance(status, (int, float)) else None
        return None

    def snapshot(self, status=None):
        markers = list({**web_rules.BLOCK_MARKERS, **web_rules.WEAK_MARKERS}.items())
        page = self.evaluate(f"({web_rules.TEXT_JS})({json.dumps(markers)})") or {}
        url = str(page.get("url") or "")
        text = str(page.get("text") or "")[:MAX_TEXT]
        title = str(page.get("title") or "")[:300]
        found = [m for m in page.get("markers") or [] if isinstance(m, str)]
        return {"url": url, "title": title, "status": status, "text": text,
                "blocked": web_rules.detect_block(status, title, text, found)}

    def navigate(self, url):
        since = self.cdp.mark()
        r = self.call("Page.navigate", {"url": url}, PAGE_TIMEOUT)
        if r.get("errorText"):
            refused = [x for x in self.refusals if " REFUSE " in x]
            why = "the address isn't public" if refused else sandbox_net.printable(r["errorText"], 80)
            raise Refused(f"The page didn't load ({why}).", 502, "load_failed")
        return self.wait_load(since) if r.get("loaderId") else None

    @contextmanager
    def element(self, selector):
        """Hold a reference to the checked node in the main frame's isolated world for this action."""
        group = f"ra-input-{secrets.token_hex(8)}"
        try:
            frame = self.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
            context = self.call("Page.createIsolatedWorld", {"frameId": frame, "worldName": "ra-input"})
            result = self.call("Runtime.callFunctionOn", {
                "executionContextId": context["executionContextId"], "objectGroup": group,
                "functionDeclaration": """function(selector) {
                    let el;
                    try { el = document.querySelector(selector); } catch { return 'selector'; }
                    if (el) el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
                    return el;
                }""",
                "arguments": [{"value": selector}],
            })
            if result.get("exceptionDetails"):
                raise Refused("Chrome couldn't check the element.", 409, "target_check")
            node = result["result"]
        except (KeyError, OSError):
            raise Refused("Chrome couldn't check the element.", 409, "target_check") from None
        try:
            if node.get("value") == "selector":
                raise Refused("That selector isn't valid CSS.", 400, "selector")
            if node.get("subtype") == "null":
                raise Refused("No element matches that selector on the current page.", 404, "not_found")
            if not node.get("objectId"):
                raise Refused("Chrome couldn't check the element.", 409, "target_check")
            yield CheckedElement(node["objectId"], context["executionContextId"], frame, group)
        finally:
            with suppress(OSError):
                self.call("Runtime.releaseObjectGroup", {"objectGroup": group})

    def on_element(self, element, function, *args, objects=()):
        try:
            result = self.call("Runtime.callFunctionOn", {
                "objectId": element.object_id, "functionDeclaration": function,
                "arguments": [{"value": arg} for arg in args] + [{"objectId": obj} for obj in objects],
                "returnByValue": True,
            })
            if not result.get("exceptionDetails"):
                return result["result"]["value"]
        except (OSError, KeyError):
            pass
        raise Refused("Chrome couldn't check the element.", 409, "target_check")

    def field_info(self, element):
        return self.on_element(element, f"""function() {{
            return Object.assign(({web_rules.FIELD_JS})(this), ({FORM_JS})(this));
        }}""")

    def click_at(self, element, check):
        point = self.on_element(element, """function() {
            const r = this.getBoundingClientRect();
            return r.width && r.height ? [Math.round(r.left + r.width / 2), Math.round(r.top + r.height / 2)] : null;
        }""")
        if point is None:
            raise Refused("That element isn't visible.", 409, "hidden")
        x, y = point
        self.click_hit(element, x, y, check)

    def click_hit(self, element, x, y, check):
        """Check and activate the native hit, including controls inside shadow roots."""
        refusal = Refused("Chrome couldn't verify the click target.", 409, "hit_target")
        try:
            # CDP hit testing takes document coordinates. DOM hit testing takes viewport coordinates.
            page_x, page_y = self.on_element(element, """function(x, y) {
                return [Math.round(x + window.scrollX), Math.round(y + window.scrollY)];
            }""", x, y)
            hit = self.call("DOM.getNodeForLocation", {
                "x": page_x, "y": page_y, "includeUserAgentShadowDOM": True,
            })
            if hit["frameId"] != element.frame_id:
                raise refusal
            resolved = self.call("DOM.resolveNode", {
                "backendNodeId": hit["backendNodeId"], "executionContextId": element.context_id,
                "objectGroup": element.group,
            })
            object_id = resolved["object"]["objectId"]
            if not object_id:
                raise refusal
        except (KeyError, OSError, Refused):
            raise refusal from None

        # A trusted mouse release can follow pointer capture instead of the hit test. Dispatch
        # a DOM click directly on the checked hit, in the same call as the final recheck.
        inspect_hit = f"""function(x, y, pageX, pageY, checked, hit) {{
            if (!(hit instanceof Element) || !hit.isConnected ||
                Math.round(x + window.scrollX) !== pageX || Math.round(y + window.scrollY) !== pageY ||
                hit.matches('iframe, frame, object, embed')) return null;
            let retargeted = hit;
            for (let root = retargeted.getRootNode(); root instanceof ShadowRoot; root = retargeted.getRootNode()) {{
                if (root.elementFromPoint(x, y) !== retargeted) return null;
                retargeted = root.host;
            }}
            if (document.elementFromPoint(x, y) !== retargeted) return null;
            const info = el => Object.assign(({web_rules.CLICK_JS})(el), ({FORM_JS})(el));
            const controls = [info(this)];
            let containsHit = false;
            for (let node = hit; node instanceof Element;) {{
                if (node.matches(':disabled')) return null;
                if (node === this) containsHit = true;
                else if (node === hit || node.matches('a, button, input, select, textarea, label, [role=button]')) {{
                    controls.push(info(node));
                }}
                const parent = node.assignedSlot || node.parentNode;
                node = parent instanceof ShadowRoot ? parent.host : parent;
            }}
            if (!containsHit) return null;
            if (checked === null) return controls;
            if (JSON.stringify(controls) !== JSON.stringify(checked)) return null;
            hit.dispatchEvent(new PointerEvent('click', {{
                bubbles: true, cancelable: true, composed: true, view: window,
                clientX: x, clientY: y, detail: 1, pointerId: -1,
            }}));
            return true;
        }}"""
        args = (x, y, page_x, page_y)
        try:
            controls = self.on_element(element, inspect_hit, *args, None, objects=(object_id,))
        except Refused:
            raise refusal from None
        if controls is None:
            raise refusal
        for info in controls:
            check(info)
        try:
            clicked = self.on_element(element, inspect_hit, *args, controls, objects=(object_id,))
        except Refused:
            raise refusal from None
        if clicked is not True:
            raise refusal

    def require_focus(self, element, focus=False):
        active = self.on_element(element, """function(focus) {
            if (focus) {
                this.focus({preventScroll: true});
                if (document.activeElement === this && typeof this.select === 'function') this.select();
            }
            return this.isConnected && document.activeElement === this;
        }""", focus)
        if active is not True:
            raise Refused("The requested field doesn't have keyboard focus.", 409, "focus_target")

    def type_text(self, element, text, submit, check):
        self.require_focus(element, focus=True)
        for ch in text:
            check(self.field_info(element), False)
            self.require_focus(element)
            self.call("Input.dispatchKeyEvent", {"type": "keyDown", "text": ch, "unmodifiedText": ch})
            self.call("Input.dispatchKeyEvent", {"type": "keyUp"})
            time.sleep(random.uniform(0.04, 0.12))
        if submit:
            check(self.field_info(element), True)
            self.require_focus(element)
            enter = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}
            self.call("Input.dispatchKeyEvent", {"type": "keyDown", "text": "\r", **enter})
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", **enter})

    def screenshot(self):
        data = self.call("Page.captureScreenshot", {"format": "png"}).get("data") or ""
        if len(data) > MAX_SCREENSHOT * 4 // 3:
            raise Refused("The screenshot is too large.", 413, "too_large")
        return data


# --- the daemon's rules and state ------------------------------------------------------------

class Daemon:
    """Sessions, caps and the actions behind the HTTP API. clock: monotonic seconds (tests move it);
    sleep: the pacing wait (tests skip it)."""

    def __init__(self, cfg, chrome, log=None, clock=time.monotonic, sleep=time.sleep):
        self.token = cfg["token"]
        self.peers = {str(home_proxy.ipaddress.ip_address(p)) for p in cfg["peers"]}
        self.chrome = chrome
        self.log = log or (lambda line: None)
        self.clock, self.sleep = clock, sleep
        self.lock = threading.Lock()  # one action at a time: one tab
        self.session = None  # {"id", "until", "last"}
        self.calls = collections.deque()
        self.opens = collections.deque()  # (time, site)
        self.last_action = 0.0
        self.type_history = collections.defaultdict(list)

    # --- checks --------------------------------------------------------------------------------

    def authorized(self, headers):
        scheme, _, token = (headers.get("authorization") or "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode(), self.token.encode())

    def _trim(self, now):
        for q in (self.calls, self.opens):
            while q and now - (q[0][0] if isinstance(q[0], tuple) else q[0]) >= 3600:
                q.popleft()

    def open_session(self, now=None):
        now = self.clock() if now is None else now
        with self.lock:
            s = self.session
            if s and now < s["until"] and now - s["last"] < TAKEOVER_SEC:
                raise Refused("The agent browser is busy with another conversation; try again in a few minutes.",
                              409, "busy")
            self._trim(now)
            sid = secrets.token_hex(8)
            self.session = {"id": sid, "until": now + WINDOW_SEC, "last": now}
            self.type_history.clear()
        if self.chrome.home_guard is not None:
            try:
                self.chrome.home_guard.refresh_home_ipv4()
            except OSError as e:
                self.log(f"home IPv4 unknown ({e}): IPv4 destinations refused this session")
        self.log(f"SESSION {sid} open for {WINDOW_SEC}s")
        return {"session": sid, "window": WINDOW_SEC, "calls_left": MAX_CALLS_PER_HOUR - len(self.calls),
                "opens_left": MAX_OPENS_PER_HOUR - len(self.opens)}

    def check_session(self, sid, now):
        s = self.session
        if not s or not isinstance(sid, str) or not hmac.compare_digest(sid.encode(), s["id"].encode()):
            raise Refused("No open agent-browser session for this call (open one with POST /session).", 401, "session")
        if now >= s["until"]:
            self.session = None
            raise Refused("The agent-browser session expired; open a new one.", 401, "session")
        self._trim(now)
        if len(self.calls) >= MAX_CALLS_PER_HOUR:
            raise Refused(f"Hourly cap of {MAX_CALLS_PER_HOUR} agent-browser calls reached.", 429, "cap")
        self.calls.append(now)
        s["last"] = now
        s["until"] = max(s["until"], now + WINDOW_SEC // 2)

    def take_open(self, url, now):
        site = site_of(url)
        if len(self.opens) >= MAX_OPENS_PER_HOUR:
            raise Refused(f"Hourly cap of {MAX_OPENS_PER_HOUR} page opens reached.", 429, "cap")
        if sum(1 for _, s in self.opens if s == site) >= MAX_OPENS_PER_SITE:
            raise Refused(f"Hourly cap of {MAX_OPENS_PER_SITE} page opens on {site} reached (human pace).", 429, "cap")
        self.opens.append((now, site))

    def pace(self):
        wait = self.last_action + MIN_GAP_SEC + random.uniform(0, 0.8) - self.clock()
        if wait > 0:
            self.sleep(wait)
        self.last_action = self.clock()

    # --- one API call --------------------------------------------------------------------------

    def handle(self, path, sid, body):
        """One validated API call: (HTTP status, JSON-able dict)."""
        if path == "/session":
            return 200, self.open_session()
        actions = {"/open": self.do_open, "/read": self.do_read, "/links": self.do_links, "/click": self.do_click,
                   "/type": self.do_type, "/screenshot": self.do_screenshot, "/close": self.do_close}
        if path not in actions:
            raise Refused("Unknown call.", 404, "unknown")
        if not isinstance(body, dict):
            raise Refused("The body must be a JSON object.", 400, "bad_request")
        with self.lock:
            now = self.clock()
            self.check_session(sid, now)
            if path == "/close":
                return 200, self.do_close(body)
            if path != "/open" and not self.chrome.running():
                raise Refused("No page is open in the agent browser (laptop_open first).", 409, "no_page")
            self.pace()
            try:
                return 200, actions[path](body)
            except Refused as e:
                self.log(f"REFUSE {path}: {e.code}")
                raise

    def do_open(self, body):
        url = check_url(body.get("url"))
        self.take_open(url, self.clock())
        self.chrome.start()
        self.type_history.clear()
        status = self.chrome.navigate(url)
        snap = self.chrome.snapshot(status)
        self._check_landed(snap)
        self.log(f"OPEN {site_of(url)} -> {'blocked' if snap['blocked'] else 'ok'} (HTTP {status})")
        return snap

    def _check_landed(self, snap):
        """After any navigation: a redirect to a refused place (sign-in, a private name) leaves a blank tab."""
        try:
            if snap["url"].startswith(("http://", "https://")):
                check_url(snap["url"])
        except Refused as e:
            self.chrome.navigate("about:blank")
            raise Refused(f"The page went somewhere refused: {e}", e.status, "redirect") from None

    def do_read(self, body):
        return self.chrome.snapshot()

    def do_links(self, body):
        n = body.get("max")
        n = n if type(n) is int and 1 <= n <= web_rules.MAX_LINKS else 150
        links = self.chrome.evaluate(f"({web_rules.LINKS_JS})({n})") or []
        return {"url": self.chrome.snapshot()["url"], "links": [x for x in links if isinstance(x, list) and len(x) == 3]}

    def _selector(self, target):
        target = str(target or "").strip()
        if target.isdigit() and 0 < int(target) <= web_rules.MAX_LINKS:
            return f'[data-ra-link="{int(target)}"]'
        if not target or len(target) > MAX_SELECTOR or any(not c.isprintable() for c in target):
            raise Refused(f"Give a link number or a CSS selector (at most {MAX_SELECTOR} characters).", 400, "selector")
        return target

    def do_click(self, body):
        def check(info):
            if why := click_refusal(info):
                raise Refused(f"Refused: {why}.")
            href = info.get("href") or ""
            if href.startswith(("http://", "https://")):
                check_url(href)

        since = self.chrome.cdp.mark()
        with self.chrome.element(self._selector(body.get("target"))) as element:
            self.chrome.click_at(element, check)
        status = self.chrome.wait_load(since, timeout=8)
        snap = self.chrome.snapshot(status)
        self._check_landed(snap)
        self.log(f"CLICK on {site_of(snap['url'])}")
        return snap

    def do_type(self, body):
        text = body.get("text")
        if not isinstance(text, str) or not text or len(text) > MAX_TYPE or any(not c.isprintable() for c in text):
            raise Refused(f"Type 1-{MAX_TYPE} printable characters (no newlines).", 400, "text")
        submit = body.get("submit") is True
        def check(info, enter):
            if why := field_refusal(info, text):
                raise Refused(f"Refused: {why}.")
            if enter and info.get("has_form") and not info.get("form_search"):
                raise Refused("Enter can only submit a search form.", 403, "form_submit")

        with self.chrome.element(self._selector(body.get("selector"))) as element:
            info = self.chrome.field_info(element)
            check(info, submit)
            history = self.type_history[str(info.get("field") or "")]
            if web_rules.split_card(history, text):
                raise Refused("Refused: the text, with what was typed there before, looks like a payment card number.")
            # Remember the attempt even if it loses focus after some characters were sent.
            history.append(text)
            del history[:-web_rules.TYPE_HISTORY]
            since = self.chrome.cdp.mark()
            self.chrome.type_text(element, text, submit, check)
        status = self.chrome.wait_load(since, timeout=8) if submit else None
        snap = self.chrome.snapshot(status)
        self._check_landed(snap)
        self.log(f"TYPE {len(text)} chars on {site_of(snap['url'])}{' + Enter' if submit else ''}")
        return snap

    def do_screenshot(self, body):
        return {"png": self.chrome.screenshot()}

    def do_close(self, body):
        self.session = None
        self.type_history.clear()
        if self.chrome.running():
            try:
                self.chrome.navigate("about:blank")
            except (Refused, OSError):
                pass
        self.log("SESSION closed")
        return {"closed": True}

    def idle_tick(self, now=None):
        """Quit Chrome after IDLE_STOP_SEC without calls (the launchd agent keeps running)."""
        now = self.clock() if now is None else now
        with self.lock:
            last = max([self.last_action] + ([self.session["last"]] if self.session else []))
            if self.chrome.proc is not None and now - last >= IDLE_STOP_SEC:
                self.session = None
                self.chrome.stop()
                self.log("chrome stopped (idle)")


# --- HTTP ------------------------------------------------------------------------------------

def make_handler(daemon):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "agent-browser"
        sys_version = ""

        def log_message(self, fmt, *args):  # noqa: D401 (our own log, one line per decision)
            pass

        def answer(self, status, data):
            raw = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
            self.close_connection = True

        def do_GET(self):  # noqa: N802
            self.answer(405, {"error": "POST only", "code": "method"})

        def do_POST(self):  # noqa: N802
            peer = str(self.client_address[0]).split("%", 1)[0]
            if peer not in daemon.peers:
                daemon.log(f"REFUSE peer {peer}: not the agent host")
                self.close_connection = True
                return
            headers = {k.lower(): v for k, v in self.headers.items()}
            if not daemon.authorized(headers):
                daemon.log("REFUSE bad token")
                return self.answer(401, {"error": "bad token", "code": "token"})
            try:
                n = int(headers.get("content-length") or 0)
            except ValueError:
                n = -1
            if not 0 <= n <= MAX_BODY:
                return self.answer(413, {"error": "request too large", "code": "too_large"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                status, data = daemon.handle(self.path, headers.get("x-session"), body)
            except ValueError:
                status, data = 400, {"error": "The body must be JSON.", "code": "bad_request"}
            except Refused as e:
                status, data = e.status, {"error": str(e), "code": e.code}
            except OSError as e:
                daemon.log(f"error on {self.path}: {e}")
                status, data = 502, {"error": f"The agent browser failed: {sandbox_net.printable(str(e), 200)}",
                                     "code": "chrome"}
            self.answer(status, data)

    return Handler


def serve(cfg, log):
    guard = home_proxy.HomeProxy({"token": cfg["token"], "peers": cfg["peers"]}, log)  # only its home checks
    chrome = Chrome(cfg.get("chrome") or CHROME, PROFILE, log, guard)
    daemon = Daemon(cfg, chrome, log)

    class Server(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in cfg["listen"] else socket.AF_INET
        daemon_threads = True

    try:
        server = Server((cfg["listen"], cfg["port"]), make_handler(daemon))
    except OSError as e:
        log(f"can't listen on {cfg['listen']}:{cfg['port']} ({e}); is Tailscale connected?")
        return 1

    def idle():
        while True:
            time.sleep(30)
            daemon.idle_tick()
    threading.Thread(target=idle, daemon=True).start()
    log(f"listening on {cfg['listen']}:{cfg['port']} for {', '.join(sorted(daemon.peers))}; profile {PROFILE}")
    try:
        server.serve_forever()
    finally:
        chrome.stop()
    return 0


# --- config ----------------------------------------------------------------------------------

def load_config(p=CONFIG):
    with open(p, encoding="utf-8") as f:
        cfg = json.load(f)
    if not home_proxy.tailnet_ip(cfg.get("listen")):
        raise ValueError("listen must be this Mac's Tailscale address")
    peers = cfg.get("peers")
    if not isinstance(peers, list) or not peers or not all(home_proxy.tailnet_ip(p) for p in peers):
        raise ValueError("peers must be the host's Tailscale address(es)")
    if type(cfg.get("port")) is not int or not 1024 <= cfg["port"] <= 65535:
        raise ValueError("port must be 1024-65535")
    if not isinstance(cfg.get("token"), str) or len(cfg["token"]) < 32:
        raise ValueError("no token: run make home-line-setup")
    if "chrome" in cfg and not (isinstance(cfg["chrome"], str) and cfg["chrome"].startswith("/")):
        raise ValueError("chrome must be an absolute path")
    return cfg


def configure(p, listen, port, peer, token):
    if not home_proxy.tailnet_ip(listen) or not home_proxy.tailnet_ip(peer):
        raise SystemExit("error: --listen and --peer must be Tailscale addresses (100.64.0.0/10 or fd7a:115c:a1e0::/48)")
    old = {}
    try:
        with open(p, encoding="utf-8") as f:
            old = json.load(f)
    except (OSError, ValueError):
        pass
    token = token or old.get("token")
    if not token:
        raise SystemExit("error: no token: run make home-line-setup")
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    data = {"listen": listen, "port": port, "peers": [peer], "token": token}
    if isinstance(old.get("chrome"), str) and old["chrome"].startswith("/"):
        data["chrome"] = old["chrome"]
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, p)
    print(f"agent browser config written: listen {listen}:{port}, host {peer} ({p})")


def show(p):
    try:
        cfg = load_config(p)
    except (OSError, ValueError) as e:
        print(f"config: not usable ({e})")
        return 1
    chrome = cfg.get("chrome") or CHROME
    print(f"listen: {cfg['listen']}:{cfg['port']}")
    print(f"host: {', '.join(cfg['peers'])}")
    print(f"chrome: {chrome} ({'found' if os.path.exists(chrome) else 'missing'})")
    print(f"profile: {PROFILE} ({'signed in to Google: refused' if signed_in() else 'signed out'})")
    print(f"caps: session window {WINDOW_SEC} s, {MAX_CALLS_PER_HOUR} calls/hour, {MAX_OPENS_PER_HOUR} opens/hour "
          f"({MAX_OPENS_PER_SITE} per site), {MIN_GAP_SEC} s between actions")
    try:
        with open(LOG, encoding="utf-8") as f:
            tail = f.readlines()[-15:]
        print(f"log ({LOG}), last lines:")
        print("".join(tail).rstrip())
    except OSError:
        print(f"log: none yet ({LOG})")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="The owner's agent Chrome for host agents (DOM level).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--config", default=CONFIG)
    c = sub.add_parser("configure")
    c.add_argument("--config", default=CONFIG)
    c.add_argument("--listen", required=True)
    c.add_argument("--port", type=int, default=8788)
    c.add_argument("--peer", required=True)
    c.add_argument("--token-stdin", action="store_true")
    w = sub.add_parser("show")
    w.add_argument("--config", default=CONFIG)
    a = ap.parse_args(argv)
    if a.cmd == "configure":
        token = sys.stdin.readline().strip() if a.token_stdin else None
        configure(a.config, a.listen, a.port, a.peer, token)
        return 0
    if a.cmd == "show":
        return show(a.config)
    log = home_proxy.FileLog(LOG)
    try:
        cfg = load_config(a.config)
    except (OSError, ValueError) as e:
        log(f"config {a.config}: {e}")
        return 1
    return serve(cfg, log)


if __name__ == "__main__":
    sys.exit(main())
