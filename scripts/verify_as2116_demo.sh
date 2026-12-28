#!/bin/sh
# Run from any directory. Local is the default, DEMO requires an explicit --demo.
set -eu
exec uv run --script "$(dirname "$0")/verify_as2116.py" "$@"
