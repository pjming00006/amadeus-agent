#!/usr/bin/env bash
# Sets up (or updates) the GPU model box: run as root on a fresh Ubuntu 24.04 x86_64 g6.xlarge.
# From the laptop: scripts/gpu-model/push.sh INSTANCE_ID setup (copies this directory to
# /opt/gpu-model/src and runs this script there as the gpu-model-setup unit). Safe to run again: each
# step skips what is already in place.
#
# 1. settings: settings.env -> /etc/gpu-model/settings.env; /etc/gpu-model/settings.local.env is kept
# 2. NVIDIA driver (ubuntu-drivers, NVIDIA_DRIVER_BRANCH) unless one >= NVIDIA_DRIVER_MIN_MAJOR is loaded
# 3. vLLM in /opt/gpu-model/venv from vllm-requirements.txt (pip --require-hashes; rebuilt when the lock changes),
#    with FlashInfer's prebuilt kernels (flashinfer-cubin, flashinfer-jit-cache + flashinfer-jit-cache-sm89 for the
#    L4): KV_CACHE_DTYPE=fp8 needs them, as the box has no CUDA toolkit (nvcc) to compile them; checked against
#    the GPU's compute_cap (kv_plan.py kernels) and pip check
# 4. model files for MODEL, each sha256 checked (fetch_model.py, manifest in models/)
# 5. API key /etc/gpu-model/api-key (root 0600, made once; vLLM gets it through LoadCredential)
# 6. systemd: gpu-model-vllm.service (starts at boot), gpu-model-idle.timer (self-shutdown)
# A fresh driver needs a reboot: the script schedules it (shutdown -r +1) and vLLM starts after it.
# shellcheck source-path=SCRIPTDIR
set -euo pipefail

SRC=$(cd "$(dirname "$0")" && pwd)
GM=/opt/gpu-model
ETC=/etc/gpu-model
log() { printf 'gpu-model setup: %s\n' "$*"; }
die() { printf 'gpu-model setup: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root"
[ "$(uname -m)" = x86_64 ] || die "needs x86_64 (g6.xlarge), not $(uname -m)"
# shellcheck source=/dev/null
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = 24.04 ] || die "needs Ubuntu 24.04, not ${PRETTY_NAME:-unknown}"
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l

log "settings"
install -d -m 0755 "$ETC"
install -m 0644 "$SRC/settings.env" "$ETC/settings.env"
[ -f "$ETC/settings.local.env" ] ||
  printf '# Your overrides of settings.env (KEY=value lines). setup.sh never replaces this file.\n' >"$ETC/settings.local.env"
for f in "$ETC/settings.env" "$ETC/settings.local.env"; do
  # shellcheck source=settings.env
  . "$f"
done

[[ "$MODEL_PORT" =~ ^[1-9][0-9]{0,4}$ ]] && [ "$MODEL_PORT" -le 65535 ] && [ "$MODEL_PORT" != 18000 ] ||
  die "MODEL_PORT must be a TCP port other than the vLLM loopback port (18000)"

log "packages"
apt-get update -q
apt-get install -y -q python3-venv python3-dev python3-boto3 build-essential ubuntu-drivers-common curl nginx

reboot=0
major=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -n1 | cut -d. -f1 || true)
if [[ "$major" =~ ^[0-9]+$ ]] && [ "$major" -ge "$NVIDIA_DRIVER_MIN_MAJOR" ]; then
  log "NVIDIA driver $major already loaded"
else
  utils="nvidia-utils-${NVIDIA_DRIVER_BRANCH%-open}"
  if [ "$(dpkg-query -W -f='${Status}' "$utils" 2>/dev/null || true)" != "install ok installed" ]; then
    log "installing NVIDIA driver $NVIDIA_DRIVER_BRANCH"
    ubuntu-drivers install --gpgpu "nvidia:$NVIDIA_DRIVER_BRANCH"
    apt-get install -y -q "$utils"
  fi
  reboot=1
fi

log "user and directories"
id vllm >/dev/null 2>&1 || useradd --system --home-dir /var/lib/gpu-model/vllm --shell /usr/sbin/nologin vllm
install -d -m 0755 "$GM" "$GM/bin" "$GM/models" /var/lib/gpu-model /var/log/gpu-model
install -d -o vllm -g vllm -m 0750 /var/lib/gpu-model/vllm
install -m 0755 "$SRC/vllm-serve.sh" "$SRC/gpu_idle.py" "$SRC/fetch_model.py" "$SRC/benchmark.py" "$SRC/kv_plan.py" \
  "$GM/bin/"
install -m 0644 "$SRC/gpu_settings.py" "$GM/bin/"

if [ ! -s "$ETC/api-key" ]; then
  log "new API key in $ETC/api-key"
  (umask 077 && python3 -c 'import secrets; print(secrets.token_hex(32))' >"$ETC/api-key")
fi
chown root:root "$ETC/api-key"
chmod 0600 "$ETC/api-key"

log "authenticated model listener"
key=$(<"$ETC/api-key")
[[ "$key" =~ ^[a-f0-9]{64}$ ]] || die "invalid GPU model API key"
site=$(<"$SRC/nginx.conf")
site=${site//@MODEL_PORT@/$MODEL_PORT}
site=${site//@API_KEY@/$key}
(umask 077 && printf '%s\n' "$site" >"$ETC/nginx-site.new")
mv -f "$ETC/nginx-site.new" "$ETC/nginx-site.conf"
unset key site
ln -sfn "$ETC/nginx-site.conf" /etc/nginx/sites-enabled/gpu-model
rm -f /etc/nginx/sites-enabled/default
nginx -t

lock_sha=$(sha256sum "$SRC/vllm-requirements.txt" | cut -d' ' -f1)
if [ "$(cat "$GM/venv/.lock-sha256" 2>/dev/null || true)" != "$lock_sha" ]; then
  log "installing vLLM ($(grep -m1 '^vllm==' "$SRC/vllm-requirements.txt" | cut -d' ' -f1))"
  systemctl stop gpu-model-vllm.service 2>/dev/null || true
  rm -rf "$GM/venv"
  python3 -m venv "$GM/venv"
  "$GM/venv/bin/pip" install --quiet --no-cache-dir --require-hashes --only-binary :all: --no-deps \
    -r "$SRC/vllm-requirements.txt"
  echo "$lock_sha" >"$GM/venv/.lock-sha256"
else
  log "vLLM up to date"
fi
# fp8 needs the kernels for THIS GPU (nvidia-smi's compute_cap; flashinfer-jit-cache-sm89 on the L4): pip check's
# "requires flashinfer-jit-cache-smXX" means they're missing, whatever else is installed.
pip_check=$("$GM/venv/bin/pip" check 2>&1) || { printf '%s\n' "$pip_check"; log "warning: pip check found problems (above)"; }
kernels=$(/usr/bin/python3 "$GM/bin/kv_plan.py" kernels 2>&1) || true
arch=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -n1 || true)
if grep -q 'requires flashinfer-jit-cache-sm' <<<"$pip_check"; then
  log "warning: FlashInfer has no kernels for this GPU (pip check: $(grep -m1 -o 'requires flashinfer-jit-cache-sm[0-9a-z]*' <<<"$pip_check")): KV_CACHE_DTYPE=fp8 can't run, it falls back to auto (kv_plan.py)"
elif [ "$kernels" = ok ]; then
  log "FlashInfer prebuilt kernels for this GPU (compute_cap ${arch:-unknown}) installed: KV_CACHE_DTYPE=fp8 can run"
else
  log "warning: $kernels: KV_CACHE_DTYPE=fp8 can't run, it falls back to auto (kv_plan.py)"
fi
# New kernels or settings: a failed fp8 start is tried again. As the vllm user: the state is in its directory.
runuser -u vllm -- /usr/bin/python3 "$GM/bin/kv_plan.py" reset

log "model $MODEL"
/usr/bin/python3 "$GM/bin/fetch_model.py" "$SRC/models"

log "systemd units"
install -m 0644 "$SRC"/systemd/gpu-model-vllm.service "$SRC"/systemd/gpu-model-idle.service \
  "$SRC"/systemd/gpu-model-idle.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable nginx.service gpu-model-vllm.service gpu-model-idle.timer
if [ "$reboot" = 1 ]; then
  log "done; rebooting in 1 minute to load the NVIDIA driver. vLLM starts after the reboot."
  shutdown -r +1
else
  systemctl restart gpu-model-vllm.service
  systemctl restart nginx.service
  systemctl start gpu-model-idle.timer
  log "done; vLLM is starting (a few minutes): push.sh INSTANCE_ID status"
fi
