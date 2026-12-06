#!/usr/bin/env bash
# Telegram /deploy ships only what you merged on GitHub. The agent host can push to main (its deploy key
# has write access and a private repo on GitHub Free has no branch protection), so deploy.sh runs this
# before planning: every commit the deploy adds must have been made by GitHub itself (committer
# "GitHub <noreply@github.com>", signed with a web-flow key from web-flow.gpg). PR merges, squash and
# rebase merges and web edits are; anything pushed with git isn't. The App and the PR token have no
# Contents write, so only you can make such commits on main (the Merge button).
#
# Which commits are checked (git rev-list --first-parent, so a merge's PR side is what you reviewed):
#   target descends from last-sha          last-sha..target on the first-parent line. Every one, not just
#                                          the tip: a commit pushed to main becomes the first parent of
#                                          the next merge.
#   target is last-sha, or on its          the target itself (redeploy or rollback: what came before it
#   first-parent line                      was checked when last-sha was deployed)
#   no last-sha (first deploy)             the target itself
#
# Fails closed when main was rewritten. A force-push can drop last-sha from main; the next web merge's first
# parent is then a commit nobody checked, and comparing from last-sha would miss it. So with last-sha set:
#   last-sha isn't in the clone            fetch it from origin (and unshallow); still missing: refused (exit 3)
#   main doesn't contain last-sha          refused (exit 3): deploy from the laptop, then make deploy-mark
#   target neither descends from last-sha  refused (exit 3): a commit inside a merged PR, or a rollback off
#   nor is on its first-parent line        main's first-parent line
# deploy.sh tells ParameterNotFound (first deploy) from other SSM errors, so last-sha is empty only then.
#
# Offline on purpose: git verify against the vendored keys, no GitHub API call, token or rate limit, and
# nothing a commit can change (this file and the keys are in the deployer stack, laptop-applied).
#
# Usage: check-commits.sh <keyring> <target> [<last-sha> [<main>]]   (run inside the clone)
#   main      the branch the target is on (default origin/main)
#   ALLOWED   full SHAs you allowed from the laptop (make deploy-allow); they pass unsigned
# Exit 0: all good (prints what was checked). Exit 1: prints "<short> <subject>" per refused commit,
# newest first. Exit 2: setup error (printed). Exit 3: refused, main was rewritten or the target isn't on
# the first-parent line (prints the reason, then what to do).
set -euo pipefail

keyring=${1:?keyring} target=${2:?target} last=${3:-} main=${4:-origin/main}
LAPTOP="Review main, then deploy from the laptop (make deploy) and run make deploy-mark SHA=<sha>."
command -v gpg >/dev/null || { echo "gpg not found"; exit 2; }

GNUPGHOME=$(mktemp -d)
export GNUPGHOME
trap 'rm -rf "$GNUPGHOME"' EXIT
gpg --batch --quiet --import "$keyring" 2>/dev/null || { echo "can't import $keyring"; exit 2; }
# Trust exactly the primary keys in the keyring (the only keys this GNUPGHOME has).
trusted=$(gpg --batch --with-colons --list-keys 2>/dev/null | awk -F: '$1 == "pub" {p = 1; next} p && $1 == "fpr" {print $10; p = 0}')
[ -n "$trusted" ] || { echo "no keys in $keyring"; exit 2; }

# exit 3: why, then what to do.
rewritten() {
  printf '%s\n%s\n' "$1" "$LAPTOP"
  exit 3
}

if [ -z "$last" ]; then
  scope="the commit itself (first deploy)"
  commits=$target
else
  [[ "$last" =~ ^[0-9a-f]{40}$ ]] || rewritten "the last deploy in SSM isn't a commit hash."
  if ! git cat-file -e "$last^{commit}" 2>/dev/null; then
    # Not in the clone: fetch it with all of its history (a shallow clone can't tell ancestry).
    if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
      git fetch --quiet --unshallow origin 2>/dev/null || true
    fi
    git cat-file -e "$last^{commit}" 2>/dev/null || git fetch --quiet origin "$last" 2>/dev/null || true
  fi
  git cat-file -e "$last^{commit}" 2>/dev/null ||
    rewritten "main was rewritten: the last deploy (${last:0:7}) is gone from GitHub."
  git merge-base --is-ancestor "$last" "$main" ||
    rewritten "main was rewritten: it no longer contains the last deploy (${last:0:7})."
  if [ "$last" = "$target" ]; then
    scope="the commit itself (redeploy)"
    commits=$target
  elif git merge-base --is-ancestor "$last" "$target"; then
    scope="every commit since ${last:0:7}"
    commits=$(git rev-list --first-parent "$last..$target")
  elif git rev-list --first-parent "$last" | grep -xF "$target" >/dev/null; then
    # Keep reading after a match so git can finish writing under pipefail.
    scope="the commit itself (rollback)"
    commits=$target
  else
    printf '%s\n%s\n' "${target:0:7} isn't on main's first-parent line before the last deploy (${last:0:7})." \
      "Pick a merge commit on main (/deploy lists them), or deploy from the laptop (make deploy)."
    exit 3
  fi
fi

refused=()
for c in $commits; do
  if [[ " ${ALLOWED:-} " == *" $c "* ]]; then
    continue
  fi
  # %G?: G good, U good (key not ultimately trusted: expected, nothing is), Y good but the key has
  # expired since (the 2017 key), X good but the signature has expired. B/R/E/N: refused.
  # (\x1f, not a tab: read would merge the empty fields of an unsigned commit.)
  IFS=$'\x1f' read -r status primary committer <<<"$(git log -1 --format='%G?%x1f%GP%x1f%cn <%ce>' "$c")"
  if [[ "$status" =~ ^[GUXY]$ ]] && grep -qxF "$primary" <<<"$trusted" && [ "$committer" = "GitHub <noreply@github.com>" ]; then
    continue
  fi
  refused+=("$(git log -1 --format='%h %s' --abbrev=7 "$c")")
done

if [ "${#refused[@]}" -gt 0 ]; then
  printf '%s\n' "${refused[@]}"
  exit 1
fi
echo "Merged on GitHub: $scope"
