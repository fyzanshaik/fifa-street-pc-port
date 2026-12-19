# Agent guide — FIFA Street Eval

Read [README.md](README.md), [LOG/PROGRESS.md](LOG/PROGRESS.md) and
[docs/BUILDING-MACOS.md](docs/BUILDING-MACOS.md) before changing this project.
The progress log is the canonical account of findings, measurements, failed
experiments and current limits. Older diagnostic documents retain historical
detail; their early status statements do not describe the latest build.

## Objective and current priority

Evaluate agents in FIFA Street (2012) on Apple Silicon using the owner's game
data. Keep the native runtime reproducible. Read [the evaluation guide](docs/EVALUATION.md)
and [task catalog](tasks/README.md). Run `bash scripts/test-eval.sh` for offline
changes. Separate trial validity, reward, model coverage and heuristic control
evidence. A timed trial can pass without reaching full time. Follow the
[integration checkpoints](docs/MACOS-CHECKPOINTS.md) for runtime changes.

This is a recompilation project, not the original EA source code. The host,
runtime patches, build scripts and generated-code templates can be modified;
generated guest code comes from original binaries and is not committed.

## Agent coordination

- Codex Astra coordinates scope, architecture, checkpoints, documentation,
  integration, independent verification and Git delivery.
- The owner's 17 December 2026 direction supersedes the October provider rules.
  Use Antigravity Neon for performance analysis of the current fork and upstream.
  Use OpenCode DeepSeek for implementation after research and for broad tasks.
  Neon may delegate bounded implementation to OpenCode DeepSeek. Keep Codex
  responsible for final review. Check available model IDs and report provider
  failures. Do not change global models or authentication.
- Give bounded tasks, file ownership, acceptance checks and a report. A worker's
  done state is not proof. Shared infrastructure mutations must be serialized;
  parallel writers require isolated worktrees or non-overlapping ownership.
- Keep tracker work in the parent. Do not create issues, messages or unrelated
  integrations just to execute this repository task.

## Repository layout

| Path | Role |
|---|---|
| `tasks/*/` | Harbor task metadata, instructions, native environment specs and verifier entry points |
| `scripts/restreet-bench-suite.py` | Batch validation, session lifecycle and grading |
| `scripts/restreet_env/` | Match policies, observations, actions and session transport |
| `scripts/verify-match-task.py` | Offline verification, reward and scorecards |
| `Installer/recomp-template/` | Host, startup hooks, opt-in controller/capture seams and generator templates |
| `patches/` | Saved SDK changes; the ignored SDK checkout is not the deliverable |
| `config/macos/` | Mac runtime/key profiles |
| `scripts/` | Build, package, verify, play, diagnostics and focused tests |
| `docs/BUILDING-MACOS.md` | Current setup/rebuild/install guide |
| `docs/CONTROLS-MACOS.md` | Complete keyboard reference |
| `LOG/PROGRESS.md` | Consolidated engineering history and agent handoff |
| `LOG/evidence/` | Small, sanitized measurement summaries; no original game material |
| `ReXGlue/`, `build/`, `private/` | Ignored local SDK, generated code, binaries, raw traces and game data |

## Build and play

Use the repository root as cwd. Verify Xcode licensing and a supported C++23
toolchain before building. Never accept an agreement or change authentication
on the user's behalf as part of setup.

```sh
./scripts/build-macos.sh --gamedata "/absolute/path/to/GameData" --check-only
./scripts/build-macos.sh --gamedata "/absolute/path/to/GameData" --jobs 2
./scripts/play-macos.sh
```

Use `./scripts/logs-macos.sh` in another Terminal to watch normal-play sessions.
It may start before the game and follows each new session automatically; Ctrl+C
stops the viewer only. Finder launches use separate logs inside the bundle.

Normal play is unbounded. Keep live diagnostics serialized under one operator.
Unattended testing requires explicit permission. The owner authorized it for
the current December overnight work only, with isolated saves, local capture,
offline play and virtual input. Avoid sign-ins, agreements and network modes.
Keep benchmarks and heavy builds out of manual comparisons. Announce the time
limit. Stop only the process you launched, gracefully, and preserve its actual
exit status. Avoid OS window automation. Do not attach `sample` to the owner’s live game.
A two-second request coincided with a 7.58-second freeze on this Mac.
Prefer the built-in timing flags in a separate diagnostic session.

## Repeatable agent smoke check

The owner authorized agents to verify the offline game using in-process capture
and the local virtual controller. Use the canonical rebuilt app. Run the
following from the repository root first. These commands do not open the game.

```sh
bash scripts/test-macos-frame-capture.sh
bash scripts/test-macos-virtual-input.sh
python3 scripts/test-macos-capture-verifier.py
python3 scripts/test-macos-agent-check.py
python3 scripts/run-macos-agent-check.py
```

After those pass, with the owner present or explicit unattended permission,
announce automatic closure within
90 seconds and run `python3 scripts/run-macos-agent-check.py --live`. Use one
fresh session per attempt. Never point tests at personal saves or reuse a
running game. This test uses a disposable copy of the app, fresh user and cache
directories, a private socket, and one D-pad Down pulse on virtual pad 0.
Keep captures and logs under ignored `build/macos/logs/agent-check/`.

Inspect the exit status and session `result.json`. Require fresh changing
nonblack images with matching checksums, rejection of slot 1, advancing
driver packets for neutral, press and release, a newer valid frame after
release (`final_frame`), and a clean game exit without forced termination. Record
failed attempts too. Packet changes prove driver reads. They cannot establish
a visible menu action, CPU opponent, score, simulation speed or deterministic
replay. Keep sign-in, agreements, online play and real save operations outside
this check. Normal play still uses human controls.

## Playing an isolated offline match

For an authorized match, use the [tool playbook](docs/AGENT-PLAY.md).
Run its offline checks first. Keep `python3 scripts/restreet.py start --seconds 600`
in the foreground with a retained process handle. Use a separate shell tool for
`status`, `observe`, `act` and `stop`, each with `--session ID`. Read the returned
PNG with the local image viewer. The game opens a window but needs no desktop
automation. Use the latest frame index with `observe --after` and inspect each
menu before pressing a button. Never use an OCR hint to authorize an action.

A verified short route uses Hit the Streets → Custom Match → two-minute
halves. Decline saving settings. Check the selected side, possession, team
colors and direction of play after kickoff and halftime. Verify the final
panel before selecting Restart Match. Confirm the reset score and clock.
Check the child exit after stopping. Keep raw captures and private profile
data in ignored session storage. A successful reset does not establish
determinism. The [default five-a-side route](docs/SINGLE-AGENT-INPUT.md#offline-five-a-side-route)
remains available.

## Two-pad and human sessions

Both supervised pad modes exclude the keyboard for the entire session.
If the owner wants to play, stop the supervised game and let them use
normal input. Do not silently switch back to automation or record a human
demonstration. Use the [two-controller guide](docs/AGENT-PLAY.md#two-virtual-controllers)
for `--dual`, verify each side visually and check that both selections
are live. For active play on Adidas Z5, use the [local play loop](docs/AGENT-PLAY.md#local-play-loop).
Confirm both selected players, sides and direction first. Use a single
`--continuous` client for at most 15 seconds at a time. Check `release_all`
and the current state before another burst. Stream acknowledgements alone
do not prove driver reads. For the built-in policy, check each keeper's
slot at kickoff and after a change of ends. Supply `--keeper-slots HOME AWAY`
only if both are known. Inspect `keeper.passes` separately from
`keeper.unconfirmed_passes` and `keeper.acknowledged_pulses`. Replaying old positions tests
decisions only. Report a live distribution only with a new trajectory and
both pass counters increasing. The local loop uses rules. Keep these results separate from
[model comparisons](docs/AGENT-EXPERIMENT.md). Never queue menu navigation.

## Experimental pitch observations

Use the [separate telemetry build](docs/BUILDING-MACOS.md#experimental-pitch-telemetry)
and the [play guide](docs/AGENT-PLAY.md#read-pitch-coordinates). Run
`bash scripts/test-restreet.sh "$app"` before launch. This runs the offline
fixtures and preflight only. Announce a limit, retain the foreground handle,
and start with `python3 scripts/restreet.py start --seconds 600 --app "$app" --telemetry`.
Inspect each menu and verify the kickoff visually. Use
`python3 scripts/restreet.py pitch --session "$id" --after "$last_seq"` to
request a fresh publication. A stale or missing sample means unknown. Keep
the ring, raw captures, profiles and diagnostic output local.

The [pitch reader](docs/AGENT-PITCH-STATE.md) exposes privileged information.
Keep it separate from visual-only comparisons. A changing sequence need not
indicate advancing gameplay. Capture pause stops frame readback and encoding
while the simulation continues. Never infer a pass from a controller packet,
an active-player change or a later screenshot alone. For a visually confirmed single-pad kickoff, use the
[guarded pass test](docs/AGENT-PLAY.md#verify-a-kickoff-pass). Require a new
teammate candidate, active selection, ball travel, receiver proximity and
both team pass counter deltas in a continuous window. A candidate can
change before the ball arrives. Resume
capture and inspect the current state before issuing another command.

## Preserve the validated configuration

- Pinned SDK: `c94f5ebdcb3c9d1a460ca48e04f9758448f8d518`.
- Ordered production stack: `rexglue-macos-base.patch`, then
  `rexglue-macos-portability.patch`, then `rexglue-macos-drawable-recovery.patch`,
  then `rexglue-macos-texture-fetch.patch` (focused upstream Vulkan decoder fix),
  then `rexglue-macos-audio-windows.patch` (opt-in diagnostic counters),
  then `rexglue-macos-performance.patch` (runtime and GPU changes).
  Use `scripts/rexglue-patches.sh`; do not apply old presentation/input experiment
  patches on top or decide stack state from one reverse-check.
- Mac uses Vulkan/MoltenVK, synchronous queue submission, unpaced **host**
  presentation and idle toast/exit suppression. Guest vsync stays enabled;
  resolve readback remains `full`. Keep `clock_no_scaling=false`; the clock
  bypass is a diagnostic experiment, not the fix.
- Do not change audio queue capacity or remove completion waits without a
  failing correctness test and a controlled measurement supporting the change.
- Keep the runtime/key templates in root TOML scope; the build concatenates
  them. Real-table profile tests must load through the SDK, because text-only
  preservation tests missed bindings accidentally scoped under `[custom]`.
- Keep arrow/Space controls and avoid bare Shift/Ctrl/Alt bindings: the SDK's
  exact modifier matching can suppress simultaneous movement.
- Keep Windows behavior and original license/author notices. Intel Macs remain
  unverified; successful compilation on Apple Silicon says nothing about Intel.

## Rebuild and patch pitfalls

1. Edit source in `Installer/recomp-template/`; the build workspace is a copy.
   Generated guest source is overwritten. Persistent guest changes need an
   override/template/hook and supported-input validation.
2. SDK edits in ignored `ReXGlue/` must be represented in the appropriate saved
   patch. Generate portability diffs against the local-changes-applied SDK base,
   excluding recovery changes that belong to the following patch.
3. Rebuild the **consumer host**, runtime and GPU plugin after UI/host integration
   changes. `ReXApp` is compiled into the host; updating only dylibs missed a
   real wakeup fix during this investigation.
4. Stage canonical `runtime/librexruntime.dylib` and
   `runtime/librexgpu-xenos.dylib` from the game build tree, not possibly stale
   copies beside the executable. Bundle verification compares actual bytes.
5. Package Mach-O files through fresh staging inodes. In-place overwrites can
   retain macOS code-signature vnode state and cause a launch to be killed.
6. A moved `.app` still needs its absolute GameData link to resolve. No game data
   is embedded. Preserve existing shader caches and saves during diagnostics.
7. Mac builds use `rexglue-macos-base.patch`, an exact copy of the tested
   pre-v1.1 base patch. Windows keeps its newer `rexglue-local-changes.patch`.
   Do not switch the Mac builder to that Windows patch without separate stack,
   ABI, rebuild and gameplay validation.

## Validation and measurement

Run checks appropriate to the change, and capture exact commands/results:

```sh
bash scripts/test-macos-patch-sequence.sh
bash scripts/test-macos-perf-fixes.sh
bash scripts/test-macos-adaptive-some.sh
bash scripts/test-macos-spin-option.sh
bash scripts/test-macos-spin-hooks.sh
python3 scripts/test-match-host-health.py
python3 scripts/test-diagnose-match-stutter.py
python3 scripts/test-restreet-audio-windows.py
bash scripts/test-macos-vulkan-texture-fetch.sh
bash scripts/test-macos-native-libc.sh
bash scripts/test-macos-drawable-recovery.sh
bash scripts/test-macos-presenter-resize.sh
bash scripts/test-macos-guest-clock.sh
bash scripts/test-macos-runtime-clock.sh build/macos/out
bash scripts/test-macos-keyboard-profile.sh build/macos/out
bash scripts/test-macos-install.sh
bash scripts/test-macos-logs.sh
bash scripts/test-macos-host-defaults.sh
bash scripts/test-macos-runtime-config.sh
bash scripts/test-macos-shader-storage.sh build/macos/out
bash scripts/verify-macos-artifacts.sh build/macos/out
bash scripts/verify-macos-app.sh "build/macos/out/FIFA Street.app"
```

Tests require their documented SDK/runtime inputs. Inspect each script's help
and arguments; some older diagnostic fixtures default to a historical candidate
directory, so pass the intended output explicitly. Use `rg --files --no-ignore`
when inspecting ignored generated code/logs. Do not invent a pass for a test
that was only syntax-checked or a manual run that was never performed.

Host presents can repeat the same frame. New-output cadence is not simulation
FPS. Stack sample counts are wall observations, not CPU percentages. Fence,
register and nested pipeline durations overlap; do not add them. GPU timestamp
spans cover the instrumented principal commands, not the whole frame. Preserve
dropped-event counts, cache state, instrumentation, screen boundaries, machine
and audio-device differences. Zero backend-inserted silence does not prove
perfect physical playback. An interrupted wrapper (130) is not a game crash
when its child exits cleanly.

## Publication and handoff

`origin` is the owner's fork, `upstream` is SamuelitoDaVila's repository. The
Mac support is merged into `main`; `macos-support` retains the original delivery
checkpoint. Push only when requested, after review and checks;
never force-push or replace unrelated upstream history. Do not publish original
game assets, generated guest code, private absolute paths, provider credentials,
core dumps, binaries or large raw traces. Preserve raw diagnostics locally and
commit sanitized small evidence with provenance and limitations instead.

Update `LOG/PROGRESS.md` after meaningful work: problem, hypothesis, change,
evidence, outcome, failures/lessons and remaining verification. Keep README and
build/control instructions consistent with the shipped scripts. Describe
agent/evaluation features as experimental until actual matches and measured
model comparisons prove them.
