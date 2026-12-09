#!/usr/bin/env bash
# install-pre-push.sh DIR REPO [MODE]: puts the pre-push guard (pre-push next to this file) into the clone DIR of
# the repo REPO. Run as the agent user by agentctl: `agentctl clone` (make repo-add, ra-repo --created) and
# `agentctl install` (every deploy, for each clone on root's repo list). Prints a line only when it changes
# something or skips; exit 0 unless DIR is unusable.
#
# - An older copy of the guard (ours, or the one hand-installed on 2026-12-03) is replaced.
# - A different pre-push hook is kept: moved to pre-push.local, which the guard runs after its check. If a
#   pre-push.local exists too, both are left alone and the guard isn't installed (warning).
# - Exempt repos get no guard; an earlier copy of it is removed there (and pre-push.local moved back).
set -euo pipefail

HOOK="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)/pre-push"

# Repos whose workflow pushes their main on purpose: no guard. The one list (agentctl clone/install).
#   remote-agent-memory  the legacy nightly memory backup. Explicit policy supplies its own target.
#   reading-companion    the owner's reading log (no code): its AGENTS.md has the agent commit and push
#                        main after every reading check-in.
EXEMPT=(remote-agent-memory reading-companion)

dir=${1:?usage: install-pre-push.sh DIR REPO}
repo=${2:?usage: install-pre-push.sh DIR REPO}
name=${repo#*/}
mode=${3:-}

say() { printf 'pre-push guard: %s\n' "$*"; }

trace_vault_guard() {
  local outcome=ok
  if [ "$1" -ne 0 ]; then outcome=error; fi
  python3 -I "${HOOK%/*}/../tracing/tracing.py" action agentctl vault.hook.reconcile "$outcome" \
    </dev/null >/dev/null 2>&1 || true
}
if [[ "$mode" = enabled || "$mode" = disabled ]]; then
  trap 'trace_vault_guard "$?"' EXIT
fi

# The guard or the hand-installed hook it replaces (same refusal message).
ours() { grep -qF -e "remote-agent pre-push guard" -e "Push an agent/* branch and open a PR." -- "$1" 2>/dev/null; }

exempt() {
  local e
  case "$mode" in
    enabled|memory) return 0 ;;
    disabled|guarded) return 1 ;;
  esac
  for e in "${EXEMPT[@]}"; do [ "${name,,}" = "$e" ] && return 0; done
  return 1
}

common=$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) ||
  { echo "pre-push guard: $dir is not a git clone; skipped" >&2; exit 1; }
if [ "$mode" = enabled ]; then
  if [ "$(git -C "$dir" rev-parse --is-inside-work-tree --show-prefix)" != true ]; then
    echo "pre-push guard: vault.clone_path must be the root of the clone" >&2
    exit 1
  fi
  origin=$(git -C "$dir" config --get remote.origin.url || true)
  case "${origin,,}" in
    "git@github.com:${repo,,}" | "ssh://git@github.com/${repo,,}" | "https://github.com/${repo,,}" | \
    "git@github.com:${repo,,}.git" | "ssh://git@github.com/${repo,,}.git" | "https://github.com/${repo,,}.git") ;;
    *) echo "pre-push guard: vault clone_path must point to a clone of vault.repo" >&2; exit 1 ;;
  esac
fi
hooks=$common/hooks
hook=$hooks/pre-push
mkdir -p "$hooks"

if exempt; then
  if [ -f "$hook" ] && ours "$hook"; then
    rm -f -- "$hook"
    if [ -e "$hook.local" ] || [ -L "$hook.local" ]; then mv -f -- "$hook.local" "$hook"; fi
    say "removed from $name (exempt: it pushes its main on purpose)"
  fi
  exit 0
fi

if [ -n "$(git -C "$dir" config --get core.hooksPath || true)" ]; then
  echo "pre-push guard: warning: $name sets core.hooksPath, so git won't run .git/hooks/pre-push there" >&2
fi

if { [ -e "$hook" ] || [ -L "$hook" ]; } && ! ours "$hook"; then
  if [ -e "$hook.local" ] || [ -L "$hook.local" ]; then
    echo "pre-push guard: warning: $name has its own pre-push and a pre-push.local; left both, guard NOT installed" >&2
    exit 0
  fi
  mv -- "$hook" "$hook.local"
  say "kept $name's own pre-push as pre-push.local (runs after the guard)"
fi

if [ -f "$hook" ] && [ ! -L "$hook" ] && [ -x "$hook" ] && cmp -s -- "$HOOK" "$hook"; then
  exit 0
fi
tmp=$(mktemp "$hooks/.pre-push.XXXXXX")
cp -- "$HOOK" "$tmp"
chmod 755 "$tmp"
mv -f -- "$tmp" "$hook"
say "installed in $name (refuses pushes to main/master)"
