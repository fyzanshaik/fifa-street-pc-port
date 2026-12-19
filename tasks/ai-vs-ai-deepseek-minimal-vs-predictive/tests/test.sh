#!/usr/bin/env bash
set -eu
task=$(cd "$(dirname "$0")/.." && pwd)
exec python3 "${EVAL_ROOT:-$task/../..}/scripts/verify-match-task.py" \
  --spec "$task" --session-dir "${SESSION_DIR:-/logs/agent}" \
  --reward-dir "${VERIFIER_DIR:-/logs/verifier}"
