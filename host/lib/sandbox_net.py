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
"""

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


def address_allowed(ip):
    """True only for a public unicast address (IPv4-mapped IPv6 judged by its IPv4 part)."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr in ipaddress.ip_network("64:ff9b::/96"):  # NAT64 well-known prefix
            addr = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return addr.is_global and not addr.is_multicast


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


def _pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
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
    gives Chromium a 127.0.0.1 TCP one: host/mcp/servers/browser)."""

    def __init__(self, path=None, log=None, resolver=resolve, listener=None, max_connections=MAX_CONNECTIONS):
        self.path = str(path) if path is not None else None
        self.log = log or (lambda line: None)
        self.resolver = resolver
        self.max_connections = max_connections
        self.allowed = 0
        self.refused = 0
        self.busy = 0  # connections closed because max_connections were open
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
                    if self.busy == 1:  # one line, not one per connection
                        self.log(f"{time.strftime('%H:%M:%S')} REFUSE {self.max_connections} connections already open"
                                 " (further ones are closed and only counted)")
                conn.close()
                continue
            threading.Thread(target=self._handle_slot, args=(conn,), daemon=True).start()

    def _handle_slot(self, conn):
        try:
            self._handle(conn)
        finally:
            self._slots.release()

    def _record(self, ok, line):
        with self._lock:
            if ok:
                self.allowed += 1
            else:
                self.refused += 1
        self.log(f"{time.strftime('%H:%M:%S')} {'ALLOW' if ok else 'REFUSE'} {printable(line)}")

    def _handle(self, conn):
        upstream = None
        try:
            deadline = time.monotonic() + HEAD_TIMEOUT
            head = b""
            while b"\r\n\r\n" not in head:
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                conn.settimeout(left)
                chunk = conn.recv(8192)
                if not chunk:
                    return
                head += chunk
                if len(head) > MAX_HEAD:
                    conn.sendall(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                    return
            head, _, extra = head.partition(b"\r\n\r\n")
            try:
                method, host, port, request = parse_head(head)
            except (ValueError, IndexError):
                self._record(False, "malformed request")
                conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                return
            target = f"{host}:{port}"
            try:
                addrs = self.resolver(host, port)
            except PermissionError as e:
                self._record(False, f"{method} {target}: {e}")
                conn.sendall(f"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nX-Ra-Sandbox: {printable(e)}\r\n\r\n".encode())
                return
            except (OSError, UnicodeError) as e:
                self._record(False, f"{method} {target}: {e}")
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            last = None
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
                self._record(False, f"{method} {target}: {last}")
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            self._record(True, f"{method} {target} ({sockaddr[0]})")
            conn.settimeout(None)
            upstream.settimeout(None)
            if request is None:
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                if extra:
                    upstream.sendall(extra)
            else:
                upstream.sendall(request + b"\r\n\r\n" + extra)
            t = threading.Thread(target=_pipe, args=(upstream, conn), daemon=True)
            t.start()
            _pipe(conn, upstream)
            t.join()
        except OSError:
            pass
        finally:
            for s in (conn, upstream):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
