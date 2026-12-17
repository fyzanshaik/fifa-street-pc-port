#!/usr/bin/env bash
#
# test-macos-spin-option.sh - offline regression tests for the macOS builder's
# opt-in guest spin-sleep hook switch.
#
# Runs a temporary copy of scripts/build-macos.sh against fixture XEX2 modules,
# fixture supported hashes and stubbed tools. No real game data, SDK checkout,
# build or game launch is used.
#
# Covers: help text, ON/OFF validation, ON rejection of a FIFA_SUPPORTED_INPUTS
# override, ON accepting the script-local supported hashes, explicit OFF passed
# to CMake when the variable is unset (clearing a stale cached ON), and ON
# passed to CMake.
#
# Usage: scripts/test-macos-spin-option.sh
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
BUILD="${ROOT}/scripts/build-macos.sh"
VERIFY_SUPPORTED="${ROOT}/scripts/verify-supported-inputs.py"

PASSED=0
FAILED=0
ok()  { printf 'OK   %s\n' "$1"; PASSED=$((PASSED + 1)); }
bad() { printf 'FAIL %s\n' "$1"; FAILED=$((FAILED + 1)); }

TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT

expect() {
  local label="$1" want="$2" needle="$3"; shift 3
  if [[ "${1:-}" == "--" ]]; then shift; fi
  local out rc
  set +e
  out="$("$@" 2>&1)"
  rc=$?
  set -e
  if [[ "${rc}" -ne "${want}" ]]; then
    bad "${label} (exit ${rc}, wanted ${want})"
    printf '%s\n' "${out}" | sed 's/^/       /'
    return
  fi
  if [[ -n "${needle}" ]] && ! grep -qF -- "${needle}" <<<"${out}"; then
    bad "${label} (missing output: ${needle})"
    printf '%s\n' "${out}" | sed 's/^/       /'
    return
  fi
  ok "${label}"
}

FIXTURE_ROOT="${TMP}/fixture"
FIXTURE_SCRIPTS="${FIXTURE_ROOT}/scripts"
FIXTURE_GD="${TMP}/GameData"
TOOLS="${TMP}/tools"
mkdir -p "${FIXTURE_SCRIPTS}" \
  "${FIXTURE_ROOT}/Installer/recomp-template/recomp-templates/codegen" \
  "${FIXTURE_GD}/dlc/dlc_FootballCompEng/dlc/FootballCompEng" \
  "${TOOLS}"

cp "${BUILD}" "${FIXTURE_SCRIPTS}/build-macos.sh"
cp "${VERIFY_SUPPORTED}" "${FIXTURE_SCRIPTS}/verify-supported-inputs.py"
chmod +x "${FIXTURE_SCRIPTS}/build-macos.sh"
: > "${FIXTURE_ROOT}/Installer/recomp-template/recomp-templates/codegen/register_cpp.inja"

printf 'XEX2%s' "default" > "${FIXTURE_GD}/default.xex"
printf 'XEX2%s' "fifadll" > "${FIXTURE_GD}/fifadllzf.xex.dll"
printf 'XEX2%s' "compeng" \
  > "${FIXTURE_GD}/dlc/dlc_FootballCompEng/dlc/FootballCompEng/FootballCompEngzf.xex.dll"

python3 - "${FIXTURE_GD}" "${FIXTURE_SCRIPTS}/supported-macos-inputs.json" <<'PY'
import hashlib
import json
import os
import sys

gd, out = sys.argv[1], sys.argv[2]
rels = [
    "default.xex",
    "fifadllzf.xex.dll",
    "dlc/dlc_FootballCompEng/dlc/FootballCompEng/FootballCompEngzf.xex.dll",
]
modules = {}
for rel in rels:
    with open(os.path.join(gd, rel), "rb") as stream:
        modules[rel] = hashlib.sha256(stream.read()).hexdigest()
with open(out, "w", encoding="utf-8") as stream:
    json.dump({"schema": "restreet-macos-supported-inputs/1", "modules": modules}, stream)
PY
OVERRIDE_SPEC="${TMP}/override-supported.json"
cp "${FIXTURE_SCRIPTS}/supported-macos-inputs.json" "${OVERRIDE_SPEC}"

cat > "${TOOLS}/clang" <<'SH'
#!/usr/bin/env bash
case "${1:-}" in
  --version)    echo "Apple clang version 17.0.0 (clang-1700.0.0.0)" ;;
  -dumpversion) echo "17.0.0" ;;
esac
exit 0
SH
chmod +x "${TOOLS}/clang"

echo "== validation guard and help =="
expect "help documents RESTREET_BUILD_SPIN_HOOKS" 0 \
  "RESTREET_BUILD_SPIN_HOOKS" -- "${BUILD}" --help

expect "invalid spin option rejected" 1 \
  "RESTREET_BUILD_SPIN_HOOKS must be ON or OFF" -- \
  env FIFA_CLANG="${TOOLS}/clang" FIFA_CLANGXX="${TOOLS}/clang" \
      FIFA_BUILD_ROOT="${TMP}/build-invalid" \
      RESTREET_BUILD_SPIN_HOOKS=maybe \
      "${FIXTURE_SCRIPTS}/build-macos.sh" --gamedata "${FIXTURE_GD}" --check-only

expect "ON rejects FIFA_SUPPORTED_INPUTS override" 1 \
  "Guest spin hooks require the shipped module hashes" -- \
  env FIFA_CLANG="${TOOLS}/clang" FIFA_CLANGXX="${TOOLS}/clang" \
      FIFA_BUILD_ROOT="${TMP}/build-on-override" \
      RESTREET_BUILD_SPIN_HOOKS=ON FIFA_SUPPORTED_INPUTS="${OVERRIDE_SPEC}" \
      "${FIXTURE_SCRIPTS}/build-macos.sh" --gamedata "${FIXTURE_GD}" --check-only

expect "ON accepts script-local supported hashes" 0 \
  "Preflight OK" -- \
  env -u FIFA_SUPPORTED_INPUTS \
      FIFA_CLANG="${TOOLS}/clang" FIFA_CLANGXX="${TOOLS}/clang" \
      FIFA_BUILD_ROOT="${TMP}/build-on-check" \
      RESTREET_BUILD_SPIN_HOOKS=ON \
      "${FIXTURE_SCRIPTS}/build-macos.sh" --gamedata "${FIXTURE_GD}" --check-only

expect "OFF still allows override for check-only preflight" 0 \
  "Preflight OK" -- \
  env FIFA_CLANG="${TOOLS}/clang" FIFA_CLANGXX="${TOOLS}/clang" \
      FIFA_BUILD_ROOT="${TMP}/build-off-override" \
      RESTREET_BUILD_SPIN_HOOKS=OFF FIFA_SUPPORTED_INPUTS="${OVERRIDE_SPEC}" \
      "${FIXTURE_SCRIPTS}/build-macos.sh" --gamedata "${FIXTURE_GD}" --check-only

echo "== CMake option forwarding =="
REXGLUE_PIN="$(sed -n 's/^REXGLUE_PIN="\([0-9a-f]*\)"$/\1/p' "${BUILD}")"
[[ -n "${REXGLUE_PIN}" ]] \
  || { echo "could not read REXGLUE_PIN from ${BUILD}" >&2; exit 2; }

SDK_BIN_DIR="${FIXTURE_ROOT}/ReXGlue/out/mac-arm64/Release"
mkdir -p "${FIXTURE_ROOT}/ReXGlue/.git" "${SDK_BIN_DIR}"

cat > "${TOOLS}/git" <<SH
#!/usr/bin/env bash
if [[ " \$* " == *" rev-parse "* ]]; then
  printf '%s\n' "${REXGLUE_PIN}"
fi
exit 0
SH
cat > "${TOOLS}/cmake" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$@" > "${MOCK_CMAKE_LOG}"
exit 17
SH
cat > "${TOOLS}/ninja" <<'SH'
#!/usr/bin/env bash
exit 0
SH
cat > "${SDK_BIN_DIR}/rexglue" <<'SH'
#!/usr/bin/env bash
mkdir -p generated/default generated/fifadllzf_xex generated/FootballCompEngzf_xex
: > generated/default/sources.cmake
: > generated/fifadllzf_xex/sources.cmake
: > generated/FootballCompEngzf_xex/sources.cmake
: > generated/default/dll_targets.cmake
exit 0
SH
cat > "${FIXTURE_SCRIPTS}/rexglue-patches.sh" <<'SH'
#!/usr/bin/env bash
exit 0
SH
cat > "${FIXTURE_SCRIPTS}/verify-macos-startup-order.py" <<'PY'
raise SystemExit(0)
PY
cat > "${FIXTURE_SCRIPTS}/verify-macos-memory-barriers.py" <<'PY'
raise SystemExit(0)
PY
chmod +x "${TOOLS}/git" "${TOOLS}/cmake" "${TOOLS}/ninja" \
  "${SDK_BIN_DIR}/rexglue" "${FIXTURE_SCRIPTS}/rexglue-patches.sh"

CMAKE_OFF_LOG="${TMP}/cmake-args-off.log"
expect "unset spin option reaches game configure" 1 \
  "game configure failed" -- \
  env -u RESTREET_BUILD_SPIN_HOOKS -u FIFA_SUPPORTED_INPUTS \
      PATH="${TOOLS}:${PATH}" \
      FIFA_CLANG="${TOOLS}/clang" FIFA_CLANGXX="${TOOLS}/clang" \
      FIFA_BUILD_ROOT="${TMP}/build-off" \
      MOCK_CMAKE_LOG="${CMAKE_OFF_LOG}" \
      "${FIXTURE_SCRIPTS}/build-macos.sh" --skip-sdk --gamedata "${FIXTURE_GD}"
if grep -qxF -- '-DRESTREET_BUILD_SPIN_HOOKS=OFF' "${CMAKE_OFF_LOG}" 2>/dev/null; then
  ok "unset spin option passes explicit OFF to CMake"
else
  bad "unset spin option did not pass -DRESTREET_BUILD_SPIN_HOOKS=OFF to CMake"
fi

CMAKE_ON_LOG="${TMP}/cmake-args-on.log"
expect "ON spin option reaches game configure" 1 \
  "game configure failed" -- \
  env -u FIFA_SUPPORTED_INPUTS \
      PATH="${TOOLS}:${PATH}" \
      FIFA_CLANG="${TOOLS}/clang" FIFA_CLANGXX="${TOOLS}/clang" \
      FIFA_BUILD_ROOT="${TMP}/build-on" \
      RESTREET_BUILD_SPIN_HOOKS=ON \
      MOCK_CMAKE_LOG="${CMAKE_ON_LOG}" \
      "${FIXTURE_SCRIPTS}/build-macos.sh" --skip-sdk --gamedata "${FIXTURE_GD}"
if grep -qxF -- '-DRESTREET_BUILD_SPIN_HOOKS=ON' "${CMAKE_ON_LOG}" 2>/dev/null; then
  ok "ON spin option passes -DRESTREET_BUILD_SPIN_HOOKS=ON to CMake"
else
  bad "ON spin option did not pass -DRESTREET_BUILD_SPIN_HOOKS=ON to CMake"
fi

echo
echo "=============================================================="
printf ' spin-option tests: %d passed, %d failed\n' "${PASSED}" "${FAILED}"
echo "=============================================================="
[[ "${FAILED}" -eq 0 ]] || exit 1
echo "ALL SPIN-OPTION TESTS PASSED"
