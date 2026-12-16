#!/usr/bin/env bash
#
# macos-capture-benchmark.sh - compile and run the synthetic benchmark for the
# macOS opt-in guest-frame capture serialization path.
#
# Compares the exact pre-optimization two-pass stats/PPM encoder with the fused
# single-pass implementation on deterministic 1280x720 R8G8B8X8 frames. No
# ReXGlue SDK, generated guest code, game launch or rebuild is required.
#
# Usage: scripts/macos-capture-benchmark.sh
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
BENCH_SRC="${ROOT}/scripts/macos-capture-benchmark.cpp"
CXX="${CXX:-/usr/bin/clang++}"

[[ -f "${BENCH_SRC}" ]] || { echo "missing benchmark source: ${BENCH_SRC}" >&2; exit 2; }
command -v "${CXX}" >/dev/null 2>&1 || { echo "C++ compiler not found: ${CXX}" >&2; exit 2; }

BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "${BUILD_DIR}"' EXIT

echo ">>> Compiling macOS capture benchmark..."
"${CXX}" -std=c++23 -Wall -Wextra -Werror -O2 \
  -o "${BUILD_DIR}/macos-capture-benchmark" "${BENCH_SRC}"

echo ">>> Running macOS capture benchmark..."
"${BUILD_DIR}/macos-capture-benchmark"

echo "OK   macOS capture benchmark completed"
