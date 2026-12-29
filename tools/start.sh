#!/usr/bin/env bash
set -eu
dir="$(cd -- "$(dirname -- "$0")" && pwd)"
if [ -f "$dir/tools/rv1126b_gui.py" ]; then dir="$dir/tools"; fi
export PYTHONHOME=""
export PYTHONPATH=""
export PYTHONNOUSERSITE=1
export PYTHONUTF8=1
if [ -x "$dir/runtime/python/bin/python3" ]; then
  exec "$dir/runtime/python/bin/python3" -s -B "$dir/rv1126b_gui.py" "$@"
fi
exec /usr/bin/python3 -B "$dir/rv1126b_gui.py" "$@"
