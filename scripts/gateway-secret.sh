#!/usr/bin/env bash
# Laptop-side: store one model provider key for the model gateway (docs/setup/model-gateway.md) root-only on the
# host, in /srv/agent/secrets/model-gateway/<name> (0600; the agent user can't read it). The key never crosses SSM
# in the clear: root on the host and this script agree on a key by Diffie-Hellman (host/rootlib/ra_common/sealed.py,
# loaded from this checkout; RFC 3526 group 14, as make app-secret), the key is sealed with it, and only the public
# values and the ciphertext go through SSM Run Command (whose parameters stay in SSM's history). Root checks the
# name against host/gateway/models.json, stores the key and restarts the gateway.
# The key comes from FILE, or is asked for here (hidden) when FILE is empty.
# Usage: gateway-secret.sh <aws-cli> <region> <instance-id> <name> [file]
set -euo pipefail
python=$("$(dirname "$0")/dev-python.sh")

aws=$1 region=$2 id=$3 name=$4 file=${5:-}
export AWS_PAGER=""   # AWS CLI v2 pages terminal output by default; these calls must not wait for less
[[ "$name" =~ ^[a-z][a-z0-9_]{2,39}$ ]] || { echo "error: NAME must be a key name from host/gateway/models.json (e.g. openai_api_key)" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
if [ -n "$file" ]; then
  [ -f "$file" ] || { echo "error: FILE '$file' doesn't exist" >&2; exit 1; }
  value=$(cat "$file")
else
  read -rsp "Value of $name (hidden; Enter when done): " value
  echo
fi
[ -n "$value" ] || { echo "error: empty key" >&2; exit 1; }

GATEWAY_SECRET=$value "$python" -I - "$here" "$aws" "$region" "$id" "$name" <<'PY'
import os, subprocess, sys

here, aws, region, iid, name = sys.argv[1:]
value = os.environ.pop("GATEWAY_SECRET").strip()
sys.path.insert(0, f"{here}/../host/rootlib")
from ra_common import Refused, sealed  # noqa: E402 (the repo's copy)

DOMAIN = b"ra-gateway-secret/v1"  # host/lib/gateway/model_gateway.py SEAL_DOMAIN


def host(cmd):
    r = subprocess.run([f"{here}/ssm-exec.sh", aws, region, iid, cmd], stdout=subprocess.PIPE, text=True)
    if r.returncode != 0:
        sys.exit(f"gateway-secret: `agentctl gateway {cmd.split()[2]}` failed on the host. See the error above.")
    return r.stdout.strip()


peer = "".join(host("/usr/local/bin/agentctl gateway transfer-key").split()[-1:])
private, public = sealed.keypair()
try:
    key = sealed.shared(private, peer, DOMAIN)
except Refused as e:
    sys.exit(f"error: unexpected answer from the host ({e})")
blob = sealed.seal(key, DOMAIN, name, value.encode())
print(host(f"/usr/local/bin/agentctl gateway secret {name} {public} {blob}"))
PY
