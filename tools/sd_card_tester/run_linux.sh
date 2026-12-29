#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Prefer system /usr/bin/python3 (built with Xft/Fontconfig CJK anti-aliased fonts)
# over Conda/pyenv Python whose Tk is often compiled without Xft.
if [ -x /usr/bin/python3 ] && /usr/bin/python3 -c "import tkinter" >/dev/null 2>&1; then
    exec /usr/bin/python3 "$SCRIPT_DIR/sd_card_tester.py" "$@"
fi
exec python3 "$SCRIPT_DIR/sd_card_tester.py" "$@"
