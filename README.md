<div align="center">

<img src="docs/images/project-icon.png" alt="ReStreet" width="64">

# ReStreet for macOS

**FIFA Street (2012), running natively on Apple Silicon.**

A source-build Mac port by **[fyzanshaik](https://github.com/fyzanshaik)**, built on
**[SamuelitoDaVila's ReStreet](https://github.com/samuelit0davila/fifa-street-pc-port)**.

[Get started](#get-started) · [Architecture](#how-it-works) · [Controls](#keyboard-controls) · [Performance](#performance-and-fixes) · [Harbor AI Benchmarks](#harbor-style-ai-vs-ai-benchmarks) · [Engineering log](LOG/PROGRESS.md)

</div>

This fork adds macOS support to the original Windows project. It recompiles
supported Xbox 360 game binaries into native **arm64** code using ReXGlue and
reuses the existing **Vulkan renderer**, with **MoltenVK translating Vulkan calls
to Apple's Metal API**. It also adds the Mac build, runtime fixes, app packaging,
keyboard profile and diagnostics needed to play and develop on a Mac.

The long-term goal is **agentic game benchmarks**: human versus AI and AI versus
AI, with repeatable observations, actions and evaluation results. A usable,
reproducible Mac game is the foundation.

## Status

| Area | Current state |
|---|---|
| Apple Silicon | Native build; boot, menus and playable matches manually checked |
| Gameplay and audio | The owner observed match stutter and audio dropouts. [Runtime tests](docs/MATCH-STUTTER.md) track both. |
| Window resizing | Blank-window defect fixed; owner confirmed resizing works on the tested Mac |
| Distribution | Source-build preview; no downloadable Mac game binary |
| Performance | **v2 stack (`R1+R3A+R4+R5`)**: live active play improved from 20.71 (`full`) to **29.10–34.52 new outputs/s** (`fast` 3-slot, peak 37.88 FPS, ~99.9% M5 GPU saturation, 0 capture fence stalls, −99.6% repeated presents). Default config remains `full` until broader visual validation. |
| Intel Macs | Untested |
| AI benchmarks | **Experimental Harbor-style AI-vs-AI pipeline verified live**: zero-AI identical-team provisioning, 24-action football control compiler (`10/10` control families empirically confirmed), continuous keepalive daemon (<1 ms IPC), live `gemini-decision-2` vs `predictive` paired side-swapped matches (`2/2 PASS`), and standalone post-match verifier. Multi-match statistical significance (`N >= 10`) and deterministic replay remain open. |

Tested on an **Apple M5 MacBook, 16 GB RAM, macOS 26.6.2**. Save/reload, every
mode, multiple controllers and background/display transitions are not fully validated. See the
[validation status](docs/STATUS.md) and [engineering log](LOG/PROGRESS.md) for
what was measured and what remains open.

## Get started

### 1. Prepare your Mac and game data

You need:

- An **Apple Silicon Mac**.
- Xcode command line tools with **AppleClang 16+**, or LLVM Clang 18+, for C++23.
- **CMake, Ninja and Python 3.9+**.
- Your own extracted **FIFA Street (2012) Xbox 360 `GameData`**, matching the
  [supported module revision](scripts/supported-macos-inputs.json).

Game assets and original executables are not included. This repository contains
the port's host code, runtime patches and build tools, rather than original EA
source code. The build validates your module hashes before compilation.

### 2. Clone, check and build

```sh
git clone --branch main https://github.com/fyzanshaik/fifa-street-pc-port.git
cd fifa-street-pc-port
brew install cmake ninja

# Check tools and game inputs before compiling.
./scripts/build-macos.sh --gamedata "/absolute/path/to/GameData" --check-only

# Build and package the Mac app.
./scripts/build-macos.sh --gamedata "/absolute/path/to/GameData" --jobs 2
```

Install Python with `brew install python` if `python3` is missing. The build
prepares the pinned SDK and bundled Vulkan/MoltenVK dependencies; no separate
Homebrew Vulkan installation is needed. The first build takes time. Subsequent
builds reuse the SDK and generated code.

### 3. Play or install

Run the built app:

```sh
./scripts/play-macos.sh
```

Or install it into `~/Applications` for Finder access:

```sh
./scripts/install-macos.sh
```

The output is `build/macos/out/FIFA Street.app`. Installation copies the app
without copying game assets; **keep your original `GameData` folder in place**,
because the app links to it. An existing installation is replaced only with
`--force`. Normal play has **no time limit**.

For toolchain help, rebuild options and packaging details, use the
[Mac setup guide](docs/BUILDING-MACOS.md).

## Watch live session logs

From the repository, start the viewer in **Terminal 1**:

```sh
./scripts/logs-macos.sh
```

Launch the installed app in **Terminal 2**:

```sh
./scripts/play-macos.sh "$HOME/Applications/FIFA Street.app"
```

The viewer can start before or after the game. It prints the latest session's
last 20 lines, follows new lines and automatically switches on subsequent
launches. **Ctrl+C stops only the viewer.** Each normal-play session is retained
under `build/macos/logs/play/<UTC>/fifastreet.log`.

Finder launches use separate logs inside the app bundle. Direct driver messages
such as MoltenVK notices remain in the launch Terminal. See
[log options and locations](docs/BUILDING-MACOS.md#logs-and-troubleshooting) to
pin a session or change the history length.

## How it works

### Build: original binaries to a native Mac app

ReXGlue's recompilation technology comes from the upstream projects. This fork
adapts the build and runtime for macOS and saves those changes as reproducible
patches.

```mermaid
flowchart TD
    Data["Your Xbox 360 GameData"] --> Check["Validate supported module hashes"]
    Check --> Generate["ReXGlue: PowerPC binaries to generated C++"]
    SDK["Pinned ReXGlue SDK + saved Mac patches"] --> Compile["C++23 / CMake / Ninja: compile for arm64"]
    Generate --> Compile
    Compile --> App["FIFA Street.app"]
    App --> Install["Optional install into ~/Applications"]
    Data -. "App links to assets; no asset copy" .-> App
```

Generated game code, the local SDK checkout and build products are not committed.
The app still needs your original game data at runtime.

### Runtime: native CPU code, Vulkan graphics through Metal

The existing Vulkan renderer is reused; it is not replaced by a new Metal
renderer. MoltenVK supplies the graphics compatibility layer.

```mermaid
flowchart LR
    Game["Recompiled game code<br/>Native Apple Silicon / arm64"] --> Runtime["ReXGlue runtime + Mac support"]
    Runtime --> Platform["Cocoa / SDL<br/>Window, input and audio"]
    Runtime --> Vulkan["Existing Vulkan renderer"]
    Vulkan --> MoltenVK["MoltenVK"]
    MoltenVK --> Metal["Apple Metal"]
    Metal --> GPU["Apple GPU"]
```

## Keyboard controls

For a first match: **arrows** move, **E** sprints, **Space** passes and **D**
shoots. Xbox button prompts remain visible in the game.

| Key | Default action / Xbox input |
|---|---|
| Arrow keys | Player movement or menu selection / left stick |
| Space | Confirm or ground pass / A |
| D or Backspace (Mac Delete) | Back in menus or shoot / B |
| A | Lob pass or manual tackle / X |
| S | Through pass; hold to rush goalkeeper / Y |
| E / Q | Sprint / RT; Street Ball Control or defensive jockey / LT |
| W / R | Flair modifier or switch defender / LB; flick ball up / RB |
| I / J / K / L | Skill-stick up / left / down / right |
| Enter | Start or pause |

Close the window to exit, or hold **Enter** and press **D** for the host exit
prompt; **Space** confirms. The [full controls guide](docs/CONTROLS-MACOS.md)
covers stick clicks, tactics and customization. Actions follow the default
layout in [EA's Xbox 360 manual](https://eaassets-a.akamaihd.net/eahelp/manuals/fifa-street-manuals_Microsoft%20XBOX360.pdf);
custom in-game controller layouts can change them.

## Performance and fixes

The port initially had build/boot failures, black screens, severe menu delays
and broken-sounding audio. The main improvements were:

| Fix | Effect |
|---|---|
| Mac loading, startup ordering and PowerPC memory barriers | Correct native startup and guest synchronization |
| Precise idle waits | Idle audio-worker CPU fell from about 100% to 1% of one core in the runtime fixture |
| Dormant overlays and host presentation | Removed unnecessary redraws and reduced graphics queue contention |
| Shader-cache reload on Darwin | Reused persisted pipelines instead of resetting caches each launch |
| Anchored guest clock | Preserved fractional ticks and removed a shared mutex from frequent clock reads |
| Build, packaging and controls | Reproducible app builds, installation, arrow-key input and session logs |
| **v2 Triple-buffered async readback (`R1`)** | Upgraded `fast` readback from 2 to 3 slots with targeted submission waits, eliminating hot-key full GPU drains |
| **v2 Lock-free flat indirect dispatch (`R3` Tier A)** | Replaced mutex-guarded `unordered_map` lookups with demand-paged `mmap` atomic dispatch (**404×** faster at 6 threads, TSan-clean) |
| **v2 Zero-churn capture staging & toast cap (`R4`)** | Persistent staging buffer + command pool + achievement toast throttle eliminated 593 capture fence stalls (5.55 s &rarr; 0 ms) and the 120 Hz toast repaint storm (502 &rarr; 2 active repeats) |
| **v2 Event-driven guest fence hub & `mach_wait_until` (`R5`)** | Cross-dylib fence wakeups dropped **134 &rarr; 5.7 µs** p50; leeway-aware pacing cut 16.67 ms Darwin timer misses **70.7% &rarr; 1.56%** |

Selected recorded results (Apple M5):

| Measurement | Before (`b2fe86f` `full`) | After (`v2` `fast`) |
|---|---:|---:|
| Active gameplay new displayed outputs/s | 20.71 FPS (`49.87 ms` med) | **29.10–34.52 FPS** (`33.35 ms` med, 37.88 peak) |
| Active repeated host presents (incl. achievement toast) | 502 | **0–2** (`−99.6%`) |
| `presenter_fence_wait >= 1 ms` (with capture active) | 593 (`5,552 ms`) | **0 (`0.0 ms`)** |
| Hot-key `Vulkan resolve wait` log lines | 846 | **46** (0 active hot-key stalls) |
| Indirect dispatch 6-thread microbenchmark (offline) | 601.9 ns | **1.49 ns (`404.1×`)** |
| Fence wakeup p50 microbenchmark (offline) | 134.0 µs | **5.7 µs** |
| Inter-burst agent decision gap (live match) | 5,052 ms (15 s bursts) | **57–74 ms max** (`0.48 ms` keepalive IPC p50) |

Host redraws can repeat a frame, so new-output cadence is distinct from simulation
tick rate and is not proof of sustained 60 FPS. Shipped config retains
`readback_resolve="full"` by default; pass `--readback-resolve fast --spin-sleep`
to opt into the v2 `fast` path during isolated testing. Read
[LOG/PROGRESS.md](LOG/PROGRESS.md) and
[20261218-v2-perf-and-decision-models.json](LOG/evidence/20261218-v2-perf-and-decision-models.json)
for full provenance, audio-window caveats and offline vs live separation.

## Harbor-style AI-vs-AI benchmarks

The experimental benchmark harness treats each FIFA Street match as a
self-contained Harbor-style task: **deterministic zero-AI environment
provisioning &rarr; kickoff agent warm-up &rarr; uninterrupted 20 Hz dual-pad
gameplay &rarr; immutable post-match verification**.

```mermaid
flowchart LR
    Spec["tasks/*.json<br/>MatchTaskSpec"] --> Prov["Zero-AI Provisioner<br/>match_provisioner.py"]
    Prov --> Kickoff["Kickoff Warm-Up<br/>24 Football Actions + 5 Roles"]
    Kickoff --> T1["Tier 1: 20 Hz Reflex + Action Compiler<br/>&lt;1 ms Keepalive Unix IPC"]
    T1 <--> T2["Tier 2: Async Event-Triggered AI<br/>gemini-decision-2 / DeepSeek LLM"]
    T1 --> Ver["Standalone Post-Match Verifier<br/>verify-match-task.py &rarr; verification.json"]
```

### Architecture and verified components

- **Full Xbox 360 Football Action Interface (`scripts/restreet_env/football_actions.py`):**
  Exposes **24 semantic football actions** compiled onto `stream_pair` (movement,
  sprint `RT`, Street Ball Control `LT`, charged short/through/lob/flair/give-and-go
  passes `A`/`Y`/`X`/`LB+A`, charged & flair shots `B`/`LB+B`, `RB` flick-up,
  heading-relative right-stick skills `RX/RY`, defensive `LT` jockey, `A`/`LT+RT`
  contain, `X` standing tackle, `LB` switch defender, `Y` rush keeper, `DPad`
  tactics) plus persistent 5-role recognition (`GK/FIXO/LW/RW/PIVOT`). All **10/10**
  required control families (`20/21` fired primitives) were empirically confirmed
  in live match telemetry ([evidence](LOG/evidence/20261219-harbor-live-controls-vs-decision2.json)).
- **Deterministic Zero-AI Provisioner (`scripts/restreet-setup-match.py`):**
  Uses coarse perceptual frame signatures and top-right EA-offline-banner
  detection (zero LLM calls) to drive cold boot &rarr; Hit the Streets &rarr;
  5-a-Side / Custom Match &rarr; Select Sides (`Pad 0` Home + `Pad 1` Away) &rarr;
  identical teams (`Chicago Fire` vs `Chicago Fire`) &rarr; live `phase=12`
  kickoff (`0` retries across verified back-to-back runs). Fails loudly with
  `dual_side_not_assigned` if `active[1] < 0` in `ai-vs-ai` mode.
- **Decoupled Two-Tier Async Agents (`scripts/restreet-task.py`):**
  Supports `decision2` (Google `POST /v1beta/decisions`, zero output tokens,
  keepalive HTTPS, rate-limit backoff & RTT circuit breaker), `llm`
  (OpenAI-compatible / DeepSeek endpoints using the cached kickoff warm-up
  prompt), `predictive` (`A1+A4` local physics/lane/pre-aim controller), `rule`,
  and `control_showcase`. Automatically nudges post-goal `phase=2` kickoffs and
  detects halftime end changes.
- **Standalone Post-Match Verifier (`scripts/verify-match-task.py`):**
  Grades completed sessions from immutable logs (`result.json`, `session.json`,
  `pitch-positions.jsonl`, `task-run.json`, `action-effects.jsonl`, `game.log`)
  into a deterministic `verification.json` (`PASS`/`FAIL`).

### Run a zero-touch Harbor benchmark suite

Validate task specs offline (never launches the game):

```sh
python3 scripts/restreet-bench-suite.py --check-only tasks/*.json
```

Run an isolated zero-touch AI-vs-AI match (`gemini-decision-2` vs `predictive`,
identical teams, disposable saves/caches, graceful shutdown + post-match
verification):

```sh
python3 scripts/restreet-bench-suite.py \
  tasks/ai-vs-ai-decision2-vs-predictive.json \
  --app "build/macos/out/FIFA Street.app" \
  --readback-resolve fast --spin-sleep \
  --home-api-key-file "/path/to/gemini-api-key-file"
```

Ready-to-run task specs in `tasks/`:
- `tasks/ai-vs-ai-decision2-vs-predictive.json` & `tasks/ai-vs-ai-predictive-vs-decision2.json` (paired side-swapped mirror)
- `tasks/ai-vs-ai-decision2-vs-decision2.json` (live Decision-2 mirror duel)
- `tasks/ai-vs-ai-opencode-deepseek-vs-deepseek.json` & `tasks/ai-vs-ai-decision2-vs-opencode-deepseek.json` (batched micro-plan DeepSeek V4.1 Flash Fast via OpenCode Inference API)
- `tasks/ai-vs-ai-deepseek-minimal-vs-predictive.json` (`fallback_mode="minimal"` motor-only fallback to isolate pure model IQ)
- `tasks/human-vs-decision2.json` & `tasks/human-vs-deepseek.json` (**Human vs AI** via `--human-ai`: Pad 0 stays on your Mac keyboard/gamepad, Pad 1 driven by live AI)
- `tasks/ai-vs-ai-controls-showcase.json` (24-action football control regression test)
- `tasks/ai-vs-cpu-decision2.json` (AI-vs-CPU benchmark)

Watch live 2D pitch telemetry, dual animated Xbox 360 virtual controllers, and
real-time `TIER-2 AI` vs `REFLEX` decision calls side-by-side in any browser
(auto-follows active sessions, zero overhead on the game):

```sh
python3 scripts/restreet-live-hud.py --port 8765
# Open http://127.0.0.1:8765
```

Verified live zero-touch Harbor runs (`6/6 PASS`, `0` setup retries; see
[paired evidence](LOG/evidence/20261219-harbor-paired-decision2-vs-predictive.json)
and [model-duel evidence](LOG/evidence/20261219-harbor-deepseek-and-microplans.json)):
- `gemini-decision-2` vs `predictive` (`N=2` paired): **2–1** aggregate goals, **81.5% vs 68.8%** passes, `$0.013`/match.
- `gemini-decision-2` vs `gemini-decision-2`: **0–1**, `$0.015` combined, 34.33 FPS.
- `DeepSeek V4.1 Flash Fast` vs `DeepSeek V4.1 Flash Fast` (OpenCode Inference, `reasoning_effort="none"`): **2–1**, 110/110 HTTP 200, 691 ms RTT p50.
- `gemini-decision-2` vs `DeepSeek` batched micro-plans: **1–2** (`26/26` accepted batched plans, `33` steps executed, `15` conditional `else` branch rescues). Larger paired sets (`N >= 10`) remain needed for statistical significance.

## Play from a shell or agent

A tool-driven agent completed both halves of an offline custom match against
the CPU, inspected the final score and restarted at 0–0. The experimental
[play guide](docs/AGENT-PLAY.md) covers setup, safe controls, and how to
check a result. The app opens a real window. Inputs and observations use the
game's virtual controller and renderer directly.

After the offline checks, launch a fresh session for up to ten minutes.
Leave this command running and use the returned session ID from another shell.

```sh
python3 scripts/restreet.py start --seconds 600
```

Use `observe`, `act`, `status` and `stop` as described in the guide.
[Two-pad mode](docs/AGENT-PLAY.md#two-virtual-controllers) adds paired
actions and a [local rule-based loop](docs/AGENT-PLAY.md#local-play-loop) tested at about 15 paired updates per second. Supervised sessions exclude the
keyboard. For manual play use the [normal controls](docs/CONTROLS-MACOS.md).
The [optional pitch reader](docs/AGENT-PLAY.md#read-pitch-coordinates)
exposes player and ball positions as JSON. It needs a separate build and
an explicit `--telemetry` session. It can expose off-camera players.
Keep results separate from agents that use the screen alone.
A [kickoff test](docs/AGENT-PLAY.md#verify-a-kickoff-pass) verifies a completed
pass while image capture is suspended. [Match diagnostics](docs/MATCH-STUTTER.md)
separate audio starvation, presentation gaps and simulation timing. The
[experiment plan](docs/AGENT-EXPERIMENT.md) explains how to measure whether
a model improves the same local controller. Exact replay and model benchmarks
remain open.

The [single-agent test](docs/SINGLE-AGENT-INPUT.md) uses an isolated profile,
the game's own frame capture and one virtual pad. Run the preflight first.
The second command opens the game, sends one D-pad Down pulse and closes the
test instance within 90 seconds. Keep ordinary play closed during this check.

```sh
python3 scripts/run-macos-agent-check.py
python3 scripts/run-macos-agent-check.py --live
```

The test checks frame content, input driver reads and shutdown. It cannot
verify team assignment, in-match movement or score.

## Documentation

| Guide | Purpose |
|---|---|
| [Mac setup](docs/BUILDING-MACOS.md) | Prerequisites, supported inputs, build, install and troubleshooting |
| [Controls](docs/CONTROLS-MACOS.md) | Keyboard reference and customization |
| [Validation status](docs/STATUS.md) | Verified behavior and remaining gaps |
| [Progress and diagnostics](LOG/PROGRESS.md) | Findings, measurements, failed approaches and lessons |
| [Agent playbook](docs/AGENT-PLAY.md) | Launch, observe, control, restart and measure a match |
| [Coordinate research](docs/AGENT-PITCH-STATE.md) | Measured control delays and proposed image-free observations |
| [Agent instructions](AGENTS.md) | Workflow, validation and mistakes to avoid |

## Windows support

This fork retains the Windows v1.1 runtime and launcher with selected upstream
installer and CI fixes. Use [upstream releases](https://github.com/samuelit0davila/fifa-street-pc-port/releases)
for Windows downloads and the [Windows build guide](docs/BUILDING.md) to compile
it. Those `.exe` downloads are not Mac installers.

Mac builds use a separate saved base patch from the version validated here.
Newer Windows SDK changes require separate Mac validation before adoption.

## Credits

- **[SamuelitoDaVila](https://github.com/samuelit0davila/fifa-street-pc-port)** — original ReStreet port, Windows installer and launcher.
- **[fyzanshaik](https://github.com/fyzanshaik)** — macOS fork, project direction, manual gameplay checks and agent-benchmark goal; development assisted by OpenAI Codex, Google Antigravity (Gemini), and OpenCode with DeepSeek.
- **Emran_Ahm3d** — upstream investigations into patch line endings, module registration, game-data paths, FootballCompEng boundaries and resource-compiler compatibility.
- **[ReXGlue](https://github.com/rexglue/rexglue-sdk)** and **[Xenia](https://github.com/xenia-project/xenia)** — recompilation and runtime foundations.
- **SDL, Vulkan, MoltenVK, LLVM, CMake, Ninja and other dependencies** — their respective authors and license notices.

## License and game content

Original project-authored code uses the [MIT License](LICENSE), with the existing
copyright notice retained. SDK patches and third-party components retain their
own licenses; see [third-party notices](licenses/README.md).

This repository does not include game assets, original Xbox executables,
generated game code or a Mac game binary. FIFA Street content, artwork and
trademarks belong to their respective owners. This is an unofficial community
project, unaffiliated with EA, Microsoft or Xbox.
