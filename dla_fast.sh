#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

exec python dla_circle.py \
  --numba --n-walkers 64 \
  --dynamic-spawn --dynamic-spawn-margin 4 \
  --steps-per-frame 200000 \
  --fps 0 \
  --auto-tune-numba-chunk \
  --color --palette-mode random \
  --render-mode blit \
  "$@"
