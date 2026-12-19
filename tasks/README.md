# Match tasks

Start with the [control showcase](ai-vs-ai-controls-showcase/). It runs locally
without model credentials. The remaining tasks use external inference.
[Run a trial](../docs/EVALUATION.md) from the repository root.

| Task | Home | Away | Play budget |
| --- | --- | --- | --- |
| [ai-vs-ai-controls-showcase](ai-vs-ai-controls-showcase/) | control_showcase | predictive | 150 s |
| [ai-vs-ai-decision2-vs-decision2](ai-vs-ai-decision2-vs-decision2/) | gemini-decision-2 | gemini-decision-2 | 180 s |
| [ai-vs-ai-decision2-vs-deepseek](ai-vs-ai-decision2-vs-deepseek/) | gemini-decision-2 | deepseek-chat | 180 s |
| [ai-vs-ai-decision2-vs-opencode-deepseek](ai-vs-ai-decision2-vs-opencode-deepseek/) | gemini-decision-2 | deepseek-v4.1-flash-fast | 180 s |
| [ai-vs-ai-decision2-vs-predictive](ai-vs-ai-decision2-vs-predictive/) | gemini-decision-2 | predictive | 180 s |
| [ai-vs-ai-deepseek-minimal-vs-predictive](ai-vs-ai-deepseek-minimal-vs-predictive/) | deepseek-v4.1-flash (minimal fallback) | predictive | 180 s |
| [ai-vs-ai-deepseek-vs-deepseek](ai-vs-ai-deepseek-vs-deepseek/) | deepseek-chat | deepseek-chat | 180 s |
| [ai-vs-ai-opencode-deepseek-vs-deepseek](ai-vs-ai-opencode-deepseek-vs-deepseek/) | deepseek-v4.1-flash-fast | deepseek-v4.1-flash-fast | 180 s |
| [ai-vs-ai-predictive-vs-decision2](ai-vs-ai-predictive-vs-decision2/) | predictive | gemini-decision-2 | 180 s |
| [ai-vs-cpu-decision2](ai-vs-cpu-decision2/) | gemini-decision-2 | cpu | 180 s |
| [human-vs-decision2](human-vs-decision2/) | human | gemini-decision-2 | 540 s |
| [human-vs-deepseek](human-vs-deepseek/) | human | deepseek-v4.1-flash-fast | 540 s |

## Add a task

Copy a similar folder and choose a unique slug. Set the same slug in
`task.toml` under the `fifa-street-eval/` namespace and in
`environment/match.json` as `task_id`. Describe the policy, evaluated side
and objective in `instruction.md`. Keep the agent timeout equal to the play
budget. Retain the executable `tests/test.sh` wrapper for the shared verifier.

The native runner reads `environment/match.json` for policies, limits and
verification thresholds. It accepts either the directory or a standalone JSON
file. Older `tasks/NAME.json` commands now use `tasks/NAME`. Validate all
directories with `python3 scripts/restreet-bench-suite.py --check-only tasks/*/`.
Keep human trials out of automated batches.
