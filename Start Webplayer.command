#!/bin/sh
set -eu

export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if [ "${1:-}" = '--terminal' ]; then
  exec python3 -B "$(dirname "$0")/prepare.py"
fi
exec python3 -B "$(dirname "$0")/prepare.py" --dashboard
