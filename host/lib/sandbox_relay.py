"""Runs INSIDE a `ra-sandbox run --net on` sandbox: 127.0.0.1:PORT -> the proxy's Unix socket.

  python3 -I /ra-sandbox/relay.py PORT SOCKET

The sandbox's network namespace has only loopback, so tools can't reach ra-sandbox's proxy
(lib/sandbox_net.py, outside) over TCP; this relays each local TCP connection byte for byte to
the bind-mounted Unix socket. It decides nothing: the proxy outside does all the checking.
Binds first, then forks into the background and the parent exits 0, so the caller's command
starts only once the port is ready. Dies with the sandbox (its PID namespace). Stdlib only.
"""

import os
import socket
import sys
import threading


def pipe(src, dst):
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


def handle(conn, path):
    up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        up.connect(path)
        t = threading.Thread(target=pipe, args=(up, conn), daemon=True)
        t.start()
        pipe(conn, up)
        t.join()
    except OSError:
        pass
    finally:
        up.close()
        conn.close()


def main():
    port, path = int(sys.argv[1]), sys.argv[2]
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(64)
    if os.fork():
        os._exit(0)
    os.setsid()
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle, args=(conn, path), daemon=True).start()


if __name__ == "__main__":
    main()
