#!/usr/bin/env bash
# M6-S10 CI entry: run the full benchmark suite and enforce the recorded gate.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  if [ -x "$REPO/.venv/bin/python" ]; then
    PY="$REPO/.venv/bin/python"
  else
    PY="python3"
  fi
fi
export PYTHONPATH="$REPO/python/src${PYTHONPATH:+:$PYTHONPATH}"
OUT="${KEEL_BENCH_OUT:-$REPO/bench/last-report.json}"
"$PY" -m keel bench \
  --suite "$REPO/bench" \
  --out "$OUT" \
  --check "$REPO/bench/baseline.json" \
  "$@"

if [ "${KEEL_WORKLOADS_CI:-0}" = "1" ]; then
  WOUT="${KEEL_WORKLOADS_OUT:-$REPO/bench/workloads/last-report.json}"
  "$PY" -m keel bench \
    --workloads \
    --out "$WOUT" \
    --check "$REPO/bench/workloads/baseline.json"
fi
