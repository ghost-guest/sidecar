#!/bin/sh
# skr installer (macOS / Linux)
#   sh install.sh            init + index + daemon + Claude Code hook
#   sh install.sh --vector   also set up the optional vector tier
#   sh install.sh --no-hook  skip Claude Code hook registration
set -e

DIR=$(cd "$(dirname "$0")" && pwd)
SRC="$DIR/src"
PY="${PYTHON:-python3}"
WITH_VECTOR=0
NO_HOOK=0
for a in "$@"; do
  case "$a" in
    --vector) WITH_VECTOR=1 ;;
    --no-hook) NO_HOOK=1 ;;
  esac
done

export PYTHONPATH="$SRC${PYTHONPATH:+:$PYTHONPATH}"

echo "== skr install =="
echo "source: $SRC"
"$PY" -m skr init
"$PY" -m skr index --no-mcp || true

if [ "$WITH_VECTOR" = "1" ]; then
  echo "== vector tier =="
  "$PY" -m skr setup-vector
  "$HOME/.skr/venv/bin/python" -m skr models install
  "$HOME/.skr/venv/bin/python" -m skr index --force --embed
fi

if [ "$NO_HOOK" = "0" ]; then
  "$PY" -m skr install claude
fi

"$PY" -m skr ensure || true
"$PY" -m skr doctor || true

echo
echo "done. optional: add to PATH ->  ln -s \"$DIR/bin/skr\" ~/.local/bin/skr"
echo "check:  $DIR/bin/skr status"
