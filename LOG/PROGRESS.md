# FIFA Street Eval — progress, findings and diagnostics

Last updated 19 December 2026. This is the consolidated engineering record for
[FIFA Street Eval](https://github.com/fyzanshaik/fifa-street-eval/tree/main)
based on [SamuelitoDaVila's ReStreet](https://github.com/samuelit0davila/fifa-street-pc-port).
Read this before resuming optimization. The original Windows work and licenses
are credited in [README.md](../README.md).

## Outcome and current direction

We started with a Mac-only machine, a game that could not reliably build/boot,
black-screen reports, an unresponsive autosave prompt, severe menu delay and
broken-sounding audio. The native port now reaches matches.
The owner reported intermittent buffering, visible stutter and a recovered
freeze during December keyboard play. Keep profiling separate from human
sessions. See [match measurements](../docs/MATCH-STUTTER.md) and
[upstream integration](../docs/MACOS-CHECKPOINTS.md).

Agent evaluation is now the primary goal. The [task catalog](../tasks/README.md)
and [evaluation guide](../docs/EVALUATION.md) describe the native runner and
post-match grading. Prior runtime and experiment notes below are historical.

This is a source-build Apple Silicon preview. It is not the original EA source;
it recompiles supported original Xbox binaries into native guest code, linked to
our host/runtime. Save/reload, every mode, multiple controllers, background/display transitions,
Intel Macs and sustained 60 FPS remain incompletely validated. Latest late
main-menu measurements are about 25 new displayed outputs/s, not proof of 60 FPS
or a measurement of simulation tick rate. Good gameplay is a human observation,
not an unattended full-match regression suite.

## Human-vs-AI trace forensics and control/breaker fixes — 19 December 2026

**Problem.** Auditing all nine completed live match traces (including two
owner-played `human-vs-ai` matches: `20261219-092412-c72b92` Human `1–0`
`gemini-decision-2` and `20261219-093641-5a8df1` Human `3–4` `deepseek-v4.1-flash-fast`)
exposed four concrete harness bottlenecks: (1) `action_to_control("shoot")` held
`buttons="B", rt=0.85` continuously without releasing, so carriers walked into the
goalkeeper (`10.8–23.9 ft/s` peak ball speed, `1` hard kick `≥55 ft/s` vs human's
`18`); (2) `RTTCircuitBreaker` used `700 ms` EWMA / `300 ms` healthy thresholds,
permanently locking ~`800 ms` LLMs into `OPEN_BREAKER` across all five DeepSeek
runs (`624–1,411` calls shed, `84.9%` local reflex ticks in `5a8df1`, `0` model
shots); (3) `build_decision2_questions()` listed 14 flat choices with `carry`
first, yielding `0` passes and `0` skills in `c72b92`; and (4) forward-only pass
filtering (`PASS_AHEAD_MIN = +1.0 ft`) blocked lateral/support 5-a-side passes
while strict condition names dropped `11` valid DeepSeek micro-plans.

**Changes.**
- `scripts/restreet_env/match_task.py`: added `_apply_charge_release_edge()`
  enforcing multi-tick charge → explicit release (`buttons=""`) + cooldown cycles
  (with `rt=0.0` and away-from-keeper aim on shots), heading-relative right-stick
  skill arcs with `lt=1.0`, per-backend `RTTCircuitBreaker` profiles (`llm`
  `1400/2200/4000 ms`, `decision2` `500/850/2000 ms`), situation-focused
  Decision-2 questions (5–7 choices), lateral/support passing (`PASS_SUPPORT_MIN
  = -10.0 ft`, forward targets sorted first), and plan condition synonym
  normalization.
- `scripts/restreet-live-hud.py` & `scripts/restreet-task.py`: aligned Adidas Z5
  HUD canvas (`+X` left, `+Z` up) with the in-game camera and added Pad-1 Away
  kickoff nudging (`phase == 2`, reducing kickoffs from `20.1 s` AFK timeout to
  `1.5–2.9 s`).
- `scripts/bench-microplan-harness.py` & `scripts/test-match-task.py`: added
  `VirtualTier2Worker.drain_retired()` for request-ID trace compatibility and 6
  unit tests (`TestControlAndBreakerFixes`).

**Verification.** `bash scripts/test-eval.sh` passed **187 / 187** portable tests
and all 12 Harbor task specs. Offline 15,679-sample replay
(`scripts/bench-microplan-harness.py`) confirmed `batched_microplan_llm` at
`1000 ms` RTT reached `38.73%` `model_controlled_pct` (`52.0 µs` Tier-1 p50),
`minimal_fallback_microplan` ran at `26.3–30.3 µs` p50, and `single_step_decision2`
improved to `52.93%` (`82.4%` accept rate, `738` est. input tokens/call vs `780`).
Live match validation of these fixes and request-level traces runs next.

## Evaluation cleanup

On 19 December 2026 the fork was renamed to `fifa-street-eval`.
The old README centered on installation and the flat JSON specs omitted
the task instructions and grading entry points. Each matchup now has a
Harbor-format directory. The native runner uses its environment JSON and
the task wrapper calls the shared verifier. The Mac game remains a local
dependency. No game data or generated source moved.

**Evidence and fixes.** Earlier summaries could count stoppages between
active samples, retain a passing verifier verdict after runner errors, or
report a window as complete without reaching full time. The suite now
checks the batch and credentials before launch, bounds supervisor startup,
stops on failed runs, records the supervisor exit and enables the cadence
logs required for grading. Keep human matches supervised. The runner now
preserves task pricing, scopes ambient keys to providers and omits key-file
paths from the recorded spec.

The old event log showed progress and goals but had no per-call attribution.
New request and result events share an ID with controller changes on the
same side. The verifier checks these links and requires model participation.
The HUD distinguishes action changes from model-controlled ticks.
Reward is separate from validity. Competitive trials score win/draw/loss
for the designated side. The showcase grades control coverage.

**Offline regrade.** [Nine completed local sessions](evidence/20261219-eval-regrade.json)
were graded into separate ignored directories. Six timed AI trials passed.
The older controls run contained malformed pitch JSON at line 2844.
Both human sessions exhausted their budgets. One lacked cadence diagnostics
and never reached second-half play. The other reached the second half.
The archives predate request IDs, so their attribution is aggregate only.
Historical results below retain their original grading rules.

**Checks.** `bash scripts/test-eval.sh` and
`uv run --no-project --python 3.14 bash scripts/test-eval.sh` passed 181
offline tests each, including all 12 native task inputs. Harbor 0.30.0
loaded all 12 directories via `harbor.models.task.task.Task` on Python 3.13.
Mermaid 11 parsed the README flowchart. Running
`python3 scripts/test-football-actions.py` separately exposed an
interpreter-sensitive replay check on 15,679 local samples. Mean update time
was 287.03 µs on Python 3.9 and 181.05 µs on 3.11, both above the 100 µs
threshold. The same 35 tests passed on 3.14 at 43.68 µs. The portable suite
runs the 34 synthetic cases separately. No threshold changed. No new game,
external inference or end-to-end Harbor sandbox run was performed for
this cleanup. Verify the new trace links and shutdown behavior in a future
supervised native trial.

## December 19 — Harbor-style AI-vs-AI match task, full football control verification & live Decision-2 match

Problem: The prior Python daemon restricted agents to basic movement, sprint,
and `A`/`B` taps, leaving most FIFA Street Xbox 360 controls (`X`, `Y`, `LB`,
`RB`, `LT`, `RX/RY` right-stick skills, `DPad` tactics, charged shots/passes)
unexposed and unverified in-game. In addition, menus should be provisioned
deterministically with identical teams (zero AI calls), with agents warmed up
at kickoff and graded afterward by an immutable post-match verifier (Harbor
task pattern).

Implemented (`scripts/`):
- **Full football action compiler & verifier**
  (`scripts/restreet_env/football_actions.py`, `scripts/test-football-actions.py`,
  35/35 tests, `67.8 µs/tick` across 15,679 trace samples): exposes all 24
  semantic FIFA Street actions (movement, sprint, `LT` Street Ball Control,
  charged `A`/`Y`/`X`/`LB+A` short/through/lob/flair/give-and-go passes,
  charged `B`/`LB+B` shots, `RB` flick-up, heading-relative `RX/RY` skill arcs,
  `LT` jockey, `A`/`LT+RT` contain, `X` tackle, `LB` switch defender, `Y`
  keeper rush, `DPad` tactics), persistent 5-role recognition
  (`GK/FIXO/LW/RW/PIVOT`), kickoff warm-up prompt generator, and empirical
  telemetry verifier.
- **Deterministic zero-AI match provisioner**
  (`scripts/restreet_env/match_provisioner.py`, `scripts/restreet-setup-match.py`,
  `scripts/test-setup-match.py`, 22/22 tests): drives identical-team `ai-vs-ai`
  (Pad 0 Home + Pad 1 Away, failing loudly if `active[1] < 0`) and `ai-vs-cpu`
  using coarse perceptual frame signatures and pitch telemetry gates with zero
  LLM calls.
- **Harbor task runner & standalone post-match verifier**
  (`scripts/restreet_env/match_task.py`, `scripts/restreet-task.py`,
  `scripts/verify-match-task.py`, `scripts/test-match-task.py`, 26/26 tests):
  supports `MatchTaskSpec`, kickoff warm-up prompt, non-blocking async Tier 2
  (`decision2` keepalive HTTPS and OpenAI-compatible `llm` / DeepSeek) over
  20 Hz Tier 1 control, automatic post-goal `phase == 2` kickoff nudging, and
  deterministic post-match `verification.json` grading.

Live isolated verification (`20261218-190509-1437ae`, see
[sanitized record](evidence/20261219-harbor-live-controls-vs-decision2.json)):
- Identical teams (`Chicago Fire` vs `Chicago Fire`), both virtual pads active
  (`active=[3, 9]` / `[4, 8]`), Home=`control_showcase` vs Away=live
  `gemini-decision-2` (`--readback-resolve fast`), 153.65 s active play,
  1,643 paired commands, exit 0 (`forced_stop=false`, `release_all_ok=true`).
- **Harbor Verifier verdict: `PASS` (`10/10` required checks passed).**
- **Empirical live control verification (`10/10` required families, `20/21` total):**
  `movement` 30/30, `sprint` 30/30, `street_control` (`LT`) 15/30,
  `short_pass` (`A`) 30/42, `through_pass` (`Y`) 22/30, `lob_pass` (`X`) 23/30,
  `flair_pass` (`LB+A`) 24/30, `give_and_go` 22/30, `shoot` (`B`) 26/57,
  `flair_shot` (`LB+B`) 8/29, `flick_up` (`RB`) 13/29, `skills` (`RX/RY`) 23/58,
  `jockey` (`LT`) 29/29, `contain` 29/29, `standing_tackle` (`X`) 25/43,
  `switch_defender` (`LB`) 21/29, `rush_keeper` (`Y`) 29/29, `tactics` (`DPad`)
  116/116.
- **Live `gemini-decision-2` AI-vs-AI metrics:** Away (`decision2`) won **2–0**
  with 63.07% possession, 3/5 passes, 18 confirmed shots, 14 confirmed tackles;
  **372 live calls / 370 responses**, **keepalive RTT p50 = `105.32 ms`** (p95
  `483.12 ms`), `0` output tokens, **`$0.0155` total cost**; persistent Unix IPC
  p50 = **`0.464 ms`** (p95 `0.715 ms`), decision gap p50 = `56.26 ms` (max
  `63.12 ms`); host cadence **`36.172 new outputs/s`**, **`0.0%` repeated
  presents**, `0` present timeouts, `CPU p50 = 75.0%`.
- **Two live bugs caught and fixed immediately:** (1) exact RGB checksum in
  `frame_signature` let the EA intro video trigger `title_start` 1 step early —
  switched live transition signatures to coarse perceptual `grid_hash`/`roi_hash`;
  (2) post-goal `phase == 2` kickoff pauses — added automatic `phase == 2`
  kickoff nudging to `restreet-task.py`. Next tuning item: relax the
  `has_control` gate in `TwoTierAgent` when `decision2` selects defensive
  intents (currently 225/336 rejections were defensive-state `has_control < 0.5`).

- **Live model-vs-model duels, batched micro-plans, `human-vs-ai`, and Live HUD**
  (see [sanitized record](evidence/20261219-harbor-deepseek-and-microplans.json)):
  - Added conditional 1–4 step micro-plans (`steps`, `until`, `if`/`else`,
    `cancel_on`, teammate actor-switch continuity, `MAX_INTENT_TTL_MS=3000`),
    `fallback_mode="minimal"`, bounded 5-event `TacticalMemory`, OpenCode
    Inference API `reasoning_effort="none"` (`deepseek-v4.1-flash-fast`
    486–987 ms vs ~2.8 s default), offline replay benchmark
    `scripts/bench-microplan-harness.py` (600 ms RTT: `46.5%` vs `20.4%`
    model-controlled ticks, −38% calls), `--full-match` halftime auto-resume,
    `--human-ai` mode across `pad.py`/`session.py`/`restreet.py`/`restreet-task.py`
    (Pad 0 human keyboard/gamepad, Pad 1 AI via `stream_one`), and real-time
    SSE dashboard `scripts/restreet-live-hud.py` (16/16 tests).
  - Four additional consecutive zero-touch Harbor matches (`6/6` total `PASS`,
    `0` provisioning retries each):
    - `gemini-decision-2` vs `gemini-decision-2` (`6c174b`): **0–1**,
      `$0.0151` combined, 34.33 FPS, `85.7%` vs `66.7%` passes.
    - `DeepSeek V4.1 Flash Fast` vs `DeepSeek V4.1 Flash Fast` (`fbef1f`,
      single-step schema): **2–1**, 110/110 HTTP 200 (`0` 429s), RTT p50 691 ms,
      31.61 FPS.
    - `gemini-decision-2` vs `DeepSeek` single-step (`926bb3`): **1–1**
      (`plans_accepted=0`, `model_controlled_pct=12.87%` on DeepSeek).
    - `gemini-decision-2` vs `DeepSeek` mandatory batched `"steps"` (`2c8cbd`):
      **1–2** (DeepSeek Away win; `plans_accepted=26/26`,
      `plan_steps_executed=33`, `plan_branches_taken=15`, `13.65` vs `10.06`
      controlled ticks/plan, −18% calls).

- **Zero-touch paired side-swapped Harbor benchmark (`N=2`, see
  [sanitized record](evidence/20261219-harbor-paired-decision2-vs-predictive.json)):**
  Added `tasks/*.json` specs, `scripts/restreet-bench-suite.py`, `min_call_interval_s`
  + HTTP 429 exponential backoff in `match_task.py`, and deterministic top-right
  EA-offline-banner detection in `match_provisioner.py`. Executed two back-to-back
  zero-touch runs (`restreet-bench-suite.py`, 0 manual inputs, 0 AI calls in
  setup, `0` provisioning retries in both runs, `active=[4, 9]` identical `CHI`
  vs `CHI`):
  - Match 1 (`20261218-194254-d6a7ba`): Home=`gemini-decision-2` **2–0**
    Away=`predictive` (`PASS 10/10`, 179.52 s active, 2,763 cmds, max gap
    57.32 ms, IPC p50 0.478 ms, 34.52 FPS, `accept_rate=58.52%`, 3 HTTP 429s,
    `$0.0134`, passes `83.3%` vs `62.5%`).
  - Match 2 (`20261218-194754-17aa4a`, side-swapped): Home=`predictive` **1–0**
    Away=`gemini-decision-2` (`PASS 10/10`, 170.91 s active, 2,754 cmds, max gap
    60.29 ms, IPC p50 0.523 ms, 33.14 FPS, `accept_rate=63.70%`, 4 HTTP 429s,
    `$0.0132`, passes `75.0%` vs `80.0%`).
  - Aggregate (`N=2` paired): **`gemini-decision-2` 2–1 `predictive`** (+1 GD),
    pass completion **`81.48%` (22/27)** vs **`68.75%` (22/32)**, total API cost
    **`$0.0265`** across both matches. Note: both matches were won by Home
    (illustrating why paired side-swapped design and `N >= 10` matches are
    required for statistical significance).

## December 18 — v2 rendering stack, uninterrupted daemon, and live Decision Models benchmark

Problem: On Apple Silicon macOS (`b2fe86f`), active match output averaged
20.71 new outputs/s in `full` readback (`053d9d`, 502 repeated presents,
216.819 ms worst active gap, 593 `presenter_fence_wait >= 1 ms` totaling
5,552 ms from per-capture staging churn) and 28.13 new outputs/s in 2-slot
`fast` readback (`44eb48`, still stalling ~24.12 ms/frame across two hot
3.59 MiB resolve keys). Meanwhile, 15-second rule-based controller bursts left
up to 5.052 s of inter-burst stationary gaps, and visual menu navigation burned
main-agent context on screenshots.

Parallel exploration: Benchmarked 10 standalone designs under ignored
`build/macos/experiments/` (5 rendering: R1 triple-buffered async readback, R2
adaptive selective readback v2, R3 lock-free flat indirect dispatch + inline
GPR/LR, R4 zero-churn capture staging + toast throttling, R5 event-driven
guest fence hub + `mach_wait_until` leeway pacing; 5 agent: A1 continuous match
daemon + keepalive IPC, A2 two-tier async reflex + intent hierarchy, A3
event-triggered Ramp-style decomposed decision pipeline, A4 predictive pre-aim
& lane-aware control, A5 confidence-gated hybrid latency router), plus trace
forensics confirming the 2-slot vs 3-frames-in-flight readback mismatch and
the 4.486 s achievement-toast repaint storm (`497/502` active repeats).

Integrated changes:
- **SDK (`patches/rexglue-macos-performance.patch`)**: Integrated R1 (3-slot
  `ReadbackBuffer` ring with targeted submission waits in `fast` mode via
  `readback_ring.h`), R3 Tier A (runtime-only demand-paged `mmap` flat
  `std::atomic_ref` indirect dispatch table in `FunctionDispatcher`, 404.1× at
  6 threads, TSan-clean), R4 (persistent zero-churn capture staging buffer +
  command pool + fence in `VulkanPresenter`, achievement toast steady-hold
  suppression & 30 Hz fade cap), and R5 (cross-dylib `GuestFenceNotifier`
  anchored in `librexruntime.dylib` + `LeewayAdaptiveSleepGuard` with idle
  decay in `Installer/recomp-template/src/guest_spin_hooks*`). Kept shipped
  default `readback_resolve="full"`, `clock_no_scaling=false`, and audio queue
  capacity unchanged (`8`). R2 (`some` v2) remains staged offline for follow-up.
- **Agent & Decision Models (`scripts/`)**: Added monotonic deadline + keepalive
  NDJSON IPC to `scripts/restreet_env/session.py`, integrated A1+A4 into
  `scripts/restreet-daemon.py` + `scripts/restreet_env/predictive_control.py`,
  and added Google Decisions API (`v1beta/decisions`, zero output tokens)
  clients and benchmarks in `scripts/restreet_env/decision_model.py`,
  `scripts/restreet_env/decision_vision.py`, `scripts/restreet-auto-match.py`,
  and `scripts/decision_model_bench.py`.

Validation and evidence (see
[sanitized record](evidence/20261218-v2-perf-and-decision-models.json)):
- **Offline tests (all passed):** `test-macos-patch-sequence.sh` (34/34),
  `test-macos-spin-hooks.sh` (`-O2` + ASan/UBSan), `test-macos-adaptive-some.sh`
  (50/50), `test-macos-perf-fixes.sh` (TSan), `test-macos-drawable-recovery.sh`,
  `test-macos-guest-clock.sh` (1,224 assertions), `test-macos-host-defaults.sh`,
  `test-macos-runtime-config.sh` (18/18), `test-macos-install.sh` (70/70),
  `test-restreet-session.py` (50/50), `test-restreet-pad.py` (31/31),
  `test-restreet-duel.py` (40/40), `test-match-host-health.py` (10/10),
  `test-diagnose-match-stutter.py` (19/19), `test-restreet-audio-windows.py`
  (9/9), `test-restreet-daemon-vision.py` (4/4), `test-decision-model.py`
  (45/45), plus ABI-clean full rebuild (441 targets), fresh-inode staging,
  `verify-macos-artifacts.sh`, `verify-macos-app.sh`, and `test-restreet.sh`.
- **Live Google `gemini-decision-2` benchmarks (`0` output tokens, `$0.10/1M` input):**
  Keepalive HTTPS p50 RTT measured **157.5 ms** (min 143.3 ms, 294 tok text)
  vs 357.6 ms for `gemini-decision-1`; 512×288 JPEG p50 **454.8 ms** (1,288
  tok). In a 42-call live ablation over 14 real match states (42/42 HTTP 200),
  `ascii_pitch` used the fewest tokens (715.0/call) and achieved **92.86%**
  `has_control` accuracy (Brier `0.0529`), `compact_json` achieved the highest
  action agreement (42.86%), and all formats hit **100%** agreement on
  high-confidence calls.
- **Live isolated verification match (`20261218-180513-e6a1f5`, `--readback-resolve fast`):**
  `restreet-auto-match.py` navigated menus to live kickoff using 22
  `gemini-decision-2` vision calls (`$0.0036`, zero coding-agent context
  images) and verified visually clean active gameplay (`clean_p = 0.968–0.986`,
  confirmed by direct screenshot inspection). Over 34 active-play windows
  (170.61 s), active output rose from **20.71 → 29.10 new outputs/s** (p50
  29.45, p90 32.59, max 34.09, kickoff/cutscene peak 37.88; median frame time
  49.87 → **33.35 ms**, GPU saturation ~99.9%). Even with an achievement unlock
  firing during the match, active repeated presents dropped **502 → 2 (−99.6%)**,
  `presenter_fence_wait >= 1 ms` dropped **593 (5,552 ms) → 0 (0.0 ms)**,
  `host_paint >= 1 ms` dropped **511 → 50**, and `Vulkan resolve wait` dropped
  **846 → 46** (zero hot-key active resolve stalls). `restreet-daemon.py`
  streamed **1,206 uninterrupted commands** over **149.57 s** (`3` segments,
  `0` restarts, persistent IPC p50 **0.739 ms** / p95 **0.972 ms**, max
  decision gap **74.44 ms** vs 5,052 ms baseline, `release_all_ok=true`).
  Session exited 0 cleanly (`forced_stop=false`, 479.81 s).

Caveats and remaining work:
- Live verification session `e6a1f5` ran pad 0 vs CPU (the visual navigator
  advanced through Quick Match without assigning pad 1 on Select Sides);
  a live two-pad full-regulation match exercising halftime side-swap in
  `restreet-daemon.py` remains to be run.
- `e6a1f5` recorded 17 active audio silence blocks across 5 of 474 windows
  (`0.019%`) during `thermal=fair` and a 580k VM-compression / 20.6k swapout
  spike; re-checking audio windows on a cool, low-memory-pressure dual-pad run
  is needed before changing any default config.
- Full-match live closed-loop evaluations comparing `gemini-decision-2`
  policies (A2+A3+A5) against predictive and rule baselines remain future work.

## December 18 — live two-pad regulation check

One authorized 600-second session ran at 08:05 UTC using the reviewed
private bundle and controller revision `be8fa26`. Used disposable saves,
guest output and two virtual pads. Chicago Fire and Chivas USA played
both three-minute halves, changing ends at halftime. Confirmed both goals
and the 1–1 score at 0:00. The game offered Resume Match. Stopped there
without playing extra time. Both game and supervisor exited 0 after
562.899 s without a forced stop. See the
[sanitized record](evidence/20261218-dual-regulation.json) and
[audio and presentation results](../docs/MATCH-STUTTER.md#two-pad-regulation-check).

Twenty rule-based bursts issued 3,935 paired updates. All acknowledged
neutral release. Four stopped at phase changes and one stopped on stale
data. The publication after sequence 2768 took 76.3 ms, longer than one
66 ms policy cycle. Kept the guard and checked the state before continuing.
Menus, kickoffs and burst boundaries were supervised. No model comparison,
human input recording or deterministic replay was attempted.

Filtered the sampler's full position records to the first through last
acknowledgement of each burst using paired UTC and monotonic timestamps.
In 7,771 samples the near-ball stationary proxy peaked at 0.066 s for
Chicago and 0.243 s for Chivas. Including gaps between bursts, Chivas
reached 5.052 s. The agent still needs continuous decisions during play.

The geometry check credited 11 trajectories. One was an outfield pass by
slot 8 to 9. Both kickoff formations showed slots 0 and 5 at their own
goals. Rechecking the recorded spans against those slots left five
distributions per side. Each included ball travel, a switch to a nearby
teammate and one increment to both pass counters. Added a reporting-only
`--keeper-slots` option and separated unconfirmed trajectories. Replayed
all 11 using each request publication as the time anchor. This reporting
change was verified offline only. The controller behavior did not change.

Ran `bash scripts/test-restreet.sh "$app"` before and after, plus
`python3 scripts/test-match-host-health.py` and
`python3 scripts/test-diagnose-match-stutter.py`. All passed, including
40 duel tests after the correction. Used `diagnose-match-sample.py` with
`--positions --host-health --interval 1`, then `restreet-audio-windows.py`
and `restreet-tempo.py` on local traces. No missed publications or probe
errors. Keep full readback and the normal profile unchanged.

## December 18 — keeper and audio verification

The continuous policy could request a pass without knowing whether the
ball reached a teammate. It now checks the pitch ring once after releasing
both pads. Repeated pulses can share one completion. The strict kickoff
test still requires press and release packets. The continuous loop reports
only trajectory evidence, with a keeper inferred from position and ball
height. See the [playbook](../docs/AGENT-PLAY.md#local-play-loop).

Replayed every other publication from three uninterrupted held-ball
stretches with a mock bridge. In the 22:56:45 UTC trace, sequences
2567–2899 and 3571–3902 yielded 84/167 and 83/166 pass requests. In the
23:06:07 trace, 2517–2680 yielded 41/82. These include lower ball heights
than the earlier replay. No stretch contained an attempt counter change,
and none scored a completion. A separate positive trajectory check on the
22:56:45 trace from sequence 4110 identified a ground pass from slot 5
to slot 9 at 4132. That check used the first publication as the time
anchor without attributing the pass to any input. This offline review
preceded the live check above.

The sampler can now save positions from its existing ring reads. Replayed
the 23:06:07 final ring in temporary storage. All 1,024 rows matched the
reader apart from read-relative age. The tempo tool parsed all rows.
Fixed an output collision that truncated the existing timing trace before
refusing to replace a positions file. A repeat run preserved all three files.

Ran `bash scripts/test-restreet.sh "$app"` against the reviewed private
bundle, including 39 duel tests, 21 pass-evidence tests and 12 guarded pass
tests. All passed, with preflight true and launch false. The 19 stutter
and sampler tests and 10 host health tests also passed.

The [audio report](../docs/MATCH-STUTTER.md#separate-match-audio-from-startup-and-menus)
aligns the compact pitch stream to runtime reports using the sampler's
paired UTC and monotonic timestamps. Checked six archived sessions against
an independent calculation. For UTC starts 16:44:30, 17:30:06, 20:21:20,
22:48:00, 22:56:45 and 23:06:07 on Dec 17, qualifying audio windows
numbered 71, 21, 166, 74, 75 and 11. The corresponding inserted silence
counts were 30, 0, 30, 0, 11 and 0. Lifetime counts were 44, 0, 90, 0,
11 and 4. The older 16:11:29 trace retained its 24 active blocks and
reported unavailable per-window timings as unknown.

Review caught a false clean report when only retained closed audio
probes were present. Exclude intervals starting after closure, reject
mixed runtime sessions and preserve the timing of the worst measured
silence interval per stream. All nine audio fixtures passed in a second
full offline preflight. These counters cannot establish perceived
sound quality or attribute the stall to any one runtime change.

## December 18 — performance review and two-pad play

The previous full-readback candidate had only 22.31 seconds of active
play. Its reduced aggregate CPU use warranted a longer check. Menu-only
results could not establish an App Nap fix or faster gameplay.

- Reviewed and exported the sixth patch against the pinned SDK with the
  first five applied. It covers scheduling, SDL queue lock scope, presenter
  waits, the window-paint timing marker, coherent mappings, completed-buffer
  eviction, lower log volume and experimental adaptive readback. Serialized
  observer replacement with guest invalidation. A delayed reader must check
  the completed submission and actual byte count before CPU access. Otherwise
  a required copy waits for the current slot. A skipped copy cannot count
  as a refresh. Preserved guest timing, audio queue size and full readback.
- Added the missing build switch and module checks for the optional spin
  sleeps. The first local incremental configure attempted code generation
  against an unexpanded input placeholder. Reused the verified generated
  objects and third-party build products in an isolated build instead.
  The real GPU build caught a protected nested type referenced by an
  external helper that the extracted fixture had accepted. Deducing its
  type fixed the build. Rebuilt the host, runtime, GPU plugin and hooks,
  relinked both guest libraries and packaged a fresh private bundle.
  A clean code generation and full dependency rebuild remain separate checks.
- The six-patch sequence passed on pinned source including upgrades, reruns
  and rejected conflicts. Ran the spin option and hook tests, adaptive and
  in-flight readback tests, performance fixtures, host defaults, config,
  drawable recovery, runtime clock, keyboard, shader storage, host health,
  stutter and the offline play suite. The rebuilt runtime passed 48 enabled
  checks including real SDL software streams. Artifact and bundle checks
  passed. Both live samplers completed with zero reported pitch misses.
- Compared two fresh dual sessions using Chicago and Chivas on Adidas Z5.
  The first ran full readback with the earlier spin candidate. The second
  used fast readback on the rebuilt candidate. Both exited 0 without force.
  See [interval selection and results](../docs/MATCH-STUTTER.md#december-18-review).
  Neither a causal speedup nor elimination of audio dropouts is established.
- Each session ran three 15-second local policy bursts of 222 paired
  updates each at about 15.1 Hz. One burst per session ran with guest
  capture suspended. Capture resumed at 333 from 332 and 330 from 329.
  Slower six-second paired tests observed driver press and release on both
  pads for 29/29 and 30/30 commands. Stream acknowledgements alone cannot
  prove reads. Both teams recorded completed passes. Both tests stopped in
  the first half at 0–0. No human recording or model evaluation took place.
- Ran the tempo estimator on full-precision samples between the first
  and last acknowledged update of each continuous burst, breaking at
  sequence gaps. In 1,317 samples per run the longest stationary spells
  meeting the near-ball proxy were 0.10/0.00 s and 2.03/8.48 s respectively
  for home/away. The long hold was a goalkeeper with the ball raised and
  teammates beyond the short pass radius. It persisted at 15 Hz.

The follow-up review separated POSIX priority values from relative worker
priorities. Cross-thread macOS requests apply at entry or the next SDK wait
or sleep. This avoids interrupting guest execution. A compute-only thread
can defer such a request. Guest priority overrides stay disabled by default.
The adaptive policy now records a skip under the invalidation lock, caches
address lists, and limits the table scanned on guest writes to 256 entries.
The wait hook rejects the unmapped top 3 MiB and distinguishes a new wait
at a reused address using the guest initialization timestamp. Re-exported
the SDK patch and rebuilt all affected targets.

The continuous controller now aims at a free teammate and can request a
keeper pass with release gaps. On replay of the recorded high-ball samples
from the fast session, it requested distribution on 48/97 home and 78/156
away decisions at half the publication rate. This tests decisions only.
The live supervisor also checks for linked spin support and reports failed
neutral release. Neutral confirmation with an unchanged packet counts as
an acknowledgement only.

The final rebuilt full candidate (23:06:07 UTC) passed preflight and both
controllers reached gameplay. The revised loop sent 55 paired updates at
15.11 Hz before a phase change stopped it early. Neutral release succeeded.
The child exited 0 at 130.213 s without force. Only 13.67 s met the active
filter, with one complete cadence report and 11 complete audio windows.
Four silence blocks occurred outside those windows. This was a guard check,
not a sustained comparison. Live keeper distribution remains unverified.
The final focused controller suites passed 31 pad and 36 duel tests.

## Technology and reproducible inputs

| Component | Role / constraint |
|---|---|
| ReXGlue SDK | Recompilation, guest runtime, kernel/input/audio/graphics; pin `c94f5ebdcb3c9d1a460ca48e04f9758448f8d518` |
| Generated C++ guest code | Derived locally from the owner's original XEX modules; never committed |
| C++23 / AppleClang | Native host, runtime and guest code; AppleClang 16+ or LLVM Clang 18+ |
| CMake + Ninja | SDK and consumer builds, Mac presets and artifact staging |
| Vulkan + MoltenVK | Xenos translation and host presentation through Metal; bundled SDK dependencies, not Homebrew Vulkan |
| Cocoa / SDL3 | Native window, physical/keyboard controller input and host audio |
| Xbox audio format | Guest planar big-endian float32, 256 frames × 6 channels, 48 kHz |
| Runtime diagnostics | Opt-in JSONL, stage timings, source audio counters, thread CPU and principal-GPU timestamp spans |
| Test machine | Apple M5 MacBook, arm64, 16 GB RAM, macOS 26.6.2; results do not establish compatibility with every Mac |

The exact three supported module hashes are in
[`scripts/supported-macos-inputs.json`](../scripts/supported-macos-inputs.json).
Guest-address hooks make a revision guard essential. Other regions/revisions are
rejected, not silently recompiled at wrong addresses. No game data is published.
The bundle links to the owner's extracted GameData and needs that folder to stay
in place. SDK/generated code/build products and raw diagnostics remain ignored.

Production patch order:

1. `patches/rexglue-macos-base.patch` — saved tested pre-v1.1 project runtime
   adaptations (formerly `rexglue-local-changes.patch`).
2. `patches/rexglue-macos-portability.patch` — saved Mac fixes and opt-in probes.
3. `patches/rexglue-macos-drawable-recovery.patch` — acquire/drawable recovery.
4. `patches/rexglue-macos-texture-fetch.patch` — upstream Vulkan size decoding.

Old input/presentation experiment patches are not in the production stack.
The Mac implementation was tested from upstream `1bd7d9b`. It was first
published on `macos-support`, then merged into the owner's `main` at their
request. Windows v1.1 (`edc0783`) is retained; the Mac stack uses a separate
byte-identical saved base patch so the newer Windows SDK changes are not
silently activated on Mac. Integrating those changes into the Mac runtime needs
fresh patch-stack, ABI, build and gameplay validation.

## Chronological findings

### 1. Mac build and compiler portability

**Problems.** Xcode licensing initially blocked compiler tools. Windows CRT
functions, SDK paths/scopes, module names and generated registration size also
blocked native builds. The repository did not have a complete Mac workflow.

**Changes.** Added `scripts/build-macos.sh`, Mac CMake presets, pinned recursive
SDK preparation, supported-input preflight, Mac manifest/template overrides,
canonical staging, `.app` packaging and artifact/bundle verification. POSIX font
I/O uses `fseeko`; SDK version probing uses the SDK source rather than consumer
Git tags. The Vulkan ICD helper derives its source from `REXSDK_DIR` when the SDK
subdirectory's `REXGLUE_ROOT` does not reach the consumer scope.

**Large registration tables.** Approximately 159k registration calls in one
function were pathological for the Clang backend. A Mac-only generator override
chunks calls into 512-call helpers without changing the registration sequence.
Data-only registration/init tables use `-O0` without PCH; guest hot code remains
optimized. Merely reducing compiler optimization for every guest file would
penalize runtime work and did not address the right compilation seam.

**Evidence.** Native builds/packages and clean-snapshot builds completed during
the investigation. Compile checks prove artifact integrity, not gameplay.
The low default parallelism (`--jobs 2`) protects a 16 GB machine; the first build
takes tens of minutes. The owner completed the Xcode license step manually.

### 2. Guest module loading and startup object lifetime

**Module loading.** Generated modules register bare target names. Windows adds
`.dll`; POSIX `dlopen` does not invent `lib<target>.dylib` or search the same way.
The Mac loader resolves the actual dylib beside the host and reports `dlerror`.
Windows loading behavior is retained. Packaging verifies actual registration and
image info via `dlopen`, rather than treating file existence as success.

**Startup crash.** Guest `sub_820509A8` started its worker before constructing
both CEvent objects that the worker signals. On a multicore host, the worker
could read still-null fields at `this+0x4C/+0x50` and fault at guest address `0x4`.
Two revision-specific mid-assembly hooks construct and publish both events
before spawn, then skip the redundant original constructions. Unexpected state
or allocation/constructor failure is fatal rather than permitting the unsafe
spawn. `guest_start_events_core.h` supplies a testable ordering seam.

**Lesson.** Repeated launch attempts and object-lifecycle theories were too slow
without an exact guest fault, relevant instruction path and an ordering fixture.
Do not treat a successful worker task or a window opening as proof the runtime
started correctly.

### 3. App packaging and black-screen/acquire recovery

**Packaging.** Bundle host/runtime/GPU/guest dylibs/config/Vulkan files together.
The host and its shared libraries must come from one consistent build. Updating
only a next-to-host copy can miss the linker's canonical output. Later work
identified the same stale-copy hazard for the GPU plugin.

**Fresh inodes.** Rewriting signed Mach-O files in place can retain macOS vnode
signature state and cause the next launch to be killed. Packaging uses a fresh
staging directory and a rename/rollback, not an in-place executable overwrite.

**Black-screen investigation.** A render-thread sample in `nextDrawable` can
be a normal wait; it did not by itself prove a permanent freeze. Acquire/recovery
classification and sync-object replacement have 45 unit checks and production
build verification. Recovery is saved in its own stack patch. Early boots
reached title/autosave, but we never proved every reported black screen came
from this acquire path or that resize/background recovery is fully fixed.

**Lesson.** Separate classifier correctness, artifact integration and actual
screen behavior. Neither a unit pass nor a stack dominated by a wait is a
complete live presentation diagnosis.

### 4. Controls and the autosave prompt

The owner reported that Space would not dismiss the autosave prompt. Some
runs later progressed title → autosave → loading → EA logo → main menu via
manual keyboard input. Focus explanations remained inferences until input
routes were inspected. We added opt-in keyboard-to-guest tracing and tested the
real MnK driver without automating the game window.

The stable profile is `config/macos/keyboard-arrows.toml`: arrows move,
Space=A, D/Backspace=B, A=X, S=Y, Q=LT, E=RT, W=LB, R=RB, IJKL=right stick,
Z/C=stick clicks, TGFH=D-pad, Tab=Back, Return=Start. Xbox prompts stay visible.
A real-driver fixture verifies the bindings, releases, move+sprint+pass together,
and the Start+B exit combination. Bare Shift/Ctrl/Alt were avoided because
exact modifier matching can suppress the unmodified movement binding.
See [the complete control reference](../docs/CONTROLS-MACOS.md).

### 5. Idle audio-worker CPU and generated PowerPC fences

**Wait bug.** A multi-object alertable wait polled in 1 ms slices; POSIX duration
rounding could reduce the remaining sleep to zero. The idle worker then spun.
A real-runtime fixture reproduced about 100% of one CPU core before the precision
fix and about 1% after it. Timeout, token selection/consumption, wait-all and
shutdown semantics are tested. This removed wasted idle CPU; the first manual
comparison still had bad menu/audio, so it was not the entire symptom.

**PPC barriers.** Missing `sync`, `lwsync` and `eieio` generation was separately
reproduced. The backport emits the required fences. Checks cover real instruction
emission and ARM64 assembly, and the game rebuild audits 453 generated fences.
Memory correctness matters on ARM; these checks do not imply a measured FPS gain.

### 6. Measure frames and audio before guessing

Added opt-in audio producer/callback counters, stage wall and thread CPU scopes,
frame sequence markers, principal GPU timestamps and thread CPU snapshots.
Detailed bounded queues report lost records; summaries remain available.
Software-only real SDL callback and concurrent recorder tests exercise the actual
runtime seam without opening an audio device. ThreadSanitizer stress tests cover
recorder concurrency.

**Host presents are not new frames.** The old host loop could present one guest
image repeatedly at 60/s while the guest produced near one new output/s. We
tracked swap signature, processor arrival, output publication and host sequence,
so repeated presentation could not masquerade as gameplay FPS.

**Sampling perturbation.** One long gap coincided with external stack sampling;
we collected a comparison without that sample. Phase timing, cache state and
measurement overhead must be recorded. GPU query spans are principal-command
spans, not the complete GPU/host frame time. Stack counts are wall observations,
not CPU percentages. Fence/register/pipeline durations overlap, so adding their
wall totals is invalid.

### 7. Queue submission experiments — partial improvements and a crash

The refined slow-menu run `20261010T005303.522510Z` attributed 101.638 s of long
GPU-Commands queue acquisition to shared queue locking; 99.77% overlapped presenter
submission holding that queue. Principal guest API calls totaled only 0.388 s.

An asynchronous MoltenVK comparison (`20261010T005701.200429Z`) reduced queue
acquisition to 3.962 ms and improved whole-run new-output cadence from 4.06/s to
5.90/s, with smoother early navigation reported. Late cadence still fell below
1/s and resolve fence waits rose to 112.776 s. Removing one wait moved work;
it did not prove end-to-end performance was fixed.

A later asynchronous/unpaced presentation comparison crashed before the main
menu in a MoltenVK callback-copy path (`_block_object_assign`). A standalone
presentation stress fixture passed but did not reproduce the game's lifecycle.
Synchronous submission became the stable comparison setting. Host-only unpaced
presentation is kept separate from guest vsync/time. Do not re-enable async as
an optimization merely because the synthetic fixture passes.

### 8. Hidden overlays caused continuous host redraws

Even with no visible overlay, the achievement toast and exit dialog requested
continuous repaint. A 45-second paint-origin trace recorded 9,211 custom paint
events with two registered dialogs asking for redraw. Fixes let dormant dialogs
sleep and wake on notification/input, retaining animation, expiry, confirm,
cancel and teardown behavior. Actual UI-owned runtime scheduling fixtures failed
before the fix and passed afterward.

**Integration mistake.** Early candidates replaced runtime/GPU dylibs but did
not rebuild the consumer host. `ReXApp` is compiled into that executable, so its
notification-wake integration was missing. Rebuilding all three corrected the
candidate. The full-host run `20261010T092816.972034Z` had improved music/movement:
repeated presents fell from 20,101 to two; queue-acquisition wall time fell from
72.600 s to 0.145 s; audio silence insertion fell from 0.885% to zero on the same
endpoint. Most late windows reached 23–25 new outputs/s. This was a scheduling
improvement, not a 60 FPS result.

### 9. Persistent shader-cache read position on Darwin

The remaining 11.162-second output gap was traced to compilation: the longest
10.848-second GPU command batch contained 10.740 s of graphics pipeline creation
(99.01%). The cache opened description/shader files in `a+b`; the Darwin stream
was initially at EOF. Existing headers were missed and caches reset each launch.

A failing real-file fixture reproduced initial position 4 / zero bytes readable
for a four-byte file. `OpenShaderStorageFile` now seeks to zero before reading,
retaining append writes and closing on seek failure. Header/record reload,
append, second reopen and invalid path tests pass. The next run preloaded all
79 persisted graphics pipelines. Later sessions preloaded about 120.

The cache-fixed restart `20261010T095318.756591Z` reached usable gameplay, with
remaining audio breakup. It stopped at the owner's request: wrapper exit 130
was interruption, while the game exited 0. Do not report that as a game crash.
Existing user shader caches are outside the app bundle; rebuilding/repackaging
the app must not casually wipe them. Correct description reload does not avoid
all new Metal pipeline compilation; cold/warm startup remains a confound.

### 10. Source audio content and a rejected buffering guess

Added numerical-silence, non-silent lag-1/lag-4 repetition, invalid/out-of-range
float sample and peak counters. Guest PCM is decoded as big-endian float32;
positive/negative zero count as silence, NaN/Inf are distinct from range excess.
Legacy byte fingerprints remain for compatibility. Old traces without these
fields are unknown, not measured zero. No PCM recordings are saved.

The content run `20261010T100957.527778Z` had slight audible breakup yet zero
backend-inserted silence and zero invalid/out-of-range source samples. Non-silent
repeats occurred only around elapsed 23–25 s. Later source silence could be an
intentional passage or an upstream gap; aggregate counters cannot distinguish
those. Increasing the queue was not supported by this starvation evidence and
was not promoted. Default remains eight 256-frame blocks (about 42.7 ms of
queue capacity, not measured end-to-end latency).

Seven source-content checks, real SDL callback checks (20 disabled / 30 enabled),
JSONL round-trip/accounting and recorder TSAN stress pass. A fixture measured
roughly 1.10 μs/block disabled and 8.41 μs enabled; probe overhead is a fixture
measurement and diagnostics remain opt-in.

### 11. Native fence polling was slower, not an optimization

A headless MoltenVK benchmark compared full blocking with up to 200 μs of status
polling followed by the same required completion wait. Four alternating-order
rounds per mode checked all 8,100 GPU-written 4 KiB readbacks. Mean round-average
wait was 247.314 μs blocking versus 291.273 μs polling; caller CPU was 9.557 versus
208.639 μs/operation. Polling stayed disabled. A small serial fill is not a game
frame; the benchmark cannot predict FPS. Completion waits cannot be skipped
because the CPU consumes GPU-written data.

### 12. Mac guest clock: fractional time loss and reader contention

The 90-second CPU profile `20261010T101809.575426Z` observed Main XThread largely
in guest `sub_82613E70` → `sub_82725190` → `QueryGuestTickCount`, with a busy deadline
loop. EAAudioCore Dac also read that clock and could block on its shared mutex.
The sample began at 60.5 s; the user confirmed the main menu at about 69.2 s, so
exact sample phase remains uncertain. RenderThread had a separate hot guest path
through `sub_82713710` / `sub_826FCC30`.

**Reproduced clock error.** The real runtime at 50 MHz guest / 24 MHz host floored
every tiny delta, throwing away fractional ticks on each read. Under heavy reads,
nominal 1x guest time measured 0.960726 (one reader) / 0.980007 (eight readers) of
host rate. The existing bypass stayed near 1x. The same-app bypass run
`20261010T102447.092264Z` received “Better” music feedback but late output rates
fell to 18–20/s. Bypass also changes origin and disables scalar/wall-time controls,
so it was not adopted as the solution.

**Fix.** Mac-only anchored rational conversion computes elapsed guest time from
a stable host/guest anchor, independent of read count. Atomic coherent mapping
snapshots allow readers to avoid shared state mutation and the mutex. Rare
config updates use one writer mutex, invalidate readers before sampling the
rebase time, and publish all fields together. An interrupted reader falls back
to the mutex instead of spinning around a descheduled writer. Checked 64-bit
multiplication keeps wide division off the usual path; 128-bit conversion handles
large products. Scalar quantization is preserved; rebasing may lose less than
one guest tick per config change, not per query. Windows clock logic is retained.

**Correctness evidence.** 1,224 mapping assertions pass ordinarily and under
ThreadSanitizer, including eight readers against a scaling writer, exact 25/12
conversion, read-count independence, monotonicity, coherent mapping, interruption,
large products and continuity. Public runtime APIs test 0.5x/1x/2x rate, frequency,
durations, guest wall-time overrides and uptime. The real-runtime rate regression
passes at 0.999924 / 1.000006 with one/eight readers. Fixture throughput improvement
is not extrapolated to game FPS.

**Manual evidence.** The normal-clock candidate `20261010T103730.761417Z` received
“Main menu—music and movement improved.” Confirmation was recorded at elapsed
75.806 s; the remaining section was requested at the main menu. It exited cleanly
at the 120-second bound (121.140 s overall, game exit 0). No audio-buffer change
was made. Later owner feedback described gameplay as good/everything fine and
asked to pause optimization and package/document the work.

## Selected comparable measurements

These are sequential observations, not fully phase/cache-matched benchmarks.
All three recent audio runs used synchronous submission, host unpaced mode,
idle-overlay suppression and frame diagnostics. The bypass changes more than
mutex behavior. Exact earlier menu-entry times are not known.

| Measurement | Content baseline | Clock bypass | Anchored Mac clock |
|---|---:|---:|---:|
| Run suffix (20261010 UTC) | 100957.527778Z | 102447.092264Z | 103730.761417Z |
| Human report | Slight breakup | Better | Menu music/movement improved |
| Late new outputs/s, rows ending 90–120 s | 25.236 | 18.381 | 24.565 |
| Largest producer gap, ms | 30.288 | 38.277 | 26.639 |
| Largest callback gap, ms | 23.318 | 23.402 | 23.317 |
| Inserted backend silence | 0 | 0 | 0 |
| Non-silent repeated blocks, lag-1 / lag-4 | 17 / 13 | 454 / 430 | 1 / 0 |
| Invalid / out-of-range source samples | 0 / 0 | 0 / 0 | 0 / 0 |
| Pipeline creation wall time, whole run | 7.555 s | 0.630 s | 13.481 s |
| Lost detailed frame points | 1,054 | 1,164 | 1,462 |
| Game exit / stop reason | 0 / time limit | 0 / time limit | 0 / time limit |

For the latest recorded thread intervals, RenderThread averaged 98.85% of one
core and Main XThread 90.63%. The clock correction did not remove guest busy
waiting or prove a frame-rate increase. The next performance investigation, if
requested, is a fresh RenderThread/resolve-path profile before changing pacing,
synchronization or readback semantics.

## Evidence and diagnostic locations

Portable summaries of all 17 retained performance-check sessions with an
analysis file are in [LOG/evidence/macos-measurements.json](evidence/macos-measurements.json). Raw traces remain
local under `build/macos/logs/`; they total gigabytes, contain machine paths and
are not a sensible Git payload. Game-derived code/caches and any memory/core dumps
must stay private. The summaries retain run IDs, actual counters, artifact/patch
hashes where available, event losses and limits; they are not complete raw traces.

Historical detailed methodology and experiments remain available:

- [Frame/presentation diagnostics](../docs/MACOS-FRAME-DIAGNOSTICS.md).
- [Audio/runtime diagnostics and collection](../docs/MACOS-PERFORMANCE-DIAGNOSTICS.md).
- [Pinned runtime research and primary-source links](../docs/MACOS-RUNTIME-RESEARCH.md).
- [Build and advanced host/control/capture seams](../docs/BUILDING-MACOS.md).

Important local artifacts: `guest-clock-candidate/out` is the tested normal-clock
candidate; `audio-content-candidate/out` is the baseline/bypass candidate;
`shader-cache-candidate/out` is the earlier playable cache candidate. Canonical
build/play output is `build/macos/out`; normal play must not silently prefer an
old candidate just because it exists. A release-preparation build stages the
current source and stable config there. Experimental paths remain historical.

## Operating rules and mistakes to avoid

1. **Human availability matters.** Bounded tests unexpectedly closed before the
   owner started a match or while they were away. Normal play has no timer;
   announce test duration and keep controls manual under the current instruction.
2. **Inspect worker evidence.** Early iterations relied too heavily on done
   notifications. Read changes, commands and actual results. Parallel workers
   added coordination cost; the owner requested single-agent optimization until
   explicitly authorizing OpenCode again for release preparation.
3. **Persist ignored SDK work.** `ReXGlue/` is not committed. Saved patches, new
   private headers, build inputs and stack tests must reproduce the work.
4. **Patch stacks overlap.** A later patch can invalidate an earlier reverse-check.
   Check the full ordered stack and partial-prefix states before mutating it.
   Twenty real-Git stack checks cover clean, full, partial, conflicted and
   unrelated-edit cases; don't declare an earlier patch missing from one hunk.
5. **Rebuild/stage all consumers.** Host integration and canonical runtime/GPU
   staging matter; a successful targeted library build can leave stale copies.
6. **Preserve fresh Mach-O inodes.** Use package staging/rollback. Verify bundle
   architecture, dependency resolution, byte equality and guest module loading.
7. **Don't overinterpret counters.** 60 host presents/s can mean repeated images;
   zero backend silence can coexist with audible defects. Samples, cache state,
   endpoint and phase have material effects.
8. **Keep failed experiments.** Async crashed in the real game, polling consumed
   more CPU, and clock bypass changed time semantics. Document them to avoid
   repeating plausible but harmful changes.
9. **Don't remove correctness waits or fake guest time.** Prove a bottleneck and
   preserve data visibility/time controls. Smaller native GPU spans don't mean
   every guest resolve may skip completion.
10. **Keep SDK/app ownership clear.** Read dependencies, change persistent source,
    run focused real-seam regressions, then test the rebuilt game manually.
11. **Don't claim original source or full agentic support.** Host/runtime seams
    are editable; the original game was recompiled. Virtual-pad/capture fixtures
    do not establish completed human/AI or AI/AI matches.
12. **Protect private inputs.** Never commit game data, original executables,
    generated guest code, raw PCM, private paths, credentials or giant traces.

## Release preparation: install, controls and reproducibility

The owner paused deeper optimization after good gameplay feedback and requested
publication on their fork. Codex owns README, agent instructions and this log;
OpenCode Build sessions use verified official `deepseek/deepseek-flash` for the
implementation. The game remains closed; all new helper checks use fixtures.

Normal play now selects the canonical `build/macos/out/FIFA Street.app`, has no
shutdown timer and clears diagnostic opt-ins for its child. Historical candidate
folders no longer silently override it. Runtime settings have a single source
in `config/macos/fifastreet-runtime.toml`; both terminal and Finder use that
persisted config. A Mac host helper establishes synchronous MoltenVK submission
before GPU initialization while respecting an explicit environment override.
The pinned MoltenVK already defaults to synchronous; setting it explicitly
makes the intended comparison configuration clear.

The build combines that runtime config with the shipped arrow/Space profile,
stages both canonical runtime and GPU libraries, verifies their bytes and
packages a fresh bundle. The opt-in installer targets `~/Applications` and
preserves an absolute GameData symlink instead of copying assets. It requires
`--force` for replacement, stages before swapping and keeps rollback inside an
owned temporary directory.

Review exposed several useful failures before publication:

- The first profile rewrite stopped at its header and deleted later settings;
  an empty profile could erase the file. Validation must precede replacement,
  with all nonbinding lines and file modes preserved.
- A later rewrite retained real TOML sections but appended keys inside their
  scope. The real SDK/MnK loader reproduced incorrect arrow input, even though
  text-only checks passed. Root bindings must precede tables. Test loaded
  behavior as well as preserved bytes.
- A real GameData directory would copy assets during installation. Require a
  resolving absolute symlink, not merely a file reachable through a directory.
- Textual destination comparisons missed aliases of the source; a public
  `.previous` rollback name could delete an unrelated backup. Canonical path
  comparisons and an owned staging directory avoid those errors.
- Helpers must reject malformed quoted profiles and install destinations inside
  the source bundle, before mutation or copying.

The original reviewed install regression went from 24 passing / 26 failing to
50 passing / zero failing. Play argument checks went from 3 passing / 4 failing
to 7 passing. The final helper suite has 70 passing / zero failing checks,
including root and nested TOML tables loaded by the real MnK driver, strict
quoted-profile refusal, idempotency and refusal of source-descendant installs.
Runtime config (18 checks), host defaults and build portability (72 checks)
also pass. No fixture is a new live-match check.

The owner's fork `main` already contains a newer Windows release and substantial
SDK changes. `macos-support` preserves the upstream baseline (`1bd7d9b`) used
for Mac validation rather than silently combining an untested SDK stack. The
remote `origin` is the owner's fork; `upstream` retains the original repository.
Upstream author/license credit remains intact.

### Final integration evidence (10 October 2026)

The normal `build-macos.sh --gamedata <private-game-data> --jobs 2` invocation
finished with exit 0: SDK preparation, regeneration, host/runtime/GPU compilation,
canonical staging and bundle verification. This was an incremental integration
build, not a new full clean rebuild. Regeneration reported 0 written / 861
unchanged files. Both before and after the CMake generation step, startup hooks
and 453 barriers (29 `eieio`, 393 `lwsync`, 31 `sync`) passed verification.

| Final check | Result |
|---|---|
| Fresh pinned-source patch-stack reproduction | 20 passed, zero failures |
| Clock mapping and concurrency | 1,224 assertions, ordinary and ThreadSanitizer |
| Public runtime clock controls and rate | Passed; normal guest/host rate 0.999764 with one reader, 0.999999 with eight; monotonic |
| Real-runtime idle wait behavior | Zero failures; CPU ratios 0.010 nonalertable / 0.013 alertable |
| Shader storage reload | Existing header, append, second launch reload and invalid-path checks passed |
| Codegen fences | Real decoder/writer and emitted ARM64 `dmb ish` checks passed |
| Startup, controller bridge, frame capture and source-audio fixtures | Passed |
| Install/profile helpers | 70 passed, zero failures, including real SDK section-scoping regressions |
| Play arguments / runtime config / portability / host defaults | 7 / 18 / 72 checks and host-default behavior passed |
| Staged, bundled and installed keyboard configs | 25 bindings, releases, move+sprint+pass and exit chord passed through real MnK |
| Canonical output and packaged `.app` | Architecture, dependencies, canonical runtime/GPU bytes and guest-module loading passed |
| Installed copy at `~/Applications/FIFA Street.app` | Installation and bundle/control verification passed; GameData remains an absolute link |
| Publication hygiene | Script syntax, local documentation links and source whitespace checked; no game assets, generated code, binaries, credentials or raw logs staged |

The new host contains the MoltenVK environment default; it is compiled and
packaged, not merely copied from a previous candidate. The app was not launched
for this release preparation, and the installed copy remains closed. Manual
performance/playability evidence is from the earlier recorded candidates and
owner feedback. No new live-match, save/reload or sustained-frame-rate claim is
made. Final artifact and patch hashes, commands/results and all retained run
summaries are in [the evidence file](evidence/macos-measurements.json).

The normal build currently analyzes the manifest once explicitly and can repeat
that pass through CMake after rebuilding its generator. The final regeneration
was unchanged, but those analyses still take minutes. Incremental compile reuse
does not make the entire build instant; avoid starting full builds during a
manual performance comparison. Optimizing generation caching is future work.

### Integration into the fork's main branch

The owner requested delivery on `main` after the initial `macos-support` push.
Both histories are merged, without a force push. The existing Windows v1.1
installer, launcher, changelog and SDK patch are preserved. README and status
conflicts combine Mac instructions with the upstream Windows v1.1 validation
record rather than downgrading it to v1.0.

`patches/rexglue-macos-base.patch` is an exact copy of the validated base patch
from `9116774` (SHA-256 `d5eac5126ad83fc794ef72be7d59eb9f9d7fedd34bcf8d37cc3ee434597e5e70`).
The Mac builder and two stack/recovery tests select that file. The newer Windows
`rexglue-local-changes.patch` remains byte-identical to `edc0783`. All three Mac
stack payloads are unchanged, so the tested SDK and installed app need no new
rebuild for this path-selection change. There was no game launch.

Fresh stack reproduction passed 20 checks; portability passed 72; drawable
recovery GREEN checks passed and the RED controls failed as intended. Supported
input check-only preflight also passed. These are integration checks, not a
performance comparison against Windows v1.1.

The upstream changes are worth future review: adaptive `Some` readback refreshes
invalidated/sporadic GPU result ranges to reduce stale-data visual artifacts
while avoiding unnecessary GPU-to-guest-memory copies. It is the most relevant
performance experiment for our Mac `Full` path. The upstream VSync improvement
has Direct3D 12 validation, but Vulkan VSync is explicitly untested in its status
record; no MoltenVK improvement is assumed. Logo Mods support and Windows
launcher/direct-play/scaling changes serve customization and Windows usability.
Preserve this working baseline and measure a separate readback candidate before
changing the Mac production defaults.

### Reusable normal-play log viewer

The owner requested a single command for logs before starting the next game.
The original printed `tail -f` path was session-specific: following the previous
file would not follow a new launch. `scripts/logs-macos.sh` follows the latest
normal-play UTC session, waits when no session/log exists and switches when the
next session directory appears. `--session ID` pins a session and `--lines N`
sets the initial history. Ctrl+C ends only the watcher. It reads files and has
no game-process control or log-file mutations.

The play command now prints the exact pinned-session viewer command. The
README and Mac guide explain using two Terminals: viewer first, then normal
play. The viewer follows `fifastreet.log`; direct driver stdout/stderr remains
in the launch Terminal. Finder logs live inside the bundle and do not create
these normal-play session folders.

The initial suite passed 42 behavioral checks on fake logs/processes, covering
late session creation, appends, switching before the next file exists, pinned
sessions, truncation/replacement, argument validation and stop isolation. Review
then reproduced a split-line defect: an initial `first=le` plus a later `ft\n`
was displayed as two lines. Large-log attachment also read the entire file for
a 20-line tail, and disappearance between replacement stat/open could stop the
watcher. New regression fixtures reproduced five failures before the fixes
(51 passing / 5 failing checks). Partial-byte buffering, chunked tail/append
reads and retry on disappearance resolved them. The final suite passes all
57 checks, including split UTF-8 writes and a synthetic 400,000-line log;
launcher argument checks pass 7/7. Codex independently reran both suites and
the original split-line reproducer after reviewing the implementation.

OpenCode Build used the official `deepseek/deepseek-flash` model, verified from
session metadata; Codex owns this documentation and final Git review. No real
game was launched or rebuilt for this CLI-only addition. These fixtures prove
log-viewer behavior, not gameplay or performance improvement. A pathological
single line can still require holding that line in memory; truncation followed
by regrowth beyond the old offset between polls is not detectable. Raw worker
reports and RED/GREEN output remain in ignored local diagnostic storage.


### README structure and attribution

Reorganized the README around status, prerequisites/build/play, session logs,
architecture, controls, measured fixes, future benchmarks and credits. Two
Mermaid diagrams show the local binary-to-arm64 build pipeline and the runtime
Vulkan → MoltenVK → Metal graphics path. Attribution now uses `fyzanshaik` as
requested, while retaining the upstream port and runtime credits. Performance
figures retain screen/cache and measurement limitations; planned AI evaluations
remain clearly marked as future work. This is documentation-only work: no build,
gameplay, runtime setting or keyboard binding changed.

### Fixed blank window after live resize

The owner reports that even a small manual window resize can leave the game
window blank. The supplied MoltenVK log shows an initial three-image swapchain
at 1280×720 and a replacement three-image swapchain at 1825×1045 on an Apple M5
with an LG ULTRAWIDE display. Primitive-restart warnings appeared before the
replacement; the log alone does not identify the cause or establish that
presentation resumed. Earlier acquire classifier/sync tests did not verify this
live resize case.

The owner confirmed that audio continues while the resized window is blank.
OpenCode Build used official `deepseek/deepseek-flash`, verified in T3 execution
metadata. Investigation began while the game was running; builds and packaging
waited until a read-only process check found it closed. The real game was never
launched, automated or stopped by the investigation.

**Reproducer and cause.** A separate SDL fixture drives the real
`VulkanPresenter` and MoltenVK, with a thread publishing synthetic nonblank guest
output. Against the original runtime, resizing to 1600×900 and 1825×1045 left
the `CAMetalLayer` drawable at 1×1, producing a failing dimensions check. In the
pinned MoltenVK, `MVKSwapchain::initCAMetalLayer` sets the new extent and then
can call the old swapchain's `forceUnpresentedImageCompletion`, which assigns
1×1 when presentations remain unfinished. The presenter had no subsequent
restoration. This supplies a concrete failure mechanism consistent with the
owner's symptom; the fixture does not inspect final screen pixels.

**Fix and evidence.** The Mac presenter restores the created swapchain's extent
on its layer after successful recreation and retirement of the old swapchain.
The change is saved in the third production patch, with a new private helper
header. The consumer's `rexruntime` target rebuilt successfully; canonical
runtime staging and fresh-inode packaging refreshed `build/macos/out/FIFA
Street.app`. Host/GPU sources and validated runtime settings did not change.
Codex independently ran the resize fixture: 1600×900, 1825×1045 and 1500×800
all retained the expected dimensions; the forced-1×1 control failed at all
three sizes. Fresh pinned-source patch sequencing passed 20 checks, existing
acquire classifier/sync GREEN and RED checks passed, and canonical artifact
and bundle verification passed. Raw output remains in ignored
`build/macos/logs/presenter-resize/`.

**Review and final verification.** The initial test accepted any nonzero
negative-control exit and cached a queue without retaining its lock for
submission. A fresh follow-up worker added a dedicated drawable-defect exit
status (4), required mismatch/failure sentinels, a process watchdog, Vulkan
result checks, queue locking and GPU resource cleanup before device destruction.
The probe checks successful refresh and paint activity, reads SDL surface pixel
dimensions and no longer explicitly activates its window. Codex reran the
hardened suite: GREEN exit 0, all three sizes correct, 115 successful refreshes,
83 paint events and zero refused refreshes/painter failures; RED exit 4, all
three sizes at 1×1, 114 successful refreshes and zero painter failures. These
activity counts establish fixture activity, not visible game pixels or FPS.

`scripts/install-macos.sh --force` refreshed the existing installed app after
another no-game-process check. Codex independently verified the installed bundle
and its 25 keyboard bindings through the real MnK driver. Installed and canonical
runtime hashes match. Commands, hashes and limits are recorded in
[the resize evidence summary](evidence/macos-resize-recovery.md).

The owner then tested the updated installed game and confirmed “works!” for
resizing, closing the reported manual reproduction. This establishes recovery
for that check on the tested Mac, not every resize/background scenario.
Background recovery and Intel Macs remain unverified. The probe uses pixel
dimensions, but the wrapper's exact 1825×1045
sentinel targets the tested external display's 1× scale; a Retina-only fixture
run needs corresponding wrapper expectations. Do not infer visible nonblank
output solely from drawable sizes. Agents did not launch or control the real
game; the final game check was performed by the owner. The owner requested
publication of this fix on the fork after confirming success.

### Additional macOS credit on title and main menu

The owner asked whether the displayed `PORTED BY` credit could be changed, then
accepted adding `macOS port: fyzanshaik` alongside the existing upstream credit.
The displayed line is baked into menu textures, not a runtime string. The
Windows installer applies a hash-gated texture recipe; the Mac production path
does not invoke that installer or include the newer Windows Mods loader.

Two OpenCode Build tasks used official `deepseek/deepseek-flash`, verified in
T3 execution metadata. They added a Mac helper for the two already-credited
supported screen archives. It edits only the new line's BC3 blocks in a private
cloned `data1.big`; all unrelated entries remain symlinks to original GameData.
Source and output hashes are checked before a staged profile is published. The
original logo and upstream credit blocks remain intact. The line lives in the
press-start and main-menu textures, avoiding an overlay or gameplay redraw cost.

Review found two real encoding mistakes before delivery: the first decoder
ignored the XPR2 fetch constant's `k8in16` byte order, producing pink/blue preview
art instead of the original neutral logo/red banner; it also used BC1's
three-colour rule where BC3 always has four colour entries. Independent golden
vectors, the actual fetch header and the SDK's swap/tiling definitions corrected
both. The initial CoreText renderer was replaced by a deterministic bitmap font
to make pinned output hashes reproducible across systems. In-place mutation and
backup/revert code were removed in favour of a private profile. Check/dry-run
paths perform no mutations, and failed preparation cannot publish half a profile.

Codex visually reviewed the corrected decoded previews and independently ran
all 63 fixture checks: codec/reference vectors, endian transforms, tiling,
container validation, preservation, profile refusal/no-mutation cases,
idempotence and second-target failure safety. The installed bundle and real
25-binding MnK checks pass. Source menu hashes remain the supported originals;
the profile hashes match the pinned outputs. A full source/profile comparison
finds 5,641 differing bytes, zero outside the two texture ranges, with archive
size unchanged; unrelated profile entries resolve to their original files.

Canonical and installed apps now link to the private credit profile. Original
GameData, caches, saves, executable modules, runtime settings and Windows paths
are unchanged. No compilation was needed; packaging used fresh inodes. Agents
did not launch or control the game. Actual in-game visibility of both added
lines remains unverified until the owner checks it. The helper currently
requires the previously credited supported menu archives; plain retail data
is refused. Reproduction and reversal are documented in the
[Mac guide](../docs/BUILDING-MACOS.md#optional-macos-menu-credit). Raw asset
previews and cloned archives remain private, never a repository payload.

## Agent environment design — 11 October 2026

**Direction.** The owner opened the agent-environment design track and selected
a text/JSON LLM against the game's built-in AI as the first playable experiment,
with video for humans. This is evaluation of a fixed model initially; RL training,
vision comparisons and AI/AI are later possibilities. Normal-play optimization
remains paused. Research delegation moved, at the owner's direction, to Codex
subagents through T3 Code. The framework report completed; the port-feasibility
task hit a usage limit, so the parent completed the relevant source inspection.

**Findings.** Existing virtual XInput and continuous presenter capture are useful
seams, not a completed environment. The controller server services one connected
client at a time, so a persistent broker should own the socket. Capture image and
metadata replacements are separately atomic, and checksum changes do not count
simulation ticks. Gameplay field layouts, a coherent state snapshot boundary,
CPU-opponent assignment, direct match launch and repeatable reset remain unproven.
The pinned SDK's running `XThread::Save` returns false and its execution restore
path is unimplemented; subsystem Save/Pause declarations do not establish usable
game savestates or fixed-tick stepping. This rules out assuming a ready-made
checkpoint reset shortcut.

**Proposal.** [Agent environment design](../docs/AGENT-ENVIRONMENT-DESIGN.md)
records repository evidence, current primary framework sources, observation and
action contracts, live versus controlled-step timing, menu/reset options and
acceptance gates. Start with a read-only validated gameplay observation probe,
then a scripted bounded-controller loop, then one supervised JSON-driven LLM
match. Keep the environment independent of model providers; Pi/LangGraph are
optional policy runtimes, and Harbor needs a tested native Mac integration and
reliable episodes before use. Built-in AI determinism is not claimed.

**Evidence and limits.** This was a source/documentation design investigation.
No application code or stable runtime settings changed; no game was launched,
input injected, build run or agent match measured. The proposal is not shipped
environment support. Future game validation remains owner-supervised under the
repository's operating rules. Failed worker execution is not validation evidence.

## REA and gameplay recovery investigation — 11 October 2026

**Question.** Would REA enable reconstructing the compiled game as modern Mac
C/C++ and extracting gameplay for the agent environment?

**Findings.** A T3-delegated Codex Plan audit completed; the parent independently
checked upstream commit `ed1519ddee02739f57136e356786f64c7f74fed0` in a read-only
temporary checkout. REA wraps decompiler evidence, not an automatic source
reconstruction pipeline. Its Ghidra bridge labels pseudocode non-source and
non-compilable. The common target classifier omits PowerPC/XEX and the Ghidra
adapter enforces an architecture allowlist. Mac ARM64 fixture support does not
establish original Xbox import support. Generated guest C++ and known guest hooks
already provide a starting point for targeted semantic recovery.

**Decision proposal.** [REA feasibility](../docs/REA-FEASIBILITY.md) records primary
sources and a bounded investigation: recover score/clock/phase, then ball and
controlled-player state; validate observation during owner-driven transitions;
investigate genuine match start/rematch separately. Exposing gameplay through
the existing engine and extracting an independent gameplay library have different
dependency requirements. Whole-engine recovery should not block the first
JSON-agent-versus-built-in-AI experiment.

**Limits.** Documentation/source research only. No REA installation, application
changes, build, game launch, input injection or live memory validation. Gameplay
layouts, compatible Xbox analysis tooling and subsystem isolation remain open.

## Single-agent controller foundation — 11 October 2026

**Scope.** The owner prioritized one tool-controlled player against built-in AI,
deferring second-controller discovery and multiplayer work. The independent REA
thread continues separately. A T3-delegated OpenCode task ran with the configured
official `deepseek/deepseek-flash`; Codex reviewed the changes and evidence.

**Change.** Experimental `RESTREET_CONTROL_MODE=agent-cpu` exposes only virtual
pad 0 on guest user 0, excludes foreign devices, and rejects commands for slot 1
without perturbing slot 0. The driver reports non-exposed devices not connected.
The protocol stays version 1; normal-play opt-in behavior and both older modes
are preserved. Tests cover mode selection/routing and actual receiver behavior;
a new CLI fixture checks request encoding against a test-double server. See
[single-agent input](../docs/SINGLE-AGENT-INPUT.md) for setup and limits.

**Parent validation.** `bash scripts/test-macos-virtual-input.sh` passed the C++
behavioral checks and Python CLI fixture. `/usr/bin/clang++ -std=gnu++23 -Wall
-Wextra -fsyntax-only`, using pinned SDK/fmt/spdlog/simde include paths, passed
for `Installer/recomp-template/src/control_bridge.cpp`. Documentation link checks
and `git diff --check` passed. A second bounded worker round corrected comments
that inferred CPU team behavior from an empty input slot; it changed no code.

**Review lesson.** The receiver handles one connected client at a time. A new
CLI `release` cannot preempt a holding CLI; release must come from the owning
connection or its disconnect. Documentation now separates adapter presence,
game controller detection and match configuration. Future agent tools should
share a persistent broker.

**Remaining evidence.** No host rebuild, game launch, gameplay input or measured
agent match. The SDK-facing driver was syntax-checked, not runtime-tested; CLI
wire encoding and real receiver behavior were tested separately. Confirm one
controller on the selection screen, manual CPU/team setup, movement/pass/shoot
and release during a later owner-supervised session. Structured observations,
model integration and repeatable episode setup remain outstanding.

## Credit-profile startup regression — 11 October 2026

**Symptom.** The owner reported startup SIGBUS after the optional credit change.
Two saved macOS reports (PIDs 5104 and 5513) agree on a main-guest-thread null
read at host `0x300000000`, with first guest frame `sub_826945B0`. The normal-play
log records `NtCreateFile` failure for `data/loc/locale.big` immediately before
the unhandled guest read. That file exists in the original extract. Primitive
restart warnings also appear in the previous successful long-play log and do
not identify this regression.

**Cause and feedback loop.** The profile builder linked directories as well as
files. The pinned POSIX `ListFiles` classifies symlink directories as files from
`dirent.d_type`; `PopulateEntry` consequently skips their children. Full lazy
`ResolvePath` can succeed, but the actual open path resolves the parent and
calls `GetChild` for the leaf, which remains missing. An OpenCode/official
DeepSeek worker reproduced this using the built runtime against both synthetic
layouts and the real original/profile trees. The parent independently ran
`bash scripts/test-macos-credit-vfs.sh`: old layout has `OPENFILE_LEAF NULL`,
while real-directory layout and fixed synthetic builder output have
`OPENFILE_LEAF OK`. The probe reproduces the lookup seam; it does not launch a
guest or establish live startup recovery.

**Minimal fix.** The helper now materializes real directory structure, keeps
unrelated leaf files linked and preserves the independent patched archive.
Ancestor directory cycles are refused before publication. Staging, hash gates
and original-asset immutability are retained. New tests fail against the previous
builder. Parent validation: `bash scripts/test-macos-credits.sh` passes 95 checks,
the VFS fixture passes, and `git diff --check` is clean. No SDK or runtime changes
are needed; the user preferred this narrow fix over removing the optional credit.

**Local repair applied.** A second OpenCode/official DeepSeek round built the new
private `profile-v3-vfs-fix` from original supported GameData. It contains 18 real
directories and 105 unrelated leaf-file links, with zero directory symlinks or
broken leaf targets. Its patched `data1.big` is byte-identical to the prior
profile; the source comparison still differs by only 5,641 bytes inside the two
permitted texture ranges. Source archive hashes/mtimes and bundle binary/config
hashes remain unchanged. Only canonical and installed GameData links changed;
no rebuild, repackaging or cache/save/settings mutation was needed. Old profiles
remain available.

**Deployment evidence and lesson.** Parent independently compiled the probe
against the existing runtime and tested through both deployed bundle links:
`OPENFILE_LEAF OK`, exit 0; the old profile still yields `OPENFILE_LEAF NULL`,
exit 1. Parent archive hashes confirm old/new credited output is identical.
Both `bash scripts/verify-macos-app.sh` checks passed for canonical and installed
apps. A worker's first `mv` attempt followed a destination directory symlink and
placed a temporary link inside the old profile; that entry was removed without
changing bundle links. Final swaps used adjacent staged symlinks plus
`os.replace`. Parent verified no temporary links remain. This is why link repair
must use rename semantics rather than a directory-following move command.

**Owner validation.** After the link repair, the owner reported that startup
works and supplied a screenshot of the press-start screen. The macOS credit
line is visible beneath the preserved upstream credit. This confirms live
startup recovery and title-screen credit visibility. Agents did not launch or
control the game. Main-menu credit visibility and a post-repair match were not
separately documented by this check; single-agent controller gameplay remains
unverified.

## Owner-driven gameplay slowdown baseline — 11 October 2026

**Symptom and scope.** The owner reports graphics and audio deteriorating
10–20 seconds into gameplay, with controls remaining responsive. They explicitly
authorized the parent to launch the installed app for diagnostics. The existing
bounded launcher ran with `--frame-diagnostics --seconds 300`, without external
stack sampling, input injection, configuration edits or builds. The owner drove
menus and a match, then reported some deterioration and match completion.

**Timing and outcome.** Session `20261011T152259.435263Z` exited 0 after
300.827 seconds at its announced time limit, without forced-kill escalation.
The match-start report was recorded approximately 71.452 seconds from launch;
the combined deterioration/completion report arrived at 314.546 seconds, after
capture ended. These are report receipt times, not precise gameplay boundaries.
No exact slowdown onset or result-screen transition was captured. All three
existing performance/runtime/frame analyzers completed successfully.

**Measurements.** New-output cadence was 19.83/s in fully contained windows
between launch seconds 75–95, 19.76/s at 95–125, 18.91/s at 125–175 and
approximately 17.8/s at 175–275. The final 275–297 segment was 14.77/s, with
unknown gameplay/result phase. These are displayed new outputs, not simulation
FPS, and the early menus are not a valid smooth-gameplay baseline. RenderThread
and Main XThread each consumed roughly one CPU core during post-report windows;
polling/spinning may contribute. Guest fence waits totaled 188.554 seconds wall
time, versus 0.753 seconds calling-thread CPU, across 106,373 waits. Those
durations overlap other scopes and do not establish a root cause. Queue-lock
acquisition totaled 2.183 seconds over the full run; graphics-pipeline creation
totaled 0.968 seconds and was almost absent after the match-start report.

**Audio and trace limits.** Backend consumption stayed near the nominal
187.5 guest blocks/s. Only one inserted-silence block (256 frames, 5.33 ms) was
recorded in the entire run; there were no nonfinite or out-of-range PCM samples.
This does not prove clean audible playback or explain the owner's audio report.
The endpoint was earbuds, so other-device comparisons require care. Detailed
frame points dropped 1,743 records; stage detail reports no drops. Full raw
traces remain ignored locally. Small sanitized measurements and limitations are
in [baseline evidence](evidence/20261011-gameplay-slowdown-baseline.json).

**Next discriminating work.** First obtain a matched owner-driven run without
runtime/GPU probes and with explicit smooth/slow/result phase reports; measurement
overhead is not controlled by this single trace. Then narrow the existing resolve
fence path and guest render/main polling before changing synchronization or
readback. Shader compilation is not supported as the sustained post-report
cause by this trace. Backend audio starvation is likewise not supported as an
explanation for persistent audible degradation. No performance fix, proven
10–20 second onset or causal attribution is claimed.

**Requested redraw/CPU review and graph.** The parent examined the saved trace
and source paint/overlay decisions, and prepared a five-minute graph of output
cadence versus host paint calls, process/per-thread CPU, graphics waits, resident
memory and audio delivery. T3 previews passed at 728 and 360 pixels; actual series
toggle and cross-series hover checks passed with no narrow-screen overflow.
The recorded paint calls are 6,447 requested plus six forced; all 6,452 recorded
UI and toast decisions have continuous repaint false. Cadence logs report only
six repeated outputs among 6,409 presents. These observations argue against an
idle-overlay/repeated-presentation redraw storm in this session, with dropped
point detail retained as a limitation.

Five-second averages over launch seconds 75–125 versus 175–275 put process CPU
at 271.0% versus 329.0% (100% is one logical CPU). Aggregated job-manager threads
rise from 47.6% to 89.3%, and GPU Commands from 9.8% to 18.1%. Main/render remain
near a core each, with possible polling/spinning; these measures do not prove
whole-machine CPU exhaustion or useful guest work. Guest fence wait wall time
is about 69.0% versus 66.1% of reporting intervals, so substantial baseline
waiting does not itself explain the deterioration. All 14,826 recorded long
guest fence waits carry the Resolve reason, totaling 147.609 seconds; the
under-1-ms filter excludes many waits from this detail. Resident memory
fluctuates and falls later; a memory leak is not established. Sanitized evidence
now includes these values and their units. A separate read-only OpenCode Plan
audit through T3 completed on official `deepseek/deepseek-flash`, reporting
execution metadata from its own session. It independently corroborated the
redraw/CPU/long-resolve-wait findings and checked the publication-to-paint
coalescing path. The parent accepted the corroborated observations; a small
principal-submission GPU span is not evidence that whole-frame GPU cost is
negligible, and unsupported static phase labels or per-output attribution are
not promoted. No additional run or application change occurred. Next checks
remain a matched probes-off capture and targeted slow-phase stacks to distinguish
guest work from polling, with exact owner phase reports.

## Probes-off owner-stopped gameplay comparison — 11 October 2026

**Authorization and collection.** The owner requested a comparison launch with
no time limit, stopping only on their `done` report; this overrides the usual
bounded diagnostic duration for this session. A one-off parent orchestration
command launched the installed app with only the same presentation timing and
guest-performance CSV flags, recording process CPU/RSS each second. Runtime
JSONL, detailed GPU timing, external stack sampling, capture and virtual input
were disabled. No tracked launcher or application code, persisted configuration,
game data, caches or saves were changed. The runtime JSONL file is absent.

**Phase reports and shutdown.** In session `20261011T154905.520993Z`, match start
was reported at launch second 71.792 and deterioration at 119.179, about 47.4
seconds after the start report. The owner later confirmed slowdown began while
actively playing in the foreground, before switching to chat. `done` arrived at
238.761 seconds; only then did the collector request graceful termination of
its owned game process. Actual game exit was 0 after 239.922 seconds, stop reason
`owner_done`, without escalation. `done` does not mean the match ended.

**Result.** The existing performance analyzer passed on the saved trace. Fully
contained cadence windows in the first 20 seconds after the match-start report
average 20.29 new outputs/s (15.084 seconds measured); windows at 45–75 seconds
average 8.98/s (25.266 seconds measured), and 75–165 seconds remain roughly
9–10/s. Process CPU averages about 2.64 cores initially and 2.57 cores at 45–75
seconds, remaining close to 2.6 through most of this slow segment. Thus detailed
probes are not required to reproduce the symptom, and increasing total CPU
consumption is not a necessary explanation. The first run's job-manager CPU rise
remains an observation of that run, not an established slowdown cause.

**Comparison limits and next measurement.** Same installed app/settings and
earbuds endpoint are confirmed; teams, arena, exact actions, scenes and cache
state were not matched independently. These two live matches cannot establish
relative diagnostic overhead or explain why the second slowed more. No detailed
waits or stacks were captured in the second run. Targeted smooth/slow stacks are
the next discriminator for useful guest work versus polling and render/readback
waiting; foreground loss no longer explains onset in this run. Defaults and
correctness waits remain unchanged. Small sanitized figures and limits are in
[comparison evidence](evidence/20261011-gameplay-probes-comparison.json). A T3
comparison graph was prepared from both saved sessions; no new run was launched.

**Focused optimization audit.** A fresh T3-delegated OpenCode Plan task completed
on official `deepseek/deepseek-flash`, with session metadata checked by the
worker. It found no evidenced current-path defect. Parent source review confirms
that Full resolve readback waits for queued GPU work before making copied data
available to guest memory; removing that wait is not an established correct fix.
`WAIT_REG_MEM` is a GPU command packet: unmatched values with wait >= `0x100`
sleep under guest vsync, while shorter waits yield. The measured register-wait
CPU/wall split supports waiting rather than CPU saturation at this scope, but
does not classify every individual wait.

The historical October 10 sample identified resolve waits and a guest clock
polling loop, but was taken before the clock fix and before confirmed gameplay.
It is useful for recognizing symbols, not a current smooth/slow baseline. Next
profiling is two owner-marked two-second external samples with runtime/GPU
probes off. The local `sample` usage output confirms that duration is seconds
and interval milliseconds; a 10-ms interval is proposed to reduce collection
frequency. Sampling may disturb playback; sample windows must be excluded from
cadence comparisons, and useful-work/blocked-time claims must respect sample
semantics. No samples, new game launch or optimization change occurred during
the code audit. Owner readiness for a further manual match is pending.

## Full match and performance work paused — 11 October 2026

**Owner direction.** After the third capture, the owner noted that slowdown now
seems irregular and requested analysis and retained findings while leaving
optimization aside. Performance tuning is paused. This supersedes the pending
profiling proposals above; no additional run, sample, tuning change or rebuild
is scheduled. The game is closed.

**Capture and outcome.** Session `20261011T162009.383667Z` used the same installed
app/settings with detailed runtime/GPU probes disabled. One external two-second
sample at a 10-ms interval was taken following match start. The owner played both
halves, reported that the first half had not deteriorated much, then requested
closure after game completion. No clear slow-phase report was received, so the
second planned sample was not taken. Exit 0 after 559.355 seconds on the owner's
request, without forced-kill escalation. This is a full-match performance
capture, not complete structured gameplay state or a completed smooth/slow pair.

**Measured behavior.** Excluding sampling-affected windows with a conservative
five-second margin, launch seconds 100–180 averaged 19.495 new outputs/s;
180–300 averaged 17.166/s; and 360–520 after the halftime report averaged
18.426/s. Corresponding mean process CPU was 2.84, 3.24 and 3.37 logical cores.
The severe sustained 9–10/s regime from the preceding probes-off run did not
clearly recur. Higher CPU therefore coexisted with better cadence, further
weakening rising total CPU as a necessary cause. These are owner-marker phase
proxies with uncontrolled actions/scenes, not a deterministic comparison.

**First sample.** GPU Commands had 159 of 172 wall observations in resolve
fence/condition waiting and eight in register-wait sleep. Main XThread had 133
clock-read observations across disjoint branches, with the prominent path reaching
`mach_absolute_time`; no clock-mutex stall is shown in that path. RenderThread
was predominantly in recompiled guest rendering work. Four job managers were
mostly observed in single-object waits. This describes a short relatively stable
interval and cannot identify what changed during the earlier severe slowdown.
Wall observations are not CPU percentages. The sample disturbed playback;
that dip is excluded rather than treated as the reported bug.

**Memory, review and delivery.** RSS was non-monotonic, peaked at 743.828 MiB
over the entire capture and ended at 426.281 MiB. The sample's physical footprint
`2.3G` is separate accounting; neither metric establishes a leak. A fresh
read-only OpenCode Plan audit on official `deepseek/deepseek-flash` completed,
and the parent independently checked accepted numbers and stack branches.
The existing performance analyzer passed; documentation links, JSON parsing
and `git diff --check` were checked. Consolidated observations, non-claims and
provenance are in [gameplay findings](../docs/MACOS-GAMEPLAY-PERFORMANCE-FINDINGS.md)
and [small sanitized evidence](evidence/20261011-full-match-performance.json).
No code defect or optimization fix is claimed. Raw traces and sample paths stay
ignored locally; no original game material or generated code is published.

## Git delivery validation — 11 October 2026

At the owner's request to commit and push the pending checkout changes, the
parent reran the credit fixtures (95 checks), runtime-backed old/new/built-profile
VFS regression, virtual-controller behavioral tests, CLI wire-format fixture and
SDK-facing controller syntax check; all passed. JSON parsing, 70 local document
links, publication checks for private paths/credential patterns/binary content
and `git diff --check` passed. Raw diagnostics, generated code and original game
data remain ignored. The independent REA worktree is kept separate. No new build
or gameplay validation was performed; single-agent input remains experimental
and performance optimization remains paused.

## Agent workflow update — 19 October 2026

The owner requested removal of the Atlan branding from the global personal
agent instructions and directed that this project's work no longer use
DeepSeek. The global header/contact branding was removed, and the repository's
coordination rules now use Codex directly or native Codex subagents when useful.
Earlier OpenCode/DeepSeek workflow instructions are superseded; historical
execution records above retain their actual provider attribution. The interrupted
upstream-audit delegation was cancelled to prevent further execution or automatic
delivery. No game, build, runtime setting or provider authentication changed.
Instruction text and whitespace checks were reviewed; no application tests were
needed for these instruction/documentation edits.

## Upstream comparison — 19 October 2026

The owner requested a comparison against the latest original repository and
recommendations for this fork. Fresh fetches put both local and origin `main`
at `b1ad64c`, upstream `main` at `c3733ad`, and their common ancestor at Windows
v1.1 `edc0783`: seven fork-only commits and 15 upstream-only commits. Source
inspection covers v1.2/v1.3 runtime, host and packaging changes, later online-beta
announcements and the Discord release workflow. The latest published binary is
v1.5.7, but v1.5.5/v1.5.6/v1.5.7 tags all point to the same documentation commit;
the inspected source launcher remains v1.3 offline. Online/automation/new-control
and exact v1.5.6 implementation deltas cannot be extracted from these tags.

[The comparison report](../docs/UPSTREAM-COMPARISON-2026-10-19.md) records the
commit inventory, source-versus-release distinction, candidate dependencies and
adoption order. Recommended first steps are the small Windows package/fixture
maintenance changes and a separate Vulkan texture-size decoding candidate.
Native memory routines and codegen/dispatch optimizations are plausible later
CPU experiments; retain the tested Mac clock, Full readback and current pacing.
The source-package helper also omits the newly required native-hook source,
and the upstream critical-section spin code needs ARM64 adaptation.

A non-checkout merge-tree inspection reports only README/status textual
conflicts, but auto-merges CMake's native-hook inclusion, which would affect the
Mac shared template too. Thus a small conflict count is not semantic validation.
Fetches, revision/count checks and release/tag inspection succeeded; merge-tree
returned expected exit 1 for those conflicts. No upstream source was imported,
application test/build/game launch was performed, or runtime default changed.
The cancelled DeepSeek delegation supplies no evidence; Codex completed the
source inspection. Performance optimization remains paused.

## Focused upstream Vulkan texture fix — 19 October 2026

**Problem and chosen scope.** The owner accepted the recommended first Mac
backport: upstream v1.3's texture-size decoder fix. A 2D shader fetch can address
guest 3D texture data, whose size uses 11/11/10-bit packing rather than the
ordinary 2D 13/13-bit layout. The old Vulkan translator selected packing by
shader instruction dimension alone. No native memory hooks, clock, limiter,
presentation, synchronization or readback-policy changes were adopted.

**Change.** `patches/rexglue-macos-texture-fetch.patch` preserves the exact
upstream `df5f8ef` translator diff and its comparison switch, enabled by default.
The builder applies it fourth, after the unchanged base/portability/drawable
patches. Instructions and patch-stack tests now cover all four patches. The
SDK's shader storage reloads guest microcode and retranslates it before creating
pipelines, so existing caches and storage formats are retained.

**Behavioral evidence.** A native Codex worker authored a synthetic microcode
fixture that runs the actual SDK analyzer/translator and evaluates the emitted
SPIR-V size expressions consumed by coordinate arithmetic. Codex independently
reran it: fixed source passes 384 cases with zero failures, including default
enablement, switch on/off, 2D/cube fetches, normalized-offset/unnormalized/weight
paths, fetch indices 0/7 and dimension boundaries. The pre-fix source fails 18
of 192 cases with exit 1 and the dedicated `TEXTURE_SIZE_REGRESSION` sentinel;
harness errors are distinct. A 256×32×8 guest texture decoded as 6400×3592
before the fix and 256×32 after it. This evaluates generated arithmetic; it is
not GPU execution or an in-game screenshot check.

**Integration and review.** Fresh four-patch reproduction passes 26 checks;
build portability passes 83 and runtime config 18. An initial late-conflict
fixture changed a line outside the patch hunks and was incorrectly accepted;
replacing the fourth patch's fixture file with incompatible content now proves
rejection without applying any earlier patches. The consumer GPU target rebuilt
successfully (translation object and plugin link). Canonical staging used a
fresh inode; repackaging refreshed `build/macos/out/FIFA Street.app`, preserving
the existing absolute GameData link and host/runtime/config hashes. Artifact
and bundle verification pass; shader-storage reload/append checks pass with one
existing SDK unused-parameter warning. A separate native Codex review checked
patch provenance, integration and cache behavior; the parent corrected two
stale build-script comments it identified. Its follow-up fixture review found
no concrete blocker and retained the limits on SPIR-V/GPU/rendering validation.

**Outcome and remaining verification.** The source backport and canonical app
are ready for an owner-driven affected menu/UI check. The installed app was not
replaced. No game was launched, input injected, user cache/save modified, clean
build performed or performance gain measured. Source and canonical plugin
hashes, exact checks and limits are in
[the evidence summary](evidence/macos-vulkan-texture-fetch.json). Raw output
and a previous-plugin backup stay ignored locally. No commit or push was made.

## Owner-driven post-backport check — 19 October 2026

At the owner's request, normal play launched the updated canonical app in session
`20261019T031237Z`, without a timer, input injection or detailed frame probes.
The owner reported an FPS drop, then suggested switching between the game and
chat might contribute. Focus at the onset was not independently recorded.
The owner has not yet confirmed affected menu/UI improvement or a final outcome.

Read-only process checks around the report observed roughly 221–305% CPU
(100% is one logical core), a roughly 2.2–2.4 GB macOS footprint, and fluctuating
RSS below the earlier 707 MiB reading. A three-second system VM window recorded
zero swapins/swapouts; large accumulated swap usage does not prove active swap
stalls. No thermal/performance warning was reported by `pmset`. The preceding
60-second log segment had no pipeline creations or warning/error records.
Normal play has no cadence records, so an exact FPS drop was not measured.

One announced two-second external sample at a 10-ms interval recorded GPU
Commands waiting on resolve-fence completion in 149 of 171 wall observations,
with Main XThread frequently polling the clock and RenderThread in guest
rendering work. These are wall observations, not CPU percentages or a matched
smooth/slow comparison. Sampling can itself disturb playback. The sample does
not establish that the texture fix caused a regression or identify the slowdown
cause. Raw output stays ignored under the session directory.

Further sampling stopped after the focus-change suggestion. The next manual
check is to remain in the foreground for one or two minutes and note whether
the drop occurs before returning to chat. No focus was forced, settings changed,
game stopped or additional optimization attempted during that check. The owner
subsequently requested closure; the launched process received graceful
termination and exited 0, without forced-kill escalation. No foreground-only
comparison result or visual-validation confirmation was received before closure.

## Fork refresh and Mac performance review — 17 December 2026

The owner asked Codex Astra to coordinate the update, Neon to investigate
performance across the current fork and upstream, and OpenCode DeepSeek to
implement changes. This supersedes the October coordination and tuning pause.
The existing local Vulkan work was reviewed and committed separately. Its
patch and fixture hashes match the October evidence. The separate REA research
checkout and the installed app were left intact.

`git fetch origin` and `git fetch upstream` found the fork at `b1ad64c`,
upstream main at `0b554e3` and the 2.1.5 beta at `09a783e`. Neon reviewed
the GPU and CPU changes. Source comparison confirmed that the updated online
launchers do not bring a newer native Mac engine. The
[checkpoint list](../docs/MACOS-CHECKPOINTS.md) records what was taken and why.
Installer files match the fetched upstream copies. Package inputs exist,
both backend manifests parse and `actionlint .github/workflows/release-installer.yml`
passed. Neither PowerShell nor .NET was installed to run the Windows installer.

**Memory experiment.** Upstream combines three C routines with a limiter.
We separated the memory routines and excluded all aliased views. The SDK maps
both 0x80000000 and 0x90000000 to backing offset 0x80000000 on this Mac.
The isolated CMake configurations produced zero hook objects with the option
OFF and one with it ON. `bash scripts/test-macos-native-libc.sh` passed
against SDK headers with stub originals, including both overlap directions,
rejected ranges and disabled modes. The October PCH was incompatible with the
current AppleClang build. Compiling with its textual header instead and
relinking a separate dylib against the existing guest objects succeeded.
The link map attributes all three replacements to the new object and retains
the three original bodies. The separate candidate passed bundle verification.
No native memory fast path was enabled for the live smoke test. No match
speedup or equivalence to every guest side effect has been established.

**Validation.** `xcodebuild -checkFirstLaunchStatus` and
`bash scripts/build-macos.sh --check-only` passed. Both generated-source
audits passed, including 29 eieio, 393 lwsync and 31 sync barriers. The
following focused commands passed from the root with the pinned SDK.

```sh
for name in patch-sequence vulkan-texture-fetch build-portability runtime-config \
  frame-capture virtual-input host-defaults play-args install logs startup-hook \
  drawable-recovery guest-clock present-mode credits credit-vfs native-libc; do
  bash "scripts/test-macos-$name.sh" || exit 1
done
for name in keyboard-profile shader-storage runtime-clock idle-toast; do
  bash "scripts/test-macos-$name.sh" "$PWD/build/macos/out" || exit 1
done
bash scripts/verify-macos-artifacts.sh build/macos/out
bash scripts/verify-macos-app.sh "build/macos/out/FIFA Street.app"
python3 scripts/test-macos-capture-verifier.py
python3 scripts/test-macos-agent-check.py
python3 scripts/run-macos-agent-check.py
```

The idle-toast fixture first linked against its historical candidate default
and failed on missing overlay symbols. Passing the current output explicitly
resolved the failure. Results include 26 patch checks, 384 texture cases,
83 portability checks, 18 runtime-config checks, 70 install checks, 57 log
checks, 95 credit checks and 1,224 guest-clock assertions including a TSAN run.
Existing SDK compiler warnings remain. No clean guest rebuild was performed.

## Live agent verification — 17 December 2026

The old host predated `agent-cpu`. After updating the three changed control
sources in the ignored workspace, we recompiled the two bridge translation
units with the existing Ninja commands, relinked the host, staged it on a
fresh inode and repackaged with the existing GameData link. The canonical
app passed verification, including both guest modules and canonical runtime
and GPU bytes.

The first `python3 scripts/run-macos-agent-check.py --live` ran with a
fresh user directory and cache. Three initial readbacks had no output, then
frames 3 and 4 passed the changing RGB check at 1280×720. The virtual driver
read neutral, D-pad Down and release as packets 1, 2 and 3. Slot 1 was refused.
The last local image showed the title screen. The child exited 0 after
22.305 seconds. This first version waited two seconds after release. The
smoke test does not determine whether the title acted on the button.

A second fresh session repeated the same packet sequence and exit 0 in
22.302 seconds. Both final images showed the title screen. The blinking
Press Start text differed at frame 20. This is direct evidence against using
bitwise screenshot equality at a fixed wall time as the acceptance check.
The hardened runner also checks for a newer valid nonblack frame after release.
It passed on a third launch with post-release frame 20 and exit 0 in 23.589
seconds. Its nine offline tests include timeout, stale/black output, slot
isolation, verifier failure and a forced-stop test double. A mock initially
patched a copied runpy namespace. Patching the function globals corrected
the fixture. No live session required a forced stop.

## Capture optimization and verification, 17 December 2026

Continuous recording allocated new frame storage and traversed the raw pixels
twice. Reusing buffers and combining RGB packing with statistics reduced
synthetic 720p CPU time by 26–27% with identical bytes and checksums. See
[benchmark and follow-ups](../docs/MACOS-PERF-AUDIT-2026-12.md).
The capture fixture passed including scalar parity, padded rows, overflow
and reuse, also under ASan and UBSan. The verifier fixture passed. Review
restored close-before-metadata ordering for scheduled PPM writes and made
the benchmark refuse an existing scratch directory.

After host rebuilds and package verification the optimized and final reviewed
apps passed the same live check in 23.623 and 22.678 seconds. Both games
exited 0 with valid post-release frames 20 and 19 respectively. The
[five-run summary](evidence/20261217-macos-agent-check.json) records the
different probe versions. Native memory hooks remained off. This establishes
repeated startup and driver access. Testing a visible menu response and actual
play requires a longer interactive session.

## First agent-controlled match segment, 17 December 2026

The short test established pad reads but could not demonstrate gameplay.
At `6111d3b` a separate bounded run used the existing gamepad CLI and internal
capture with a fresh offline profile. [The route and observations](../docs/SINGLE-AGENT-INPUT.md#offline-five-a-side-route)
include the side selection, players, pass, sprint, shot input, pause and
resume. The pause panel showed one pass and one shot on target for Chicago.
Chivas played independently. The game closed cleanly within four minutes.
A tutorial image lingered across inputs, so scripted setup must tolerate
delayed displays. No persistent broker or terminal score was tested here.

## Native memory startup check, 17 December 2026

We refreshed the host of the isolated linked candidate and reran bundle and
supported-input preflight. Only the game module differed from the canonical
app. [Four launches](evidence/20261217-native-startup.json) on AC power,
hooks off/on/on/off, reached the title and exited 0. Peak sampled RSS varied
from 449,200 to 465,440 KiB with hooks off and 441,472 to 459,952 KiB with
hooks on. Those ranges overlap. The runs sampled startup only and did not
count calls through the hooks. Keep them off by default until matched gameplay
and memory measurements justify changing that choice.

## Persistent control and two complete offline matches, 17 December 2026

The previous one-shot pad test stopped during the first half. The new
[tool playbook](../docs/AGENT-PLAY.md) uses a foreground supervisor, private
control socket, persistent pad, atomic PNG observations and explicit shutdown.
The host opens a window. No desktop capture, OS input or account was used.

We ran the same linked candidate twice with a fresh isolated profile using
`python3 scripts/restreet.py start --seconds 600 --app "$candidate" --preset normal`
and then `--preset native`. Both games completed two two-minute halves at
adidas Z5 on Easy. Chicago lost 0–1 both times. The first match gave Chicago
four shots on target, the second zero. The game showed 0–0, first half and
2:00 on both restarts. The second restart also confirmed one pass and one
shot on target after a short kickoff sequence. The games exited 0 after
552.488 and 563.275 seconds with no forced stop. Concurrent start and
post-exit input were rejected. See [sanitized runs](evidence/20261217-agent-matches.json)
and [sampling limits](../docs/AGENT-PERFORMANCE.md). No native speedup is
established. Keep the opt-in defaults unchanged.

The first session logged 92 successful actions. We then added per-action
packet evidence and corrected pre-bridge exits that could announce success.
All 95 calls in the second log had consecutive press/release packet pairs
from 2/3 to 190/191. The supervisor acknowledged each request. The on-screen
panel independently showed outcomes. Neither verifies deterministic replay.

**Review and checks.** Repeated the five smoke prerequisites listed in
AGENTS.md and all six playbook fixtures. Results included 9 smoke lifecycle,
11 pad, 22 supervisor, 18 metrics and 32 Vision checks plus the capture,
observation and scoreboard fixtures. Observation initially lost a specific
malformed-session error when the final retry timed out. Fixed precedence and
added a deterministic test. Malformed process probes now preserve unknown exit
status. Neutral acknowledgements no longer imply driver reads.

The initial OCR heuristic misread Quit to Match Setup on a results panel.
After the fix, local Vision recognized both final panels as post-match and both
halftime menus as pause. The parser correctly reported CHI 0–0 CHV at 0:48
and abstained on missing digits and distorted team text. Read the image to
verify every selection. In a synthetic verifier check on the same Mac, one
warmed `inspect_pair` per revision with tracemalloc around the call, fixture
setup excluded, used 5,536,940 peak traced bytes at c8b9eb8 and 2,767,456
after removal of the chunk join and RGB copy. Controller tests after the
observation error fix were offline. The matches used the earlier retry logic.

The [state and timing study](../docs/AGENT-PITCH-STATE.md) records long gaps
between decisions and the next research gate. Validate a coherent player and
ball snapshot through one pass before attempting a local tactical controller.

### 17 December 2026 — excluding image capture from a pass measurement

Press and release packets establish that the virtual driver read the command.
To test the resulting play independently, DeepSeek added cooperative suspension
to continuous guest capture and the session CLI. The worker acknowledges a
request between attempts and drops the acknowledgement before the next
readback. The supervisor refuses image observations during suspension.

On the first isolated 90-second host check, frame 12 held the same metadata
and image inodes, sizes and modification times through the pause. Observation
was refused. Resume produced frame 13. Stopping during a second pause exited
with status 0 after 12.691 seconds without a forced kill, but left the two
sentinels on disk. DeepSeek added explicit supervisor cleanup. A second
isolated check held frame 14, resumed at 15 and stopped while paused with
status 0 in 17.130 seconds. No sentinels, pause state or telemetry file
remained. Each new session uses a separate directory.

The host also passed `scripts/run-macos-agent-check.py --app "$app" --live`
with the original guest module. One early capture failed before nine fresh
nonblank observations yielded two distinct checksums. Slot 1 was rejected,
driver packets advanced 1 → 2 → 3, frame 19 followed release and the process
exited with status 0 after 23.153 seconds.

The template host was rebuilt in the existing arm64 release tree and staged
on fresh inodes in an ignored candidate bundle. The installed app and normal
output bundle were left alone. The capture fixture passed at `-O2` with
AddressSanitizer and UndefinedBehaviorSanitizer. The default host configuration,
runtime configuration, native memory, startup ordering, guest memory barrier
and supported-input checks also passed.

### 17 December 2026 — live telemetry calibration

The first five-a-side match rejected 2,794 consecutive snapshots. The
decoder checked storage reserved for eight balls, but the game populated
one. Reading the used vector range fixed that rejection. The second run
included temporary local layout diagnostics. Both stopped cleanly, after
140.755 and 205.320 seconds respectively.

Chicago Fire kicked off against Chivas USA on Adidas Z5. With capture held
at frame 291, a single A pulse (220 ms, left stick −0.95, 0.2) produced
packets 28 and 29. The recorded window spans 97 publications from 3195 to
3291 without a rejection. Chicago's attempted counter increased at 3208.
Control moved from slot 4 to slot 3. At 3230 the completion counter increased
and the ball was 2.30 feet from slot 3, 21.48 feet from its starting point.
Capture resumed at 292. The initial evaluator reported a half change because
a presumed half index advanced by two each update. Replaying the original
samples with a counter regression check confirmed the pass 1.178 seconds
after sending. The reported receiver changed while the ball was still in
flight. That field alone cannot time physical contact.

During the same run the owner reported audio buffering and frame drops.
Among 1,716 consecutive unpaused phase-12 publication intervals, the median
was 33.03 ms, p95 43.76 ms and maximum 108.74 ms. Sixteen exceeded 50 ms.
These are intervals between game publications. They cannot measure display
FPS or establish the cause of an audio gap.

### 17 December 2026 — clean pass and measured audio dropout

The telemetry guest was relinked without calibration prints and staged in
a fresh copy of the candidate bundle. The normal preset and the new
`--perf-diag` option ran with a disposable cache on battery. The combined
offline suite passed before launch. The candidate exited 0 after 305.175 s.

Chivas took kickoff and scored. At Chicago's restart the
[guarded pass](../docs/AGENT-PLAY.md#verify-a-kickoff-pass) held image capture
at frame 431. It verified one action, 99 consecutive samples, packets 28
and 29, slot 4 to 3, attempted at sequence 4281 and completed at 4304.
After 1.208 s, the ball had moved 21.32 feet and slot 3 was 2.28 feet away.
The next image was 432. Both freeze flags now block the test. Fixtures
cover a single used ball slot and refusal outside single-pad telemetry.
See the [sanitized summary](evidence/20261217-pitch.json).

A separate capture-off interval contained two adjacent 130 ms publication
gaps, 24 new inserted silence blocks across two audio windows and a 248 ms
host presentation gap. This reproduces the timing problem even with image
capture suspended. See [diagnostics and limits](../docs/MATCH-STUTTER.md).
No change to synchronization, audio buffering or normal play was made.

### 17 December 2026 — audio reporting windows

A run-wide peak could hide later stalls. The fifth Mac patch adds
per-report queue extrema, submission and callback gaps and threshold
counts under the existing diagnostics switch. The analyzer preserves
these fields when present. No default queue size or audio mix changed.

We relinked a separate candidate runtime from the release build with the
new diagnostics and SDL driver objects. An added SDL assertion caught
a real reporting error. An empty request followed by a refill could
miss the zero depth in both stereo and six-channel tests (46/48).
Recording the empty pull fixed both cases. The linked suite passed
48/48 with diagnostics enabled, 35/35 disabled. Standalone and concurrent
ThreadSanitizer checks passed. All 15 analyzer fixtures passed.
The initial candidate preflight compared against the unchanged production
runtime and correctly rejected the new bytes. The candidate uses its own
link output as the runtime reference and the production GPU reference.

### 17 December 2026 — two virtual slots and the first tempo check

The supervised CLI can assign two virtual pads over a single persistent
bridge. A paired request validates both actions before sending, holds
both on one timer and releases each explicitly. An early fixture depended
on a 10 ms scheduling margin. Forcing separate expiry boundaries in the
fake driver removed that timing dependency. Tests also cover rejection
of the first press without sending the second, stale decisions and
driver reads on both slots through the real supervisor with a fake game.

In a fresh live run, the blue pad moved to the right while red stayed on
the left. One paired A pulse advanced both MLS selectors with packets
12/13 and 4/5 respectively. The runtime emitted the new audio windows.
The owner requested keyboard control at team selection. We stopped the
virtual session cleanly after 92.297 s and launched a separate disposable
keyboard session without the bridge, capture or telemetry. Two-sided
gameplay and shooting remain unverified.

The [experiment plan](../docs/AGENT-EXPERIMENT.md) separates local play
from model decisions. The offline tempo tool found 2.156 s eligible and
0.348 s stationary across the earlier 99-sample pass window. This small
window cannot characterize a match or prove who had the ball.

### 17 December 2026 — owner keyboard session and profiling interference

The owner reported poor performance in the isolated keyboard session.
Capture, virtual input, pitch telemetry and timing instrumentation were off.
The Mac was on battery with Low Power Mode disabled. Process CPU was about
271–324% and NSProcessInfo reported fair thermal conditions at the spot
checks. The last of 119 pipeline creations occurred at 22:01:20 IST.
The two VM checks seven seconds apart showed unchanged swap counters.
These observations cannot establish a frame rate or a specific cause.

A two-second external `sample` request at 22:03:00.042 IST returned only
two wall observations per thread. The owner reported a full freeze. The
normal log stream went silent for 7.583 seconds ending at 22:03:07.675.
The next largest gap in the inspected period was 0.156 seconds. The
timing strongly implicates the profiler in that interruption. Discard
the sample as performance evidence. Never repeat this during human play.
The earlier performance issue preceded sampling and remains open.

## Earlier runtime follow-up list

- Use the installed app for a manual match, then validate save/reload, longer
  sessions, additional modes and physical controllers when useful to the owner.
- Keep canonical build/package/install checks as the delivery gate; preserve
  normal-clock and presentation settings for both terminal and Finder launches.
- Performance investigation has resumed. Preserve the tested
  `Full` readback stack and retained findings. Any future evaluation of upstream
  adaptive `Some` readback needs a separate controlled Mac comparison; Windows
  results are not MoltenVK validation. Profile RenderThread/resolve work before
  changing correctness waits, guest time or readback semantics.
- For agentic benchmarks, follow the proposed
  [observation/action/reset acceptance gates](../docs/AGENT-ENVIRONMENT-DESIGN.md#10-first-implementation-milestone-and-acceptance-gates).
  Validate structured gameplay fields and one JSON-agent-versus-built-in-AI match
  before expanding to unattended reset, controlled stepping or AI/AI.

See [AGENTS.md](../AGENTS.md) for exact operations and coordination rules. No
remaining frame-rate, full-mode or AI-evaluation guarantee is implied by this log.
