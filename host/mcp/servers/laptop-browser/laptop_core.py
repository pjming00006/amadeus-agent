"""The laptop-browser MCP server's logic (docs/architecture/laptop-browser.md): host agents read pages through a
separate agent Chrome on the owner's Mac (laptop/agent-browser), for sites that block the host's headless browser.

server.py wires these into MCP tools; this module has the rules, the client for the Mac's daemon and the outbox,
so the offline tests (tests/test_laptop_browser.py) run it against a fake daemon.

- Set up: ra-homeline --install gives this unit its config as a systemd credential (CREDENTIAL: the Mac's
  Tailscale address, the daemon's port and token, from `make home-line-setup`) and a drop-in that lets exactly
  that address through the template's tailnet deny. No credential: every tool says so (NOT_SET_UP).
- The owner's switch (/laptop on|off in Telegram; docs/setup/laptop-browser.md): SWITCH_FILE, root-written by
  ra-homeline, read before every call. Missing, unreadable, not root's or writable by others: off. Off: every
  tool answers SWITCHED_OFF at once and nothing is sent to the Mac (a session still open is dropped here without
  a /close; the daemon lets it go after its own idle time).
- Fail fast: a TCP connect within HEALTH_TIMEOUT before a session; the Mac asleep, Tailscale or the daemon
  stopped -> OFFLINE, once, no retries (the agent tells the owner instead of looping).
- One daemon session per MCP session (one agent CLI process: a chat turn, a dev job, a Remote Control session):
  POST /session, then the session id on every call; the daemon serves one at a time ("busy" for the others) and
  enforces its own caps and pacing. Closed by laptop_close or after IDLE_CLOSE_SEC without calls.
- The same checks as the host's browser before anything leaves this host (host/lib/web_rules.py, copied into the
  build): public http(s) URLs only, no card numbers typed. The element checks (login, password, card and
  personal-data fields; buy, checkout, sign-in controls; phase 1: anything that sends, submits, deletes or books)
  run on the Mac, where the page is (agent_browser.py); this side passes their refusal on.
- Results: page text and links between random boundary markers, labeled untrusted (web_rules.render). A bot check
  or CAPTCHA comes back as BLOCKED: never retried, never solved; the owner decides.
- The outbox (OUTBOX_NAME in the unit's state dir) is how this unprivileged server reaches root: one small JSON
  file per tool call (tool, site host, result) and per session start/end (counts, site hosts). A systemd path unit
  runs `ra-homeline --spool-laptop`, which writes them as trace events and the sessions as activity-log lines.
  Never URLs, page text, typed text or selectors.

Stdlib and the shared host/lib page rules and site ladder.
"""

import asyncio
import base64
import http.client
import ipaddress
import json
import os
import pathlib
import secrets
import socket
import stat
import sys
import threading
import time
import urllib.parse

import site_ladder
from browser_trace import current_trace_id, publish_event
import web_rules  # host/lib/web_rules.py, copied next to this file by the install

CREDENTIAL = "laptop-browser"  # LoadCredential name (ra-homeline --install writes the drop-in)
OUTBOX_NAME = "laptop-outbox"
SWITCH_FILE = "/var/lib/ra-homeline/laptop-switch.json"  # ra-homeline's LAPTOP_SWITCH (root 0644)
HEALTH_TIMEOUT = 1.5
CONTROL_TIMEOUT = 10
CALL_TIMEOUT = 90  # an open: the daemon's pacing + a 30 s load + settling
IDLE_CLOSE_SEC = 300
IDLE_POLL_SEC = 30
MAX_TYPE = 200
MAX_TARGET = 300
MAX_SCREENSHOTS = 20
MAX_ANSWER = 12 * 1024 * 1024
MAX_FILE = 64 * 1024
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
INPUT_REFUSALS = ("target_check", "hit_target", "focus_target", "form_submit")

SWITCHED_OFF = ("Laptop browser is switched off by the owner (/laptop on in Telegram). Nothing was opened. "
                "Tell the owner the page needs it and stop; they can switch it on with /laptop on.")
NOT_SET_UP = ("The laptop browser isn't set up on this host (docs/setup/laptop-browser.md). Use another source, "
              "or tell the owner the page needs it.")
OFFLINE = ("Laptop browser offline: the owner's Mac didn't answer (asleep, off, or Tailscale or the agent browser "
           "isn't running). Not retried. Tell the owner, or use another source; don't try again in a loop.")
BUSY = ("The laptop browser is busy with another conversation. Try again in a few minutes, or use another source.")
NOTHING_OPEN = "No laptop-browser page was open in this conversation."
UNTRUSTED_NOTE = web_rules.UNTRUSTED


def log(msg):
    print(f"[laptop-browser] {web_rules.sandbox_net.printable(msg, 500)}", file=sys.stderr, flush=True)


def host_of(url):
    return web_rules.site_host(urllib.parse.urlsplit(url or "").hostname or "")[:253]


def load_config(p):
    """The credential written by ra-homeline --install: {"address", "port", "token"}; ValueError if bad."""
    with open(p, encoding="utf-8") as f:
        cfg = json.loads(f.read(MAX_FILE))
    addr = ipaddress.ip_address(str(cfg.get("address")))
    if not any(addr in net for net in TAILNET):
        raise ValueError("address isn't a Tailscale address")
    port = cfg.get("port")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("bad port")
    token = cfg.get("token")
    if not isinstance(token, str) or len(token) < 32 or not token.isalnum():
        raise ValueError("bad token")
    return {"address": str(addr), "port": port, "token": token}


def config_from_environment(environ=None):
    """The credential's config, or None (not set up / unusable)."""
    environ = os.environ if environ is None else environ
    creds = environ.get("CREDENTIALS_DIRECTORY")
    if not creds or not os.path.exists(os.path.join(creds, CREDENTIAL)):
        return None
    try:
        return load_config(os.path.join(creds, CREDENTIAL))
    except (OSError, ValueError, TypeError) as e:
        log(f"config unusable: {e}")
        return None


def switch_on(p=SWITCH_FILE, owner=0):
    """The owner's switch: True only if p is a regular file owned by `owner`, not writable by group or others,
    holding {"on": true}."""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022 or st.st_size > MAX_FILE:
            return False
        data = json.loads(os.read(fd, MAX_FILE).decode("utf-8"))
    except (OSError, ValueError):
        return False
    finally:
        os.close(fd)
    return isinstance(data, dict) and data.get("on") is True


class Offline(Exception):
    """The Mac's daemon can't be reached."""


class DaemonClient:
    """JSON over HTTP to the Mac's daemon, with the token. connect: socket.create_connection (tests: a fake)."""

    def __init__(self, cfg, connect=socket.create_connection, http_connection=http.client.HTTPConnection):
        self.cfg, self.connect, self.http_connection = cfg, connect, http_connection

    def reachable(self):
        try:
            self.connect((self.cfg["address"], self.cfg["port"]), timeout=HEALTH_TIMEOUT).close()
        except OSError:
            return False
        return True

    def post(self, path, body=None, session=None, timeout=CALL_TIMEOUT):
        """(HTTP status, answer dict). Offline when the connection fails."""
        raw = json.dumps(body or {}).encode()
        headers = {"Authorization": f"Bearer {self.cfg['token']}", "Content-Type": "application/json"}
        if session:
            headers["X-Session"] = session
        conn = self.http_connection(self.cfg["address"], self.cfg["port"], timeout=timeout)
        try:
            conn.request("POST", path, raw, headers)
            r = conn.getresponse()
            data = r.read(MAX_ANSWER + 1)
            status = r.status
        except (OSError, http.client.HTTPException) as e:
            raise Offline(str(e)) from None
        finally:
            conn.close()
        if len(data) > MAX_ANSWER:
            return 502, {"error": "the answer was too large", "code": "too_large"}
        try:
            answer = json.loads(data or b"{}")
        except ValueError:
            return 502, {"error": "the answer wasn't JSON", "code": "bad_answer"}
        return status, answer if isinstance(answer, dict) else {"error": "bad answer", "code": "bad_answer"}


class Session:
    """One MCP session's use of the laptop browser."""

    def __init__(self, key, now):
        self.key, self.started, self.last = key, now, now
        self.sid = None  # the daemon's session id
        self.event = secrets.token_hex(6)  # the id its start/end events share
        self.connected_once = False
        self.closed = False
        self.opens = self.calls = self.blocked = self.refused = 0
        self.call_reason = None
        self.sites = []
        self.snap = None
        self.shots = []
        self.lock = threading.Lock()


class LaptopBrowser:
    """The server's state: config (None = not set up), state_dir (the outbox), outbox (screenshots, readable by
    the agent user). client: DaemonClient (tests: a fake). clock: epoch seconds. switch: the owner's switch
    (tests: a function)."""

    def __init__(self, cfg, state_dir, outbox, client=None, clock=time.time, switch=switch_on):
        self.cfg = cfg
        self.switch = switch
        self.client = client or (DaemonClient(cfg) if cfg else None)
        self.state_dir = pathlib.Path(state_dir) if state_dir else None
        self.outbox = pathlib.Path(outbox) if outbox else None
        self.clock = clock
        self.sessions = {}
        self.lock = threading.Lock()
        self.snap_ids = 0
        self.last_auth_refusal = float("-inf")

    # --- the outbox (metadata only) ------------------------------------------------------------

    def spool(self, kind, **fields):
        if self.state_dir is None:
            return
        try:
            eid = fields.pop("id", None) or secrets.token_hex(6)
            publish_event(self.state_dir, OUTBOX_NAME, f"{kind}-{secrets.token_hex(6)}.json",
                          {"v": 1, "kind": kind, "id": eid, "ts": int(self.clock()), **fields})
        except OSError as e:
            log(f"outbox write failed: {e}")

    def record(self, tool, domain, outcome, reason=None, session_id=None):
        fields = {"reason": reason} if reason else {}
        self.spool("call", tool=tool, domain=domain or None, outcome=outcome, trace_id=current_trace_id(),
                   session_id=session_id, **fields)

    def auth_refused(self):
        # An unauthenticated caller must not be able to flood the spool.
        with self.lock:
            now = self.clock()
            if now - self.last_auth_refusal < 60:
                return
            self.last_auth_refusal = now
        self.record("mcp_auth", None, "refused", "mcp_auth")

    def end_session(self, s, why):
        self.spool("session", id=s.event, phase="end", why=why, opens=s.opens, calls=s.calls, blocked=s.blocked,
                   refused=s.refused, seconds=int(self.clock() - s.started), sites=s.sites[:10])

    # --- sessions ------------------------------------------------------------------------------

    def session(self, key):
        with self.lock:
            s = self.sessions.get(key)
            if s is None:
                s = self.sessions[key] = Session(key, self.clock())
            return s

    def ensure_daemon_session(self, s):
        """Open the daemon's session for s when it has none. Offline / Busy-ish refusals as messages."""
        if s.sid:
            return None
        if not self.client.reachable():
            return "offline", OFFLINE
        try:
            status, answer = self.client.post("/session", timeout=CONTROL_TIMEOUT)
        except Offline:
            return "offline", OFFLINE
        if status == 409:
            return "busy", BUSY
        if status != 200 or not isinstance(answer.get("session"), str):
            return "error", f"The laptop browser refused a session: {self.daemon_error(answer)}"
        s.sid = answer["session"]
        if not s.connected_once:
            s.connected_once = True
            self.spool("session", id=s.event, phase="start", trace_id=current_trace_id())
        return None

    @staticmethod
    def daemon_error(answer):
        return web_rules.clean_line(answer.get("error") or "no reason given", 300)

    def daemon_call(self, s, path, body):
        """(outcome, answer or message). Reopens an expired daemon session once."""
        for attempt in (1, 2):
            problem = self.ensure_daemon_session(s)
            if problem:
                return problem
            try:
                status, answer = self.client.post(path, body, session=s.sid)
            except Offline:
                s.sid = None
                return "offline", OFFLINE
            if status == 401 and answer.get("code") == "session" and attempt == 1:
                s.sid = None
                continue
            if status == 200:
                return "ok", answer
            if status == 409 and answer.get("code") == "busy":
                return "busy", BUSY
            if status in (400, 403, 404, 409, 413, 429):
                if answer.get("code") in INPUT_REFUSALS:
                    s.call_reason = answer["code"]
                return "refused", self.daemon_error(answer)
            return "error", f"The laptop browser failed: {self.daemon_error(answer)}"
        return "error", "The laptop browser kept dropping the session."

    # --- tools (blocking: server.py runs them in threads) --------------------------------------

    def run(self, key, tool, fn, *args):
        """One tool call: set-up check, the owner's switch, the per-session lock, the call event."""
        if self.client is None:
            self.record(tool, None, "not_setup")
            return NOT_SET_UP
        while True:
            if not self.switch():
                self.drop_sessions()
                self.record(tool, None, "switched_off")
                return SWITCHED_OFF
            s = self.session(key)
            with s.lock:
                if s.closed:  # this call was waiting while close ended the logical session
                    continue
                s.last = self.clock()
                s.calls += 1
                s.call_reason = None
                try:
                    outcome, text, domain = fn(s, *args)
                except web_rules.Refused as e:
                    outcome, text, domain = "refused", str(e), None
                if outcome == "refused":
                    s.refused += 1
                self.record(tool, domain, outcome, s.call_reason, session_id=s.event)
                return text

    def render_page(self, s, answer, max_chars):
        self.snap_ids += 1
        snap = web_rules.Snapshot(self.snap_ids, str(answer.get("url") or ""), str(answer.get("title") or ""),
                                  answer.get("status") if type(answer.get("status")) is int else None,
                                  str(answer.get("text") or ""))
        s.snap = snap
        site = host_of(snap.url)
        if site and site not in s.sites:
            s.sites.append(site)
        note = "Opened in the owner's laptop agent Chrome (the last automatic level of the web ladder)."
        return web_rules.render(snap, 0, max_chars, note, read_tool="laptop_read")

    def blocked(self, s, url, reason):
        s.blocked += 1
        host = host_of(url)
        return (f"{web_rules.BLOCKED_PREFIX} {host} showed a {reason} in the owner's laptop agent Chrome too. "
                "This was the last automatic level: don't retry it, don't work around it, and never solve a CAPTCHA. "
                "Tell the owner: they can open the page themselves in the agent Chrome on their Mac, or you use "
                "another source.")

    def answer_page(self, s, outcome, answer, url, max_chars):
        if outcome != "ok":
            return outcome, (f"Refused: {answer}" if outcome == "refused" and not answer.startswith("Refused")
                             else answer), host_of(url)
        page_url = str(answer.get("url") or url)
        if answer.get("blocked"):
            return "blocked", self.blocked(s, page_url, web_rules.clean_line(answer["blocked"], 120)), host_of(page_url)
        return "ok", self.render_page(s, answer, max_chars), host_of(page_url)

    def open(self, key, url, max_chars=web_rules.CHUNK):
        def go(s, url):
            url = web_rules.check_url(url)
            outcome, answer = self.daemon_call(s, "/open", {"url": url})
            if outcome == "ok":
                s.opens += 1
            outcome, text, domain = self.answer_page(s, outcome, answer, url, max_chars)
            if outcome in site_ladder.LAPTOP_RESULTS and self.state_dir is not None:
                landed = answer.get("url")
                http_status = answer.get("status")
                if (isinstance(landed, str) and landed.startswith(("http://", "https://"))
                        and (outcome == "blocked" or type(http_status) is int and 200 <= http_status < 400)):
                    try:
                        with self.lock:
                            site_ladder.record_laptop(url, outcome, self.state_dir, now=self.clock())
                    except (OSError, ValueError):
                        log("Site ladder write failed.")
                        s.call_reason = "ladder_write_failed"
            return outcome, text, domain
        return self.run(key, "laptop_open", go, url)

    def read(self, key, cursor="", max_chars=web_rules.CHUNK):
        def go(s, cursor):
            if cursor:
                sid, offset = web_rules.parse_cursor(cursor, "laptop_read")
                if s.snap is None or sid != s.snap.id:
                    return "refused", "That cursor is from an older page; call laptop_read() without one.", None
                return "ok", web_rules.render(s.snap, offset, max_chars, read_tool="laptop_read"), host_of(s.snap.url)
            if s.snap is None:
                return "refused", NOTHING_OPEN, None
            outcome, answer = self.daemon_call(s, "/read", {})
            return self.answer_page(s, outcome, answer, s.snap.url, max_chars)
        return self.run(key, "laptop_read", go, cursor)

    def links(self, key, max_links=150):
        def go(s, max_links):
            if s.snap is None:
                return "refused", NOTHING_OPEN, None
            try:
                n = max(1, min(web_rules.MAX_LINKS, int(max_links or 150)))
            except (TypeError, ValueError):
                n = 150
            outcome, answer = self.daemon_call(s, "/links", {"max": n})
            if outcome != "ok":
                return outcome, answer, host_of(s.snap.url)
            links = [x for x in answer.get("links") or [] if isinstance(x, list) and len(x) == 3]
            return "ok", web_rules.render_links(str(answer.get("url") or s.snap.url), links, s.snap.boundary,
                                                click_tool="laptop_click"), host_of(s.snap.url)
        return self.run(key, "laptop_links", go, max_links)

    def click(self, key, target, max_chars=web_rules.CHUNK):
        def go(s, target):
            if s.snap is None:
                return "refused", NOTHING_OPEN, None
            target = str(target or "").strip()
            if not target or len(target) > MAX_TARGET:
                return "refused", f"Give a link number or a CSS selector (at most {MAX_TARGET} characters).", None
            outcome, answer = self.daemon_call(s, "/click", {"target": target})
            return self.answer_page(s, outcome, answer, s.snap.url, max_chars)
        return self.run(key, "laptop_click", go, target)

    def type(self, key, selector, text, submit=False, max_chars=web_rules.CHUNK):
        def go(s, selector, text, submit):
            if s.snap is None:
                return "refused", NOTHING_OPEN, None
            text = str(text or "")
            if not text or len(text) > MAX_TYPE or any(not c.isprintable() for c in text):
                return "refused", f"Type 1-{MAX_TYPE} printable characters (no newlines).", None
            if web_rules.luhn_card(text):
                return "refused", "Refused: the text looks like a payment card number.", None
            selector = str(selector or "").strip()
            if not selector or len(selector) > MAX_TARGET:
                return "refused", f"Give the field's CSS selector (at most {MAX_TARGET} characters).", None
            outcome, answer = self.daemon_call(s, "/type", {"selector": selector, "text": text,
                                                            "submit": bool(submit)})
            return self.answer_page(s, outcome, answer, s.snap.url, max_chars)
        return self.run(key, "laptop_type", go, selector, text, submit)

    def screenshot(self, key):
        def go(s):
            if s.snap is None:
                return "refused", NOTHING_OPEN, None
            if self.outbox is None:
                return "error", "Screenshots aren't available (no outbox).", None
            outcome, answer = self.daemon_call(s, "/screenshot", {})
            if outcome != "ok":
                return outcome, answer, host_of(s.snap.url)
            try:
                png = base64.b64decode(str(answer.get("png") or ""), validate=True)
            except ValueError:
                png = b""
            if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                return "error", "The laptop browser sent no PNG.", host_of(s.snap.url)
            self.outbox.mkdir(parents=True, exist_ok=True)
            p = self.outbox / f"laptop-{secrets.token_hex(6)}.png"
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "wb") as f:
                f.write(png)
            os.chmod(p, 0o644)
            s.shots.append(p)
            while len(s.shots) > MAX_SCREENSHOTS:
                try:
                    s.shots.pop(0).unlink()
                except OSError:
                    pass
            return "ok", (f"Screenshot of the laptop agent tab saved: {p} ({len(png)} bytes; the tab only, never the "
                          "owner's screen). It shows untrusted third-party content."), host_of(s.snap.url)
        return self.run(key, "laptop_screenshot", go)

    def drop_sessions(self):
        """Switched off: forget every open session without contacting the Mac (their end events still go out)."""
        with self.lock:
            keys = list(self.sessions)
        for k in keys:
            self.close(k, "switched_off")

    def close(self, key, why="closed"):
        if why == "closed" and self.client is not None and not self.switch():
            self.drop_sessions()
            self.record("laptop_close", None, "switched_off")
            return SWITCHED_OFF
        with self.lock:
            s = self.sessions.pop(key, None)
        if s is None:
            if why == "closed":
                self.record("laptop_close", None, "ok")
            return NOTHING_OPEN
        with s.lock:
            s.closed = True
            if s.sid and self.client is not None and why != "switched_off" and self.switch():
                try:
                    self.client.post("/close", {}, session=s.sid, timeout=CONTROL_TIMEOUT)
                except Offline:
                    pass
            if s.connected_once:
                self.end_session(s, why)
            for p in s.shots:
                try:
                    p.unlink()
                except OSError:
                    pass
        if why == "closed":
            self.record("laptop_close", s.sites[-1] if s.sites else None, "ok", session_id=s.event)
        return "Closed this conversation's laptop-browser session." if s.sid else NOTHING_OPEN

    def close_idle(self, now=None):
        now = self.clock() if now is None else now
        with self.lock:
            idle = [k for k, s in self.sessions.items() if now - s.last >= IDLE_CLOSE_SEC and not s.lock.locked()]
        for k in idle:
            self.close(k, "idle")
        return idle

    def watch_idle(self):
        """server.py's idle thread: ends sessions idle IDLE_CLOSE_SEC (their end event, the daemon's /close)."""
        while True:
            time.sleep(IDLE_POLL_SEC)
            try:
                self.close_idle()
            except Exception as e:  # noqa: BLE001 (the watcher must keep running)
                log(f"idle check failed: {e}")

    async def call(self, key, method, *args):
        return await asyncio.to_thread(getattr(self, method), key, *args)

