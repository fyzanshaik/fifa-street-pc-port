# Contributing to FIFA Street Eval

Start with the [evaluation guide](docs/EVALUATION.md), [task catalog](tasks/README.md)
and [engineering log](LOG/PROGRESS.md). For changes to the game runtime,
read the [Mac build guide](docs/BUILDING-MACOS.md) and preserve the upstream
Windows build and license notices.

## Reproduce the change

1. Add an offline fixture for a new policy, observation, action or grading rule.
   Cover failure cases such as stale telemetry, missing evidence and fallback-only play.
2. Run `bash scripts/test-eval.sh` from the checkout root. This uses synthetic
   data and local mock servers. For the optional machine-dependent replay
   benchmark, run `python3 scripts/test-football-actions.py ReplaySanityTests`.
3. Describe the commands and outcomes. Keep offline checks, archived regrades
   and new live matches separate. Include task ID, revision, platform,
   instrumentation, evaluated side, policy and fallback settings for live work.
4. Explain any change to reward semantics or comparability. Preserve historical
   evidence and record new findings in [the log](LOG/PROGRESS.md).

Use your own game copy for local testing. Keep original binaries, extracted
assets, generated guest code, screenshots, raw session logs, personal paths,
saves and credentials out of issues and commits. Use small sanitized summaries.

Original project contributions are accepted under MIT. Changes to third-party
or derived SDK code must preserve the applicable upstream notices and licenses.
