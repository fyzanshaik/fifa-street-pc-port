# Measure a Mac agent session

Start a session using the [play guide](AGENT-PLAY.md). From another shell use
the game process ID in `child_pid` from live status. The parent PID measures
the supervisor instead. The sampler works with Python 3.9+ and does not send
signals to the game.

```sh
python3 scripts/restreet.py status --session "$id"
python3 scripts/restreet-metrics.py --pid "$child_pid" \
  --frames "build/macos/logs/agent-play/$id/frames" --seconds 100 --interval 0.5
```

The sampler prints one JSON object. It reads `ps` and optionally the latest
frame metadata. The initial sample may predate attachment. Repeated metadata
does not count as progress. Probe errors, malformed reads, capture failures
and missed samples need separate attention. Use the supervisor's result for
the actual child exit code. Run `python3 scripts/test-restreet-metrics.py`
to check the sampler independently.

## What the measurements mean

- CPU is aggregate process CPU across threads. 100% represents one logical
  core. RSS measures resident pages. Metal and compressed memory can make
  macOS physical footprint substantially different. [October measurements](../LOG/evidence/20261011-full-match-performance.json)
  included both. Short-term variation cannot establish a leak.
- Capture cadence is limited by the configured interval. A changing frame can
  be a blinking prompt. This sampler does not measure simulation speed or FPS.
- In [two December matches](../LOG/evidence/20261217-agent-matches.json),
  both 100-second samples near first kickoff returned 200 process readings
  and 200 successful frame metadata samples. The same linked candidate ran
  first with hooks off, then on. Median RSS was 613.7 and 643.0 MiB respectively.
  Peak sampled RSS was 656.6 and 826.7 MiB. Median CPU was 292.3% and 319.5%.
  Differences in play, replays, sampling boundaries and run order prevent a
  causal comparison. The module marker cannot establish call counts. Keep
  native memory hooks disabled by default.
- The [capture worker](MACOS-PERF-AUDIT-2026-12.md#capture-cost) reuses
  buffers. The Python verifier reads regular files at their known size on
  the common path and hashes the original buffer from the payload offset.
  A synthetic 1280×720 verification reduced peak traced Python allocations
  from 5,536,940 to 2,767,456 bytes. This saving applies to `inspect_pair`.

## Memory experiments to prioritize

1. Measure allocation time and peak footprint in VulkanPresenter capture
   staging. Reuse a transfer buffer, pool and fence only with correct resize,
   failure, synchronization and shutdown handling. Capture off should incur
   no allocation.
2. Audit the synchronous Full resolve path for redundant double buffering.
   Confirm all readers and completion boundaries before reusing a single slot.
   Exercise eviction with outstanding frames. Keep completion waits intact.
3. Compare disposable bundle copies with filesystem clones. Check new inodes,
   code signatures, isolation from source writes and fallback filesystems.
4. Measure idle upload pages and texture retention across several matches
   before changing cache budgets. Preserve the validated runtime profile.

These experiments remain open. Compare matching routes across repeated
sessions and record power, cache state, instrumentation and failure counts.
