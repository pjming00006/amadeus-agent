#!/usr/bin/env bash
# Laptop side of the GPU model box, over SSM (no SSH, no inbound ports). The box must be running.
#   scripts/gpu-model/push.sh INSTANCE_ID setup      copy scripts/gpu-model to /opt/gpu-model/src and run
#                                                    setup.sh there in the background (gpu-model-setup unit)
#   scripts/gpu-model/push.sh INSTANCE_ID status     setup progress, vLLM state, health, today's hours
#   scripts/gpu-model/push.sh INSTANCE_ID benchmark  start benchmark.py in the background (gpu-model-benchmark)
#   scripts/gpu-model/push.sh INSTANCE_ID report     print the last benchmark report
#   scripts/gpu-model/push.sh INSTANCE_ID logs [vllm|setup|benchmark|idle] [LINES]
#                                                    the unit's journal on the box (default: vllm, 200 lines)
# Uses .venv/bin/aws (make dev) and scripts/ssm-exec.sh. Region: AWS_REGION, else us-west-2.
# shellcheck disable=SC2016 # the single-quoted commands expand on the box, not here
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
usage() { sed -n '2,9p' "$here/push.sh" >&2; exit 2; }
cd "$here/../.."
id=${1:-}
cmd=${2:-}
[ -n "$id" ] && [ -n "$cmd" ] || usage
aws=${AWS:-.venv/bin/aws}
region=${AWS_REGION:-us-west-2}
[ -x "$aws" ] || { echo "push.sh: no $aws: run make dev" >&2; exit 1; }
run() { scripts/ssm-exec.sh "$aws" "$region" "$id" "$@"; }

case "$cmd" in
  setup)
    project=$("$aws" ec2 describe-instances --instance-ids "$id" --region "$region" \
      --query 'Reservations[0].Instances[0].Tags[?Key==`Project`].Value | [0]' --output text)
    [[ "$project" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ && "$project" != None && "$region" =~ ^[a-z0-9-]+$ ]] || {
      echo 'Could not read the GPU project and region.' >&2
      exit 1
    }
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    COPYFILE_DISABLE=1 tar -C scripts -czf "$tmp/bundle.tgz" --exclude __pycache__ gpu-model
    b64=$(python3 -c 'import base64,sys; print(base64.b64encode(open(sys.argv[1],"rb").read()).decode())' "$tmp/bundle.tgz")
    sum=$(python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())' "$b64")
    run 'systemctl is-active --quiet gpu-model-setup && { echo "setup already running" >&2; exit 1; };
         rm -rf /opt/gpu-model/upload && install -d -m 0700 /opt/gpu-model/upload'
    chunk=16000
    for ((i = 0; i < ${#b64}; i += chunk)); do
      run "printf %s '${b64:i:chunk}' >>/opt/gpu-model/upload/bundle.b64"
    done
    run "set -e; cd /opt/gpu-model/upload
         [ \"\$(tr -d '\\n' <bundle.b64 | sha256sum | cut -d' ' -f1)\" = $sum ] || { echo 'upload corrupted' >&2; exit 1; }
         base64 -d bundle.b64 >bundle.tgz && rm -rf src.new && mkdir src.new && tar -xzf bundle.tgz -C src.new --no-same-owner
         rm -rf /opt/gpu-model/src && mv src.new/gpu-model /opt/gpu-model/src && cd / && rm -rf /opt/gpu-model/upload
         install -d -m 0755 /etc/gpu-model
         printf '%s\n' '{\"region\":\"$region\",\"parameter\":\"/$project/gpu-model/runtime-cap\"}' >/etc/gpu-model/runtime-settings.json
         systemctl reset-failed gpu-model-setup 2>/dev/null || true
         systemd-run --unit gpu-model-setup --description 'GPU model setup' /opt/gpu-model/src/setup.sh
         echo 'Setup started (downloads ~18 GB of weights). Check: push.sh $id status'"
    local_cap=$(run 'cd /opt/gpu-model/src && python3 -c "import gpu_settings as g; from pathlib import Path; p=g.ETC / \"settings.local.env\"; s=g.load((p,)); print(s.get(\"DAILY_CAP_HOURS\", \"default\"))"')
    local_cap=$(printf '%s' "$local_cap" | tr -d '[:space:]')
    if [[ "$local_cap" != default && ! "$local_cap" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
      echo 'GPU runtime override must be a non-negative number.' >&2
      exit 1
    fi
    "$aws" ssm put-parameter --name "/$project/gpu-model/runtime-default" --type String \
      --value "$local_cap" --overwrite --region "$region" >/dev/null
    ;;
  status)
    run 'for u in gpu-model-setup gpu-model-benchmark gpu-model-vllm nginx gpu-model-idle.timer; do
           printf "%s: %s\n" "$u" "$(systemctl is-active "$u" 2>/dev/null || true)"; done
         if curl -fsS -m 5 -o /dev/null http://127.0.0.1:18000/health 2>/dev/null; then echo "Health: ok"; else echo "Health: not ready"; fi
         python3 -c "import json; s=json.load(open(\"/var/lib/gpu-model/idle-state.json\")); print(\"Hours in past 24 h: %.2f\" % (s[\"run_seconds\"]/3600))" 2>/dev/null || true
         python3 -c "import json; s=json.load(open(\"/var/lib/gpu-model/vllm/kv-state.json\")); print(\"KV cache: %s, MAX_MODEL_LEN %s (%s)\" % (s.get(\"dtype\"), s.get(\"max_model_len\"), s.get(\"phase\"))); s.get(\"fallback\") and print(\"KV fallback: \" + s[\"fallback\"])" 2>/dev/null || true
         echo "--- setup log (last 15 lines)"
         if systemctl is-active --quiet gpu-model-setup; then journalctl -u gpu-model-setup -n 15 --no-pager -o cat 2>/dev/null || true
         else journalctl SYSLOG_IDENTIFIER=setup.sh -n 15 --no-pager -o cat 2>/dev/null || true; fi
         echo "--- vLLM log (last 10 lines)"; journalctl -u gpu-model-vllm -n 10 --no-pager -o cat 2>/dev/null || true'
    ;;
  benchmark)
    run 'systemctl is-active --quiet gpu-model-benchmark && { echo "benchmark already running" >&2; exit 1; }
         systemctl reset-failed gpu-model-benchmark 2>/dev/null || true
         systemd-run --unit gpu-model-benchmark --description "GPU model benchmark" /usr/bin/python3 /opt/gpu-model/bin/benchmark.py
         echo "Benchmark started (about 10-15 min, restarts vLLM twice). Then: push.sh '"$id"' report"'
    ;;
  report)
    run 'cat /var/lib/gpu-model/benchmark.txt 2>/dev/null || echo "No report yet."
         systemctl is-active --quiet gpu-model-benchmark && echo "(benchmark still running)" || true'
    ;;
  logs)
    unit=${3:-vllm}
    lines=${4:-200}
    [[ "$unit" =~ ^(vllm|setup|benchmark|idle)$ ]] || usage
    [[ "$lines" =~ ^[0-9]{1,5}$ ]] || usage
    # A finished setup's transient unit is gone ("Failed to open /run/systemd/transient/..."): its lines by name.
    run "if [ $unit = setup ] && ! systemctl is-active --quiet gpu-model-setup; then
           journalctl SYSLOG_IDENTIFIER=setup.sh -n $lines --no-pager -o short-iso 2>&1 || true
         else journalctl -u gpu-model-$unit -n $lines --no-pager -o short-iso 2>&1 || true; fi"
    ;;
  *) usage ;;
esac
