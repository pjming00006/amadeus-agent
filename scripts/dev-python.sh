#!/usr/bin/env bash
# Print the checked interpreter for laptop scripts, even when called outside make.
set -euo pipefail
root=$(cd -P "$(dirname "$0")/.." && pwd -P)
pin=$(<"$root/.python-version")
python="$root/.venv/bin/python"

minor() {
  "$1" -I -S -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null
}

case ${1:-} in
  --find)
    # Setup only. An old .venv can be first on PATH, including under make.
    name="python$pin"
    IFS=: read -r -a dirs <<<"$PATH"
    if [ "$(uname -s)" = Darwin ]; then
      for prefix in /opt/homebrew /usr/local; do
        dirs+=("$prefix/bin" "$prefix/opt/python@$pin/bin")
      done
      install="brew install python@$pin"
    else
      install="sudo apt install $name $name-venv"
    fi
    for dir in "${dirs[@]}"; do
      [ "$dir" -ef "$root/.venv/bin" ] && continue
      candidate="${dir:-.}/$name"
      if [ -x "$candidate" ] && [ "$(minor "$candidate")" = "$pin" ]; then
        printf '%s\n' "$candidate"
        exit 0
      fi
    done
    echo "dev-setup: Python $pin is required. Run '$install'." >&2
    exit 1
    ;;
  --check-runner)
    # CI calls this before make prepends the venv to PATH.
    actual=$(minor python3) || actual=unavailable
    [ "$actual" = "$pin" ] || {
      echo "validate: runner python3 is $actual but .python-version requires $pin." >&2
      exit 1
    }
    exit 0
    ;;
esac

if [ ! -x "$python" ] || [ "$(minor "$python")" != "$pin" ]; then
  echo "dev-python: .venv needs Python $pin. Run 'make dev-code' or 'make dev'." >&2
  exit 1
fi
if [ "${1:-}" = --run ]; then
  shift
  exec "$python" -I "$@"
fi
printf '%s\n' "$python"
