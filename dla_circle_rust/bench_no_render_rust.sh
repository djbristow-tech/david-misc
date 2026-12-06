#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

ARGS=(
  --no-render
  --bench
  --bench-interval 5
  --steps-per-frame 200000
  "$@"
)

if command -v xvfb-run >/dev/null 2>&1; then
  xvfb-run -a ./rust-run.sh "${ARGS[@]}"
else
  echo "error: xvfb-run is required for headless Rust benchmarking." >&2
  echo "install it (e.g. Ubuntu/Debian: sudo apt-get install xvfb) and retry." >&2
  exit 1
fi
