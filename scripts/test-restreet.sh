#!/usr/bin/env bash
# Offline prerequisites for a supervised session. Never forward --live.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ $# -gt 1 || "${1:-}" == -* ]]; then
  echo "Usage: bash scripts/test-restreet.sh [path/to/FIFA Street.app]" >&2
  exit 2
fi
export PYTHONDONTWRITEBYTECODE=1
for check in frame-capture virtual-input pitch; do
  bash "scripts/test-macos-$check.sh"
done
python3 scripts/test-macos-capture-verifier.py
python3 scripts/test-macos-agent-check.py
for check in pad observation session metrics scoreboard pitch pass-evidence pass duel tempo audio-windows; do
  echo "Checking $check"
  python3 "scripts/test-restreet-$check.py"
done
bash scripts/test-restreet-screen.sh
python3 scripts/run-macos-agent-check.py --app "${1:-build/macos/out/FIFA Street.app}"
