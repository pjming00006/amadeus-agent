#!/usr/bin/env bash
# Laptop-side (on the Mac that runs the home proxy): pair the agent host with this Mac's home-line proxy and,
# with an auth key, join the host to the owner's tailnet (README "Home line").
#  1. Root on the host and this script agree on a key by Diffie-Hellman (ra_common/sealed.py, loaded from this
#     checkout; RFC 3526 group 14, as make email-approval-key). Only public values and ciphertext cross SSM Run
#     Command, whose parameters and output stay in SSM's history.
#  2. Both sides derive the proxy token from it; the Tailscale auth key (asked here, hidden) goes sealed.
#     `ra-homeline --setup` stores both root-only in /srv/agent/secrets/home-line/ (never in SSM, ~ or the repo).
#  3. `agentctl homeline` on the host installs Tailscale, joins as tag:ra-host (shields up, no DNS or routes),
#     deletes the used auth key and gives the browser its config.
#  4. The Mac proxy's config (this Mac's Tailscale address, the host's, the token) goes to
#     ~/Library/Application Support/remote-agent-home-proxy/config.json (0600). Then: make home-proxy-install.
#  5. The same for the laptop agent browser (laptop/agent-browser, its own token from the same key, port 8788):
#     ~/Library/Application Support/remote-agent-agent-browser/config.json. Then: make agent-browser-install.
# MAC_IP= overrides this Mac's Tailscale address, PORT= the proxy port (8787).
# Usage: home-line-setup.sh <aws-cli> <region> <instance-id>
set -euo pipefail
python=$("$(dirname "$0")/dev-python.sh")

aws=$1 region=$2 id=$3
export AWS_PAGER=""   # AWS CLI v2 pages terminal output by default; these calls must not wait for less
here=$(cd "$(dirname "$0")" && pwd)
ts=$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)
mac_ip=${MAC_IP:-$("$ts" ip -4 2>/dev/null | head -n1 || true)}
port=${PORT:-8787}
[ -n "$mac_ip" ] || { echo "error: Tailscale isn't connected on this Mac (open the Tailscale app, or set MAC_IP=)" >&2; exit 1; }

echo "This Mac's Tailscale address: $mac_ip (proxy port $port)"
read -rsp "Tailscale auth key for the host (tskey-auth-..., tagged tag:ra-host; Enter if the host already joined): " key
echo
HOME_LINE_AUTH_KEY=$key "$python" -I - "$here" "$aws" "$region" "$id" "$mac_ip" "$port" <<'PY'
import importlib.machinery, importlib.util, os, re, subprocess, sys

here, aws, region, iid, mac_ip, port = sys.argv[1:]
auth = os.environ.pop("HOME_LINE_AUTH_KEY", "").strip()
sys.path.insert(0, f"{here}/../host/rootlib")
from ra_common import Refused, sealed  # noqa: E402 (the repo's copy)
loader = importlib.machinery.SourceFileLoader("ra_homeline", f"{here}/../host/bin/ra-homeline")
spec = importlib.util.spec_from_loader("ra_homeline", loader)
ra = importlib.util.module_from_spec(spec)
loader.exec_module(ra)

if auth and not re.fullmatch(r"tskey-[A-Za-z0-9_-]{10,200}", auth):
    sys.exit("error: that doesn't look like a Tailscale auth key (tskey-...)")


def host(cmd):
    r = subprocess.run([f"{here}/ssm-exec.sh", aws, region, iid, cmd], stdout=subprocess.PIPE, text=True)
    if r.returncode != 0:
        sys.exit(f"error: the host refused `{cmd.split()[0]} {cmd.split()[1]}` (is this version deployed? see above)")
    return r.stdout.strip()


peer = "".join(host("/usr/local/bin/ra-homeline --transfer-key").split()[-1:])
private, public = sealed.keypair()
try:
    key = sealed.shared(private, peer, ra.SETUP_DOMAIN)
except Refused as e:
    sys.exit(f"error: unexpected answer from the host ({e})")
token = sealed.derive(key, ra.TOKEN_PURPOSE)
blob = sealed.seal(key, ra.SETUP_DOMAIN, ra.AUTH_LABEL, auth.encode()) if auth else "-"
print(host(f"/usr/local/bin/ra-homeline --setup {public} {mac_ip} {port} {blob}"))
out = host("/usr/local/bin/agentctl homeline")
print(out)
m = re.search(r"host address: (\S+)", out)
if not m or not ra.tailnet_address(m.group(1)):
    sys.exit("error: the host isn't on the tailnet yet (see above); fix that, then run make home-line-setup again")
r = subprocess.run([sys.executable, "-I", f"{here}/../laptop/home-proxy/home_proxy.py", "configure", "--listen", mac_ip,
                    "--port", port, "--peer", m.group(1), "--token-stdin"], input=token + "\n", text=True)
if r.returncode != 0:
    sys.exit("error: couldn't write the Mac proxy's config")
r = subprocess.run([sys.executable, "-I", f"{here}/../laptop/agent-browser/agent_browser.py", "configure", "--listen",
                    mac_ip, "--port", str(ra.LAPTOP_PORT), "--peer", m.group(1), "--token-stdin"],
                   input=sealed.derive(key, ra.LAPTOP_TOKEN_PURPOSE) + "\n", text=True)
if r.returncode != 0:
    sys.exit("error: couldn't write the agent browser's config")
print("Next: make home-proxy-install (on this Mac), then send /homeline on in Telegram.")
print("Laptop agent browser (optional, docs/setup/laptop-browser.md): make agent-browser-install.")
PY
