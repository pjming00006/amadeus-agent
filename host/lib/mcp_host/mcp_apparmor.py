"""AppArmor profiles that let an MCP server's pinned Chromium use its own sandbox (docs/MCP.md, "Chromium sandbox").

Ubuntu 24.04 sets kernel.apparmor_restrict_unprivileged_userns=1: an unconfined program still gets a user
namespace, but without capabilities, so Chromium's namespace sandbox stops with "No usable sandbox". Ubuntu's
fix for such apps (its `chrome` profile) is a named, unconfined profile that adds `userns` for one binary;
agentctl does the same for bwrap. This writes /etc/apparmor.d/ra-mcp-<server>-chromium for the real paths of
a server.json "chromium_sandbox" (one profile per binary, all under /opt/ra-mcp/downloads/<sha256>/, root-owned,
sha256-pinned: ra-mcp-<server>-chromium for the first, ra-mcp-<server>-chromium-2 and so on for the others) and
loads it. A new pin rewrites it for the new paths; removing the server or the key removes it.

Called by lib/mcp_host/mcp_runtime.py install (root). Stdlib only.
"""

import pathlib
import shutil
import subprocess

APPARMOR_DIR = pathlib.Path("/etc/apparmor.d")
USERNS_RESTRICTED = pathlib.Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
APPARMOR_LOADED = pathlib.Path("/sys/kernel/security/apparmor/profiles")


def name(server_name):
    return f"ra-mcp-{server_name}-chromium"


def names(server_name, count):
    """The profile names for a server's count binaries: the first keeps name(), the others get -2, -3, ..."""
    return [name(server_name)] + [f"{name(server_name)}-{i}" for i in range(2, count + 1)]


def binaries_of(binary):
    return list(binary) if isinstance(binary, (list, tuple)) else [binary]


def text(server_name, binary):
    """The profile file for one binary or a list of them."""
    bins = binaries_of(binary)
    out = (f"# Written by host/lib/mcp_host/mcp_apparmor.py for ra-mcp@{server_name} (server.json \"chromium_sandbox\").\n"
           "# Lets these pinned Chromium builds create user namespaces for their own sandbox under\n"
           "# kernel.apparmor_restrict_unprivileged_userns=1, like Ubuntu's chrome profile. Changes are overwritten.\n"
           "abi <abi/4.0>,\n"
           "include <tunables/global>\n")
    for profile, b in zip(names(server_name, len(bins)), bins):
        out += f"\nprofile {profile} {b} flags=(unconfined) {{\n  userns,\n}}\n"
    return out


def loaded(profile):
    try:
        return any(line.startswith(f"{profile} (") for line in APPARMOR_LOADED.read_text().splitlines())
    except OSError:
        return False


def userns_restricted():
    try:
        return USERNS_RESTRICTED.read_text().strip() == "1"
    except OSError:
        return False


def ensure(server_name, binary, write, log):
    """Write (write(path, text) -> changed) and load the profiles for binary (one path or a list) when the kernel
    restricts user namespaces; True if it changed. RuntimeError if it can't be loaded: without it Chromium's
    sandbox can't start, and the browser would only refuse."""
    if not userns_restricted():
        return False
    bins = binaries_of(binary)
    for b in bins:
        if not b.is_file():
            raise RuntimeError(f"chromium_sandbox: {b} is not in the download")
    path = APPARMOR_DIR / name(server_name)
    changed = write(path, text(server_name, bins))
    if changed or not all(loaded(n) for n in names(server_name, len(bins))):
        if not shutil.which("apparmor_parser"):
            raise RuntimeError("user namespaces are restricted but apparmor_parser is missing")
        r = subprocess.run(["apparmor_parser", "-r", str(path)], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"apparmor_parser -r {path}: {r.stderr.strip()[:300]}")
        log(f"AppArmor profile {name(server_name)} loaded for {', '.join(str(b) for b in bins)}")
        return True
    return False


def remove(server_name, log):
    """Unload and delete a server's profile (server removed, or no "chromium_sandbox"); True if there was one."""
    path = APPARMOR_DIR / name(server_name)
    if not path.exists():
        return False
    if shutil.which("apparmor_parser"):
        subprocess.run(["apparmor_parser", "-R", str(path)], capture_output=True, text=True)
    path.unlink()
    log(f"AppArmor profile {name(server_name)} removed")
    return True
