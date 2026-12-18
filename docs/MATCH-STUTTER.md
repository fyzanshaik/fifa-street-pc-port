# Match Stutter and Audio Buffering Investigation (macOS)

## December 18 review

### Two-pad regulation check

The 08:05 UTC session on December 18 ran both three-minute halves on
battery with full readback and spin sleeps. The 66 complete presentation
reports during active play covered 331.902 s. They recorded 7,351 presents
including 502 repeats, giving **20.64 new outputs/s**. The longest reported
gap was **216.819 ms**. Pitch publication averaged 30.07/s over 357.907 s
of active play. These are different measurements. Frame pacing remains
an open issue.

All 349 qualifying audio intervals had zero inserted silence blocks and
zero put failures. The longest submission gap was 43.756 ms, the longest
callback gap 28.017 ms and the minimum queue depth zero. Of 32 inserted
blocks in the complete process trace, 18 fell in two halftime reports,
two in an end-of-regulation report and 12 in the final report spanning
shutdown. Those reports were outside measured active play. Physical sound
was unmeasured. See [the session record](../LOG/evidence/20261218-dual-regulation.json).

### Earlier comparisons

The owner reported match stutter and intermittent audio breakup. A short
menu test cannot establish how a full pitch performs. These are isolated
five-a-side experiments on the same Apple Silicon Mac, with cold session
caches. The labels describe groups of changes. A row cannot establish the
effect of one switch.

| Session (UTC start) | Active seconds | Median process CPU | New outputs/s | Longest frame gap (ms) | Silence blocks |
|---|---:|---:|---:|---:|---:|
| Dec 17 16:44:30, earlier full | 73.88 | 330.0% | 16.80 | 198.99 | 30 |
| 17:30:06, performance candidate, full | 22.31 | 98.8% | 21.02 | 53.45 | 0 |
| 20:21:20, experimental some | 167.93 | 207.8% | 21.21 | 210.13 | 30 |
| 22:48:00, two pads, full | 75.22 | 94.6% | 21.79 | 67.91 | 0 |
| 22:56:45, rebuilt two pads, fast | 75.91 | 99.5% | 28.13 | 169.25 | 11 |

Compute durations from consecutive phase-12, unpaused pitch publications.
Align their monotonic timestamps with UTC using paired sampler timestamps.
Use process CPU samples in those intervals (100% is one core). For output
rate, sum presents minus repeats and divide by total duration of complete
five-second cadence reports within the intervals. The two-pad rows each
contained 14 such reports. Frame gaps are maxima from those same reports.
For silence, sum per-stream cumulative counter deltas only between reports
inside the same active interval. The earlier full and some sessions had
44 and 90 silence blocks respectively across the entire process lifetime.

The two-pad tests used Chicago Fire and Chivas USA on Adidas Z5. Both enabled
spin sleeps, telemetry, runtime and sync timing. Both measured 30.07 pitch
publications/s. The second test used the rebuilt GPU completion guard and
the opposite kickoff side. In the fast session one audio window showed a
71.13 ms submission gap, 76.03 ms callback gap and queue minimum zero. Its
11 blocks represent 58.7 ms at 256 samples per block and 48 kHz. System
compression counters increased and game RSS dropped around this time.
Sampling cannot attribute the hitch to compression, thermal state, focus
or GPU load alone. Nominal and fair readings both occurred. Spot checks
showed a rendered pitch, teams, ball and score panel. They cannot exclude
transient corruption. Keep full readback as the normal setting.

The short follow-up at 23:06:07 UTC used the reviewed full-readback
build. It contained 13.669 seconds of active play and 11 qualifying audio
windows. None recorded inserted silence. Four blocks were inserted in
the 85.594–86.598 s report outside those windows. The small sample gives
little information about rare stalls. In the 22:56:45 run all 11 inserted
blocks fell in one interval at 140.011–141.012 s. Both submissions and
callbacks had two gaps over 42 ms there. The longest measured callback
execution took 0.379 ms. Time between callbacks and time spent executing
a callback measure different parts of the audio path.

Use the [build options](BUILDING-MACOS.md#performance-experiments) for the
candidate. Add `--sync-timing` with `--perf-diag` to record slow resolve
ranges. A resolve wait includes preceding GPU work. Host health is opt-in,
system-wide and sampled at most once per second. Treat missing fields as
unknown. No audio samples or desktop images are needed for these counters.

## Reproduced during play on 17 December 2026

In the [21:41 IST run](../LOG/evidence/20261217-pitch.json), Chicago played
Chivas USA on Adidas Z5. The Apple Silicon Mac was on battery. We used a fresh
cache, normal preset, the telemetry build and `--perf-diag`. The game exited
cleanly after 305.175 s. The sampler drained 6,039 consecutive publications.

About 200 seconds into diagnostics, three signals changed together.

- SDL inserted 22 blocks of silence in one reporting window and two in the
  next. At 256 samples per block and 48 kHz that totals 128 ms across the
  windows. The earlier 49 blocks all occurred at startup. Queue depth reached
  zero. The maximum submission gap rose to 68.297 ms, beyond the 42.67 ms
  capacity of a full eight-block queue.
- The simulation published two consecutive intervals of 131.299 and
  130.362 ms at sequences 2932–2934. Across 3,200 unpaused, phase-12
  intervals, the median was 33.266 ms. Eight intervals exceeded 50 ms.
- The overlapping five-second host report recorded a 248.401 ms maximum
  gap between new frames. Other windows also showed uneven presentation,
  with typical gaps rising from about 50 ms to 66 ms late in play.

Image capture was suspended throughout sequences 2790–3651. Disabling
capture alone cannot eliminate this failure. The observations establish
backend starvation and a visible timing gap. They do not distinguish
the underlying cause or measure physical speaker output. Align pitch
timestamps via the sampler's median wall-clock offset and the runtime
Unix anchor. The two monotonic clocks have different origins on this Mac.

### What the timing evidence narrows down

The 248 ms gap overlapped a 330 MiB drop in resident memory and a late
sample from the separate monitor. Audio device callbacks continued at
about 21 ms intervals. No pipeline was compiled near that dropout.
The process and monitor both lost time. Memory reclamation and scheduling
are plausible explanations. Resident memory alone cannot establish
compression. The later slowdown included longer resolve waits and higher
CPU time across several threads. We did not measure thermal state or
clock frequencies, so thermal throttling remains a hypothesis.

Three other host submissions coincided with waits of roughly 34–51 ms
for the shared queue. Investigate them separately from the audio event.
Record memory pressure and thermal state in a future comparison before
changing thread priorities, queue capacity or synchronization.

### Reproduce with an isolated diagnostic session

Follow the [playbook](AGENT-PLAY.md#read-pitch-coordinates), adding
`--perf-diag` to `start`. Keep the terminal running. In another shell set
`id` from the launch result and run the sampler during the match.
Use a new session directory each time. Keep the large traces local.

```sh
dir="build/macos/logs/agent-play/$id"
child_pid=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["child_pid"])' "$dir/session.json")
python3 scripts/diagnose-match-sample.py --pid "$child_pid" --session-dir "$dir" \
  --out-dir "$dir" --seconds 550 --interval 1 --host-health
python3 scripts/restreet-audio-windows.py --session-dir "$dir"
python3 scripts/diagnose-match-stutter.py --session-dir "$dir" \
  --live-samples "$dir/live-samples.jsonl" --pitch-jsonl "$dir/pitch-stream.jsonl" \
  --json-out "$dir/report.json"
```

Report capture suspension with `--capture-pause-seq FIRST:LAST` only for
the verified interior of the interval in that particular session.
Run `python3 scripts/test-diagnose-match-stutter.py` for synthetic regressions.

### Separate match audio from startup and menus

Run the audio report after shutdown. It reads the compact pitch stream,
sampler clock pairs and runtime counters. It never opens audio or images.
Keep all three files from one session. The optional `--positions` sampler
flag is useful for [tempo checks](AGENT-PLAY.md#local-play-loop) and adds
no extra ring polls. The audio report works without that file.

Use `totals.valid_windows` as the number of qualifying intervals across
audio streams. Each interval needs consecutive reports at most 1.5 seconds
apart on the same stream, entirely inside one unpaused phase-12 span.
Split the span on missing sequences, rejected-count or score changes,
tick resets and publication gaps over 250 ms. The sampler needs at least
two clock pairs with at most 50 ms spread in their UTC offsets. Clock
uncertainty can still affect reports near a boundary.

The runtime retains closed streams. The report includes the final delta
at close and ignores later idle reports from that stream. For each stream,
`worst_silence_window` gives the active interval with the most inserted
blocks and that interval's own gap measurements. Its start and end are
microseconds from runtime startup. It is null when no qualifying interval
has inserted silence. Aggregate maxima may come from different intervals.

Compare `active_silence_blocks` with `lifetime_silence_blocks`. Excluded
blocks include time before observed play and intervals straddling unknown
or inactive periods. A successful report means measurements were available.
Check the counts even when the command exits successfully. Zero valid
windows cannot establish clean playback. Missing timing fields appear as
`null`. Run `python3 scripts/test-restreet-audio-windows.py` for fixtures.

### Reading the updated runtime

With the fifth Mac patch, each audio report preserves the cumulative maxima
and adds `window_submit_gap_max_us`, `window_callback_gap_max_us` and
`window_callback_max_us`. Check `window_queue_min` and `window_queue_max`
alongside the delta in `silence_blocks`. Submit gaps above 21 and 42 ms
and callback gaps above 42 ms have separate counts. The atomic counters
reset individually, so events near a reporting boundary may appear in
adjacent reports. Missing window fields in older data mean unknown.

## Earlier measurements through 17:06 IST

The remaining notes describe the earlier runs, before supervised sessions
had the opt-in diagnostic flag. Their measurement gaps apply to those runs.

All live observations come from Apple Silicon (Apple M5, 16 GB RAM, macOS
26.7.3 / 26.6.2), Vulkan via MoltenVK 1.4.1 with synchronous queue submission,
host unpaced presentation, guest vsync enabled, `Full` resolve readback, and the
anchored Mac guest clock (`clock_no_scaling=false`).

| Source | Session / Artifact | What Was Measured | Key Blind Spots |
|---|---|---|---|
| Dec 17 live gameplay sample (experimental pitch-telemetry build) | `20261217-113236-887c49` (17:02–17:06 IST); raw ignored data in `build/macos/logs/dec-sync/` (`live-samples-*`, `pitch-stream-*`, `restreet-metrics-*`, `pitch-candidate/timing.jsonl`) + `game.log` / `console.log` | 3,437 continuous guest simulation snapshots (`seq 1488..4924`, 0 gaps) including 57.16 s active gameplay (`phase=12, paused=0`); 76 1-second `ps` + `ps -M` per-thread CPU/priority/RSS snapshots; 153 `restreet-metrics.py` samples; capture-paused window (`seq 3195..3291`) | No `RESTREET_PERF_DIAG` (`runtime.jsonl`), no `VulkanFrameCadence`, no `guest-perf.csv`, no `vm_stat`/memory-pressure counters; experimental `CAL*` debug printfs in `console.log` |
| Dec 17 17:01 IST `agent-play` session | `20261217-112925-e2a268` (`game.log`, `console.log`, 16:59:27–17:01:46 IST) | Pipeline compilation bursts, audio endpoint, `[ONLINE]` log volume, capture lifecycle | No `runtime.jsonl`, no `VulkanFrameCadence`, no `pitch.bin` |
| Earlier Dec 17 `agent-play` matches | `20261217-055437-378464` (551 s), `20261217-060757-151abf` (562 s), plus short pause checks (`111149`, `111855`) | Same log-level signals + sanitized summary in [LOG/evidence/20261217-agent-matches.json](../LOG/evidence/20261217-agent-matches.json) | Same `agent-play` diagnostic blind spots; cold shader cache per session |
| Oct 11 owner-driven gameplay baselines | `20261011T152259` (probes on), `20261011T154905` (probes off), `20261011T162009` (full match + 1 stack sample); [LOG/evidence/20261011-gameplay-slowdown-baseline.json](../LOG/evidence/20261011-gameplay-slowdown-baseline.json) | `runtime.jsonl` SDL audio counters, `VulkanFrameCadence`, `fence_wait` (`Resolve`), `register_wait`, `thread_cpu`, 1 smooth stack sample | Earbuds endpoint (Dec 17 used MacBook Air Speakers); run-wide latched audio max gaps; no slow-phase stack sample |

---

## 2. Distinguishing the Five Failure Mechanisms

### 2.1 Guest Simulation Rate vs Host Presentation FPS vs Capture Cadence

Three distinct rates exist and **must never be conflated**:

1. **Guest simulation tick/publication rate** (`pitch.bin`, `sub_82A054B0` hook):
   - Measured directly in `20261217-113236-887c49` (`seq 1488..4924`, 0 gaps).
   - During active match gameplay (`phase=12, paused=0`, 57.16 s, `n=1,717` consecutive intervals):
     - Mean rate stayed locked to real time: **60.08 ticks/s** (**30.04 publications/s**, exact `dtick=2` and `dplay=2` per publication; median interval **33.03 ms**).
     - **Real hitches still occurred inside active gameplay**: `p90=40.85 ms`, `p95=43.75 ms`, `p99=49.66 ms`, `max=108.74 ms`; **213** intervals > 40 ms (12.4%), **16** > 50 ms, **7** > 67 ms (>2× nominal), and **2** > 100 ms (>3× nominal):
       - `17:05:32.178–17:05:32.575 IST`: clustered stalls of **57.8, 85.8, 108.7, 46.6, 76.4 ms** (~16.8 pubs/s instantaneous = ~33.5 sim ticks/s), immediately followed by a **catch-up burst** (`12.1–18.6 ms/pub`, ~120–160 sim ticks/s) as the guest clock caught up.
       - `17:05:42.773 IST`: **72.21 ms** followed by catch-up (`18.5, 20.8, 13.2 ms`).
       - `17:05:51.566 IST`: **68.36 ms** inside a cluster of >50 ms hitches (`17:05:45–17:05:53`).
       - `17:06:01.011 IST`: **103.69 ms** followed by catch-up (`25.1, 17.8, 16.7, 16.8 ms`).
   - During pre-match/loading (`phase 0/1/10`, `17:04:28–17:04:46 IST`): major stalls of **654.63 ms**, **188.64 ms**, **157.89 ms**, and **122.15 ms** coincided with cold-cache shader/pipeline compilation and missing-file VFS probes.
2. **Host presentation & new guest output cadence** (`VulkanFrameCadence`, `guest-perf.csv`):
   - **Unmeasured** in Dec 17 `agent-play` runs because the early supervisor did not pass `--vulkan_log_present_timing=true`, `--perf_log_csv`, or `RESTREET_PERF_DIAG`.
   - In Oct 11 owner-driven matches, **new displayed outputs/s** averaged **17–20/s** in normal play and fell to **8.98–9.72/s** in the severe foreground slowdown (`20261011T154905`), while repeated host presents stayed near zero (`0–6` across `6,409–11,184` presents).
   - **Critical caveat**: Guest simulation can average 60 ticks/s (via catch-up bursts) even while displayed visual output cadence is ~18–20/s or dipping to ~9–10/s.
3. **Frame capture metadata cadence** (`latest-frame.txt`, `restreet-metrics.py`):
   - Configured at `interval_ms=500` (~2 Hz ceiling). In `20261217-113236-887c49`, `restreet-metrics.py` observed `1.918 samples/s`, median gap `499 ms`, max gap `3,639 ms` (intentional pause around `seq 3195..3291`). **Capture cadence is never FPS.**

### 2.2 SDL Inserted Silence

- Occurs in `SDLAudioDriver::SDLCallback` (`ReXGlue/src/audio/sdl/sdl_audio_driver.cpp:204-216`) when `frames_queued_.empty()` during a CoreAudio/SDL callback (`silence_blocks` counter).
- **Dec 17 status: `unmeasured`.** All six Dec 17 `agent-play` sessions logged only the startup endpoint (`audio endpoint 'MacBook Air Speakers': 6 ch, 48000 Hz, format 0x8120; submitting 6 ch`) with `RESTREET_PERF_DIAG` unset.
- **Prior baseline (Oct 11 `20261011T152259`, 300 s, earbuds)**: Only **1** inserted silence block (256 frames = 5.33 ms, fraction `1.8e-5`) across 55,683 consumed blocks, yet the owner still reported audible degradation. Zero/near-zero inserted silence does not rule out audible breakup.

### 2.3 Guest Audio Submission Starvation & Pacing Jitter

- The guest submits 256-frame planar big-endian float32 blocks at 48 kHz (5.333 ms/block, nominal **187.5 blocks/s**).
- Default queue capacity is `audio_maxqframes=8` blocks (**42.67 ms** total capacity; after a 1024-frame / 21.33 ms CoreAudio pull, only ~21.33 ms of cushion remains before `frames_queued_` empties).
- **Dec 17 status: `unmeasured` directly** (`runtime.jsonl` absent).
- **Indirect risk evidence from Dec 17**: During active gameplay in `20261217-113236-887c49`, 16 simulation hitches lasted **50.8–108.7 ms** (exceeding the entire 42.67 ms queue depth), and pre-match loading stalled up to **654.6 ms**. Any stall that also delays `Audio Worker` / `EAAudioCore Dac` past ~21–42.7 ms causes either SDL queue starvation (`silence_blocks > 0`) or guest-side silent/repeated PCM (`silent_pcm_blocks` / `nonzero_repeated_lag1/4`).
- **Existing `AudioProbe` blind spot**: `submit_gap_max_us`, `callback_gap_max_us`, and `callback_max_us` (`ReXGlue/include/rex/perf/runtime_diagnostics.h:33`) are **run-wide latched maxima** that never reset per 1-second window. A single startup gap hides all later in-match audio jitter.

### 2.4 Callback Contention & Host OS Scheduling

- **Mutex scope in SDL audio driver** (`sdl_audio_driver.cpp:118-149, 201-256`):
  - `SDLCallback` holds `frames_mutex_` across channel conversion (`sequential_6_BE_to_interleaved_6_LE`), `SDL_PutAudioStreamData`, and `semaphore_->Release(1)`.
  - `SubmitFrame` acquires `frames_mutex_` twice; when `RESTREET_PERF_DIAG` is enabled, `AudioProbe::Submitted` runs a 6 KiB FNV-1a hash + float scan **while holding `frames_mutex_`**.
- **Direct Dec 17 scheduling/preemption signature (`20261217-113236-887c49`, `ps -M`)**:
  - In smooth gameplay (`17:05:30–17:05:31`), the two hot guest threads (`th#52`, `th#21` — corresponding to `Main XThread` / `RenderThread`) each sustained **92–98% actual CPU delta** (`UTIME+STIME`) at Mach priority `31T`, with `proc_cpu ≈ 340%` and `max dt_ms = 37.8–41.8 ms`.
  - At **every major gameplay hitch**, actual CPU delivered to **both** hot threads dropped simultaneously while reporting runnable (`R`) state, accompanied by Mach timeshare priority decay (`pri < 31T`) and/or abrupt RSS drops:
    - `17:05:32` (`85.8 / 108.7 ms` cluster): `proc_cpu` dropped `343.1% -> 297.5%`, `th#52` dropped `97.3% -> 77.9%` (`59.8%` instantaneous), `th#21` dropped `92.3% -> 74.9% -> 69.1%` (`pri=22T`), while `th#41` jumped `4.1% -> 18.0%`.
    - `17:05:42–17:05:45` (`72.2 / 54.4 ms`): RSS peaked at `728.1 MiB` then dropped **-137 MiB** in 5 s (`-47.1 MiB` at `17:05:43`, `-23.9 MiB` at `17:05:44`, `-51.5 MiB` at `17:05:45`) while `th#52`/`th#21` dipped to `73–86%`.
    - `17:05:52` (`68.4 ms`): `proc_cpu` dropped `367.2% -> 298.1%`, `th#52` fell to `67.3%` (`pri=25T`), `th#21` to `59.2%`, `th#27` to `51.2%` (`pri=22T`), RSS `-17.9 MiB`.
  - **What this rules out vs leaves open**: Pure single-thread guest CPU saturation would keep `th#52`/`th#21` pinned near 98–100%, not drop both simultaneously. However, 1 Hz `ps -M` alone cannot separate **host OS preemption / memory compression** from **short kernel/Vulkan blocking waits** within the second; `RESTREET_PERF_DIAG` (`fence_wait`, `thread_cpu`) + `vm_stat` are required to separate them.

### 2.5 GPU Stalls (Cold Shader Cache vs Full Resolve Waits vs Capture Readback)

1. **Cold shader cache in `agent-play` — CONFIRMED major contributor at match entry (including 17:01 IST)**:
   - `scripts/restreet_env/session.py:286` passes `--cache_root=<session>/cache`, creating an **empty shader cache on every session**.
   - Every Dec 17 `agent-play` match therefore compiled **119–124 graphics pipelines from scratch** via MoltenVK/Metal:
     - `20261217-112925-e2a268` (**17:01 IST**): **120** total, with **58 compiled during `17:01:02–17:01:38 IST`** right as the owner observed buffering/FPS drops.
     - `20261217-113236-887c49`: **119** total, with **57 compiled during `17:04:29–17:05:04 IST`**, overlapping the `188.6 / 654.6 / 157.9 / 122.2 ms` pre-kickoff stalls.
     - `20261217-055437-378464` and `20261217-060757-151abf`: **124** pipelines each (including late compilations at 342–390 s).
   - **Crucial separation**: In `20261217-113236-887c49`, **118** pipelines compiled pre-match, **1** compiled 0.11 s into kickoff (`17:05:04.927 IST`, `VS F7123966049B8991, PS 7ABDFEFBCADB4BF9`), and **zero** pipelines compiled afterward during the remaining ~57 s of active `phase=12` gameplay. Shader compilation therefore explains pre-kickoff / transition stalls in cold `agent-play` runs, **not** the later `17:05:32–17:06:01` active-gameplay hitches.
2. **Synchronous `Full` resolve readback & `vkWaitForFences`**:
   - Oct 11 (`20261011T152259`) measured `106,373` fence waits totaling `188.554 s` wall time (`0.753 s` CPU) in 300 s, with 100% of long (>=1 ms) waits in `Reason::Resolve` (`14,826` waits, `147.609 s`).
   - Unmeasured in Dec 17 (`RESTREET_PERF_DIAG` off). Keep `Full` readback and completion waits intact until a controlled measurement justifies any change.
3. **Per-capture `CaptureGuestOutput` overhead** (`vulkan_presenter.cpp:564-767`):
   - Every 500 ms capture allocates a dedicated 3.68 MB readback `VkBuffer` + `VkDeviceMemory`, creates/destroys a `VkCommandPool` + command buffer + fence, locks graphics/compute queue 0, submits, and synchronously waits for completion.
   - Phase-binning all 1,633 active-gameplay capture-on intervals across the 500 ms capture cycle shows a small phase-locked perturbation: median `dt_ms` peaks at **34.03 ms (`p95=45.51 ms`, 29 intervals >40 ms)** in the `0–50 ms` bin after capture start and decays to **32.46 ms (`p95=42.51 ms`, 15 intervals >40 ms)** in the `450–500 ms` bin.
   - During the 2.80 s capture-paused window (`seq 3195..3291`, `n=84`), `max dt_ms=47.97 ms` (0 >50 ms) vs capture-active (`n=1,633`, 16 >50 ms, `max=108.74 ms`). Because 2.80 s is shorter than the ~3.4 s mean spacing of >50 ms hitches — and because >50 ms hitches occur across **all 10 phase bins** — capture readback adds modest periodic jitter (~1.5 ms median / ~3–4 ms p95) rather than explaining the 68–109 ms stalls.
4. **Continuous `[ONLINE]` log spam** (`ReXGlue/src/kernel/xam/xam_net.cpp:387,414,418`):
   - Offline sessions log `WSAWaitForMultipleEvents` and `WSAResetEvent enter/leave` at `REXKRNL_INFO` ~28 lines/sec (~15,500 lines / ~1.8 MB per 9-minute match). Not proven causal for 100 ms stalls, but avoidable background file I/O.
