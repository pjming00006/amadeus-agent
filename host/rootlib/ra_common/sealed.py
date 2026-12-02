"""Secrets from the owner's laptop to root on the host without crossing SSM in the clear.

The laptop and root agree on a key by finite-field Diffie-Hellman (RFC 3526 group 14, generator 2: the same
group as ra-email's approval key and ra-app's secret uploads, which still carry their own copies and can move
here). Only public values and ciphertext travel through SSM Run Command, whose parameters and output stay in
SSM's command history. seal()/open_sealed(): an HMAC-SHA256 counter-mode keystream and an HMAC tag over the
domain, a label, the nonce and the ciphertext. Every user passes its own domain (b"ra-homeline-setup/v1"), so
a key or blob made for one tool never works for another. Stdlib only; the laptop scripts load this file from
their checkout.
"""

import base64
import hashlib
import hmac
import re
import secrets

from ra_common import Refused

DH_P = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A08798E3404DD"
    "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
    "83655D23DCA3AD961C62F356208552BB9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
    "15728E5A8AACAA68FFFFFFFFFFFFFFFF", 16)
DH_G = 2


def keypair():
    """(private exponent, public value as hex)."""
    x = secrets.randbits(256) | (1 << 255)
    return x, format(pow(DH_G, x, DH_P), "x")


def shared(private, peer_hex, domain):
    """The 32-byte key both sides get from their private exponent and the other's public hex."""
    if not re.fullmatch(r"[0-9a-f]{1,600}", peer_hex or ""):
        raise Refused("the peer's public value isn't hex")
    y = int(peer_hex, 16)
    if not 1 < y < DH_P - 1:
        raise Refused("the peer's public value is out of range")
    return hashlib.sha256(domain + b"\n" + pow(y, private, DH_P).to_bytes(256, "big")).digest()


def derive(key, purpose):
    """A named sub-key (hex) of the shared key, e.g. a token both sides need."""
    return hmac.new(key, b"derive\n" + purpose.encode(), hashlib.sha256).hexdigest()


def _keystream(key, nonce, n):
    enc = hmac.new(key, b"enc", hashlib.sha256).digest()
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hmac.new(enc, nonce + i.to_bytes(8, "big"), hashlib.sha256).digest()
        i += 1
    return bytes(out[:n])


def _tag(key, domain, label, nonce, ct):
    mac = hmac.new(key, b"mac", hashlib.sha256).digest()
    return hmac.new(mac, b"\n".join([domain, label.encode(), nonce, ct]), hashlib.sha256).digest()


def seal(key, domain, label, plaintext):
    """plaintext (bytes) -> base64 of nonce + ciphertext + tag."""
    nonce = secrets.token_bytes(16)
    ct = bytes(a ^ b for a, b in zip(plaintext, _keystream(key, nonce, len(plaintext))))
    return base64.b64encode(nonce + ct + _tag(key, domain, label, nonce, ct)).decode()


def open_sealed(key, domain, label, blob):
    """seal()'s output -> plaintext bytes; Refused when it doesn't verify."""
    try:
        raw = base64.b64decode(blob, validate=True)
    except ValueError:
        raise Refused("the upload isn't base64") from None
    if len(raw) < 48:
        raise Refused("the upload is too short")
    nonce, ct, tag = raw[:16], raw[16:-32], raw[-32:]
    if not hmac.compare_digest(tag, _tag(key, domain, label, nonce, ct)):
        raise Refused("the upload doesn't verify (wrong key or label, or damaged)")
    return bytes(a ^ b for a, b in zip(ct, _keystream(key, nonce, len(ct))))
