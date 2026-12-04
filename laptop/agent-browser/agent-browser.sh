#!/usr/bin/env bash
# The owner's agent Chrome for host agents (laptop/agent-browser/agent_browser.py; docs/setup/laptop-browser.md),
# as a launchd agent that starts at login. Run through make on the Mac:
#   make agent-browser-install     copy the daemon to ~/Library/Application Support, (re)load the launchd agent
#   make agent-browser-uninstall   unload it and remove the copy (PURGE=1: its config, token and Chrome profile too)
#   make agent-browser-status      launchd state, config (no token), profile checks, last log lines
#   make agent-browser-reset       stop it and delete the agent's Chrome profile (cookies, logins, history)
# The config (listen address, port, the host's address, token) is written by `make home-line-setup`.
# Usage: agent-browser.sh install|uninstall|status|reset
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
label=com.remote-agent.agent-browser
app="$HOME/Library/Application Support/remote-agent-agent-browser"
plist="$HOME/Library/LaunchAgents/$label.plist"
log="$HOME/Library/Logs/remote-agent-agent-browser.log"
python=${PYTHON:-/usr/bin/python3}
domain="gui/$(id -u)"
files=(agent_browser.py home_proxy.py sandbox_net.py web_rules.py)

[ "$(uname -s)" = Darwin ] || { echo "error: run this on the Mac that runs the agent browser" >&2; exit 1; }

case "${1:-}" in
  install)
    [ -f "$app/config.json" ] || { echo "error: no config yet: run make home-line-setup first (docs/setup/laptop-browser.md)" >&2; exit 1; }
    "$python" -c 'import sys; sys.exit(sys.version_info < (3, 9))' ||
      { echo "error: $python is missing or older than 3.9 (xcode-select --install, or PYTHON=/path/to/python3)" >&2; exit 1; }
    [ -x "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" ] ||
      echo "warning: Google Chrome isn't in /Applications; install it (the agent browser uses its own profile, not yours)"
    install -d -m 700 "$app"
    install -m 644 "$here/agent_browser.py" "$here/../home-proxy/home_proxy.py" "$here/../../host/lib/sandbox_net.py" \
      "$here/../../host/lib/web_rules.py" "$app/"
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
    <string>$app/agent_browser.py</string>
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
    echo "agent browser installed and started ($label); it starts again at every login"
    echo "Chrome itself starts only when an agent opens a page, and quits after 15 idle minutes"
    echo "check: make agent-browser-status"
    ;;
  uninstall)
    launchctl bootout "$domain/$label" 2>/dev/null || true
    rm -f "$plist"
    for f in "${files[@]}"; do rm -f "$app/$f"; done
    if [ "${PURGE:-0}" = 1 ]; then
      rm -rf "$app"
      echo "agent browser removed, with its config, token and Chrome profile"
    else
      echo "agent browser stopped and removed; its config and Chrome profile stay in $app (PURGE=1 deletes them)"
    fi
    echo "Host agents now get 'Laptop browser offline' and stop there."
    ;;
  reset)
    launchctl bootout "$domain/$label" 2>/dev/null || true
    rm -rf "$app/chrome-profile"
    echo "agent Chrome profile deleted (cookies, logins, history); make agent-browser-install starts the daemon again"
    ;;
  status)
    if launchctl print "$domain/$label" >/dev/null 2>&1; then
      launchctl print "$domain/$label" | grep -E '^\s*(state|pid|last exit code) =' || true
    else
      echo "launchd: not loaded (make agent-browser-install)"
    fi
    if [ -f "$app/agent_browser.py" ]; then
      "$python" -I "$app/agent_browser.py" show || true
    else
      "$python" -I "$here/agent_browser.py" show || true
    fi
    ;;
  *)
    echo "usage: agent-browser.sh install|uninstall|status|reset" >&2
    exit 2
    ;;
esac
