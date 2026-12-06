#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

python dla_circle.py \
  --fps 0 \
  --steps-per-frame 200000 \
  --numba \
  --auto-tune-numba-chunk \
  --no-render \
  --bench \
  --bench-interval 5 \
  "$@"
