#!/usr/bin/env bash
# ExecStart of gpu-model-vllm.service (runs as the vllm user): vLLM's OpenAI-compatible server for MODEL.
# The API key comes from /etc/gpu-model/api-key (root 0600) through systemd LoadCredential and reaches
# vLLM as VLLM_API_KEY, never on the command line. Settings: settings.env (+ settings.local.env, + the
# benchmark's temporary /run/gpu-model/override.env). Request logging stays off (vLLM's default), so no
# prompt or reply text lands in the journal.
# shellcheck source-path=SCRIPTDIR
set -euo pipefail

GM=/opt/gpu-model
for f in /etc/gpu-model/settings.env /etc/gpu-model/settings.local.env /run/gpu-model/override.env; do
  # shellcheck source=settings.env
  if [ -f "$f" ]; then . "$f"; fi
done

key_file=${CREDENTIALS_DIRECTORY:?gpu-model: no credentials directory (LoadCredential)}/api-key
[ -s "$key_file" ] || { echo "gpu-model: empty API key: run setup.sh" >&2; exit 1; }
VLLM_API_KEY=$(<"$key_file")
export VLLM_API_KEY

model_dir=$GM/models/${MODEL//\//--}
[ -f "$model_dir/.verified" ] || { echo "gpu-model: $MODEL not downloaded and verified: run setup.sh" >&2; exit 1; }
mapfile -t model_args <"$model_dir/.vllm-args"
read -r -a extra_args <<<"${EXTRA_VLLM_ARGS:-}"

exec "$GM/venv/bin/vllm" serve "$model_dir" \
  --host 0.0.0.0 --port "$MODEL_PORT" \
  --served-model-name "$SERVED_MODEL_NAME" \
  --max-model-len "$MAX_MODEL_LEN" \
  --gpu-memory-utilization "$GPU_MEMORY_UTILIZATION" \
  --kv-cache-dtype "$KV_CACHE_DTYPE" \
  --max-num-seqs "$MAX_NUM_SEQS" \
  "${model_args[@]}" "${extra_args[@]}"
