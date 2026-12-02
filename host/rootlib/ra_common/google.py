"""Google OAuth and HTTP pieces for the root ra-* tools that hold a Google token. The OAuth setup (pkce_pair,
redirect_uri, consent_url, parse_redirect, existing_client) is every tool's only copy (ra-email, ra-mail, ra-drive,
ra-calendar); the HTTP helpers are ra-calendar's (the older tools still have their own http_open/read_json).

Setup is the owner's, interactive, in an SSM shell: a Desktop-app OAuth client (ra-email's, reused), PKCE, a
loopback redirect nobody listens on (the owner pastes the URL from the address bar), and an exact scope set:
a token with any other scopes is never stored. http_open never follows a redirect (urllib would resend the
Authorization header to wherever it points). Each tool keeps its own allowlist of requests (check_request) in
front of http_open.
"""

import base64
import hashlib
import json
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request

from ra_common import Failed, files
from ra_common.text import one_line

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TOKEN_GRANTS = {"refresh_token", "authorization_code"}
REDIRECT_PORT = 8765  # nothing listens there: the owner copies the URL from the address bar
TIMEOUT = 120


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect."""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def http_open(method, url, data, headers, timeout=TIMEOUT):
    """-> (status, {lower-cased header: value}, response with .read(n)/.close())."""
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        r = OPENER.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e
    except (urllib.error.URLError, OSError) as e:
        raise Failed(f"can't reach {urllib.parse.urlsplit(url).netloc}: {getattr(e, 'reason', e)}") from None
    return r.status, {k.lower(): v for k, v in r.headers.items()}, r


def read_json(resp, limit):
    """The response's JSON object ({} for an empty body or a non-object); a non-JSON body becomes
    {"error": {"message": <its start>}}. Failed when it is larger than limit bytes."""
    try:
        body = resp.read(limit + 1)
    finally:
        resp.close()
    if len(body) > limit:
        raise Failed("the API response is too large")
    try:
        out = json.loads(body or b"{}")
    except ValueError:
        text = " ".join(body.decode("utf-8", "replace").split())[:300]
        return {"error": {"message": text}} if text else {}
    return out if isinstance(out, dict) else {}


def google_error(resp):
    """Google's error message from a JSON reply, as one display-safe line."""
    err = resp.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("status") or "unknown error"
    else:
        msg = f"{err}: {resp.get('error_description', '')}".strip(": ") if err else "unknown error"
    return one_line(msg, 300)


def token_request(method, url, data):
    """True for a refresh or code exchange at the token endpoint (the only POST with credentials in it)."""
    parts = urllib.parse.urlsplit(url)
    if method != "POST" or f"{parts.scheme}://{parts.netloc}{parts.path}" != TOKEN_URL or parts.query \
            or parts.fragment:
        return False
    form = urllib.parse.parse_qs((data or b"").decode("ascii", "replace"))
    grant = form.get("grant_type", [])
    return len(grant) == 1 and grant[0] in TOKEN_GRANTS


def same_scopes(granted, scopes):
    """granted (a space-separated string or a list) is exactly the set `scopes`."""
    got = granted.split() if isinstance(granted, str) else list(granted or [])
    return sorted(got) == sorted(scopes) and len(set(got)) == len(got)


def pkce_pair():
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def redirect_uri():
    return f"http://127.0.0.1:{REDIRECT_PORT}"


def consent_url(client_id, scopes, state, challenge, prompt="consent"):
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri(), "response_type": "code", "scope": " ".join(scopes),
        "access_type": "offline", "prompt": prompt, "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})


def parse_redirect(url, state, scopes):
    """The code from the URL the owner pasted after Allow; Failed on an error, another run's state or scopes
    other than exactly `scopes`."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url.strip()).query)
    if "error" in q:
        raise Failed(f"Google returned an error: {one_line(q['error'][0])}")
    if q.get("state", [""])[0] != state:
        raise Failed("the pasted URL doesn't belong to this setup run (state mismatch); start again")
    code = q.get("code", [""])[0]
    if not code:
        raise Failed("no ?code= in the pasted URL; copy the whole address bar after you click Allow")
    granted = q.get("scope", [" ".join(scopes)])[0]
    if not same_scopes(granted, scopes):
        raise Failed(f"granted scopes {granted.split()} aren't exactly {list(scopes)}: tick every box on Google's "
                     "consent page; refusing to store that token")
    return code


def existing_client(secrets_dir, names):
    """(client id, secret) from the first of the root-only token files `names` that has them (ra-email's
    Google Cloud client), or (None, None). Their refresh tokens aren't used."""
    for name in names:
        p = os.path.join(secrets_dir, name)
        if not os.path.lexists(p):
            continue
        try:
            cfg = json.loads(files.read_private(p, secrets_dir, text=True))
        except (ValueError, Failed, OSError):
            continue
        if isinstance(cfg, dict) and isinstance(cfg.get("client_id"), str) and isinstance(cfg.get("client_secret"), str):
            return cfg["client_id"], cfg["client_secret"]
    return None, None
