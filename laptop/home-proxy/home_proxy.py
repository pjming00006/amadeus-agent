#!/usr/bin/env python3
"""Home proxy: the Mac end of the browser's home line (docs/MCP.md "Home line", README "Home line").

The agent host's browser retries a page a site blocked (many block AWS addresses) once through this proxy, so
the site sees the owner's home IP. It runs on the owner's Mac as a launchd agent (`make home-proxy-install`),
from a copy in APP_DIR, with Python's standard library only:

  home_proxy.py serve [--config P]      the proxy (launchd runs this)
  home_proxy.py configure --listen IP --port N --peer IP [--token-stdin]
                                         write the config (make home-line-setup; the token comes on stdin)
  home_proxy.py show [--config P]        the config without the token, and the log's last lines

What it accepts, checked in this order (anything else is refused and logged):
- Only on the Mac's Tailscale address (config "listen"), so nothing on the home LAN or the internet can reach it,
  and only from the host's Tailscale address (config "peers"). Tailscale's ACL should allow nothing else either.
- Every request carries the token both sides derived at `make home-line-setup` (Bearer, constant-time compare).
- POST /session opens a short window (WINDOW_SEC); CONNECT host:port works only inside it. The host opens one
  per page it retries, so a stray client can't use the line in between.
- CONNECT only (no plain forwarding), ports 80/443 only, and the destination's addresses, resolved here, must all
  be public: private, loopback, link-local, CGNAT/Tailscale (100.64/10), multicast and reserved addresses are
  refused, so the home LAN (router, NAS, printers) and the tailnet stay unreachable. It connects to the address
  it checked (no DNS rebinding). The rules are host/lib/sandbox_net.py's (resolve), copied next to this file.
- Its own caps, whatever the host does: MAX_PER_HOUR new connections per rolling hour, MAX_ACTIVE at once,
  IDLE_SEC without bytes closes a tunnel, MAX_TUNNEL_SEC is the longest one, HEAD_TIMEOUT for the request head.
Every decision is one line in the log file (LOG, rotated at LOG_MAX). Stopping it (make home-proxy-uninstall,
or quitting Tailscale) turns the home line off from this side: the host then fails fast and uses only AWS.

Python 3.9+ (macOS's /usr/bin/python3), stdlib only.
"""

import argparse
import collections
import hmac
import ipaddress
import json
import os
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(HERE, "..", "..", "host", "lib"))  # running from the repo (tests)
import sandbox_net  # noqa: E402  (copied next to this file by the install)

APP_DIR = os.path.expanduser("~/Library/Application Support/remote-agent-home-proxy")
CONFIG = os.path.join(APP_DIR, "config.json")
LOG = os.path.expanduser("~/Library/Logs/remote-agent-home-proxy.log")
LOG_MAX = 5 * 1024 * 1024
WINDOW_SEC = 300
MAX_PER_HOUR = 300
MAX_ACTIVE = 48
IDLE_SEC = 60
MAX_TUNNEL_SEC = 900
HEAD_TIMEOUT = 10
MAX_HEAD = 16 * 1024
CONNECT_TIMEOUT = 10
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def tailnet_ip(text):
    try:
        addr = ipaddress.ip_address(str(text))
    except ValueError:
        return None
    return str(addr) if any(addr in net for net in TAILNET) else None


def load_config(p=CONFIG):
    with open(p, encoding="utf-8") as f:
        cfg = json.load(f)
    if not tailnet_ip(cfg.get("listen")):
        raise ValueError("listen must be this Mac's Tailscale address")
    peers = cfg.get("peers")
    if not isinstance(peers, list) or not peers or not all(tailnet_ip(p) for p in peers):
        raise ValueError("peers must be the host's Tailscale address(es)")
    if type(cfg.get("port")) is not int or not 1024 <= cfg["port"] <= 65535:
        raise ValueError("port must be 1024-65535")
    if not isinstance(cfg.get("token"), str) or len(cfg["token"]) < 32:
        raise ValueError("no token: run make home-line-setup")
    return cfg


class FileLog:
    """One line per decision, appended to path, rotated to path.1 at LOG_MAX."""

    def __init__(self, path=LOG):
        self.path = path
        self.lock = threading.Lock()

    def __call__(self, line):
        text = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {sandbox_net.printable(line, 500)}\n"
        with self.lock:
            try:
                if os.path.exists(self.path) and os.path.getsize(self.path) > LOG_MAX:
                    os.replace(self.path, self.path + ".1")
                fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(text)
            except OSError:
                sys.stderr.write(text)


def reply(conn, code, reason, body=""):
    data = body.encode()
    try:
        conn.sendall(f"HTTP/1.1 {code} {reason}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                     + data)
    except OSError:
        pass


class HomeProxy:
    """The proxy's rules and state. clock: monotonic seconds (tests move it)."""

    def __init__(self, cfg, log=None, clock=time.monotonic, resolver=sandbox_net.resolve, connect=None):
        self.token = cfg["token"]
        self.peers = {str(ipaddress.ip_address(p)) for p in cfg["peers"]}
        self.log = log or (lambda line: None)
        self.clock = clock
        self.resolver = resolver
        self.connect = connect or socket.create_connection
        self.lock = threading.Lock()
        self.window_until = 0.0
        self.recent = collections.deque()  # times of allowed CONNECTs in the last hour
        self.active = 0

    # --- checks ----------------------------------------------------------------------------------

    def authorized(self, headers, name):
        value = headers.get(name, "")
        scheme, _, token = value.partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode(), self.token.encode())

    def take_slot(self):
        """None and a slot taken, or why not (window, hourly cap, concurrency)."""
        now = self.clock()
        with self.lock:
            if now >= self.window_until:
                return "no open session (the host opens one per page)"
            while self.recent and now - self.recent[0] >= 3600:
                self.recent.popleft()
            if len(self.recent) >= MAX_PER_HOUR:
                return f"hourly cap of {MAX_PER_HOUR} connections reached"
            if self.active >= MAX_ACTIVE:
                return f"{MAX_ACTIVE} connections already open"
            self.recent.append(now)
            self.active += 1
        return None

    def free_slot(self):
        with self.lock:
            self.active -= 1

    def open_window(self):
        now = self.clock()
        with self.lock:
            self.window_until = now + WINDOW_SEC
            while self.recent and now - self.recent[0] >= 3600:
                self.recent.popleft()
            return MAX_PER_HOUR - len(self.recent)

    # --- one client connection -------------------------------------------------------------------

    def read_head(self, conn):
        deadline = time.monotonic() + HEAD_TIMEOUT
        data = b""
        while b"\r\n\r\n" not in data:
            left = deadline - time.monotonic()
            if left <= 0:
                return None, b""
            conn.settimeout(left)
            chunk = conn.recv(4096)
            if not chunk:
                return None, b""
            data += chunk
            if len(data) > MAX_HEAD:
                return None, b""
        head, _, extra = data.partition(b"\r\n\r\n")
        return head, extra

    def handle(self, conn, peer):
        peer_ip = str(peer[0]).split("%", 1)[0]
        if peer_ip not in self.peers:
            self.log(f"REFUSE peer {peer_ip}: not the agent host")
            conn.close()
            return
        try:
            head, extra = self.read_head(conn)
            if head is None:
                return
            lines = head.decode("latin-1").split("\r\n")
            parts = lines[0].split(" ")
            if len(parts) != 3:
                self.log("REFUSE malformed request")
                return reply(conn, 400, "Bad Request")
            method, target, _ = parts
            headers = {}
            for ln in lines[1:]:
                k, _, v = ln.partition(":")
                headers[k.strip().lower()] = v.strip()
            if method == "POST" and target == "/session":
                if not self.authorized(headers, "authorization"):
                    self.log("REFUSE session: bad token")
                    return reply(conn, 401, "Unauthorized", "bad token")
                left = self.open_window()
                self.log(f"SESSION open for {WINDOW_SEC}s ({left} connections left this hour)")
                return reply(conn, 200, "OK", json.dumps({"window": WINDOW_SEC, "left_this_hour": left}))
            if method != "CONNECT":
                self.log(f"REFUSE {sandbox_net.printable(method, 16)}: only CONNECT and POST /session")
                return reply(conn, 405, "Method Not Allowed")
            if not self.authorized(headers, "proxy-authorization"):
                self.log("REFUSE CONNECT: bad token")
                return reply(conn, 407, "Proxy Authentication Required")
            self.tunnel(conn, target, extra)
        except (OSError, ValueError, UnicodeError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def tunnel(self, conn, target, extra):
        try:
            host, port = sandbox_net.split_host_port(target, 443)
        except ValueError:
            self.log(f"REFUSE CONNECT {sandbox_net.printable(target, 100)}: bad target")
            return reply(conn, 400, "Bad Request")
        why = self.take_slot()
        if why:
            self.log(f"REFUSE CONNECT {host}:{port}: {why}")
            return reply(conn, 429 if "cap" in why else 403, "Refused", why)
        upstream = None
        try:
            try:
                addrs = self.resolver(host, port)
            except PermissionError as e:
                self.log(f"REFUSE CONNECT {host}:{port}: {e}")
                return reply(conn, 403, "Forbidden", str(e))
            except (OSError, UnicodeError) as e:
                self.log(f"REFUSE CONNECT {host}:{port}: {e}")
                return reply(conn, 502, "Bad Gateway")
            last = None
            for _family, sockaddr in addrs:
                try:
                    upstream = self.connect(sockaddr[:2], timeout=CONNECT_TIMEOUT)
                    break
                except OSError as e:
                    last = e
            if upstream is None:
                self.log(f"REFUSE CONNECT {host}:{port}: {last}")
                return reply(conn, 502, "Bad Gateway")
            self.log(f"ALLOW CONNECT {host}:{port} ({sockaddr[0]})")
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if extra:
                upstream.sendall(extra)
            conn.settimeout(IDLE_SEC)
            upstream.settimeout(IDLE_SEC)
            idle = sandbox_net._Idle(IDLE_SEC, (conn, upstream))
            cap = threading.Timer(MAX_TUNNEL_SEC, cut, args=(idle,))
            cap.daemon = True
            cap.start()
            t = threading.Thread(target=sandbox_net._pipe, args=(upstream, conn, idle), daemon=True)
            t.start()
            sandbox_net._pipe(conn, upstream, idle)
            t.join()
            cap.cancel()
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass
            self.free_slot()


def cut(idle):
    """MAX_TUNNEL_SEC is up: end the tunnel (both relay threads return)."""
    idle.closed = True
    for s in idle.socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def serve(cfg, log):
    proxy = HomeProxy(cfg, log)
    family = socket.AF_INET6 if ":" in cfg["listen"] else socket.AF_INET
    server = socket.socket(family, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind((cfg["listen"], cfg["port"]))
    except OSError as e:
        log(f"can't listen on {cfg['listen']}:{cfg['port']} ({e}); is Tailscale connected?")
        return 1
    server.listen(64)
    log(f"listening on {cfg['listen']}:{cfg['port']} for {', '.join(sorted(proxy.peers))}")
    while True:
        conn, peer = server.accept()
        threading.Thread(target=proxy.handle, args=(conn, peer), daemon=True).start()


def configure(p, listen, port, peer, token):
    if not tailnet_ip(listen) or not tailnet_ip(peer):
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
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"listen": listen, "port": port, "peers": [peer], "token": token}, f)
    os.replace(tmp, p)
    print(f"home proxy config written: listen {listen}:{port}, host {peer} ({p})")


def show(p):
    try:
        cfg = load_config(p)
    except (OSError, ValueError) as e:
        print(f"config: not usable ({e})")
        return 1
    print(f"listen: {cfg['listen']}:{cfg['port']}")
    print(f"host: {', '.join(cfg['peers'])}")
    print(f"caps: session window {WINDOW_SEC} s, {MAX_PER_HOUR} connections/hour, {MAX_ACTIVE} at once, "
          f"idle {IDLE_SEC} s")
    try:
        with open(LOG, encoding="utf-8") as f:
            tail = f.readlines()[-15:]
        print(f"log ({LOG}), last lines:")
        print("".join(tail).rstrip())
    except OSError:
        print(f"log: none yet ({LOG})")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="The Mac end of the browser's home line.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--config", default=CONFIG)
    c = sub.add_parser("configure")
    c.add_argument("--config", default=CONFIG)
    c.add_argument("--listen", required=True)
    c.add_argument("--port", type=int, default=8787)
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
    log = FileLog()
    try:
        cfg = load_config(a.config)
    except (OSError, ValueError) as e:
        log(f"config {a.config}: {e}")
        return 1
    return serve(cfg, log)


if __name__ == "__main__":
    sys.exit(main())
