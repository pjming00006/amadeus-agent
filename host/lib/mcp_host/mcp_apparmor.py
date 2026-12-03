"""AppArmor profiles that let an MCP server's pinned Chromium use its own sandbox (docs/MCP.md, "Chromium sandbox").

Ubuntu 24.04 sets kernel.apparmor_restrict_unprivileged_userns=1: an unconfined program still gets a user
namespace, but without capabilities, so Chromium's namespace sandbox stops with "No usable sandbox". Ubuntu's
fix for such apps (its `chrome` profile) is a named, unconfined profile that adds `userns` for one binary;
agentctl does the same for bwrap. This writes /etc/apparmor.d/ra-mcp-<server>-chromium for the real path of a
server.json "chromium_sandbox" binary (under /opt/ra-mcp/downloads/<sha256>/, root-owned, sha256-pinned) and
loads it. A new pin rewrites it for the new path; removing the server or the key removes it.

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


def text(server_name, binary):
    return (f"# Written by host/lib/mcp_host/mcp_apparmor.py for ra-mcp@{server_name} (server.json \"chromium_sandbox\").\n"
            "# Lets this one pinned Chromium build create user namespaces for its own sandbox under\n"
            "# kernel.apparmor_restrict_unprivileged_userns=1, like Ubuntu's chrome profile. Changes are overwritten.\n"
            "abi <abi/4.0>,\n"
            "include <tunables/global>\n\n"
            f"profile {name(server_name)} {binary} flags=(unconfined) {{\n"
            "  userns,\n"
            "}\n")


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
    """Write (write(path, text) -> changed) and load the profile for binary when the kernel restricts user
    namespaces; True if it changed. RuntimeError if it can't be loaded: without it Chromium's sandbox can't
    start, and the browser would only refuse."""
    if not userns_restricted():
        return False
    if not binary.is_file():
        raise RuntimeError(f"chromium_sandbox: {binary} is not in the download")
    path = APPARMOR_DIR / name(server_name)
    changed = write(path, text(server_name, binary))
    if changed or not loaded(name(server_name)):
        if not shutil.which("apparmor_parser"):
            raise RuntimeError("user namespaces are restricted but apparmor_parser is missing")
        r = subprocess.run(["apparmor_parser", "-r", str(path)], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"apparmor_parser -r {path}: {r.stderr.strip()[:300]}")
        log(f"AppArmor profile {name(server_name)} loaded for {binary}")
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
