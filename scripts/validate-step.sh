#!/usr/bin/env bash
# Keep a passing check's output out of the log. Replay both streams on failure.
step=$1
shift
output=$(mktemp "${TMPDIR:-/tmp}/ra-validate.XXXXXXXX") || exit
trap 'rm -f "$output"' EXIT

if "$@" >"$output" 2>&1; then
    if [[ $step == unittest ]]; then
        awk '/^Ran [0-9]+ tests? in / { count = $2 }
             END {
                 if (count != "") printf "validate ok: %s tests, 0 failures\n", count
                 else print "validate ok"
             }' "$output"
    else
        printf 'ok %s\n' "$step"
    fi
else
    status=$?
    printf 'validate: %s failed (exit %s)\n' "$step" "$status" >&2
    cat "$output" >&2
    exit "$status"
fi
