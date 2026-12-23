#!/usr/bin/env bash
# Check and apply the same saved prod plan. Run from the current deploy checkout.
set -euo pipefail
python=$("$(dirname "$0")/dev-python.sh")

tf=$1 tf_dir=$2
allow=()
if [ "${ALLOW_HOST_TELEGRAM_ACCESS:-}" = 1 ]; then
  allow+=(--allow-access)
fi
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
plan="$tmp/tfplan"
"$tf" -chdir="$tf_dir" plan -input=false -out="$plan"
"$tf" -chdir="$tf_dir" show -json "$plan" |
  "$python" -I terraform/modules/deployer/check_host_telegram.py ${allow[@]+"${allow[@]}"}
read -r -p "Apply this plan? Type yes to continue. " answer
if [ "$answer" != yes ]; then
  echo "Apply cancelled." >&2
  exit 1
fi
"$tf" -chdir="$tf_dir" apply -input=false "$plan"
