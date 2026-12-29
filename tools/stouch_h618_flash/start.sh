#!/usr/bin/env bash
set -eu
dir="$(cd -- "$(dirname -- "$(realpath -- "$0")")" && pwd)"
cd -- "$dir"
export PYTHONHOME=""
export PYTHONPATH=""
export PYTHONNOUSERSITE=1
export PYTHONUTF8=1
if [ -x "$dir/bin/linux/python/bin/python3" ]; then
  exec "$dir/bin/linux/python/bin/python3" -s -B stouch_gui.py "$@"
fi
exec /usr/bin/python3 -B stouch_gui.py "$@"
