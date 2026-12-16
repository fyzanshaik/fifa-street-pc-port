# Upstream comparison — 19 October 2026

Follow-up: the owner subsequently selected the Vulkan decoder backport. It is
implemented and fixture/build-verified; see the
[implementation evidence](../LOG/evidence/macos-vulkan-texture-fetch.json).
The comparison below records the pre-adoption review. In-game visual validation
remains pending.

Selective adoption is preferable to replacing the validated Mac SDK stack.
The immediately useful maintenance changes are Windows source-package fixes.
The strongest focused Mac correctness candidate is the Vulkan texture-size
decoder fix; native memory routines and codegen optimizations are candidates
for separate correctness tests and owner-driven performance comparisons.
Online-beta release features need additional source before they can be ported.

## Compared revisions and method

- Fork `main`, both local HEAD and freshly fetched `origin/main`:
  `b1ad64c86e38cccc0d8704ec37f3f4d199a60d30`.
- Freshly fetched upstream `main`:
  `c3733ad81f3886624d0455db9a78f1556cd4f9ec`, committed 18 October 2026.
- Common ancestor: `edc078390b84b5d1f3b4de7c7b6c74750eb1a3cd` (Windows v1.1).
- Divergence: seven fork-only commits and 15 upstream-only commits, including
  one merge commit. The upstream-side diff since the ancestor touches 21 files,
  with 4,023 insertions and 205 deletions; generated shader bytecode accounts for
  a substantial part of the SDK patch growth.

Sources were inspected through Git and the GitHub releases API. The public
repository's README stops at v1.5.4, while the latest published release is
[v1.5.7 Online Beta](https://github.com/samuelit0davila/fifa-street-pc-port/releases/tag/v1.5.7-online-beta),
published 18 October 2026 at 19:29:20 UTC. Release claims below are upstream
claims, not new Mac measurements.

The fork already preserves Windows v1.1, but Mac deliberately uses the older
`rexglue-macos-base.patch`, followed by portability and drawable-recovery patches.
Consequently, updating the Windows patch alone does not update Mac behavior.
Upstream v1.2/v1.3 still use SDK `c94f5eb`; the change is in the saved patch and
host source, rather than a newer SDK pin.

## What changed upstream

| Commits / release | Changes since our common ancestor | Availability / Mac relevance |
|---|---|---|
| `ce26e91`, `2066e7a`, merge `aee61e7` | Package missing `BuildIntegrity.ps1`, FootballCompEng overrides and three verification scripts; fix exit-code fixture text; retain installer executable as a GitLab artifact; replace private manifest paths with placeholders; explain CI/local manifest version split | Public source; useful maintenance for the preserved Windows path. Mac already copies the template and writes an absolute-path manifest itself. |
| `cf5203c`, v1.2 | Native memcpy/memset/memmove hooks; game frame-limiter hook; cap guest present interval; clock/codegen/dispatch/spin optimizations; Vulkan replay settings; Windows timer/D3D12 pacing work; remove old online-patch leftovers when updating offline | Public source, mixed platform relevance. Native routines and rate-changing hooks share one file and should be separated when evaluated. |
| `df5f8ef`, v1.3 | True VSync/presentation work for D3D12 and Vulkan; current-frame floor readback policy; averaged scaled color readback; Vulkan texture dimension decoding; updated overlay FPS accounting and Windows refresh restoration | Public source. Upstream documents tests on one Windows AMD system, including Vulkan. No MoltenVK evidence. |
| `5fde527`, `2fa387f`, v1.4 | Support link/banner and release announcement: community-server online modes, friends, hub/leaderboards, two regions, Discord presence | Announcement/artwork in this tree; corresponding online runtime/server implementation was not found in fetched public branches. |
| `bd8f4d8`, v1.5 | Announced new launcher/social UI, hybrid-GPU selection and opt-in performance reports | README/changelog changes; implementation absent from the inspected tree. |
| `66d8d10`, v1.5.1 | Announced checksum-verified automatic updates, last-30-session performance page and GPU reporting fixes | README/changelog changes; implementation absent from the inspected tree. |
| `f289168`, v1.5.2 | Announced open rooms, mode/stadium selection and searching-player visibility | README/changelog changes; implementation absent from the inspected tree. |
| `98f874e`, v1.5.3 | Announced automatic intro/menu-to-friend-match flow and browser launcher fallback for Wine/no WebView2 | README/changelog changes; implementation absent from the inspected tree. The automation is relevant to future episode setup, but is not a reusable implementation here. |
| `14ecf63`, `f6105d1`, `b63f5bd`, v1.5.4 | Matches tab, launcher startup/retry fixes, banners | Documentation/artwork changes; implementation absent from the inspected tree. |
| v1.5.5 release | Announced automatic room launch, stadium photos, keyboard remapping/modifier support, new folder layout, shader persistence, crowd/FPS fixes and removal of unused Tracy DLL | Windows binary release and notes. No distinct implementation commit at this tag. Keep our verified arrow/Space bindings, cache fix and required Tracy linkage. |
| v1.5.6 release | Announced better CPU scheduling while GPU waits, plus more reliable actual-GPU reporting | Windows binary release and notes. No distinct implementation commit to extract this release's scheduling change. Public v1.3 already has separate busy-poll/spin changes; these are not proof of the later binary delta. |
| v1.5.7 release | Announced game restart when launcher rooms fill and stale friend-invite server fix | Windows binary release and notes. No distinct implementation commit. |
| `c3733ad` | Discord release-announcement GitHub workflow | Optional publication automation; would send externally when configured. No need to enable for this comparison. |

The v1.5.5, v1.5.6 and v1.5.7 tags all resolve to
`b63f5bd92741fff6e5c128bf8fc2458d9affa47a`, a banner/documentation commit.
The checked-in launcher still identifies itself as `V1.3 · OFFLINE`. Thus these
tags do not supply the implementation of their advertised binary changes.
This finding concerns the fetched public tree; it does not establish whether
the author maintains source elsewhere.

Primary release references:
[v1.2](https://github.com/samuelit0davila/fifa-street-pc-port/commit/cf5203c36a014f08c318c654e90d140483a060a6),
[v1.3](https://github.com/samuelit0davila/fifa-street-pc-port/commit/df5f8efa4152dd0c94fe05c5121dbd1ac37b464b),
[v1.5.5](https://github.com/samuelit0davila/fifa-street-pc-port/releases/tag/v1.5.5-online-beta),
[v1.5.6](https://github.com/samuelit0davila/fifa-street-pc-port/releases/tag/v1.5.6-online-beta),
[v1.5.7](https://github.com/samuelit0davila/fifa-street-pc-port/releases/tag/v1.5.7-online-beta).

## Recommended adoption order

| Order | Candidate | Benefit and required evidence |
|---|---|---|
| 1: maintenance | Selectively take `ce26e91` and `2066e7a` | Fix reproducible Windows source-package omissions and fixture mismatch while leaving the Mac runtime alone. Check package contents and run the Windows fixture on Windows; do not claim a Mac test validates it. Preserve the Mac-authored manifest path and startup hooks. |
| 2: focused correctness candidate | Vulkan 2D-fetch-of-3D texture-size decoding | Correctly selects 11/11/10 size packing for a 2D fetch of guest 3D textures. Add a translator regression and compare affected menu/UI rendering in an owner-driven Mac session. Existing shader/pipeline cache compatibility needs review because translation changes. |
| 3: isolated CPU experiment | Native memcpy/memset/memmove | May replace expensive guest byte-swapped loops with optimized host routines, without changing frame pacing. Validate exact supported routines, ABI return behavior, ordinary and physical-alias addresses, MMIO fallback, address wrap, overlapping ranges, memmove direction, and any GPU memory-tracking effects. Preserve the disabled-hook path and compare on the same Mac. |
| 4: isolated codegen experiment | Inline GPR/LR save/restore and fifadllzf indirect-call fast path | Reduce per-call overhead. Requires generator/header/template changes, regeneration and full host/module integration. Check all supported helper variants, saved registers/LR, cross-module dispatch, empty slots and out-of-range targets. No measured Mac gain yet. |
| 5: optional image-quality work | Averaged scaled color readback | Relevant to render-to-texture portraits at internal scale >1. Bring shader source, compiled SPIR-V and matching push-constant layout together. It is not a fix for the current native-resolution performance baseline. |
| Later, separate performance track | Adaptive Some readback, replay settings, limiter/present-interval changes and True VSync | Potential gains, but change data freshness or timing. Require controlled Mac comparisons and correctness checks; performance tuning remains paused unless the owner reopens it. Keep stable defaults until validated. |
| Needs source | Online, social launcher, auto match setup, new controls/update/telemetry, exact v1.5.6 fix | Obtain the relevant runtime/launcher/protocol/server source before estimating a native port. Windows installers cannot provide a native ARM64 implementation. |

Evidence for the focused candidates is in the upstream
[native hooks](https://github.com/samuelit0davila/fifa-street-pc-port/blob/c3733ad81f3886624d0455db9a78f1556cd4f9ec/Installer/recomp-template/src/native_libc_hooks.cpp#L17-L77)
and
[SDK patch](https://github.com/samuelit0davila/fifa-street-pc-port/blob/c3733ad81f3886624d0455db9a78f1556cd4f9ec/patches/rexglue-local-changes.patch).
Key patch sections at this fixed revision:

- GPR/LR inline header: lines 361–438; call emission: lines 792–841.
- Clock replacement/polling: lines 1496–1643.
- Adaptive Some settings: lines 1780–1980; Vulkan readback budget: lines 5297–5320
  and 5517–5555. A nonzero budget permits reuse of an older frame's copy; default
  zero retains the forced wait.
- Vulkan texture-size decoding: lines 3342–3408.
- Averaged downscale shader: lines 4514–4550, plus the Vulkan constants/header
  and compiled shader sections.
- Critical-section spin change: lines 6692–6724.
- Guest swap pacing and interval hook: lines 6725–6818 and 6819–7193.
- Vulkan presentation changes: lines 8426–8827.

## Integration cautions found in source

1. **A clean textual merge would still change Mac code.** A non-checkout
   `git merge-tree --write-tree --name-only HEAD upstream/main` reports content
   conflicts only in `README.md` and `docs/STATUS.md`. It auto-merges CMake's
   addition of `native_libc_hooks.cpp` to the guest module. Because Mac copies
   the shared source template, a merge would enable those native hooks on Mac
   even while its SDK patch stack stays unchanged. Resolve semantic integration
   before interpreting a small conflict count as low risk.
2. **The native hook switch does not disable the limiter hook.**
   `REX_NATIVE_LIBC_HOOKS=0` gates only the first three routines. The same file
   also overrides `sub_82613E70`; its rate minimum is separately controlled by
   `REX_FRAME_LIMITER_MIN_HZ`. Separate these concerns for a useful experiment.
3. **Source packaging remains incomplete for v1.2/v1.3.** The upstream CMake
   now names `native_libc_hooks.cpp`, but `Installer/PackageInstaller.ps1` still
   copies only `main.cpp`, `fifastreet_app.h` and `stubs.cpp` from `src`.
   A source package assembled through that helper would omit the newly required
   file. Include it if adopting the hook/CMake change. This is a static finding;
   the Windows packaging workflow was not run.
4. **Keep the tested Mac clock.** Upstream also adopts anchored conversion and
   sequence snapshots, but its read path retries while a writer is active.
   Our Mac mapping has a mutex fallback, checked conversion and existing clock
   regressions. Upstream's polling relaxation uses x86 pause and Windows
   `SwitchToThread`, so copying it does not provide the same behavior on ARM64.
5. **Adapt architecture-specific spin work.** Upstream's critical-section file
   adds unguarded `<immintrin.h>` and `_mm_pause()`, plus a reduced spin count.
   It needs ARM64 handling and concurrency evidence before Mac adoption.
6. **Preserve readback and pacing correctness.** The latest launcher unlocks
   guest vblank, enables True VSync and adjusts Some sync policy; Mac retains
   guest vsync, Full readback, synchronous MoltenVK and unpaced host presentation.
   Do not copy launcher variables into the Mac profile. Upstream's default
   floor address is `1282B000`; Some policy and budget choices need their own
   validation. Do not remove Full completion waits.
7. **FPS accounting has different meanings.** The new True VSync overlay counts
   overlay draws. Our retained cadence distinguishes repeated host presents
   from new output and does not claim simulation FPS. Preserve that distinction.
8. **The newest Windows shader/controls announcements overlap existing Mac work.**
   Mac already has tested persistent shader-cache reload and keyboard movement
   combinations. There is no source here for the newly announced modifier fix;
   bare Shift/Ctrl/Alt remain unsuitable for our current SDK bindings.

The upstream
[v1.3 validation record](https://github.com/samuelit0davila/fifa-street-pc-port/blob/c3733ad81f3886624d0455db9a78f1556cd4f9ec/docs/STATUS.md)
now includes Vulkan testing on Windows, improving on the older v1.1 record.
It still does not establish MoltenVK correctness or performance.

## Validation performed and limits

- `git fetch upstream --prune` and `git fetch origin --prune`: succeeded.
- `git rev-parse HEAD origin/main`, merge-base, left/right counts, commit log,
  changed-file list and per-commit/SDK diff inspection: completed.
- GitHub releases API listing and three latest-tag commit resolutions: completed.
- `git merge-tree --write-tree --name-only HEAD upstream/main`: exit 1,
  expected for the two documentation conflicts listed above. No branch,
  worktree, index or source merge was performed.
- No upstream code was imported, no SDK/build/package was changed, no game was
  launched and no input was injected. Candidate correctness and performance
  remain unverified on Mac.
- The earlier DeepSeek audit was interrupted and cancelled after the owner's
  workflow change. No worker result is used as evidence in this report; this
  comparison was completed by Codex source inspection.

The next concrete delivery can be the small maintenance batch, followed by a
separate Vulkan texture-decoder candidate. Keep CPU and pacing experiments
independent so any benefit or regression has an attributable cause.
