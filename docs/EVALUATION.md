# Run and grade a trial

The [catalog](../tasks/README.md) contains one directory per matchup. The native
runner owns the match clock, input and cleanup. A separate process reads the
completed session to grade it. The [experiment plan](AGENT-EXPERIMENT.md)
covers comparisons and possible sources of bias.

## Build the environment

Use Apple Silicon, a supported C++23 toolchain, CMake, Ninja and Python 3.9+
(3.14 recommended for replay timing). See the [prerequisites](BUILDING-MACOS.md#prerequisites).
Run from the repository root. A fresh telemetry build can prepare its own SDK.
If the pinned SDK has already been built, the [targeted build instructions](BUILDING-MACOS.md#experimental-pitch-telemetry)
explain how to reuse it.

```sh
data="/absolute/path/to/GameData"
export FIFA_BUILD_ROOT="$PWD/build/macos/pitch"
RESTREET_BUILD_PITCH=ON ./scripts/build-macos.sh --gamedata "$data" --check-only
RESTREET_BUILD_PITCH=ON ./scripts/build-macos.sh --gamedata "$data" --jobs 2
app="$FIFA_BUILD_ROOT/out/FIFA Street.app"
unset FIFA_BUILD_ROOT
bash scripts/test-restreet.sh "$app"
```

The last command runs offline checks and app preflight. Resolve failures before
launching. The standard game build omits pitch telemetry. Keep your original
GameData in place. Close other game sessions, avoid sign-ins and online modes,
and supervise the window. Use a fresh isolated session per task.

## Compare both sides

This example uses the same model provider on opposite sides. It sends pitch
features and tactical context to Google. Check its cost and provider terms
before running. Keep keys outside the checkout. Both tasks have a 180-second
play window and a 420-second session limit per trial including setup.

```sh
key="$HOME/.config/fifa-street-eval/google.key"
python3 scripts/restreet-bench-suite.py \
  tasks/ai-vs-ai-decision2-vs-predictive \
  tasks/ai-vs-ai-predictive-vs-decision2 \
  --app "$app" --home-api-key-file "$key" --away-api-key-file "$key" \
  --json-out build/macos/pair.json
```

Key-file flags follow the side for every trial. For different providers on one
side, use separate invocations or provider-specific environment variables.
The harness looks up Gemini, OpenCode, DeepSeek and OpenAI keys only for their
respective HTTPS hosts. Custom endpoints require an explicit key file.

The suite validates the whole batch before launch, starts isolated sessions
sequentially and enables presentation diagnostics for the verifier. Setup uses
frame signatures and pitch checks without model calls. The controller targets
20 updates per second. A model can have one request in progress and one pending.
A newer decision can replace pending work. The local policy keeps playing when
a response arrives late, loses its target or fails validation.

Hold team selection, fallback mode, build, readback, diagnostics and time budget
constant. Report failures, per-side model coverage, latency, cost and sample size.
For the reverse leg, read the Away outcome when evaluating the visiting model.
Averaging Home rewards across swapped sides measures the Home advantage.

## Human vs AI

Launch the following only for a supervised human session. The human uses Home
and handles the menus and halftime. This example allows 13 minutes including
setup and up to nine minutes in the task. Leave the first terminal open.

```sh
python3 scripts/restreet.py start --app "$app" --seconds 780 --telemetry --perf-diag --human-ai
```

In a second terminal, use the printed session ID. Follow the [offline playbook](AGENT-PLAY.md),
confirm both sides and start the Away controller at kickoff. Do not use automated
provisioning for human trials. Stop the session when done and check the first
terminal for the child exit.

```sh
id="SESSION_ID"
python3 scripts/restreet-task.py run --session "$id" --spec tasks/human-vs-decision2 \
  --away-api-key-file "$HOME/.config/fifa-street-eval/google.key"
python3 scripts/restreet.py stop --session "$id"
```

## Inspect the trace

Run `python3 scripts/restreet-live-hud.py --port 8765` and open
[the local HUD](http://127.0.0.1:8765). It reads the latest session.
During play the percentage describes model versus reflex **action changes**.
When the runner writes tick counts, the HUD switches to **model-controlled ticks**.
A long held action may span many ticks.

Each directory under `build/macos/logs/agent-play/` belongs to one trial.

| Artifact | What it answers |
| --- | --- |
| `session.json`, `result.json`, `game.log` | Which mode ran, did the child exit cleanly and did the renderer report new frames? |
| `pitch-positions.jsonl` | What was observed at a given sequence number? |
| `task-events.jsonl` | When did segments, goals, model requests and results occur? |
| `action-effects.jsonl` | Which controller changes were acknowledged, and which model request or fallback produced them? |
| `actions.jsonl` | What did the supervisor record at the input boundary? |
| `task-run.json` | How many ticks used each policy, how much work was dropped, and why did the loop stop? |
| `verification.json` | Which required checks failed, what was observed and what reward was assigned? |

For new runs, join `model_request` and `model_result` events by **side and
request_id**. The request's `seq` identifies the original pitch sample. A result
can be accepted, rejected, coalesced before execution, dropped before consumption
or left unconsumed at shutdown. Match accepted IDs to action changes by the same
pair and use the action's `seq` to inspect the later pitch. A request is a
submission, an acceptance is a policy decision, and an acknowledgement only
confirms transport. Control confirmations are heuristic. Older traces only have
aggregate request counters. Never infer a completed pass from an input alone.

## Regrade without launching

Choose a completed session and its corresponding task. Write the new report to
a separate directory to retain the original. No key or game is required.

```sh
id="SESSION_ID"
SESSION_DIR="$PWD/build/macos/logs/agent-play/$id" \
VERIFIER_DIR="$PWD/build/macos/regrades/$id" \
  tasks/ai-vs-ai-decision2-vs-predictive/tests/test.sh
```

The [Harbor verifier convention](https://docs.harborframework.com/tasks/overview)
uses `/logs/verifier/reward.txt`. The local override above writes that file
and a detailed `verification.json` together. The script defaults to
`/logs/agent` for input and expects this checkout at `EVAL_ROOT` or two levels
above the task directory. The native runner uses the same Python verifier.
Stock Linux Docker cannot host the Cocoa and Metal runtime. An end-to-end
Harbor sandbox adapter remains open.

Count only valid runs. The verifier checks trial identity, data integrity, exit,
pad activity, releases, cadence, control evidence and a score from the last
active sample. Active time sums adjacent live observations at most 300 ms apart.
A model side needs an accepted decision and a recorded model action. Full-match
tasks also require second-half play and a full-time exit. The control showcase
scores coverage. Competitive rewards are 1 for winning, 0.5 for drawing and
0 for losing, evaluated for Home except in human trials, which evaluate Away.
An invalid trial returns a nonzero verifier exit and zero reward.

Keep logs, profiles, captures, keys and game data local. Share only sanitized
summaries with enough configuration to interpret them.
