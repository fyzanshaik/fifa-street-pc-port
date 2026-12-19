# FIFA Street Eval

**How much does a model help a team when the game keeps moving while it thinks?**

FIFA Street Eval runs five-a-side matches in FIFA Street (2012) and measures both the
result and how much control the model actually had. A local controller keeps playing
while a model chooses a pass, shot or short sequence of actions. Each trial records
the pitch, the decisions that arrived in time, and the controls sent to the game.

[Task catalog](tasks/README.md) · [Run and grade a trial](docs/EVALUATION.md) · [Experiment design](docs/AGENT-EXPERIMENT.md) · [Engineering log](LOG/PROGRESS.md)

**Experimental.** The 12 [Harbor-format tasks](https://docs.harborframework.com/tasks/overview)
use a native Apple Silicon runner. Live play requires your own game data and a
telemetry-enabled ReStreet build. You can inspect tasks and test the harness with
Python alone. The game opens a real window and stays offline. Model tasks send
structured observations to the selected provider and may incur charges.

## How a trial works

```mermaid
flowchart TD
    Task["Task directory<br/>Instruction, time budget, agents and checks"] --> Suite["Suite validates all tasks"]
    Suite --> Session["Fresh macOS session<br/>Disposable profile and cache"]
    Session --> Setup["Set up sides and teams<br/>Check kickoff and active players"]
    Setup --> Game["FIFA Street on Apple Silicon"]

    subgraph Loop["Live play · target 20 Hz"]
        State["Fresh pitch sample<br/>Ball, players, score and clock"]
        Local["Local controller<br/>Predictive, rule or showcase"]
        Model["Optional asynchronous model<br/>Intent or short plan"]
        Gate{"Still timely and legal?"}
        Pad["Compile actions and send bounded pad inputs"]
        State --> Local
        State -->|Decision trigger| Model
        Model --> Gate
        Gate -->|Yes| Pad
        Gate -->|No| Local
        Local -->|Baseline or fallback| Pad
    end

    Game --> State
    Pad --> Game
    State -.-> Trace["Session artifacts<br/>Telemetry, model events and actions"]
    Gate -.-> Trace
    Pad -.-> Trace
    Game -->|Time limit or full time| Stop["Release pads, stop session and check exit"]
    Stop --> Verify["Independent verifier"]
    Trace --> Verify
    Verify --> Result["Validity, reward and scorecards"]
```

The diagram follows an automated match. In a [human trial](docs/EVALUATION.md#human-vs-ai),
the human controls Home throughout. In a CPU trial the game controls Away.
All supplied tasks use **privileged pitch telemetry**, including off-camera players.
Keep screen-only agents in a separate comparison.

## Start offline

From a checkout of [fyzanshaik/fifa-street-eval](https://github.com/fyzanshaik/fifa-street-eval),
run these commands at the repository root. They use the Python standard library,
synthetic fixtures and loopback servers. They require no game or API key.

```sh
python3 scripts/restreet-bench-suite.py --check-only tasks/*/
bash scripts/test-eval.sh
```

## Run a match without a model key

Follow the [Mac setup guide](docs/BUILDING-MACOS.md#prerequisites) and
[build the telemetry app](docs/EVALUATION.md#build-the-environment).
The control showcase exercises the action interface against a local predictive
controller. It has a 150-second play budget and a 390-second session limit
including setup. Run one session at a time with normal play closed.

```sh
app="build/macos/pitch/out/FIFA Street.app"
bash scripts/test-restreet.sh "$app" &&
  python3 scripts/restreet-bench-suite.py tasks/ai-vs-ai-controls-showcase --app "$app"
```

For a model comparison, run the [side-swapped pair](docs/EVALUATION.md#compare-both-sides).
The [live HUD](docs/EVALUATION.md#inspect-the-trace) shows the pitch, controller
states and recent decisions. Raw artifacts stay under `build/macos/logs/agent-play/<session-id>/`.

## Read the result

| Question | Where to look |
| --- | --- |
| Can I count this trial? | Suite `ok` and verifier `verdict`. Exclude failed trials and report why they failed. |
| Who led when observation ended? | `gameplay_scorecard.final_score` and `winner`. Most tasks use a timed window. |
| Did the model play? | Per-side model-controlled ticks, fallback ticks, accepted requests and rejection reasons. |
| Did a control have a visible effect in telemetry? | `control_scorecard` compares commands with subsequent state changes. These are heuristic confirmations. |

A valid competitive trial earns **1 for a win, 0.5 for a draw, 0 for a loss** from
Home's perspective, or Away's in a human trial. The showcase earns 1 for passing its
control checks. Invalid trials earn zero. Always keep validity alongside reward.

In the [first side-swapped pair](LOG/evidence/20261219-harbor-paired-decision2-vs-predictive.json),
Home won both windows, 2–0 and 1–0. The model led 2–1 on aggregate. Two windows
cannot separate model quality from side advantage. A [later offline audit](LOG/evidence/20261219-eval-regrade.json)
accepted six of nine archived trials. One had malformed telemetry and two
missed full time. Exact replay and reliable rankings remain open.

## Repository map

| Area | Entry points |
| --- | --- |
| Tasks and grading | [Task directories](tasks/), [suite](scripts/restreet-bench-suite.py), [verifier](scripts/verify-match-task.py) |
| Agents and controls | [Match loop](scripts/restreet-task.py), [policies](scripts/restreet_env/match_task.py), [actions](scripts/restreet_env/football_actions.py) |
| Environment | [Session CLI](scripts/restreet.py), [setup](scripts/restreet_env/match_provisioner.py), [manual playbook](docs/AGENT-PLAY.md) |
| Game runtime | [Host](Installer/recomp-template/), [SDK patches](patches/), [Mac profiles](config/macos/), [keyboard controls](docs/CONTROLS-MACOS.md) |
| Evidence | [Sanitized records](LOG/evidence/), [runtime limitations](docs/STATUS.md), [contributing](CONTRIBUTING.md) |

The Mac runtime recompiles supported Xbox 360 binaries using ReXGlue and renders
through Vulkan and MoltenVK. The [upstream Windows project](https://github.com/samuelit0davila/fifa-street-pc-port)
and its [build guide](docs/BUILDING.md) remain available.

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
