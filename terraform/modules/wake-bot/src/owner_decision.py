"""Wire signatures for owner decisions and root-signed requests handled by the wake bot.

Callers select the kind and supply the key after their own authorization checks.
They also own expiry, replay protection, and binding to the displayed preview.
"""

import base64
import hashlib
import hmac
import json
import re

from destinations import PROFILE_COMMAND_DOMAIN, profile_command_payload
from ra_common.user_settings import ADMISSION_DOMAIN, COUNT_DOMAIN, PROPOSAL_DOMAIN

DEPLOY_SIGNATURE = r"[A-Za-z0-9_-]{12}"
HEX_SIGNATURE = r"[0-9a-f]{64}"


def _fields(*names):
    def encode(token):
        return "\n".join(str(token[name]) if name in ("iat", "exp") else token[name] for name in names)

    return encode


_card = _fields("id", "h", "a", "exp", "p", "u")
_switch = _fields("act", "mode", "n", "iat", "exp", "u")
_route = _fields("act", "op", "kind", "agent", "account", "n", "iat", "exp", "u")


def _email_card(token):
    return _card(token) + ("\n" + token["card"] + "\n" + token["footer"] if "card" in token else "")


def _route_command(token):
    # Older queued commands have no mode field.
    return _route(token) + ("\n" + token["mode"] if "mode" in token else "")


def canonical(obj):
    """Same as ra_common.signed.canonical() on the host."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _request(token):
    return canonical({name: value for name, value in token.items() if name != "sig"})


def _deploy(token):
    target = token["sha"] + (":now" if token["now"] else "")
    return target + ("\n" + token["text"] if token.get("text") else "")


KINDS = {
    "email": ("ra-email-approval/v1", _email_card),
    "drive": ("ra-drive-share/v1", _card),
    "app": ("ra-app-approval/v1", _card),
    "calendar": ("ra-calendar-event/v1", _card),
    "homeline": ("ra-homeline-open/v1", _card),
    "routes": ("ra-routes-proposal/v1", _card),
    "peer": ("ra-mail-peer/v1", _card),
    "sendas": ("ra-email-sendas/v1", _switch),
    "homeline_switch": ("ra-homeline-switch/v1", _switch),
    "laptop_switch": ("ra-laptop-switch/v1", _switch),
    "peer_command": ("ra-mail-peer-switch/v2", _fields("act", "op", "arg", "n", "order", "iat", "exp", "u")),
    "idle_command": ("ra-idle-command/v1", _fields("act", "op", "name", "value", "n", "iat", "exp", "u")),
    "routes_command": ("ra-routes-command/v1", _route_command),
    "profiles_command": (PROFILE_COMMAND_DOMAIN, profile_command_payload),
    "task_request": ("ra-tasks-request/v1", _request),
    "gpu_request": ("ra-gpu-request/v1", _request),
    "settings_count": (COUNT_DOMAIN, _request),
    "settings_admission": (ADMISSION_DOMAIN, _request),
    "settings_request": (PROPOSAL_DOMAIN, _request),
    "settings_button": ("ra-settings-button/v1", _fields("id", "setting", "a", "exp", "p", "u")),
    "deploy": ("ra-deploy-button/v1", _deploy),
}


def signing_input(kind, token):
    domain, encode = KINDS[kind]
    return f"{domain}\n{encode(token)}".encode("utf-8")


def sign(kind, key, token):
    """Return the wire signature. Callback buttons use a short URL-safe MAC."""
    digest = hmac.new(key, signing_input(kind, token), hashlib.sha256)
    return base64.urlsafe_b64encode(digest.digest()).decode()[:12] if kind in ("deploy", "settings_button") else digest.hexdigest()


def verify(kind, key, token):
    """Check only the signature for the caller's expected kind."""
    sig = token.get("sig") if isinstance(token, dict) else None
    pattern = DEPLOY_SIGNATURE if kind in ("deploy", "settings_button") else HEX_SIGNATURE
    if not isinstance(sig, str) or not re.fullmatch(pattern, sig):
        return False
    try:
        expected = sign(kind, key, token)
    except (KeyError, TypeError):
        return False
    return hmac.compare_digest(sig, expected)


def same(a, b):
    """Constant-time comparison for the webhook secret, including non-ASCII headers."""
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())
