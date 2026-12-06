#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

exec python dla_circle.py \
  --render-mode blit \
  --numba \
  --fps 0 \
  --render-every 10 \
  --steps-per-frame 200000 \
  --color \
  --palette-mode random \
  --color-source spawn \
  --dynamic-spawn \
  "$@"
