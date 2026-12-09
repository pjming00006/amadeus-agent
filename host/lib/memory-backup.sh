#!/usr/bin/env bash
# memory-backup.sh: nightly git backup of the shared agent memory (~/agent-memory) to a private
# GitHub repo. Run as the agent user by remote-agent-memory-backup.timer, or now with
# `sudo agentctl memory-backup`. Plain bash + git + rsync: no LLM.
#
# ~/agent-memory stays the live folder every agent reads and writes; it never becomes a git tree.
# The backup is a separate clone under ~/workspace (made by `sudo ra-repo` after the
# owner's Create, with a write deploy key in core.sshCommand). Each run:
#   1. checks the backup destination and updates the generated notes guidance in the memory README;
#   2. exits 0 with "remote not set up" when the clone doesn't exist yet;
#   3. fast-forwards the clone to origin/main (fails, never forces, when they diverged);
#   4. mirrors the memory folder into the clone (rsync --delete; .git, .gitignore and .migration/ kept
#      out) and writes the clone's .gitignore;
#   5. stages everything, unstages files that look like secrets (logged by name only), and commits
#      "sync YYYY-MM-DD: N changed" when anything changed;
#   6. pushes main when it is ahead of origin/main (also retries an earlier failed push). Never --force.
#      (This repo is exempt from the pre-push guard: EXEMPT in lib/git-hooks/install-pre-push.sh.)
# The last result goes to ~/.local/state/remote-agent/memory-backup.status (shown by `agentctl status`).
# Exit: 0 ok / nothing to do / not set up; 1 failure or a secret-like file was held back.
# RA_MEMORY_DIR / RA_MEMORY_BACKUP_DIR override the folders (tests).
set -euo pipefail

MEM=${RA_MEMORY_DIR:-$HOME/agent-memory}
REPO=${RA_MEMORY_BACKUP_DIR:-$HOME/workspace/remote-agent-memory}
STATE_DIR=$HOME/.local/state/remote-agent
STATUS=$STATE_DIR/memory-backup.status
RA_ROOT="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
BRANCH=main

export GIT_TERMINAL_PROMPT=0

log() { printf '[memory-backup] %s\n' "$*" >&2; }

# Records the outcome ("<iso time> <result>: <detail>") for agentctl status, logs it, exits.
finish() {
  local code=$1 result=$2 detail=$3
  mkdir -p "$STATE_DIR"
  printf '%s %s: %s\n' "$(date -Is)" "$result" "$detail" >"$STATUS.tmp" && mv "$STATUS.tmp" "$STATUS"
  log "$result: $detail"
  exit "$code"
}

g() { git -C "$REPO" "$@"; }

backup_trace_id=$(python3 -I "$RA_ROOT/lib/tracing/tracing.py" new-id) || backup_trace_id=
backup_action() {
  RA_TRACE_ID=$backup_trace_id python3 -I "$RA_ROOT/lib/tracing/tracing.py" action memory-backup "$@" || true
}

# Secret-looking content: private key blocks and well-known token formats. Deliberately simple.
SECRET_RE='-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|sk-ant-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9]{32,}|xox[abposr]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}|ya29\.[0-9A-Za-z_-]{20,}|[0-9]{8,10}:AA[A-Za-z0-9_-]{33}'

# --- 1. check the destination and reconcile the README in the live folder ------
policy=$(python3 -I "$RA_ROOT/lib/host_config.py" channel-policy) || {
  backup_action memory_backup.prepare error --reason invalid_switches
  finish 1 error "could not read the memory backup policy (see the service log)"
}
if [ "$(jq -r '.memory.backup' <<<"$policy")" = false ]; then
  backup_action memory_backup.prepare refused --reason backup_disabled
  finish 0 skipped "memory backup is disabled on this install"
fi
checkout=$(jq -r '.memory_backup_subdir // empty' <<<"$policy")
[ -z "$checkout" ] || REPO=$HOME/$checkout
TZ_NAME=$(jq -r '.memory.timezone // empty' <<<"$policy")
[ -d "$MEM" ] || finish 1 error "memory folder $MEM missing"
RA_TRACE_ID=$backup_trace_id python3 -I "$RA_ROOT/lib/agent_memory.py" "$MEM" "$REPO" ||
  finish 1 error "could not prepare the memory backup (see the service log)"

# --- 2. the clone ---------------------------------------------------------------
if [ ! -d "$REPO/.git" ] || ! g remote get-url origin >/dev/null 2>&1; then
  finish 0 skipped "remote not set up ($REPO is not a clone; create it with sudo ra-repo)"
fi

# --- 3. catch up with origin (fast-forward only) ----------------------------------
if ! timeout 120 git -C "$REPO" fetch -q origin 2>/dev/null; then
  finish 1 error "git fetch failed (network or deploy key?)"
fi
remote_ref=refs/remotes/origin/$BRANCH
has_remote=0
g rev-parse -q --verify "$remote_ref" >/dev/null && has_remote=1
if ! g rev-parse -q --verify HEAD >/dev/null; then
  # Empty clone (unborn branch): start main on origin's history if it has any.
  if [ "$has_remote" = 1 ]; then
    g checkout -q -f -B "$BRANCH" "$remote_ref"
  else
    g symbolic-ref HEAD "refs/heads/$BRANCH"
  fi
fi
current=$(g symbolic-ref -q --short HEAD || echo "(detached)")
[ "$current" = "$BRANCH" ] || finish 1 error "clone is on $current, not $BRANCH; fix it by hand"
if [ "$has_remote" = 1 ] && g rev-parse -q --verify HEAD >/dev/null; then
  if ! g merge-base --is-ancestor "$remote_ref" HEAD; then
    g merge -q --ff-only "$remote_ref" >/dev/null 2>&1 ||
      finish 1 error "local $BRANCH and origin/$BRANCH diverged; fix by hand (never force-pushed)"
  fi
fi

# --- 4. mirror the live folder -----------------------------------------------------
rsync -a --delete --exclude=/.git --exclude=/.gitignore --exclude=/.migration/ -- "$MEM/" "$REPO/"
cat >"$REPO/.gitignore" <<'EOF'
# Written by remote-agent's memory backup (host/lib/memory-backup.sh); edits are overwritten.
.migration/
.DS_Store
*.swp
*.swo
*~
*.tmp
.#*
EOF

# --- 5. stage, hold back secrets, commit ------------------------------------------
g add -A
held=()
while IFS= read -r -d '' f; do
  if grep -qE -- "$SECRET_RE" "$REPO/$f" 2>/dev/null; then
    held+=("$f")
    g reset -q -- "$f"
  fi
done < <(g diff --cached --name-only -z --diff-filter=AM)
if [ "${#held[@]}" -gt 0 ]; then
  log "refused to commit secret-looking file(s): ${held[*]} (remove the secret from $MEM)"
  backup_action memory_backup.commit refused --reason files_held
fi

committed=""
changed=$(g diff --cached --name-only | wc -l)
if [ "$changed" -gt 0 ]; then
  if [ -n "$TZ_NAME" ]; then
    today=$(TZ="$TZ_NAME" date +%F)
  else
    today=$(date +%F)
  fi
  msg="sync $today: $changed changed"
  g -c user.name=remote-agent -c "user.email=remote-agent@$(hostname)" -c commit.gpgsign=false \
    commit -q -m "$msg" || {
      rc=$?
      backup_action memory_backup.commit error --reason commit_failed
      exit "$rc"
    }
  backup_action memory_backup.commit ok
  committed=$msg
fi

# --- 6. push (fast-forward only) -----------------------------------------------------
pushed=0
if g rev-parse -q --verify HEAD >/dev/null; then
  if [ "$has_remote" = 0 ] || [ "$(g rev-list --count "$remote_ref..HEAD")" -gt 0 ]; then
    if ! timeout 120 git -C "$REPO" push -q origin "HEAD:refs/heads/$BRANCH" 2>/dev/null; then
      backup_action memory_backup.push error --reason push_failed
      finish 1 error "${committed:-no new changes}; git push failed (retried next run)"
    fi
    backup_action memory_backup.push ok
    pushed=1
  fi
fi

detail=${committed:-no changes}
[ "$pushed" = 0 ] || detail+=", pushed $(g rev-parse --short HEAD)"
if [ "${#held[@]}" -gt 0 ]; then
  finish 1 warning "$detail; held back secret-looking: ${held[*]}"
fi
finish 0 ok "$detail"
