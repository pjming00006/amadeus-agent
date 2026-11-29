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
(proxy-aware tools don't need them). Each decision is logged (one line per connection).
"""

import ipaddress
import os
import socket
import threading
import time

ALLOWED_PORTS = frozenset({80, 443})
# Named for the docs and tests; is_global already refuses them.
METADATA_ADDRESSES = ("169.254.169.254", "fd00:ec2::254")
MAX_HEAD = 64 * 1024
CONNECT_TIMEOUT = 15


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
    return host, int(port) if port else default_port


def parse_head(head):
    """Request head bytes -> (method, host, port, bytes to send upstream or None for CONNECT)."""
    lines = head.split(b"\r\n")
    method, target, version = lines[0].decode("latin-1").split(" ", 2)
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
    """Serves the proxy on a Unix socket until stop(). log(line) records each connection."""

    def __init__(self, path, log=None, resolver=resolve):
        self.path = str(path)
        self.log = log or (lambda line: None)
        self.resolver = resolver
        self.allowed = 0
        self.refused = 0
        self._lock = threading.Lock()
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
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _record(self, ok, line):
        with self._lock:
            if ok:
                self.allowed += 1
            else:
                self.refused += 1
        self.log(f"{time.strftime('%H:%M:%S')} {'ALLOW' if ok else 'REFUSE'} {line}")

    def _handle(self, conn):
        upstream = None
        try:
            conn.settimeout(30)
            head = b""
            while b"\r\n\r\n" not in head:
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
                conn.sendall(f"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nX-Ra-Sandbox: {e}\r\n\r\n".encode())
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
