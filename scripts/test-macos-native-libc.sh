#!/usr/bin/env bash
#
# test-macos-native-libc.sh - offline behavioral tests for the opt-in native
# memcpy/memset/memmove hooks.
#
# Compiles src/native_libc_hooks.cpp against the real ReXGlue hook/context
# headers with stub original __imp__sub_* bodies, then checks opt-in parsing,
# range/alias/MMIO/wrap rejection, overlap handling, r3 preservation, and the
# disabled fallback path. No game data, built runtime, or game launch is used.
#
# Usage: scripts/test-macos-native-libc.sh
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
HOOK_SRC="${ROOT}/Installer/recomp-template/src/native_libc_hooks.cpp"
CORE_SRC="${ROOT}/Installer/recomp-template/src/native_libc_hooks_core.h"
TEST_SRC="${ROOT}/Installer/recomp-template/test/native_libc_hooks_test.cpp"
CXX="${CXX:-/usr/bin/clang++}"

SDK_INC="${ROOT}/ReXGlue/include"
SIMDE_INC="${ROOT}/ReXGlue/thirdparty/simde"
SPDLOG_INC="${ROOT}/ReXGlue/thirdparty/spdlog/include"
FMT_INC="${ROOT}/ReXGlue/thirdparty/fmt/include"
HOOK_HDR="${SDK_INC}/rex/hook.h"

for file in "${HOOK_SRC}" "${CORE_SRC}" "${TEST_SRC}" "${HOOK_HDR}"; do
  [[ -f "${file}" ]] || { echo "missing required file: ${file}" >&2; exit 2; }
done
for dir in "${SIMDE_INC}" "${SPDLOG_INC}" "${FMT_INC}"; do
  [[ -d "${dir}" ]] || { echo "missing ReXGlue dependency headers: ${dir}" >&2; exit 2; }
done
command -v "${CXX}" >/dev/null 2>&1 || { echo "C++ compiler not found: ${CXX}" >&2; exit 2; }

BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "${BUILD_DIR}"' EXIT
BIN="${BUILD_DIR}/native_libc_hooks_test"

echo ">>> Compiling native libc hooks behavioral test..."
"${CXX}" -std=c++23 -fno-char8_t -DSPDLOG_FMT_EXTERNAL -Wall -Wextra -Werror -O2 \
  -isystem "${SDK_INC}" -isystem "${SIMDE_INC}" \
  -isystem "${SPDLOG_INC}" -isystem "${FMT_INC}" \
  "${HOOK_SRC}" "${TEST_SRC}" -o "${BIN}"

echo ">>> Running enabled native-libc hooks cases..."
REX_NATIVE_LIBC_HOOKS=1 "${BIN}" enabled

echo ">>> Running disabled / non-exact opt-in fallback cases..."
env -u REX_NATIVE_LIBC_HOOKS "${BIN}" disabled "unset"
for value in "" "0" "true" "10" " 1" "1 " "01" "2"; do
  REX_NATIVE_LIBC_HOOKS="${value}" "${BIN}" disabled "value=${value}"
done

echo "OK   native libc hook tests passed"
