"""Which local files may leave this host: one refusal list for tg-send (Telegram) and ra-drive (Google Drive).

  check_name(path, home)   refuse executables/scripts by extension and obvious secrets by name or location
                           (.env, keys, credentials, ~/.ssh, ~/.aws, every agent CLI login and non-default account dir,
                           /srv/agent/secrets, ...); checks the name as given and the real file behind links.
                           Returns the resolved path.
  check_content(head)      refuse executables by their first bytes ("#!" scripts, ELF, PE, Mach-O)

Runs as the user whose files they are: tg-send imports it directly; root ra-drive imports it only in its
forked child after dropping to the sudo caller (never as root), with HOME set to the caller's home.
A guardrail against mistakes and injected instructions, not a sandbox: the caller could copy a secret
to an innocent name. Stdlib + lib/accounts.py (provider login dirs) only.
"""

import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import accounts  # noqa: E402  (same directory)

# Same list as host/bin/ra-email BLOCKED_EXTENSIONS (tests check they match): executables and
# scripts Gmail refuses. Copied, not imported: ra-email is a root-owned copy outside the bundle.
BLOCKED_EXTENSIONS = frozenset(
    ".ade .adp .apk .appx .appxbundle .bat .cab .chm .cmd .com .cpl .diagcab .diagcfg .diagpack .dll .dmg .ex "
    ".ex_ .exe .hta .img .ins .isp .iso .jar .jnlp .js .jse .lib .lnk .mde .msc .msi .msix .msixbundle .msp .mst "
    ".nsh .pif .ps1 .scr .sct .shb .sys .vb .vbe .vbs .vhd .vxd .wsc .wsf .wsh .xll".split())
# Scripts and binaries on this (Linux) side too.
SCRIPT_EXTENSIONS = frozenset(
    ".sh .bash .zsh .ksh .csh .fish .command .run .bin .elf .so .py .pyc .pyw .pl .rb .php .lua .deb .rpm "
    ".appimage".split())
# Executable headers: ELF, Windows PE ("MZ"), Mach-O (both byte orders, 32/64-bit, fat).
EXEC_MAGIC = (b"\x7fELF", b"MZ", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe",
              b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")

# Obvious secrets, by name (lower-cased) and by location.
SECRET_NAMES = frozenset({
    ".env", "credentials", "credentials.json", ".credentials.json", "auth.json", ".netrc", ".pgpass",
    ".git-credentials", ".npmrc", ".pypirc", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "known_hosts",
    "authorized_keys", "gmail.json", "secrets.json", "token.json", "service-account.json"})
SECRET_SUFFIXES = (".env", ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".gpg", ".asc", ".ovpn")
SYSTEM_SECRET_PATHS = tuple(pathlib.Path(p) for p in (
    "/srv/agent/secrets", "/srv/agent/apps", "/etc/remote-agent", "/etc/shadow", "/etc/sudoers", "/etc/ssh", "/proc", "/sys", "/dev"))


class Refused(Exception):
    """Policy refusal: the file doesn't leave the host."""


def secret_paths(home=None):
    """Locations nothing may send or upload: agent CLI logins (lib/accounts.py), ~/.ssh, ~/.aws, ... ."""
    home = pathlib.Path.home() if home is None else pathlib.Path(home)
    return (*accounts.secret_paths(home), home / ".ssh", home / ".aws", home / ".gnupg", home / ".config/gh",
            *SYSTEM_SECRET_PATHS)


def under(path, root):
    return path == root or root in path.parents


def blocked_extension(name):
    """The executable/script extension of a file name (".exe", ".sh", ...), or None."""
    name = name.lower().rstrip(". ")  # Windows ignores trailing dots and spaces
    ext = "." + name.rsplit(".", 1)[1] if "." in name else ""
    return ext if ext in BLOCKED_EXTENSIONS or ext in SCRIPT_EXTENSIONS else None


def check_name(path, home=None, verb="sent", paths=None):
    """Refuse by name: executables/scripts and secret-looking files. Checks the name as given
    and the real file (a link named report.pdf to ~/.ssh/id_rsa is refused). Returns the real path."""
    path = pathlib.Path(path)
    real = path.resolve()
    for p in {path, real}:
        name = p.name.lower().rstrip(". ")
        ext = blocked_extension(p.name)
        if ext:
            raise Refused(f"{p.name}: {ext} files (executables, scripts) aren't {verb}; zip it if the owner asked "
                          "for it")
        if (name in SECRET_NAMES or name.startswith(".env.") or name.startswith("id_rsa")
                or name.startswith("id_ed25519") or name.startswith("id_ecdsa") or name.endswith(SECRET_SUFFIXES)):
            raise Refused(f"{p.name}: looks like a secret (credentials, keys, .env); not {verb}")
    for root in secret_paths(home) if paths is None else paths:
        if under(real, root) or under(pathlib.Path(os.path.abspath(path)), root):
            raise Refused(f"{path}: files under {root} are never {verb}")
    return real


def check_content(head, path="file", verb="sent"):
    """Refuse a file whose first bytes say it's an executable or a script."""
    if head.startswith(b"#!") or head.startswith(EXEC_MAGIC):
        raise Refused(f"{path}: an executable or script; not {verb} (zip it if the owner asked for it)")
