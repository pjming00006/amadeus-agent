"""ra-sandbox's egress proxy: the only way out of a `ra-sandbox run --net on` sandbox.

The sandbox always runs in its own, empty network namespace (bwrap --unshare-net: loopback only, no
route anywhere, so the EC2 instance metadata endpoint 169.254.169.254 and its IPv6 twin
fd00:ec2::254 are unreachable at the packet level). With --net on, ra-sandbox starts this proxy
*outside* the sandbox on a Unix socket that is bind-mounted in; lib/sandbox_relay.py, inside,
turns it into an HTTP proxy on 127.0.0.1:3128 and http_proxy/https_proxy point there.

Every request names a host and port; the proxy resolves the host itself and connects only when
EVERY address it resolves to is public (ipaddress.is_global) and the port is 80 or 443. So the
metadata endpoint, the VPC (10.x, the VPC DNS), this host's own localhost services (MCP servers,
...), link-local, CGNAT, multicast and IPv4-mapped/NAT64 forms of them are all refused, however
the name or IP literal is spelled (0251.0376.0251.0376, 0xa9fea9fe, a DNS name pointing there).
It connects to the address it checked, so DNS rebinding can't swap it afterwards.

Supported: HTTP CONNECT (https, git over https, pip, npm, cargo, go...) and plain absolute-URI
HTTP requests. Not supported: raw TCP to other ports, UDP, DNS lookups inside the sandbox
(proxy-aware tools don't need them). Each decision is logged (one line per connection, control
characters escaped so the sandbox can't forge lines).

The proxy runs in ra-sandbox's own process, outside the sandbox's cgroup and limits, so it bounds
what the sandbox can make it hold: at most MAX_CONNECTIONS connections at once (more are closed at
once and counted as refused), and a request head must arrive within HEAD_TIMEOUT in total.
ra-sandbox uses those defaults: established tunnels stay open as long as the client keeps them, and
only the first busy refusal is logged.

The browser MCP server (host/mcp/servers/browser) opts into two more things through the constructor,
because Chromium keeps idle keep-alive and CONNECT sockets in its pool and an ad-heavy page opens ~40
hosts: idle_timeout (a relay with no bytes either way for that many seconds is closed, freeing its
slot) and log_each_busy (the first busy refusal after every freed slot is logged, not just the
proxy's first one, so the browser can tell the agent its connection limit was reached). It may also pass
upstream, a function (host, port) -> a connected socket that already tunnels to host:port (the browser's
home line, host/mcp/servers/browser/home_line.py): the address check above still runs first, then the
connection goes through that hop instead of straight to the checked address. With upstream it also passes
auth, a per-load (username, password): every request must carry it as Proxy-Authorization: Basic, or gets a
407 (the home line's local relay listens on 127.0.0.1, where any local process could find it).
ra-sandbox passes none of these.

ra-app (host/bin/ra-app, root) runs the same proxy for an app whose manifest has "egress": agentctl install copies
this file (and sandbox_relay.py) into the root tools' shared package (/usr/local/lib/remote-agent/ra_common), and
ra-app serves it from a child that has dropped to `nobody`. It passes allow_hosts, the manifest's hostnames
("*.example.com" = any subdomain of example.com): a request for any other host, or an IP literal, is refused
before any DNS lookup; the public-address and port checks above still run for the listed ones. on_decision(ok,
host, reason) gets each decision as metadata (host None when there was none; reason one of DECISION_REASONS), so
ra-app can report refused hosts and trace them without parsing log lines.
"""

import base64
import hmac
import ipaddress
import os
import re
import socket
import threading
import time

ALLOWED_PORTS = frozenset({80, 443})
# Named for the docs and tests; is_global already refuses them.
METADATA_ADDRESSES = ("169.254.169.254", "fd00:ec2::254")
MAX_HEAD = 64 * 1024
CONNECT_TIMEOUT = 15
HEAD_TIMEOUT = 20  # seconds for the whole request head, not per recv
MAX_CONNECTIONS = 32  # each is one thread here (two while tunnelling)
HOSTNAME_RE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,251}[A-Za-z0-9_.])?\.?")
METHOD_RE = re.compile(r"[A-Z]{1,16}")
# An allow_hosts entry: a lowercase DNS name with at least two labels, optionally "*." in front (any subdomain).
ALLOW_PATTERN = re.compile(r"(\*\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
# on_decision's reason codes: allowed; not_listed (allow_hosts); not_public (address or port check);
# unreachable (DNS or connect failed); malformed (bad request); auth (proxy credentials); busy (connection limit)
DECISION_REASONS = ("allowed", "not_listed", "not_public", "unreachable", "malformed", "auth", "busy", "https_only")


def printable(text, limit=300):
    """text with control/non-printable characters escaped (\\n, \\x1b...), cut to limit: safe for one log line."""
    text = str(text)[:limit]
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def check_host(host):
    """host if it's a DNS name or an IP literal; ValueError otherwise (spaces, control characters, ...)."""
    if HOSTNAME_RE.fullmatch(host):
        return host
    try:
        ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("bad host") from None
    return host


def host_allowed(host, allow):
    """True when host (a DNS name, any case, one trailing dot allowed) is on allow (ALLOW_PATTERN entries):
    an exact name, or "*.domain" for any name ending in ".domain" (not domain itself). IP literals never match."""
    name = str(host).lower()
    name = name[:-1] if name.endswith(".") else name
    if not name or plain_address(name) is not None:
        return False
    for pattern in allow:
        if pattern.startswith("*."):
            if name.endswith(pattern[1:]) and len(name) > len(pattern) - 1:
                return True
        elif name == pattern:
            return True
    return False


def plain_address(ip):
    """ip (a string, scope id allowed) as an ipaddress object, IPv4-mapped and NAT64 IPv6 forms as their IPv4
    address; None if it isn't an IP address."""
    try:
        addr = ipaddress.ip_address(str(ip).split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr in ipaddress.ip_network("64:ff9b::/96"):  # NAT64 well-known prefix
            addr = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return addr


def address_allowed(ip):
    """True only for a public unicast address (IPv4-mapped IPv6 judged by its IPv4 part)."""
    addr = plain_address(ip)
    return addr is not None and addr.is_global and not addr.is_multicast


def resolve(host, port):
    """[(family, sockaddr)] for host:port, or raise PermissionError naming the refused address."""
    if port not in ALLOWED_PORTS:
        raise PermissionError(f"port {port} not allowed (only {sorted(ALLOWED_PORTS)})")
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"{host}: no address")
    for _family, _type, _proto, _name, sockaddr in infos:
        if not address_allowed(sockaddr[0]):
            raise PermissionError(f"{host} -> {sockaddr[0]} is not a public address")
    return [(info[0], info[4]) for info in infos]


def split_host_port(text, default_port):
    """'host:port' / '[v6]:port' / 'host' -> (host, port)."""
    text = text.strip()
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif text.count(":") == 1:
        host, port = text.split(":")
    else:
        host, port = text, ""
    if not host:
        raise ValueError("no host")
    if port and not port.isdigit():
        raise ValueError("bad port")
    return check_host(host), int(port) if port else default_port


def parse_head(head):
    """Request head bytes -> (method, host, port, bytes to send upstream or None for CONNECT)."""
    lines = head.split(b"\r\n")
    method, target, version = lines[0].decode("latin-1").split(" ", 2)
    if not METHOD_RE.fullmatch(method):
        raise ValueError("bad method")
    if method.upper() == "CONNECT":
        host, port = split_host_port(target, 443)
        return method, host, port, None
    if not target.lower().startswith("http://"):
        raise ValueError("only CONNECT or absolute http:// URLs")
    rest = target[len("http://"):]
    authority, slash, path = rest.partition("/")
    authority = authority.rsplit("@", 1)[-1]
    host, port = split_host_port(authority, 80)
    # Origin-form request line; drop the proxy's own headers.
    kept = [ln for ln in lines[1:] if not ln.lower().startswith((b"proxy-connection:", b"proxy-authorization:"))]
    upstream = b"\r\n".join([f"{method} {slash}{path or ''} {version}".encode("latin-1"), *kept])
    return method, host, port, upstream


class _Idle:
    """A relay's shared last-activity clock (both directions) for Proxy(idle_timeout=...)."""

    def __init__(self, timeout, socks):
        self.timeout = timeout
        self.socks = socks
        self.last = time.monotonic()
        self.closed = False

    def touch(self):
        self.last = time.monotonic()

    def expired(self):
        """True (and both sockets shut, so the other direction's recv returns) once idle for timeout."""
        if time.monotonic() - self.last < self.timeout:
            return False
        self.closed = True
        for s in self.socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        return True


def _pipe(src, dst, idle=None):
    """Copy src -> dst until EOF. With idle (the sockets' timeout is idle.timeout), a recv that
    times out ends the relay when neither direction moved for that long; no polling in between:
    the thread that saw the last bytes wakes about idle.timeout after them."""
    try:
        while True:
            try:
                data = src.recv(65536)
            except socket.timeout:
                if idle is not None and not idle.closed and not idle.expired():
                    continue
                break
            if not data:
                break
            dst.sendall(data)
            if idle is not None:
                idle.touch()
    except OSError:
        pass
    finally:
        for s, how in ((dst, socket.SHUT_WR), (src, socket.SHUT_RD)):
            try:
                s.shutdown(how)
            except OSError:
                pass


class Proxy:
    """Serves the proxy on a Unix socket until stop(). log(line) records each connection.
    listener: an already listening socket to serve on instead of path (the browser MCP server
    gives Chromium a 127.0.0.1 TCP one: host/mcp/servers/browser).
    idle_timeout: seconds without bytes either way after which an established relay is closed
    (None: never, ra-sandbox's default). log_each_busy: log the first busy refusal after each freed
    slot instead of only the very first one (still not one line per refused connection).
    upstream: (host, port) -> a socket already tunnelled to host:port, used instead of a direct connection
    once the resolver allowed the target (None: direct, ra-sandbox's default).
    auth: (username, password) every request must send as Proxy-Authorization: Basic (None: no check).
    allow_hosts: the only host names a request may name (host_allowed; None: any public host, ra-sandbox's default).
    https_only: require CONNECT on port 443. The client verifies TLS inside the tunnel.
    on_decision: called as on_decision(ok, host, reason) for each decision (see the module docstring)."""

    def __init__(self, path=None, log=None, resolver=resolve, listener=None, max_connections=MAX_CONNECTIONS,
                 idle_timeout=None, log_each_busy=False, upstream=None, auth=None, allow_hosts=None,
                 on_decision=None, https_only=False):
        self.path = str(path) if path is not None else None
        self.log = log or (lambda line: None)
        self.resolver = resolver
        self.max_connections = max_connections
        self.allowed = 0
        self.refused = 0
        self.busy = 0  # connections closed because max_connections were open
        self.idle_closed = 0  # relays closed by idle_timeout
        self.idle_timeout = idle_timeout
        self.log_each_busy = log_each_busy
        self.upstream = upstream
        self.auth = None if auth is None else base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
        self.allow_hosts = None if allow_hosts is None else tuple(allow_hosts)
        self.https_only = https_only
        self.on_decision = on_decision
        self._busy_logged = False  # with log_each_busy: logged since the last freed slot
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(max_connections)
        if listener is not None:
            self.server = listener
        else:
            self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.server.bind(self.path)
            os.chmod(self.path, 0o600)
            self.server.listen(64)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        try:
            self.server.close()
        except OSError:
            pass

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            if not self._slots.acquire(blocking=False):
                with self._lock:
                    self.refused += 1
                    self.busy += 1
                    if self.log_each_busy:
                        if not self._busy_logged:
                            self._busy_logged = True
                            self.log(f"{time.strftime('%H:%M:%S')} REFUSE {self.max_connections} connections already"
                                     f" open (connection limit reached; {self.busy} refused so far)")
                    elif self.busy == 1:  # one line, not one per connection
                        self.log(f"{time.strftime('%H:%M:%S')} REFUSE {self.max_connections} connections already open"
                                 " (further ones are closed and only counted)")
                self._decided(False, None, "busy")
                conn.close()
                continue
            threading.Thread(target=self._handle_slot, args=(conn,), daemon=True).start()

    def _handle_slot(self, conn):
        try:
            self._handle(conn)
        finally:
            with self._lock:
                self._busy_logged = False
            self._slots.release()

    def _record(self, ok, line, host=None, reason=None):
        with self._lock:
            if ok:
                self.allowed += 1
            else:
                self.refused += 1
        self.log(f"{time.strftime('%H:%M:%S')} {'ALLOW' if ok else 'REFUSE'} {printable(line)}")
        self._decided(ok, host, reason or ("allowed" if ok else "malformed"))

    def _decided(self, ok, host, reason):
        if self.on_decision is not None:
            try:
                self.on_decision(ok, host, reason)
            except Exception:  # noqa: BLE001  (a reporting problem never breaks the proxy)
                pass

    def _read_head(self, conn, deadline, head=b""):
        """(head, bytes after it), or None (closed, too slow, too big)."""
        while b"\r\n\r\n" not in head:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            conn.settimeout(left)
            chunk = conn.recv(8192)
            if not chunk:
                return None
            head += chunk
            if len(head) > MAX_HEAD:
                conn.sendall(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                return None
        head, _, extra = head.partition(b"\r\n\r\n")
        return head, extra

    def _authorized(self, head):
        """True/False for a Proxy-Authorization header with the right/wrong Basic credentials, None without one."""
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"proxy-authorization":
                scheme, _, cred = value.strip().partition(b" ")
                return scheme.lower() == b"basic" and hmac.compare_digest(cred.strip(), self.auth.encode())
        return None

    def _handle(self, conn):
        upstream = None
        try:
            deadline = time.monotonic() + HEAD_TIMEOUT
            got, challenged = self._read_head(conn, deadline), False
            while got is not None and self.auth is not None:
                ok = self._authorized(got[0])
                if ok:
                    break
                # Chromium sends credentials only after a 407 challenge, on the same connection or a new one.
                # Wrong ones, or none after the challenge: refused and closed.
                if ok is False or challenged:
                    self._record(False, "proxy credentials " + ("wrong" if ok is False else "missing"),
                                 reason="auth")
                    conn.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n"
                                 b"Connection: close\r\n\r\n")
                    return
                challenged = True
                body = re.search(rb"\r\n(content-length: *[1-9]|transfer-encoding:)", got[0], re.I)
                conn.sendall(b'HTTP/1.1 407 Proxy Authentication Required\r\n'
                             b'Proxy-Authenticate: Basic realm="ra-browser"\r\nContent-Length: 0\r\n'
                             + (b"Connection: close\r\n\r\n" if body else b"\r\n"))
                if body:  # its unread body would come next: the retry has to use a new connection
                    return
                got = self._read_head(conn, deadline, got[1])
            if got is None:
                return
            head, extra = got
            try:
                method, host, port, request = parse_head(head)
            except (ValueError, IndexError):
                self._record(False, "malformed request")
                conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                return
            target = f"{host}:{port}"
            if self.https_only and (request is not None or port != 443):
                self._record(False, f"{method} {target}: requires CONNECT on port 443", host, "https_only")
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            if self.allow_hosts is not None and not host_allowed(host, self.allow_hosts):
                self._record(False, f"{method} {target}: not on the allowlist", host, "not_listed")
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n"
                             b"X-Ra-Sandbox: host not on the allowlist\r\n\r\n")
                return
            try:
                addrs = self.resolver(host, port)
            except PermissionError as e:
                self._record(False, f"{method} {target}: {e}", host, "not_public")
                conn.sendall(f"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nX-Ra-Sandbox: {printable(e)}\r\n\r\n".encode())
                return
            except (OSError, UnicodeError) as e:
                self._record(False, f"{method} {target}: {e}", host, "unreachable")
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            last = None
            if self.upstream is not None:
                addrs, sockaddr = [], ("upstream",)
                try:
                    upstream = self.upstream(host, port)
                except (OSError, ValueError) as e:
                    last = e
            for family, sockaddr in addrs:
                try:
                    upstream = socket.socket(family, socket.SOCK_STREAM)
                    upstream.settimeout(CONNECT_TIMEOUT)
                    upstream.connect(sockaddr)
                    break
                except OSError as e:
                    last = e
                    upstream.close()
                    upstream = None
            if upstream is None:
                self._record(False, f"{method} {target}: {last}", host, "unreachable")
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            self._record(True, f"{method} {target} ({sockaddr[0]})", host, "allowed")
            conn.settimeout(self.idle_timeout)
            upstream.settimeout(self.idle_timeout)
            if request is None:
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                if extra:
                    upstream.sendall(extra)
            else:
                upstream.sendall(request + b"\r\n\r\n" + extra)
            idle = _Idle(self.idle_timeout, (conn, upstream)) if self.idle_timeout else None
            t = threading.Thread(target=_pipe, args=(upstream, conn, idle), daemon=True)
            t.start()
            _pipe(conn, upstream, idle)
            t.join()
            if idle is not None and idle.closed:
                with self._lock:
                    self.idle_closed += 1
        except OSError:
            pass
        finally:
            for s in (conn, upstream):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
