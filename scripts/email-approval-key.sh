#!/usr/bin/env bash
# Laptop-side: create (or rotate) the HMAC key that signs Telegram approvals for emails to people off
# the ra-email allowlist. The laptop and root on the host agree on it by Diffie-Hellman (RFC 3526 group
# 14; the code is ra-email's dh_keypair/dh_key, loaded from this checkout, stdlib only): only public
# values cross SSM Run Command, whose parameters and output stay in SSM's command history and on the
# host's SSM agent disk. Root writes the key to /srv/agent/secrets/approval.key (`ra-email
# --new-approval-key`, refused for the agent user); this script stores it as a SecureString only the
# wake-bot Lambda may read (the host role is denied it, terraform/modules/wake-bot/chat.tf). It's never
# shown, put in argv, or left on disk here.
#
# `make email-approval-key` rotates the Telegram webhook secret first (the host could read it before
# that Deny existed; with it, a forged tap would be signed).
#
# Usage: email-approval-key.sh <aws-cli> <region> <instance-id> <wake-secrets-prefix>
set -euo pipefail
python=$("$(dirname "$0")/dev-python.sh")

aws=$1 region=$2 id=$3 prefix=$4
export AWS_PAGER=""   # AWS CLI v2 pages terminal output by default; these calls must not wait for less
[ -n "$prefix" ] || { echo "error: wake bot not deployed yet (run make apply)" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)

tmp=$(umask 077; mktemp)
trap 'rm -f "$tmp"' EXIT
"$python" -I - "$here" "$aws" "$region" "$id" "$prefix/email-approval-key" "$tmp" <<'PY'
import importlib.machinery, importlib.util, json, subprocess, sys

here, aws, region, iid, name, out = sys.argv[1:]
sys.path.insert(0, f"{here}/../host/rootlib")
import ra_common  # noqa: E402,F401 (the repo's copy: the tool's loader uses it, not /usr/local/lib)
loader = importlib.machinery.SourceFileLoader("ra_email", f"{here}/../host/bin/ra-email")
spec = importlib.util.spec_from_loader("ra_email", loader)
ra = importlib.util.module_from_spec(spec)
loader.exec_module(ra)

private, public = ra.dh_keypair()
r = subprocess.run([f"{here}/ssm-exec.sh", aws, region, iid, f"/usr/local/bin/ra-email --new-approval-key {public}"],
                   stdout=subprocess.PIPE, text=True)
peer = "".join(r.stdout.split())
if r.returncode != 0 or not peer:
    sys.exit("error: the host couldn't make a key. Is it running with this version deployed (/deploy)?")
try:
    key = ra.dh_key(private, peer)
except ra.Refused as e:
    sys.exit(f"error: unexpected answer from the host ({e})")
with open(out, "w") as f:
    json.dump({"Name": name, "Type": "SecureString", "Overwrite": True, "Value": key}, f)
PY
"$aws" --region "$region" ssm put-parameter --cli-input-json "file://$tmp" >/dev/null ||
  { echo "error: could not store $prefix/email-approval-key; run this again (the host has a new key now)" >&2; exit 1; }
echo "stored $prefix/email-approval-key (Lambda-only) and /srv/agent/secrets/approval.key on the host (root only)"
echo "Approvals tapped before this no longer work; ask the agent to propose those emails again."
