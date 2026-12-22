#!/usr/bin/env bash
# Hide routine output on success and replay both streams on failure.
step=$1
shift
output=$(mktemp "${TMPDIR:-/tmp}/ra-validate.XXXXXXXX") || exit
trap 'rm -f "$output"' EXIT

if "$@" >"$output" 2>&1; then
    if [[ $step == unittest ]]; then
        awk '/^Ran [0-9]+ tests? in / { count = $2 }
             /^Warning: .* took [0-9.]+ s \(budget [0-9.]+ s\)$/ { print }
             /^RA_TEST_SUMMARY / { summary = $0 }
             END {
                 if (count != "") printf "validate ok: %s tests, 0 failures\n", count
                 else print "validate ok"
                 if (summary != "") print summary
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
