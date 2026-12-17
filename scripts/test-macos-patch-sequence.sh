#!/usr/bin/env bash
#
# test-macos-patch-sequence.sh - real-git regression tests for
# scripts/rexglue-patches.sh, the helper scripts/build-macos.sh uses to apply the
# ordered ReXGlue patch stack to the pinned SDK checkout.
#
# The patches form a stack (project changes, then macOS portability, then the
# macOS drawable/acquire recovery, then the texture-fetch backport, then the
# per-window audio diagnostics and performance patches). A later patch edits context an
# earlier one also matches, so its reverse-check fails once the later patch is
# applied. These tests build a real source tree with `git archive`, drive the
# helper with real `git apply`, and assert with real tree hashes - not output
# regexes:
#
#   fresh base        -> every patch applied, byte-identical to a plain
#                        sequential apply
#   previous stack    -> only the performance patch applied (the five
#                        present ones are left alone)
#   all old prefixes  -> each valid prefix completes to the full stack
#   fully patched     -> re-run is a no-op (exit 0, tree hash unchanged)
#   conflicting tree  -> rejected (non-zero, tree hash unchanged)
#   reverted earlier  -> fully patched with an earlier patch's file reverted is
#                        rejected: the topmost reverse-check alone does not prove
#                        the whole prefix is present (tree hash unchanged)
#   missing lower     -> a valid higher patch with a missing lower patch is
#                        rejected rather than silently treated as that prefix
#   late conflict     -> a conflict in a later patch is rejected before any
#                        patch is applied, so there is no partial mutation
#   unrelated edit    -> a valid stack carrying an unrelated edit outside the
#                        hunks is accepted and the edit preserved
#
# Requires the pinned ReXGlue checkout (ReXGlue/.git). No SDK or game build.
#
# Usage: scripts/test-macos-patch-sequence.sh
#
# Env: REXGLUE_PATCHSEQ_WORK  output directory for the temp tree and logs
#         (default build/macos/logs/recovery-build-integration/patch-sequence).

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PIN=c94f5ebdcb3c9d1a460ca48e04f9758448f8d518
HELPER="${ROOT}/scripts/rexglue-patches.sh"
LOCAL_PATCH="${ROOT}/patches/rexglue-macos-base.patch"
PORTABILITY_PATCH="${ROOT}/patches/rexglue-macos-portability.patch"
RECOVERY_PATCH="${ROOT}/patches/rexglue-macos-drawable-recovery.patch"
TEXTURE_PATCH="${ROOT}/patches/rexglue-macos-texture-fetch.patch"
AUDIO_WINDOWS_PATCH="${ROOT}/patches/rexglue-macos-audio-windows.patch"
PERFORMANCE_PATCH="${ROOT}/patches/rexglue-macos-performance.patch"
STACK=("${LOCAL_PATCH}" "${PORTABILITY_PATCH}" "${RECOVERY_PATCH}" \
  "${TEXTURE_PATCH}" "${AUDIO_WINDOWS_PATCH}" "${PERFORMANCE_PATCH}")
WORK="${REXGLUE_PATCHSEQ_WORK:-${ROOT}/build/macos/logs/recovery-build-integration/patch-sequence}"

PASSED=0
FAILED=0
ok()  { printf 'OK   %s\n' "$1"; PASSED=$((PASSED + 1)); }
bad() { printf 'FAIL %s\n' "$1"; FAILED=$((FAILED + 1)); }
fail() { echo "ERROR: $*" >&2; exit 1; }

[[ -f "${HELPER}" ]] || fail "missing ${HELPER}"
[[ -d "${ROOT}/ReXGlue/.git" ]] \
  || fail "ReXGlue checkout not found (needed to build the pinned source tree)"

rm -rf "${WORK}"
mkdir -p "${WORK}"
TREE="${WORK}/tree"

echo "== patch-sequence tests =="
echo ">>> Building pinned source tree at ${TREE}"
mkdir -p "${TREE}"
git -C "${ROOT}/ReXGlue" archive "${PIN}" | tar -x -C "${TREE}"
git -C "${TREE}" init -q
git -C "${TREE}" -c user.email=t@t -c user.name=t add -A
git -C "${TREE}" -c user.email=t@t -c user.name=t commit -qm "base ${PIN:0:12}"
BASE_COMMIT="$(git -C "${TREE}" rev-parse HEAD)"

# Return the working tree to the pinned base (tracked + untracked).
reset_tree() {
  git -C "${TREE}" reset -q --hard "${BASE_COMMIT}"
  git -C "${TREE}" clean -qfdx
}

# Content hash of the whole tree (tracked changes and untracked files included).
tree_hash() {
  git -C "${TREE}" add -A >/dev/null 2>&1
  git -C "${TREE}" write-tree
}

# Drive the helper exactly as a caller would.
run_helper() {
  bash "${HELPER}" "${TREE}" "$@"
}

# --- fresh base -> all six patches (parity with a plain sequential apply) ----
echo ""
echo "== fresh base -> all six patches =="
reset_tree
fresh_before="$(tree_hash)"
if run_helper "${STACK[@]}" \
    >"${WORK}/fresh.log" 2>&1; then
  ok "fresh base: helper exits 0"
else
  bad "fresh base: helper failed (see ${WORK}/fresh.log)"
  sed 's/^/       /' "${WORK}/fresh.log"
fi
fresh_after="$(tree_hash)"
if [[ "${fresh_after}" != "${fresh_before}" ]]; then
  ok "fresh base: helper applied patches"
else
  bad "fresh base: helper changed nothing"
fi
if git -C "${TREE}" apply --reverse --check "${PERFORMANCE_PATCH}" >/dev/null 2>&1; then
  ok "fresh base: performance patch is present at the top of the stack"
else
  bad "fresh base: performance patch missing after apply"
fi

reset_tree
git -C "${TREE}" apply "${LOCAL_PATCH}"
git -C "${TREE}" apply "${PORTABILITY_PATCH}"
git -C "${TREE}" apply "${RECOVERY_PATCH}"
git -C "${TREE}" apply "${TEXTURE_PATCH}"
git -C "${TREE}" apply "${AUDIO_WINDOWS_PATCH}"
git -C "${TREE}" apply "${PERFORMANCE_PATCH}"
reference_hash="$(tree_hash)"
if [[ "${fresh_after}" == "${reference_hash}" ]]; then
  ok "fresh base: result is byte-identical to a plain sequential apply"
else
  bad "fresh base: result differs from a plain sequential apply"
fi

# --- previous five-patch tree -> only the performance patch is applied -------
echo ""
echo "== previous five-patch tree -> only performance is applied =="
reset_tree
git -C "${TREE}" apply "${LOCAL_PATCH}"
git -C "${TREE}" apply "${PORTABILITY_PATCH}"
git -C "${TREE}" apply "${RECOVERY_PATCH}"
git -C "${TREE}" apply "${TEXTURE_PATCH}"
git -C "${TREE}" apply "${AUDIO_WINDOWS_PATCH}"
incremental_before="$(tree_hash)"
if run_helper "${STACK[@]}" \
    >"${WORK}/incremental.log" 2>&1; then
  ok "previous five-patch tree: helper exits 0"
else
  bad "previous five-patch tree: helper failed (see ${WORK}/incremental.log)"
  sed 's/^/       /' "${WORK}/incremental.log"
fi
incremental_after="$(tree_hash)"
if git -C "${TREE}" apply --reverse --check "${PERFORMANCE_PATCH}" >/dev/null 2>&1 \
    && ! git -C "${TREE}" apply --check "${PERFORMANCE_PATCH}" >/dev/null 2>&1; then
  ok "previous five-patch tree: performance applied exactly once"
else
  bad "previous five-patch tree: performance not applied exactly once"
fi
# The five already-present patches must have been untouched: the result equals
# applying only the performance patch to the five-patch tree.
reset_tree
git -C "${TREE}" apply "${LOCAL_PATCH}"
git -C "${TREE}" apply "${PORTABILITY_PATCH}"
git -C "${TREE}" apply "${RECOVERY_PATCH}"
git -C "${TREE}" apply "${TEXTURE_PATCH}"
git -C "${TREE}" apply "${AUDIO_WINDOWS_PATCH}"
git -C "${TREE}" apply "${PERFORMANCE_PATCH}"
incremental_reference="$(tree_hash)"
if [[ "${incremental_after}" == "${incremental_reference}" ]]; then
  ok "previous five-patch tree: present patches left unchanged, performance added"
else
  bad "previous five-patch tree: result differs from applying only performance"
fi

# Every older valid prefix must also advance to the same complete stack.
for prefix_count in 1 2 3 4 5; do
  reset_tree
  for (( i=0; i<prefix_count; ++i )); do
    git -C "${TREE}" apply "${STACK[i]}"
  done
  if run_helper "${STACK[@]}" >"${WORK}/prefix-${prefix_count}.log" 2>&1; then
    ok "prefix ${prefix_count}: helper completes the stack"
  else
    bad "prefix ${prefix_count}: helper rejected a valid prefix"
  fi
  if [[ "$(tree_hash)" == "${reference_hash}" ]]; then
    ok "prefix ${prefix_count}: complete result matches sequential apply"
  else
    bad "prefix ${prefix_count}: result differs from sequential apply"
  fi
done

# --- fully patched -> re-run is a no-op --------------------------------------
echo ""
echo "== fully patched -> re-run is a no-op =="
reset_tree
run_helper "${STACK[@]}" \
  >"${WORK}/full-first.log" 2>&1 || fail "setup: helper failed on a fresh base"
noop_before="$(tree_hash)"
if run_helper "${STACK[@]}" \
    >"${WORK}/full-second.log" 2>&1; then
  ok "fully patched: re-run exits 0"
else
  bad "fully patched: re-run failed (see ${WORK}/full-second.log)"
  sed 's/^/       /' "${WORK}/full-second.log"
fi
noop_after="$(tree_hash)"
if [[ "${noop_after}" == "${noop_before}" ]]; then
  ok "fully patched: re-run changed nothing"
else
  bad "fully patched: re-run modified the tree"
fi

# --- conflicting tree -> rejected, left unchanged ----------------------------
echo ""
echo "== conflicting tree -> rejected =="
reset_tree
printf 'not the pinned SDK\n' > "${TREE}/CMakeLists.txt"
conflict_before="$(tree_hash)"
if run_helper "${STACK[@]}" \
    >"${WORK}/conflict.log" 2>&1; then
  bad "conflicting tree: helper accepted it (exit 0)"
else
  ok "conflicting tree: helper rejected it"
fi
conflict_after="$(tree_hash)"
if [[ "${conflict_after}" == "${conflict_before}" ]]; then
  ok "conflicting tree: no patch was applied"
else
  bad "conflicting tree: helper modified the tree before rejecting"
fi

# --- fully patched, an earlier patch's file reverted -> rejected --------------
# The top patch's reverse-check still passes (it touches other files), so the
# highest reverse-applicable patch alone would accept it. The helper must
# instead reverse the whole prefix and notice the reverted lower patch.
echo ""
echo "== fully patched with an earlier patch file reverted -> rejected =="
reset_tree
run_helper "${STACK[@]}" \
  >"${WORK}/reverted-setup.log" 2>&1 || fail "setup: helper failed on a fresh base"
git -C "${TREE}" checkout "${BASE_COMMIT}" -- CMakeLists.txt
reverted_before="$(tree_hash)"
if run_helper "${STACK[@]}" \
    >"${WORK}/reverted.log" 2>&1; then
  bad "reverted earlier patch: helper accepted a broken stack (exit 0)"
else
  ok "reverted earlier patch: helper rejected the broken stack"
fi
reverted_after="$(tree_hash)"
if [[ "${reverted_after}" == "${reverted_before}" ]]; then
  ok "reverted earlier patch: tree unchanged"
else
  bad "reverted earlier patch: helper modified the tree while rejecting"
fi
if git -C "${TREE}" diff --quiet "${BASE_COMMIT}" -- CMakeLists.txt; then
  ok "reverted earlier patch: reverted file left as the user had it"
else
  bad "reverted earlier patch: the reverted file was changed"
fi

# --- a lower patch missing but a higher one present -> rejected ---------------
# The recovery patch touches files the portability patch does not, so it applies
# (and reverse-checks) on its own. A missing lower patch must not be accepted
# just because the top of the stack is valid.
echo ""
echo "== lower patch missing with a higher patch present -> rejected =="
reset_tree
git -C "${TREE}" apply "${LOCAL_PATCH}"
git -C "${TREE}" apply "${RECOVERY_PATCH}"
nonprefix_before="$(tree_hash)"
if run_helper "${STACK[@]}" \
    >"${WORK}/nonprefix.log" 2>&1; then
  bad "missing lower patch: helper accepted a non-prefix stack (exit 0)"
else
  ok "missing lower patch: helper rejected the non-prefix stack"
fi
nonprefix_after="$(tree_hash)"
if [[ "${nonprefix_after}" == "${nonprefix_before}" ]]; then
  ok "missing lower patch: tree unchanged"
else
  bad "missing lower patch: helper modified the tree while rejecting"
fi

# The texture-fetch patch must not hide a missing recovery patch either.
reset_tree
git -C "${TREE}" apply "${LOCAL_PATCH}"
git -C "${TREE}" apply "${PORTABILITY_PATCH}"
git -C "${TREE}" apply "${TEXTURE_PATCH}"
nonprefix_before="$(tree_hash)"
if run_helper "${STACK[@]}" >"${WORK}/missing-recovery.log" 2>&1; then
  bad "missing recovery: helper accepted texture-fetch over a broken prefix"
else
  ok "missing recovery: helper rejected the broken prefix"
fi
if [[ "$(tree_hash)" == "${nonprefix_before}" ]]; then
  ok "missing recovery: tree unchanged"
else
  bad "missing recovery: helper modified the tree while rejecting"
fi

# The audio-windows patch must not hide a missing texture-fetch patch either.
reset_tree
git -C "${TREE}" apply "${LOCAL_PATCH}"
git -C "${TREE}" apply "${PORTABILITY_PATCH}"
git -C "${TREE}" apply "${RECOVERY_PATCH}"
git -C "${TREE}" apply "${AUDIO_WINDOWS_PATCH}"
nonprefix_before="$(tree_hash)"
if run_helper "${STACK[@]}" >"${WORK}/missing-texture.log" 2>&1; then
  bad "missing texture-fetch: helper accepted audio-windows over a broken prefix"
else
  ok "missing texture-fetch: helper rejected the broken prefix"
fi
if [[ "$(tree_hash)" == "${nonprefix_before}" ]]; then
  ok "missing texture-fetch: tree unchanged"
else
  bad "missing texture-fetch: helper modified the tree while rejecting"
fi

# --- fresh base, a conflict in a later patch -> rejected, nothing applied ----
# Damages only the texture-fetch patch's file, so a helper that applies as it
# goes would commit the three older patches before failing; the audio-windows
# patch above it must not be applied either.
echo ""
echo "== fresh base with a conflict in a later patch -> rejected =="
reset_tree
printf '// not the pinned texture translator\n' \
  > "${TREE}/src/graphics/pipeline/shader/spirv_translator_fetch.cpp"
late_before="$(tree_hash)"
if run_helper "${STACK[@]}" \
    >"${WORK}/late-conflict.log" 2>&1; then
  bad "late conflict: helper accepted a tree a later patch cannot apply to"
else
  ok "late conflict: helper rejected the tree"
fi
late_after="$(tree_hash)"
if [[ "${late_after}" == "${late_before}" ]]; then
  ok "late conflict: no patch was applied (tree unchanged)"
else
  bad "late conflict: earlier patches were applied before the failure"
fi

# --- valid stack plus an unrelated edit outside the hunks -> accepted ---------
# An edit that does not fall in any patch hunk must not block a valid stack, and
# must survive.
echo ""
echo "== valid stack plus an unrelated edit outside the hunks -> accepted =="
reset_tree
run_helper "${STACK[@]}" \
  >"${WORK}/unrelated-setup.log" 2>&1 || fail "setup: helper failed on a fresh base"
printf '\n// unrelated owner note outside any patch hunk\n' >> "${TREE}/src/core/bit_stream.cpp"
unrelated_before="$(tree_hash)"
if run_helper "${STACK[@]}" \
    >"${WORK}/unrelated.log" 2>&1; then
  ok "unrelated edit: helper accepted the valid stack"
else
  bad "unrelated edit: helper rejected a valid stack (see ${WORK}/unrelated.log)"
  sed 's/^/       /' "${WORK}/unrelated.log"
fi
unrelated_after="$(tree_hash)"
if [[ "${unrelated_after}" == "${unrelated_before}" ]] \
    && grep -q "unrelated owner note outside any patch hunk" "${TREE}/src/core/bit_stream.cpp"; then
  ok "unrelated edit: no-op re-run and the edit preserved"
else
  bad "unrelated edit: the tree changed or the edit was dropped"
fi

# --- summary -----------------------------------------------------------------
echo ""
echo "=============================================================="
printf ' patch-sequence tests: %d passed, %d failed\n' "${PASSED}" "${FAILED}"
echo "=============================================================="
[[ "${FAILED}" -eq 0 ]] || exit 1
echo "ALL PATCH-SEQUENCE TESTS PASSED"
