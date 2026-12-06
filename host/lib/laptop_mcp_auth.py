"""The local laptop-browser MCP bearer, separate from the Mac daemon's token."""

import grp
import hmac
import os
import pathlib
import re
import secrets
import tempfile

NAME = "laptop-browser"
CREDENTIAL = "laptop-mcp-token"
TOKEN_FILE = pathlib.Path("/etc/remote-agent/laptop-mcp-token")


def read_token(path):
    token = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        raise ValueError("Invalid laptop-browser MCP credential.")
    return token


def install_token():
    """Root creates the credential once and shares it with the agent group and the laptop unit."""
    if TOKEN_FILE.exists():
        read_token(TOKEN_FILE)
        return False
    gid = grp.getgrnam("agent").gr_gid
    TOKEN_FILE.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=TOKEN_FILE.parent) as tmp:
        tmp.write(secrets.token_hex(32).encode() + b"\n")
        tmp.flush()
        os.fchown(tmp.fileno(), 0, gid)
        os.fchmod(tmp.fileno(), 0o640)
        try:
            os.link(tmp.name, TOKEN_FILE)
        except FileExistsError:
            read_token(TOKEN_FILE)
            return False
    return True


def client_headers(server):
    if server["name"] == NAME and server["runtime"] != "remote":
        return {"Authorization": f"Bearer {read_token(TOKEN_FILE)}"}
    return server.get("headers", {})


def require_bearer(app, token, refused):
    """Check every HTTP request before it reaches the MCP session manager."""
    expected = f"Bearer {token}".encode("ascii")

    async def authenticated(scope, receive, send):
        if scope["type"] == "http":
            headers = [value for key, value in scope["headers"] if key == b"authorization"]
            if len(headers) != 1 or not hmac.compare_digest(headers[0], expected):
                refused()
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b""})
                return
        await app(scope, receive, send)

    return authenticated
