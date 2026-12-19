#!/usr/bin/env bash
# Portable evaluation checks. No game, private recordings or external model calls.
set -euo pipefail
cd "$(dirname "$0")/.."
python="${PYTHON:-python3}"
"$python" scripts/restreet-bench-suite.py --check-only tasks/*/
for check in bench-suite match-task setup-match decision-model live-hud; do
  "$python" "scripts/test-$check.py"
done
# The other class benchmarks one specific ignored, machine-dependent recording.
"$python" scripts/test-football-actions.py SchemaTests CoordinateAndTransformTests \
  TrackerTests CompilerTests WarmupPromptTests VerifierTests
