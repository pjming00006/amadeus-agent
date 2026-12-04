#!/usr/bin/env python3
"""The headed-Chromium experiment's install (scripts/browser-experiment/README.md). Off unless
agent_settings.browser_experiment = "on".

  browser_experiment.py install   root, from `agentctl install`: on -> Xvfb, fonts and GTK from Ubuntu, plus full
                                  Chrome for Testing (same version as the browser MCP's Chrome Headless Shell),
                                  sha256-pinned, unpacked into /opt/ra-browser-experiment/downloads/<sha256>/, and
                                  an AppArmor userns profile so its own sandbox works. off -> the Chrome dir and
                                  the profile are deleted (the Ubuntu packages stay; README says how to remove them)
  browser_experiment.py status    any user: on/off, installed or not, the Chrome path (the runner reads it)

Nothing runs as a service: the runner (scripts/browser-experiment/run.py) starts Xvfb and Chrome itself, as the
agent user, and stops them at the end. Never fatal for a deploy (agentctl logs a warning). Stdlib only.
"""

import json
import os
import pathlib
import shutil
import sys

sys.dont_write_bytecode = True
LIB = pathlib.Path(__file__).resolve().parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))
import host_config  # noqa: E402
from mcp_host import mcp_apparmor, mcp_runtime  # noqa: E402

SETTING = "browser_experiment"
HOME = pathlib.Path(os.environ.get("RA_BROWSER_EXPERIMENT_HOME", "/opt/ra-browser-experiment"))
PROFILE = "browser-experiment"  # -> AppArmor profile ra-mcp-browser-experiment-chromium
VERSION = "159.0.8154.6"  # = the browser MCP's Chrome Headless Shell (Playwright 1.65.3's revision 1255)
# Google's Chrome for Testing bucket; Playwright's CDN (cdn.playwright.dev/builds/cft/...) serves the same bytes
# (both checked 2026-12-04). 208 MB zip, 412 MB unpacked.
CHROME = {
    "arm64": {
        "url": f"https://storage.googleapis.com/chrome-for-testing-public/{VERSION}/linux-arm64/chrome-linux-arm64.zip",
        "sha256": "4a9ea5f9422e268fff9df19908365b6d1e92da154607d0f90c7138cf6c42ce38",
    },
}
# Full Chrome needs GTK 3 and Vulkan on top of the browser MCP's "apt" list; Xvfb is the virtual display,
# fonts-noto-core the extra real fonts (fonts-liberation, fonts-dejavu-core and the CJK font are there already).
# About 110 MB installed with their dependencies (Mesa, icon themes).
APT = ["xvfb", "xauth", "fonts-noto-core", "libgtk-3-0t64", "libvulkan1"]


def enabled(cfg=None):
    return str(host_config.settings(cfg).get(SETTING, "")).strip().lower() == "on"


def pin(arch=None):
    a = arch or mcp_runtime.arch()
    if a not in CHROME:
        raise RuntimeError(f"no pinned Chrome for {a}")
    return CHROME[a]


def chrome_binary(home=HOME, arch=None):
    return mcp_runtime.download_dir(pin(arch)["sha256"], home) / "chrome"


def installed(home=HOME, arch=None):
    try:
        return mcp_runtime.complete(mcp_runtime.download_dir(pin(arch)["sha256"], home))
    except RuntimeError:
        return False


def install(cfg=None, home=HOME, log=mcp_runtime.log):
    """On: packages, pinned Chrome, AppArmor profile. Off: remove what install put in /opt and /etc/apparmor.d."""
    if not enabled(cfg):
        removed = mcp_apparmor.remove(PROFILE, log)
        if home.exists():
            shutil.rmtree(home, ignore_errors=True)
            removed = True
        if removed:
            log("browser experiment off: removed its Chrome and AppArmor profile (Ubuntu packages kept)")
        return "off"
    mcp_runtime.ensure_apt(APT)
    p = pin()
    d = mcp_runtime.ensure_download(p["url"], p["sha256"], home)
    for old in (home / "downloads").glob("*"):
        if old != d:
            shutil.rmtree(old, ignore_errors=True)
    mcp_apparmor.ensure(PROFILE, d / "chrome", mcp_runtime.write_if_changed, log)
    return "on"


def status(cfg=None, home=HOME):
    out = {"setting": "on" if enabled(cfg) else "off", "installed": installed(home)}
    if out["installed"]:
        out["chrome"] = str(chrome_binary(home))
        out["version"] = VERSION
    return out


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "install":
        if os.geteuid() != 0:
            raise SystemExit("run as root (sudo agentctl install)")
        try:
            state = install()
        except (RuntimeError, OSError, ValueError, mcp_runtime.subprocess.CalledProcessError,
                mcp_runtime.urllib.error.URLError, mcp_runtime.zipfile.BadZipFile) as e:
            mcp_runtime.log(f"browser experiment install failed: {e}")
            return 1
        if state == "on":
            mcp_runtime.log(f"browser experiment on: Chrome {VERSION} in {chrome_binary()}")
        return 0
    if cmd == "status":
        print(json.dumps(status()))
        return 0
    print("usage: browser_experiment.py install|status", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
