# Mac integration and agent checkpoints

Reviewed 17 December 2026. The starting fork was `b1ad64c`. Fetching
[upstream main](https://github.com/samuelit0davila/fifa-street-pc-port/tree/0b554e377ef565a23641e5fe98dad4b569836ca4)
showed 79 upstream and seven fork commits since `edc0783`. This is a selective
update. For the next review compare upstream changes since `0b554e3`, including
any release branches that have diverged. Backports will still appear in the
ancestry difference.

## What came across

| Checkpoint | Decision and validation |
|---|---|
| Installer maintenance | Applied `ce26e91` and `2066e7a`. The source package includes BuildIntegrity, both module configurations and all three verification scripts. Fixed the exit-code assertion and template paths. Retained the local and CI manifest split. |
| Windows build automation | Took the installer workflow and BuildSetup from `0b554e3`, including `6969748`. Use Release output when present and hash the CI-built runtime pairs before packaging. Source inventory and actionlint passed. Windows packaging still needs a Windows run. |
| Mac renderer | The fourth SDK patch preserves the upstream Vulkan texture-size fix as shipped in `df5f8ef`. All 384 translator cases pass. The [test evidence](../LOG/evidence/macos-vulkan-texture-fetch.json) includes a failing control. A title screen alone cannot confirm the affected UI rendering. |
| Native copy and fill | Adapted the three memory hooks from `cf5203c` with conservative bounds and [two opt-ins](BUILDING-MACOS.md#experimental-memory-routines). Real headers, stub originals and a separate linked game module checked. Keep disabled until controlled in-game comparison. |
| Agent checks | The [live probe](../AGENTS.md#repeatable-agent-smoke-check) provides a fresh profile, frame validation and a single input sequence. Read the [engineering record](../LOG/PROGRESS.md) for actual outcomes. |
| Capture overhead | Reuse image and PPM buffers, pack RGB and measure color statistics together, then hash the packed rows. See the [measured CPU savings and SDK follow-ups](MACOS-PERF-AUDIT-2026-12.md). This path is idle in normal play. |

## Upstream changes held back

The diff from `df5f8ef` to upstream main has no newer C++ runtime or SDK patch.
The [2.1.5 beta branch](https://github.com/samuelit0davila/fifa-street-pc-port/commit/09a783e751f6efbb03e1ca0a8897e612b6b5fb1d)
also changes only launcher files relative to main. The newer sources do include
online launcher code, superseding the October source inventory.

- The Windows and Linux launchers, Electron viewer, service endpoints, presence,
  account recovery, updater and publication workflows have separate platform
  and service dependencies. The macOS browser workaround targets Wine/CrossOver.
  No ranked or online runtime support is established for the native port.
- Save recovery expects a deleted-save archive that the pinned Mac runtime
  does not produce. Validate save/reload using disposable profiles first.
  Keep Mac arrows and Space. The new launcher presets bind bare Shift, which
  disrupts combined input here. DualSense artwork tools are optional modding work.
- Keep the Windows v1.1 runtime separate. Skip launcher branding, artwork,
  binaries, and the offline updater's deletion of legacy online directories.
  Preserve author notices and the Mac build's own generated manifest.

## Next acceptance checks

1. **Performance** — Compare matched foreground runs with and without an
   app switch. Mark focus transitions, same scene, audio device, warm/cold
   cache and capture overhead. Profile before attributing the irregular drop.
   Measure original and native routines on the same candidate. Check playback,
   save/reload and movement before considering defaults.
2. **Runtime experiments** — Isolate dispatch contention, ARM64 spin behavior
   and inline save/restore helpers. Require concurrent module unload tests
   before removing locks. Test adaptive resolve separately for visual
   correctness under MoltenVK. Preserve Full readback, clocks and pacing.
3. **Game observation** — Verify a visible menu transition, then confirm one
   controller on the intended team and a CPU opponent. Validate score, clock,
   phase, ball and controlled player against annotated transitions. Reject stale
   observations. See [environment gates](AGENT-ENVIRONMENT-DESIGN.md#10-first-implementation-milestone-and-acceptance-gates).
4. **Match execution** — Run a bounded scripted policy, validate movement,
   pass, shoot, release, terminal outcome and reset, then attempt one supervised
   JSON model match. Repeat with identical starting conditions and recorded
   actions before drawing any conclusion about determinism.
