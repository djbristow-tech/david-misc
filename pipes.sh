#!/usr/bin/env bash
# Run the 3D pipes screensaver, using the GPU when under WSL.
set -euo pipefail

# Run from the script's own folder so pyenv picks up its .python-version.
cd "$(dirname "$(readlink -f "$0")")"

# /dev/dxg exists only under WSL. An already-set GALLIUM_DRIVER wins.
if [[ -e /dev/dxg ]]; then
    export GALLIUM_DRIVER="${GALLIUM_DRIVER:-d3d12}"
fi

# AMD's D3D12 driver prints a harmless "Dropped Escape call" line at startup.
# Drop only that from stderr; grep ignores Ctrl+C so a traceback still gets out.
exec python pipes.py "$@" \
    2> >(trap '' INT; exec grep --line-buffered -v '^Dropped Escape call with ulEscapeCode : ' >&2)
