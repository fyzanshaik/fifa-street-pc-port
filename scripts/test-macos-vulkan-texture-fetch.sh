#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  cat <<'HELP'
Usage: test-macos-vulkan-texture-fetch.sh [SDK_DIR [RUNTIME_LIB_DIR [FETCH_SOURCE]]]
Translates synthetic guest shaders and evaluates generated SPIR-V size arithmetic.
Requires an existing Release SDK build with graphics object files and glslang
static libraries. Compiles only this test and the selected fetch translator into
build/macos/logs/vulkan-texture-fetch; does not modify SDK build outputs or run
the game. FETCH_SOURCE defaults to the SDK source; supply its pre-fix version
as a negative control (or set REX_TEXTURE_FETCH_SOURCE). A dimension mismatch
prints TEXTURE_SIZE_REGRESSION and exits 1; a harness error exits 2. Compilation
or missing SDK inputs also fail and are not evidence of the regression.
HELP
  exit 0
fi
if (( $# > 3 )); then
  echo "Too many arguments; use --help" >&2
  exit 2
fi
SDK="${1:-${ROOT}/ReXGlue}"
SDK="$(cd "${SDK}" && pwd)"
LIBS="${2:-${SDK}/out/mac-arm64/Release}"
LIBS="$(cd "${LIBS}" && pwd)"
FETCH_SOURCE="${3:-${REX_TEXTURE_FETCH_SOURCE:-${SDK}/src/graphics/pipeline/shader/spirv_translator_fetch.cpp}}"
FETCH_SOURCE="$(cd "$(dirname "${FETCH_SOURCE}")" && pwd)/$(basename "${FETCH_SOURCE}")"
COMPILER="${CXX:-clang++}"
OUT="${ROOT}/build/macos/logs/vulkan-texture-fetch"
OBJECTS="${SDK}/out/build/mac-arm64/src/graphics/CMakeFiles/rexgpu-xenos.dir/Release/pipeline/shader"
mkdir -p "${OUT}"
includes=()
for include in include . thirdparty/glslang thirdparty/fmt/include \
  thirdparty/spdlog/include thirdparty/vulkan-headers/include thirdparty/simde \
  thirdparty/sdl3/include out/build/mac-arm64/include thirdparty/tomlplusplus/include; do
  includes+=("-I${SDK}/${include}")
done
objects=()
for file in shader translator translator_disasm spirv spirv_builder spirv_translator spirv_translator_alu spirv_translator_memexport spirv_translator_rb; do
  objects+=("${OBJECTS}/${file}.cpp.o")
done
objects+=("${OBJECTS}/../../format/ucode.cpp.o" "${OBJECTS}/../../flags.cpp.o" "${OBJECTS}/../../util/draw.cpp.o")
# Always compile the requested source: stale installed GPU libraries or object
# files must not turn a source regression into a false pass.
"${COMPILER}" -std=c++23 -O2 -DNDEBUG -DREX_PLATFORM_MAC=1 -DREX_HAS_VULKAN=1 \
  -DSPDLOG_COMPILED_LIB -DSPDLOG_FMT_EXTERNAL "${includes[@]}" \
  -c "${FETCH_SOURCE}" -o "${OUT}/spirv_translator_fetch.cpp.o"
objects+=("${OUT}/spirv_translator_fetch.cpp.o")
"${COMPILER}" -Wall -Wextra -Wno-unused-parameter -Wl,-dead_strip -std=c++23 -DNDEBUG -DREX_PLATFORM_MAC=1 -DREX_HAS_VULKAN=1 "${includes[@]}" \
  "${ROOT}/scripts/vulkan_texture_fetch_test.cpp" "${objects[@]}" \
  "${LIBS}/libSPIRV.a" "${LIBS}/libglslang.a" "${LIBS}/libMachineIndependent.a" "${LIBS}/libGenericCodeGen.a" "${LIBS}/libOSDependent.a" \
  -L"${LIBS}" -lrexruntime -Wl,-rpath,"${LIBS}" -o "${OUT}/vulkan-texture-fetch-test"
cd "${ROOT}"
"${OUT}/vulkan-texture-fetch-test"
