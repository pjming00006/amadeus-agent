#!/usr/bin/env bash
# The Mac end of the browser's home line (laptop/home-proxy/home_proxy.py; README "Home line"), as a launchd agent
# that starts at login. Run through make on the Mac:
#   make home-proxy-install     copy the proxy to ~/Library/Application Support, (re)load the launchd agent
#   make home-proxy-uninstall   unload it and remove the copy (PURGE=1: its config and token too)
#   make home-proxy-status      launchd state, config (no token), last log lines
# The config (listen address, port, the host's address, token) is written by `make home-line-setup`.
# Usage: home-proxy.sh install|uninstall|status
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
label=com.remote-agent.home-proxy
app="$HOME/Library/Application Support/remote-agent-home-proxy"
plist="$HOME/Library/LaunchAgents/$label.plist"
log="$HOME/Library/Logs/remote-agent-home-proxy.log"
python=${PYTHON:-/usr/bin/python3}
domain="gui/$(id -u)"

[ "$(uname -s)" = Darwin ] || { echo "error: run this on the Mac that runs the home proxy" >&2; exit 1; }

case "${1:-}" in
  install)
    [ -f "$app/config.json" ] || { echo "error: no config yet: run make home-line-setup first (README: Home line)" >&2; exit 1; }
    "$python" -c 'import sys; sys.exit(sys.version_info < (3, 9))' ||
      { echo "error: $python is missing or older than 3.9 (xcode-select --install, or PYTHON=/path/to/python3)" >&2; exit 1; }
    install -d -m 700 "$app"
    install -m 644 "$here/home_proxy.py" "$here/../../host/lib/sandbox_net.py" "$app/"
    install -d -m 755 "$(dirname "$plist")" "$(dirname "$log")"
    cat >"$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array>
    <string>$python</string>
    <string>-I</string>
    <string>$app/home_proxy.py</string>
    <string>serve</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ProcessType</key><string>Background</string>
  <key>StandardErrorPath</key><string>$log</string>
</dict>
</plist>
PLIST
    launchctl bootout "$domain/$label" 2>/dev/null || true
    launchctl bootstrap "$domain" "$plist"
    echo "home proxy installed and started ($label); it starts again at every login"
    echo "check: make home-proxy-status"
    ;;
  uninstall)
    launchctl bootout "$domain/$label" 2>/dev/null || true
    rm -f "$plist" "$app/home_proxy.py" "$app/sandbox_net.py"
    if [ "${PURGE:-0}" = 1 ]; then
      rm -rf "$app"
      echo "home proxy removed, with its config and token (make home-line-setup makes a new one)"
    else
      echo "home proxy stopped and removed; its config stays in $app (PURGE=1 deletes it)"
    fi
    echo "The home line is off from this side: the host fails fast and uses only its AWS address."
    ;;
  status)
    if launchctl print "$domain/$label" >/dev/null 2>&1; then
      launchctl print "$domain/$label" | grep -E '^\s*(state|pid|last exit code) =' || true
    else
      echo "launchd: not loaded (make home-proxy-install)"
    fi
    if [ -f "$app/home_proxy.py" ]; then
      "$python" -I "$app/home_proxy.py" show || true
    else
      "$python" -I "$here/home_proxy.py" show || true
    fi
    ;;
  *)
    echo "usage: home-proxy.sh install|uninstall|status" >&2
    exit 2
    ;;
esac
