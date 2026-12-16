# Mac performance review, 17 December 2026

## Capture cost

On an Apple M5 with 16 GB RAM and macOS 26.7.3, run
`bash scripts/macos-capture-benchmark.sh` with no game running. The benchmark
checks PPM bytes and every statistics field, then alternates the order of the
two implementations across six rounds of 100 synthetic 1280×720 frames.

| Row stride | Previous median | Reused buffers and fused packing | Reduction in CPU time |
|---|---:|---:|---:|
| 5,120 bytes | 3.623 ms | 2.634 ms | 27% |
| 5,376 bytes | 3.561 ms | 2.621 ms | 26% |

The capture worker reuses its image and RGB buffers. It packs RGB and measures
brightness in one pass with NEON on ARM64 or a portable scalar loop. Hashing
the packed rows preserves the exact serial FNV-1a checksum. A separate 20-frame
test took 4.737 ms median including atomic file replacement. These timings
exclude GPU readback and observation by an agent. Reusing storage can reduce
allocation churn while retaining capacity. Neither peak RSS nor gameplay FPS
can be inferred from these measurements. Normal play leaves capture off.

## Experiments for the pinned SDK

These are inspection findings and proposed measurements. The production SDK
and timing defaults have not changed for these experiments.

- **Focus and occlusion.** The SDL host handles focus and minimize events but
  lacks a specific occlusion path. Trace actual window states, system power
  activity, drawable acquisition and new guest outputs together before
  testing App Nap changes. [October measurements](../LOG/evidence/20261011-gameplay-slowdown-baseline.json)
  also found foreground slowdowns.
- **UI presentation.** Count empty ImGui draws and extra queue submissions in
  VulkanPresenter when the toast and exit overlay are dormant. Verify fence
  and semaphore progression and that both overlays wake before skipping work.
- **Readback.** Check per-allocation coherence flags in the resolve and
  memexport paths before skipping any mapped-memory invalidations. In
  EvictOldReadbackBuffers, exercise the size cap with outstanding frames and
  ensure completion before freeing memory. Keep Full readback and waits.
- **Audio.** Measure time holding the SDL frames mutex during conversion and
  stream writes. Verify buffer ownership, silence counters, queue depth and
  physical playback before adopting a shorter critical section.
- **Capture resources.** VulkanPresenter creates transfer storage, a command
  pool, command buffer and fence per capture. Measure reuse under resolution
  changes, failures and shutdown. Preserve synchronization and bound retained
  storage on large outputs.

Compare matched scenes and cache states with capture off and on. Keep guest
vsync, the anchored clock and synchronous MoltenVK submission fixed. Separate
new guest outputs from repeated host presents.
