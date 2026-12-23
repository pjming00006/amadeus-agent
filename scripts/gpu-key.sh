#!/usr/bin/env bash
# Laptop-side: hand the GPU box's vLLM API key (/etc/gpu-model/api-key, made by scripts/gpu-model/setup.sh) to the
# host's model gateway as vllm_api_key (docs/setup/gpu-model.md "Give the gateway the key"), without it ever being
# printed, reaching this laptop, or crossing SSM in the clear. The same sealed path as `make gateway-secret`
# (host/rootlib/ra_common/sealed.py, domain ra-gateway-secret/v1), with the box as the sender:
#   1. the host's root makes a Diffie-Hellman key pair and prints its public value (agentctl gateway transfer-key);
#   2. root on the box (SSM Run Command) gets that public value plus a copy of sealed.py from this checkout, makes
#      its own key pair, seals the key file's contents with the shared key and prints only its public value and
#      the sealed blob;
#   3. the host's root opens it with its private value (agentctl gateway secret vllm_api_key ...), stores it
#      root-only and restarts the gateway.
# Only public values, this checkout's code and ciphertext go through SSM (whose parameters and output stay in its
# history). The box must be running (sudo ra-gpu start --wait on the host, or the EC2 console).
# Usage: gpu-key.sh <aws-cli> <region> <host-instance-id> <gpu-instance-id>
set -euo pipefail
python=$("$(dirname "$0")/dev-python.sh")

aws=$1 region=$2 host_id=$3 box_id=$4
export AWS_PAGER=""
[[ "$box_id" =~ ^i-[0-9a-f]{8,17}$ ]] || { echo "error: not an instance id: '$box_id'" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)

"$python" -I - "$here" "$aws" "$region" "$host_id" "$box_id" <<'PY'
import base64, re, subprocess, sys

here, aws, region, host_id, box_id = sys.argv[1:]
sys.path.insert(0, f"{here}/../host/rootlib")
from ra_common import Refused, sealed  # noqa: E402,F401 (the repo's copy; checks the host's answer below)

DOMAIN = "ra-gateway-secret/v1"  # host/lib/gateway/model_gateway.py SEAL_DOMAIN
NAME = "vllm_api_key"
KEY_FILE = "/etc/gpu-model/api-key"
HEX = re.compile(r"[0-9a-f]{1,600}").fullmatch
with open(f"{here}/../host/rootlib/ra_common/sealed.py", encoding="utf-8") as f:
    SEALED = f.read()


def ssm(iid, cmd, what):
    r = subprocess.run([f"{here}/ssm-exec.sh", aws, region, iid, cmd], stdout=subprocess.PIPE, text=True)
    if r.returncode != 0:
        sys.exit(f"error: {what} failed (see above)")
    return r.stdout.strip()


# Runs as root on the box with `python3 -I -c`: sealed.py's source from this checkout, behind a stand-in for its
# one import (ra_common.Refused). Prints "<public hex> <blob>", nothing else.
BOX = f"""
import sys, types
pkg = types.ModuleType("ra_common")
class Refused(Exception):
    pass
pkg.Refused = Refused
sys.modules["ra_common"] = pkg
sealed = types.ModuleType("ra_common.sealed")
exec(compile({SEALED!r}, "sealed.py", "exec"), sealed.__dict__)
try:
    value = open({KEY_FILE!r}, "rb").read().strip()
except OSError as e:
    sys.exit(f"can't read {KEY_FILE}: {{e.strerror}} (run scripts/gpu-model/push.sh <id> setup first)")
if not value:
    sys.exit("{KEY_FILE} is empty")
x, pub = sealed.keypair()
key = sealed.shared(x, sys.argv[1], {DOMAIN.encode()!r})
print(pub, sealed.seal(key, {DOMAIN.encode()!r}, {NAME!r}, value))
"""

peer = "".join(ssm(host_id, "/usr/local/bin/agentctl gateway transfer-key", "the host's transfer key").split()[-1:])
if not HEX(peer):
    sys.exit("error: unexpected answer from the host (is the model gateway change deployed?)")
prog = base64.b64encode(BOX.encode()).decode()
out = ssm(box_id, f"python3 -I -c \"$(printf %s '{prog}' | base64 -d)\" '{peer}'", "sealing the key on the GPU box")
parts = out.split()[-2:]
if len(parts) != 2 or not HEX(parts[0]) or not re.fullmatch(r"[A-Za-z0-9+/=]{48,4096}", parts[1]):
    sys.exit("error: unexpected answer from the GPU box")
print(ssm(host_id, f"/usr/local/bin/agentctl gateway secret {NAME} {parts[0]} {parts[1]}", "storing the key on the host"))
PY
