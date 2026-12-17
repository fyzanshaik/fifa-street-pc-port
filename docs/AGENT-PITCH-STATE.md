# Playing from coordinates

Research and design, 17 December 2026. The [live CLI](AGENT-PLAY.md) can
drive one pad and read the game's own frames. **World positions and tactical
commands below are proposals.** No validated ball, player, possession or
simulation-tick interface was found in the host or module configurations.
The scoreboard reader still needs a locally captured image.

## Where time goes

The [second match log](../LOG/evidence/20261217-agent-matches.json) has 95
actions with a press and release packet for each. We grouped the in-play
actions by the actual tool call in which they were submitted. We excluded
menus, the initial gap in each half, halftime and post-match actions.

| Gap after subtracting the next requested action's measured hold | Count | Median | Range |
|---|---:|---:|---:|
| Between groups, including a new decision | 15 | 7.849 s | 6.025–9.640 s |
| Within a group of consecutive CLI invocations | 49 | 155 ms | 116–287 ms |

These are differences of wall-clock completion timestamps less the next
`hold_elapsed_ms`. They include release handling, tool transport, observation,
intentional waits and other work. Neither row isolates inference or input latency.
The bridge stays connected but each CLI invocation starts Python. The current
500 ms capture also limits the freshness of visual feedback. An image-free
prompt would save context. A local controller can react while the model thinks.

## Designs worth borrowing

| System | What transfers |
|---|---|
| [Google Research Football](https://github.com/google-research/football/blob/master/gfootball/doc/observation.md) | Ball position, motion and owner, players and directions, selected player and held actions. Its separate team, ball and active-player planes are a useful debugging view. |
| [RoboCup Half Field Offense](https://github.com/LARG/HFO/blob/master/src/common.hpp) | Exposes several levels of control, including intercept, dribble to a target, mark and pass to a teammate. Report which level each policy receives. |
| [PySC2](https://github.com/google-deepmind/pysc2/blob/master/pysc2/env/sc2_env.py) | Distinguishes game updates from agent decisions. In real time the simulation can advance while the agent thinks. Count real updates and measure observation age. |
| [Voyager](https://voyager.minedojo.org/) | Reuses executable skills with feedback. For this port use a small audited vocabulary with explicit limits. Never run model-generated shell code in a match. |

## A small message for the model

Send the roster and coordinate convention once. Use stable team-local IDs for
all five players per side including the keeper. Rotate the pitch 180° when
needed so our goal stays on the left. The controller must transform pitch-space
aim back into the game's camera-relative input. Test the transform on each
venue and after side changes. Use 0–1000 along each axis, y increasing down.
Keep the pitch aspect ratio for distance and angle calculations. Report
velocity in the same units per second, height with a declared unit and use
null for unknowns. Distinguish a known loose ball from an unknown owner.

Synthetic illustration of one snapshot, abbreviated for readability.

```json
{
  "episode": 7, "seq": 1842, "age_ms": 28, "phase": "play",
  "half": 1, "clock_s": 48, "score": [0,0], "active": "A3",
  "ball": {"xy":[555,525], "v":[95,-15], "owner":"A3"},
  "us": [[55,500],[270,320],[360,770],[550,530],[760,230]],
  "them": [[950,500],[825,720],[650,560],[450,230],[390,650]],
  "held": ["sprint"], "events": ["recovered:A3"]
}
```

A0–A4 and B0–B4 index the two arrays. In production carry velocities in
parallel arrays. A model can receive just changes and high-value facts such as
pressure, open passing lanes and the last action outcome. Send a full snapshot
on sequence gaps, restart, team changes or explicit request. Keep raw state
available for audit. Generate a grid for humans from the same coordinates.

```text
           attack →
+-------------------------------+
|             B3         A4     |
|       A1                      |
| A0             A3* B2      B0 |
|           B4                  |
|          A2              B1   |
+-------------------------------+
* selected ball carrier
```

## One decision can authorize several conditional actions

A model might request the following synthetic play in one call.

```json
{
  "episode":7, "based_on":1842, "expires_ms":1500,
  "when":{"phase":"play","owner":"A3"},
  "plan":[{"pass_to":"A4","if_lane_open":true},
          {"on_receive":"A4","carry_toward":[880,350]}],
  "cancel_on":["opponent_touch","stoppage","stale_state","side_changed"]
}
```

1. Use a **persistent local loop** to consume the latest complete sample,
   recheck preconditions and update one pad. Start by targeting 20 Hz if
   fresh updates support it. A 50 ms target is an experiment. The current
   blocking `Pad.act` waits through a hold and neutral release. A continuous
   controller needs renewable, expiring states and explicit cancellation
   so it can steer without dropping the stick to neutral between updates.
2. Discard expired decisions using the sample's local monotonic timestamp.
   Reject the wrong episode, an unknown phase, a changed owner or a blocked
   lane before passing. A plan arriving seconds late will often be invalid.
   Let the model also set a longer-lived strategy, for example conservative
   short passes and press on loss. Local skills choose targets from fresh
   state under that strategy. Report which choices the local code made.
3. Send the pass once. Watch the ball depart and wait for the intended
   receiver. Switch to carrying only after confirmed control. Stop on a
   turnover, unexpected player switch, stale telemetry, timeout or menu.
   Pass targeting uses stick direction and power. The game chooses the
   recipient. A central arbiter owns the pad so conflicting requests cannot
   race. Release on disconnect. Return event deltas and request a new
   decision on exceptions. Never batch menu confirmations.
4. Keep an explicit primitive-pad track alongside assisted play. The game
   controls unselected teammates. Ten coordinates do not grant ten
   controllers. Score each track separately, including the local controller
   alone as a baseline.

## Getting real positions without pixels

1. **Locate the simulation update.** The [manifest](../Installer/recomp-template/fifastreet_manifest.toml)
   names three modules. The names alone cannot establish which owns on-pitch
   simulation. The [startup hook](../Installer/recomp-template/src/guest_start_events.cpp)
   shows guest access and byte order. The overrides specify function bounds.
   A local search for position/possession labels yielded no reliable field map.
   Trace the update that feeds the player marker, team roster and ball
   transforms on the [supported revision](../scripts/supported-macos-inputs.json).
   A renderer transform can be interpolated or camera-relative. Validate
   simulation ownership independently.
2. **Validate one field at a time.** In isolated practice, test idle, known
   stick directions, a player switch, pass, loose ball, keeper possession,
   shot, goal, pause, side swap and restart. Verify that a camera pan alone
   leaves stationary world coordinates fixed. Confirm team and active IDs
   across substitutions. Require correct units, bounds, timestamps, pointer
   lifetimes and invalidation at loading and reset. Compare with annotated
   frames during development. Never publish raw memory or guessed offsets.
3. **Export coherent snapshots.** On a verified post-update boundary copy a
   bounded record on the owning thread. Publish through a small ring with
   sequence and episode numbers. Drop obsolete snapshots and count drops.
   No OCR, JSON formatting, model calls, file waits or socket waits on that
   thread. A separate worker serves a local read-only latest-state endpoint.
   Disable capture entirely for the telemetry-only measurement.
4. **Measure before changing defaults.** Track state age and command-to-driver
   and command-to-visible-effect times at p50/p95, missing observations,
   turnovers during plans, intended receiver success and CPU/RSS overhead.
   Compare normal play, capture only, telemetry only and both. Internal
   coordinates can expose off-camera opponents. Label that privileged track
   separately from visible-only observations. Use the same controller and
   information budget for all models within a track.

The first milestone is observing the active player and ball through a
confirmed pass with capture disabled during the measured interval. Fixed-step
play is separate work requiring a safe simulation barrier. Pausing the
window, sleeping between commands or counting new PPM files cannot supply it.
