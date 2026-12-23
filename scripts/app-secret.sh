#!/usr/bin/env bash
# Laptop-side: store one secret of an app run by host/bin/ra-app in /srv/agent/secrets/apps/<app>/<name>
# (0600, owned by the app's user; the agent can't read it). The file never crosses SSM in the clear: the
# laptop agrees on a key with root on the host by Diffie-Hellman (ra-app's dh_keypair/dh_shared/seal_secret,
# loaded from this checkout, stdlib only; RFC 3526 group 14 as `make email-approval-key`), encrypts the file
# with it, and sends only the ciphertext (in pieces) through SSM Run Command, whose parameters stay in SSM's
# command history. Root checks the tag, the name against the manifest, size and JSON, and stores it.
# Usage: app-secret.sh <aws-cli> <region> <instance-id> <app> <name> <file>
set -euo pipefail
python=$("$(dirname "$0")/dev-python.sh")

aws=$1 region=$2 id=$3 app=$4 name=$5 file=$6
export AWS_PAGER=""   # AWS CLI v2 pages terminal output by default; these calls must not wait for less
[[ "$app" =~ ^[A-Za-z][A-Za-z0-9_-]{0,39}$ ]] || { echo "error: APP must be an app name (host/apps/<app>.json)" >&2; exit 1; }
[[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || { echo "error: NAME must be one of the manifest's secrets" >&2; exit 1; }
[ -f "$file" ] || { echo "error: FILE '$file' doesn't exist" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)

"$python" -IB - "$here" "$aws" "$region" "$id" "$app" "$name" "$file" <<'PY'
import importlib.machinery, importlib.util, secrets, subprocess, sys

here, aws, region, iid, app, name, file = sys.argv[1:]
sys.path.insert(0, f"{here}/../host/rootlib")
import ra_common  # noqa: E402 (the checkout's copy)
# agentctl install copies sandbox_net.py into ra_common on the host.
ra_common.__path__.append(f"{here}/../host/lib")
loader = importlib.machinery.SourceFileLoader("ra_app", f"{here}/../host/bin/ra-app")
spec = importlib.util.spec_from_loader("ra_app", loader)
ra = importlib.util.module_from_spec(spec)
loader.exec_module(ra)


def host(cmd):
    r = subprocess.run([f"{here}/ssm-exec.sh", aws, region, iid, cmd], stdout=subprocess.PIPE, text=True)
    if r.returncode != 0:
        sys.exit(f"error: the host refused `{cmd.split()[1]}` (is this version deployed? see above)")
    return r.stdout.strip()


with open(file, "rb") as f:
    data = f.read()
if len(data) > ra.MAX_CHUNK * ra.MAX_CHUNKS * 3 // 4 - 64:
    sys.exit("error: the file is too large for an app secret")
peer = "".join(host("/usr/local/bin/ra-app --transfer-key").split()[-1:])
private, public = ra.dh_keypair()
try:
    key = ra.dh_shared(private, peer)
except ra.Refused as e:
    sys.exit(f"error: unexpected answer from the host ({e})")
blob = ra.seal_secret(key, app, name, data)
tid = secrets.token_hex(8)
pieces = [blob[i:i + ra.MAX_CHUNK] for i in range(0, len(blob), ra.MAX_CHUNK)]
for i, piece in enumerate(pieces):
    host(f"/usr/local/bin/ra-app --secret-chunk {tid} {i} {piece}")
print(host(f"/usr/local/bin/ra-app --secret-commit {app} {name} {tid} {len(pieces)} {public}"))
PY
