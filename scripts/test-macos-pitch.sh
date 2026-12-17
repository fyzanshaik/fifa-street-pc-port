#!/usr/bin/env bash
#
# test-macos-pitch.sh - offline behavioral tests for the opt-in pitch-state
# publish hook.
#
# Compiles src/agent_pitch_hook.cpp against the real ReXGlue hook/context
# headers with a stub original sub_82A054B0 and a temporary stub
# agent_pitch_core.h for a controlled ring wrap, then
# checks opt-in parsing, O_EXCL multiwriter rejection, the shared-memory ring
# format, ring reuse, rejected-decode accounting, pre-original snapshot
# capture, and register preservation. No game data, built runtime, or game
# launch is used.
#
# Usage: scripts/test-macos-pitch.sh
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
HOOK_SRC="${ROOT}/Installer/recomp-template/src/agent_pitch_hook.cpp"
TEST_SRC="${ROOT}/Installer/recomp-template/test/agent_pitch_hook_test.cpp"
CXX="${CXX:-/usr/bin/clang++}"

SDK_INC="${ROOT}/ReXGlue/include"
SIMDE_INC="${ROOT}/ReXGlue/thirdparty/simde"
SPDLOG_INC="${ROOT}/ReXGlue/thirdparty/spdlog/include"
FMT_INC="${ROOT}/ReXGlue/thirdparty/fmt/include"
HOOK_HDR="${SDK_INC}/rex/hook.h"

for file in "${HOOK_SRC}" "${TEST_SRC}" "${HOOK_HDR}"; do
  [[ -f "${file}" ]] || { echo "missing required file: ${file}" >&2; exit 2; }
done
for dir in "${SIMDE_INC}" "${SPDLOG_INC}" "${FMT_INC}"; do
  [[ -d "${dir}" ]] || { echo "missing ReXGlue dependency headers: ${dir}" >&2; exit 2; }
done
command -v "${CXX}" >/dev/null 2>&1 || { echo "C++ compiler not found: ${CXX}" >&2; exit 2; }

BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "${BUILD_DIR}"' EXIT
mkdir -p "${BUILD_DIR}/src" "${BUILD_DIR}/relative"
cp "${HOOK_SRC}" "${BUILD_DIR}/src/agent_pitch_hook.cpp"
cat > "${BUILD_DIR}/src/agent_pitch_core.h" <<'EOF'
#pragma once

#include <cstdint>

namespace restreet::pitch {

struct Player {
  int32_t slot;
  int32_t team;
  float xyz[3];
};

struct Sample {
  uint32_t tick;
  uint32_t play_ticks;
  uint32_t phase;
  uint32_t paused;
  int32_t clock;
  float tick_fraction;
  int32_t score[2];
  int32_t attempted[2];
  int32_t completed[2];
  int32_t active[2];
  int32_t handler;
  int32_t candidate_team;
  int32_t candidate_slot;
  float ball[3];
  float vector32[3];
  uint32_t count;
  Player players[32];
};

bool Decode(const uint8_t* base, uint32_t address, Sample& out) noexcept;

}  // namespace restreet::pitch
EOF

BIN="${BUILD_DIR}/agent_pitch_hook_test"
echo ">>> Compiling pitch hook behavioral test..."
"${CXX}" -std=c++23 -fno-char8_t -DSPDLOG_FMT_EXTERNAL -Wall -Wextra -Werror -O2 \
  -isystem "${SDK_INC}" -isystem "${SIMDE_INC}" \
  -isystem "${SPDLOG_INC}" -isystem "${FMT_INC}" \
  -I "${BUILD_DIR}/src" \
  "${BUILD_DIR}/src/agent_pitch_hook.cpp" "${TEST_SRC}" -o "${BIN}"

echo ">>> Running disabled / non-exact opt-in fallback cases..."
env -u RESTREET_PITCH_FILE -u RESTREET_CAPTURE_ALLOW_PAUSE \
  "${BIN}" disabled "${BUILD_DIR}/unset.rspitch"

env -u RESTREET_PITCH_FILE RESTREET_CAPTURE_ALLOW_PAUSE=1 \
  "${BIN}" disabled "${BUILD_DIR}/unset-path.rspitch"

env RESTREET_PITCH_FILE= RESTREET_CAPTURE_ALLOW_PAUSE=1 \
  "${BIN}" disabled "${BUILD_DIR}/empty-path.rspitch"

missing_parent="${BUILD_DIR}/missing-parent/not-created.rspitch"
env RESTREET_PITCH_FILE="${missing_parent}" RESTREET_CAPTURE_ALLOW_PAUSE=1 \
  "${BIN}" disabled "${missing_parent}"

(
  cd "${BUILD_DIR}/relative"
  env RESTREET_PITCH_FILE=relative.rspitch RESTREET_CAPTURE_ALLOW_PAUSE=1 \
    "${BIN}" disabled "${BUILD_DIR}/relative/relative.rspitch"
)

env -u RESTREET_CAPTURE_ALLOW_PAUSE RESTREET_PITCH_FILE="${BUILD_DIR}/noallow.rspitch" \
  "${BIN}" disabled "${BUILD_DIR}/noallow.rspitch"

index=0
for value in "" "0" "true" "01" " 1" "1 " "2"; do
  path="${BUILD_DIR}/bad-pause-${index}.rspitch"
  env RESTREET_PITCH_FILE="${path}" RESTREET_CAPTURE_ALLOW_PAUSE="${value}" \
    "${BIN}" disabled "${path}"
  index=$((index + 1))
done

echo ">>> Running existing-file (O_EXCL multiwriter guard) case..."
env RESTREET_PITCH_FILE="${BUILD_DIR}/existing.rspitch" RESTREET_CAPTURE_ALLOW_PAUSE=1 \
  "${BIN}" blocked "${BUILD_DIR}/existing.rspitch"

echo ">>> Running enabled pitch-ring cases..."
env RESTREET_PITCH_FILE="${BUILD_DIR}/enabled.rspitch" RESTREET_CAPTURE_ALLOW_PAUSE=1 \
  "${BIN}" enabled "${BUILD_DIR}/enabled.rspitch"

# Validate the Python consumer against actual native output across slot zero.
PYTHONPATH="${SCRIPT_DIR}" python3 -B - "${BUILD_DIR}/enabled.rspitch" <<'PYTHON'
import sys
from restreet_env.pitch import history

for sample in history(sys.argv[1], 2, 1025):
    seed = 0x202 if sample["seq"] == 2 else 0x50000000 + sample["seq"]
    assert sample["tick"] == seed and sample["rejected"] == 2
    assert sample["attempted"] == [(seed >> 4) & 63, (seed >> 10) & 63]
    assert sample["ball"] == [1 + seed % 17, -2.5 - seed % 11, 0.5 + seed % 7]
    assert sample["players"][-1] == [
        31, 1, seed % 100 + 31 / 8, -31.5, ((seed >> 4) % 50) + 31 / 4]
PYTHON

echo ">>> Checking the production hook and snapshot decoder..."
"${CXX}" -std=c++23 -fno-char8_t -DSPDLOG_FMT_EXTERNAL -Wall -Wextra -Werror -O2 \
  -isystem "${SDK_INC}" -isystem "${SIMDE_INC}" \
  -isystem "${SPDLOG_INC}" -isystem "${FMT_INC}" \
  -c "${HOOK_SRC}" -o "${BUILD_DIR}/agent_pitch_hook_real.o"
"${CXX}" -std=c++23 -O2 -Wall -Wextra -Werror \
  -I "${ROOT}/Installer/recomp-template/src" \
  "${ROOT}/Installer/recomp-template/test/agent_pitch_test.cpp" -o "${BUILD_DIR}/decode"
"${BUILD_DIR}/decode"
echo "OK   pitch hook and decoder tests passed"
