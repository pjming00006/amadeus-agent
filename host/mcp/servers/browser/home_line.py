"""The browser's home line (docs/MCP.md "Home line"): one retry of a blocked page through the owner's Mac.

Many sites block this host's AWS address. When browser_open gets a block page (detect_block), browser_core asks
decide() whether it may load that one page again through a small proxy on the owner's Mac (laptop/home-proxy,
reached over Tailscale), which gives it the owner's home IP. Direct is always tried first; this is never used
for clicks on a live page, typing, logins or buying.

decide() checks, in order:
1. Set up: ra-homeline --install gives this unit its config as a systemd credential (CREDENTIAL: the Mac's
   Tailscale address and port, the proxy token). No credential: the feature doesn't exist (HomeLine is None).
2. The owner's switch (/homeline on|off in Telegram): SWITCH_FILE, root-written by ra-homeline. Missing,
   unreadable or not root's: off. Off: the block is returned as is.
3. The Mac answers: a TCP connect within HEALTH_TIMEOUT. Otherwise "home line offline", nothing charged.
4. The budget, kept in this unit's state dir (STATE_DIR, survives restarts; the agent can't write it): at most
   PER_SESSION automatic opens per MCP session (one per agent CLI process: a chat turn or a Remote Control
   session; the browser's tab key) and PER_DAY per day in the credential's time zone across all sessions.
   The browser's tabs share one HomeLine. decide() reads, charges and saves the state under one lock,
   so concurrent sessions can't double-spend the day's budget or a grant. Charged before the load, so a failed
   load still counts.
5. An owner approval for exactly this URL (GRANTS_FILE, root-written by ra-homeline after the tap, single use,
   used ids kept here) is used first, so an approved open never counts against the automatic budget (the
   approving tap usually comes in a new turn, i.e. a new MCP session with budget left). Over budget and no
   approval: a new approval request through the outbox (one per URL per
   REQUEST_EVERY, at most REQUESTS_PER_DAY a day): "needs approval".

The outbox (OUTBOX_NAME in the state dir) is how this sandboxed, unprivileged server reaches root: every use and
every approval request is one small JSON file (and every full-browser retry, spool_event); a systemd path unit runs `ra-homeline --spool`, which records
uses in the owner's activity log and shows requests in Telegram with Approve / Discard.

The page load itself: browser_core starts a second sandbox_net.Proxy whose upstream is connector(): the
public-address check still runs on this host first, then each connection is a CONNECT through the Mac's proxy,
with the token. open_session() first opens the Mac's short window (its own caps: laptop/home-proxy).

Stdlib only.
"""

import datetime
import ipaddress
import json
import os
import pathlib
import secrets
import socket
import stat
import threading
import time
import urllib.parse
import zoneinfo

from browser_trace import current_trace_id, publish_event

CREDENTIAL = "home-line"  # LoadCredential name (ra-homeline --install writes the drop-in)
SWITCH_FILE = "/var/lib/ra-homeline/switch.json"
GRANTS_FILE = "/var/lib/ra-homeline/grants.json"
STATE_NAME = "home-line.json"
OUTBOX_NAME = "home-line-outbox"
REFUSAL_OUTBOX = "browser-refusal-outbox"
PER_SESSION = 2
PER_DAY = 5
REQUEST_EVERY = 3600  # seconds before the same URL may be asked about again
REQUESTS_PER_DAY = 10
HEALTH_TIMEOUT = 1.5
CONNECT_TIMEOUT = 5
CONTROL_TIMEOUT = 5
MAX_FILE = 64 * 1024
MAX_SESSIONS = 200
MAX_USED = 200
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


class Decision:
    """What decide() allows: kind is off | offline | needs_approval | go (how: auto | approved)."""

    def __init__(self, kind, how=None, note="", request=None, count=None):
        self.kind, self.how, self.note, self.request, self.count = kind, how, note, request, count

    def used_note(self):
        why = (f"automatic, {self.count} of {PER_DAY} today" if self.how == "auto"
               else f"approved by the owner (request {self.request})")
        return ("Home line used: this page was blocked on this host's AWS address, so it was opened once through "
                f"the owner's home internet connection ({why}). Tell the owner you used the home line.")


def host_of(url):
    return (urllib.parse.urlsplit(url).hostname or "")[:253]


def read_trusted(p, owner=0):
    """JSON from p if it's a regular file owned by `owner` that nobody else can write, else None."""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022 or st.st_size > MAX_FILE:
            return None
        return json.loads(os.read(fd, MAX_FILE).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


def load_config(p):
    """The credential written by ra-homeline --install: {"address", "port", "token", "tz"}; ValueError if bad."""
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
    tz = cfg.get("tz")
    if not isinstance(tz, str):
        raise ValueError("missing time zone")
    zoneinfo.ZoneInfo(tz)
    return {"address": str(addr), "port": port, "token": token, "tz": tz}


def write_atomic(p, data):
    p = pathlib.Path(p)
    tmp = p.with_name(f".{p.name}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, p)


def read_head(sock, limit=8192):
    """An HTTP response head (and whatever body came with it) from sock, or OSError."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise OSError("the home line closed the connection")
        data += chunk
        if len(data) > limit:
            raise OSError("the home line sent an oversized answer")
    head, _, rest = data.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].decode("latin-1")
    parts = status.split(" ", 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise OSError("the home line sent a malformed answer")
    return int(parts[1]), head.decode("latin-1"), rest


def spool_event(state_dir, kind, clock=time.time, **fields):
    """Publish a browser event for root. Policy refusals have their own periodic drain."""
    outbox = REFUSAL_OUTBOX if kind == "call" else OUTBOX_NAME
    eid = secrets.token_hex(6)
    publish_event(state_dir, outbox, f"{kind}-{eid}.json",
                  {"v": 1, "kind": kind, "id": eid, "ts": int(clock()), **fields})
    return eid


class HomeLine:
    """The policy and the Mac connection for one browser server. owner: uid that must own the switch and
    grants files (root; tests: themselves). clock: epoch seconds."""

    def __init__(self, config, state_dir, switch_file=SWITCH_FILE, grants_file=GRANTS_FILE, owner=0,
                 clock=time.time, connect=socket.create_connection):
        self.cfg = config
        self.state_dir = pathlib.Path(state_dir)
        self.switch_file, self.grants_file, self.owner = switch_file, grants_file, owner
        self.clock, self.connect = clock, connect
        self.tz = zoneinfo.ZoneInfo(config["tz"])
        self.lock = threading.Lock()

    @classmethod
    def from_environment(cls, state_dir, environ=None, log=lambda m: None):
        """The home line if this unit has its credential (set up by `make home-line-setup`), else None."""
        environ = os.environ if environ is None else environ
        creds = environ.get("CREDENTIALS_DIRECTORY")
        if not creds or not state_dir:
            return None
        p = os.path.join(creds, CREDENTIAL)
        if not os.path.exists(p):
            return None
        try:
            cfg = load_config(p)
        except (OSError, ValueError, TypeError, zoneinfo.ZoneInfoNotFoundError) as e:
            log(f"home line config unusable: {e}")
            return None
        return cls(cfg, state_dir)

    # --- inputs ------------------------------------------------------------------------------

    def switch_on(self):
        data = read_trusted(self.switch_file, self.owner)
        return isinstance(data, dict) and data.get("on") is True

    def reachable(self):
        try:
            s = self.connect((self.cfg["address"], self.cfg["port"]), timeout=HEALTH_TIMEOUT)
        except OSError:
            return False
        try:
            s.close()
        except OSError:
            pass
        return True

    def grant_for(self, url, used, now):
        data = read_trusted(self.grants_file, self.owner)
        for g in data if isinstance(data, list) else []:
            if (isinstance(g, dict) and g.get("url") == url and isinstance(g.get("id"), str)
                    and g["id"] not in used and isinstance(g.get("exp"), (int, float)) and g["exp"] > now):
                return g["id"]
        return None

    # --- state ---------------------------------------------------------------------------------

    def state_path(self):
        return self.state_dir / STATE_NAME

    def outbox(self):
        d = self.state_dir / OUTBOX_NAME
        d.mkdir(mode=0o700, exist_ok=True)
        return d

    def today(self, now):
        return datetime.datetime.fromtimestamp(now, self.tz).strftime("%Y-%m-%d")

    def load(self, now):
        try:
            st = json.loads(self.state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st = {}
        if not isinstance(st, dict):
            st = {}
        day = self.today(now)
        fresh = {"v": 1, "day": day, "day_count": 0, "requests_day": 0, "sessions": {}, "used_grants": [],
                 "requests": {}}
        for k, v in fresh.items():
            if not isinstance(st.get(k), type(v)):
                st[k] = v
        if st["day"] != day:
            st.update(day=day, day_count=0, requests_day=0)
        st["sessions"] = dict(sorted(((k, v) for k, v in st["sessions"].items()
                                      if isinstance(v, dict) and now - v.get("t", 0) < 2 * 86400),
                                     key=lambda kv: kv[1].get("t", 0))[-MAX_SESSIONS:])
        st["requests"] = {u: r for u, r in st["requests"].items()
                          if isinstance(r, dict) and now - r.get("t", 0) < REQUEST_EVERY}
        st["used_grants"] = [g for g in st["used_grants"] if isinstance(g, str)][-MAX_USED:]
        return st

    def save(self, st):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        write_atomic(self.state_path(), st)

    def spool(self, kind, **fields):
        """One event for root's ra-homeline --spool. Returns its id."""
        return spool_event(self.state_dir, kind, self.clock, **fields)

    # --- the decision ----------------------------------------------------------------------------

    def decide(self, url, client):
        """Whether this blocked URL may be opened via the home line now (blocking: run in a thread)."""
        if not self.switch_on():
            return Decision("off")
        if not self.reachable():
            return Decision("offline", note="Home line offline: the owner's Mac didn't answer, so the page "
                                            "wasn't retried there.")
        now = self.clock()
        client = str(client or "unknown")[:128]
        with self.lock:
            st = self.load(now)
            session = st["sessions"].get(client) or {"n": 0}
            grant = self.grant_for(url, st["used_grants"], now)
            if grant:  # the owner approved this URL: use that, not the automatic budget
                st["used_grants"].append(grant)
                st["requests"].pop(url, None)
                self.save(st)
                return Decision("go", "approved", request=grant)
            if session.get("n", 0) < PER_SESSION and st["day_count"] < PER_DAY:
                st["day_count"] += 1
                st["sessions"][client] = {"n": session.get("n", 0) + 1, "t": now}
                self.save(st)
                return Decision("go", "auto", count=st["day_count"])
            limit = (f"{PER_SESSION} per conversation" if session.get("n", 0) >= PER_SESSION
                     else f"{PER_DAY} per day")
            waiting = st["requests"].get(url)
            if waiting:
                return Decision("needs_approval", request=waiting["id"], note=(
                    f"Home line: needs approval. The automatic budget ({limit}) is used up; the owner was already "
                    "asked in Telegram to approve this URL. After they tap Approve, call browser_open again with "
                    "exactly this URL. Don't work around the block otherwise."))
            if st["requests_day"] >= REQUESTS_PER_DAY:
                return Decision("needs_approval", note=(
                    f"Home line: needs approval, but {REQUESTS_PER_DAY} requests were made today already. Tell "
                    "the owner the page is blocked; don't work around it."))
            rid = self.spool("request", url=url, host=host_of(url), trace_id=current_trace_id())
            st["requests"][url] = {"id": rid, "t": now}
            st["requests_day"] += 1
            self.save(st)
        return Decision("needs_approval", request=rid, note=(
            f"Home line: needs approval. The automatic budget ({limit}) is used up, so the owner is asked in "
            "Telegram to approve opening this URL via the home line (Approve / Discard, expires in 1 hour). "
            "Tell the owner it waits for their tap; after they approve, call browser_open again with exactly "
            "this URL. Don't work around the block otherwise."))

    def finish(self, url, decision, outcome):
        """Record one home-line use (opened | blocked | failed) for the activity log. Never raises."""
        try:
            self.spool("use", url=url, host=host_of(url), how=decision.how, request=decision.request,
                       outcome=outcome, day_count=decision.count, trace_id=current_trace_id())
        except OSError:
            pass

    # --- the Mac -------------------------------------------------------------------------------

    def open_session(self):
        """Open the Mac proxy's short window (POST /session with the token). OSError when it refuses."""
        s = self.connect((self.cfg["address"], self.cfg["port"]), timeout=CONTROL_TIMEOUT)
        try:
            s.settimeout(CONTROL_TIMEOUT)
            s.sendall(("POST /session HTTP/1.1\r\nHost: home-line\r\n"
                       f"Authorization: Bearer {self.cfg['token']}\r\nContent-Length: 0\r\n"
                       "Connection: close\r\n\r\n").encode())
            code, _, body = read_head(s)
            if code != 200:
                reason = body.decode("utf-8", "replace").strip()[:200] or f"HTTP {code}"
                raise OSError(f"the Mac's proxy refused: {reason}")
        finally:
            s.close()

    def connector(self):
        """sandbox_net.Proxy's upstream: (host, port) -> a socket tunnelled through the Mac's proxy."""
        def tunnel(host, port):
            target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            s = self.connect((self.cfg["address"], self.cfg["port"]), timeout=CONNECT_TIMEOUT)
            try:
                s.settimeout(CONNECT_TIMEOUT)
                s.sendall((f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
                           f"Proxy-Authorization: Bearer {self.cfg['token']}\r\n\r\n").encode())
                code, _, rest = read_head(s)
                if code != 200 or rest:
                    raise OSError(f"the Mac's proxy refused {target} (HTTP {code})")
            except BaseException:
                s.close()
                raise
            return s
        return tunnel
