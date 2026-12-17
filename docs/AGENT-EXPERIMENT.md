# Can a model improve a fast game of street football?

The first question is whether a model helps the same local controller create
better chances and lose the ball less often. A second question is how much
decision latency the team can tolerate. We can answer both with fixed models
and an offline opponent before considering training.

## What makes a good possession?

Imagine receiving the ball near the wall with a defender closing. A player
can aim while the ball travels, lay it off immediately, carry into the open
lane or shield it. An extra second spent waiting for a tool response can
remove all four options. A deliberate pause to draw the defender can be good
play. Count how often a delay costs possession alongside the delay itself.

## Who decides what?

| Component | Responsibility |
|---|---|
| Game adapter | Read one coherent, timestamped snapshot and apply bounded controller states. Keep the same button and stick limits for every policy. |
| Local controller | Check the latest positions on each update, steer, time the button, cancel stale requests and react to turnovers. Keep acting while a model reply is pending. |
| Model | Choose an intent, a target and a fallback from a small legal set. Decide again when the situation changes. |
| Evaluator | Reconstruct what happened from state transitions and input timestamps. Keep model requests, accepted requests, game reads and outcomes separate. |

The adapter and a measured kickoff pass exist today. The model interface
below is a proposed experiment. Scripts that chase the ball are useful
baselines. Report their results separately from calls to a model.

### Example exchange

Send the score, time, attacking direction, current player, ball and all
player positions once per decision. Include a short movement history, who
appears closest to the ball and time since the observation. Give both sides
the same information. Position data includes off-camera players.

```json
{"episode":7,"seq":410,"actor":4,"situation":"receiving","pressure":"close",
 "options":["pass:3","carry:inside","shield"],"expires_in_ms":400}
```

```json
{"episode":7,"seq":410,"choose":"pass:3","if_closed":"shield"}
```

This abbreviated exchange illustrates a decision. The 400 ms budget is
an example to test. Computing pressure, lanes and target options adds
football knowledge. Give the rule-based baseline the same features. A
model gets one outstanding request. A newer situation supersedes it.
Reject a late answer, a different actor, a turnover or a blocked phase.
Apply a shot or pass at most once. If the intended receiver is marked,
choose the fallback only while the same player can still act. On stale
telemetry, menus or disconnection release input.

Batch conditional decisions such as “carry until challenged, then pass if
the lane is still open.” Never queue a blind sequence of button presses.
The next response should include the observed outcome and the new state.
If answers usually arrive after the opportunity closes, move the model up
to longer decisions such as which wing to attack or how aggressively to
press. Try low reasoning effort and short structured replies as measured
variants. A prompt cannot guarantee a deadline.

## A keyboard demonstration

Use a fresh offline profile and current bindings. Record only after the
player opts in. The intended recorder would sample the mapped controller
state delivered to the game and timestamp it against pitch publications.
Exclude raw keys, desktop activity, audio, menus and personal saves. The
existing agent-only sessions suppress physical input, so they cannot serve
as the human recorder.

Play naturally. A short possession with an immediate return pass, one
dribble past a defender, one turnover and a shot are particularly useful.
Review which actions started before reception, how long the stick stayed
engaged, and what changed when the defender closed. Ask the player about
ambiguous choices afterwards. Use these examples to design the controls
and latency tests. Reserve other matches for evaluation.

## Test order

1. **Check the controls.** Verify both sides independently, movement axes,
   cancellation, passes, shots, keeper transitions and the halftime change.
   Treat a controller packet as a driver read only. Use the
   [pass test](AGENT-PLAY.md#verify-a-kickoff-pass) as one reference.
2. **Establish pace.** Compare a local policy with itself at added delays
   of 0, 100, 250, 500 and 1,000 ms. Check the fraction of active play with
   fresh decisions, delayed or dropped actions, time to first purposeful
   input and long stationary spells near the ball. Include pre-aimed inputs.
   Report time in motion separately from useful outcomes.
3. **Measure the model's contribution.** Hold the local controller fixed.
   Alternate between its rules alone and rules plus model choices against
   the same CPU difficulty, venue, teams, half duration and cache policy.
   Swap sides and alternate run order. Record all attempts and exceptions.
   Compare matched runs, including a version delaying the rules by the
   observed model latency. This separates decision quality from delay.
4. **Compare two agents.** Use the same starting snapshot, action budget,
   fallback and observation privileges for both. Rotate sides and kickoff.
   Attribute a decision to a model only when its answer was applied. The
   game still controls unselected teammates.

Start with possessions, passes completed per attempt, turnovers under
pressure and shots on target per minute of possession. Report goals and
wins across repeated matches with sample counts and uncertainty. Calibrate
possession and shot labels against reviewed examples before scoring them.
The ranked ball candidate alone cannot establish control. Track host
frame gaps, inserted audio silence, CPU, memory, model cost, p50/p95
latency and fallback share alongside results. Report a broken or slowed
session separately. Identical starts do not guarantee identical play.
