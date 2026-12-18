# Play an offline match from tools on macOS

An agent completed a Chicago Fire versus Chivas USA match on Apple Silicon
using shell commands, the game's renderer and one virtual pad. The game still
opens a window. No desktop screenshots, mouse clicks, keyboard injection,
Accessibility permission or external decision service are required. The game
runs in real time while you think. A different kickoff team or a delayed menu
can change what the next action should be.

## Before starting

Use the [verified Mac build](BUILDING-MACOS.md) with the owner's supported
game data. Run the [smoke prerequisites](../AGENTS.md#repeatable-agent-smoke-check).
Close normal play first. Obtain permission for unattended play. Announce the
limit, use offline modes and stop on unknown prompts, agreements or sign-ins.

With Python 3.9+, the pinned SDK and Xcode tools, run the offline suite from
the repository root. It covers synthetic fixtures, controller and supervisor
tests, the screen reader and the bundle preflight. It never starts the game.
Omit the path for the normal bundle.

```sh
bash scripts/test-restreet.sh "build/macos/out/FIFA Street.app"
```

## Launch and observe

```sh
python3 scripts/restreet.py start --seconds 600
```

Keep the command running. For a shell tool, use a short initial wait and keep
its process handle for the final exit status. In a terminal, use a second shell
for the commands below. Read the JSON line on stdout, check `ok` and copy
`session_id`. Preflight diagnostics go to stderr. The supervisor accepts
30–900 seconds and reserves the final eight seconds for shutdown. A lock
prevents concurrent supervised launches. Each run gets a separate app copy,
HOME, save and cache directories, and a private socket. By default only pad 0 is exposed. Both supervised modes disable keyboard
play for the entire session. Releasing the pads cannot change that routing.
For keyboard play, close the supervised session and use normal play.

```sh
id='replace-with-session_id'
python3 scripts/restreet.py status --session "$id"
python3 scripts/restreet.py observe --session "$id" --timeout 5
```

On success view the returned `image_path` and remember `frame`. The observer
checks the capture metadata, age, geometry, RGB checksum and nonblack output
before returning a PNG. A native helper compiles on demand with a Python
fallback. Each observation replaces the same PNG. Read it before asking for
another. A new frame index can show identical content.

## Take one action and recheck

When the title displays Press Start, issue one pulse. For `last`, use the
actual frame index you just read. Repeat the observation if a transition is
still in progress.

```sh
python3 scripts/restreet.py act --session "$id" --buttons Start --hold-ms 200
python3 scripts/restreet.py observe --session "$id" --after "$last" --timeout 4
```

The pad uses an expiring hold and an explicit neutral release. Check `ok`,
`press_packet`, `release_packet` and `driver_read`. A neutral acknowledgement
can succeed with no new packet. A timeout can occur after a press took effect.
Inspect the screen before retrying. Never queue menu confirmations on a timer.

| Control | Example arguments for one `act` |
|---|---|
| Move menu selection | `--buttons DPadRight --hold-ms 180` |
| Pass back when attacking right | `--buttons A --lx -0.95 --ly 0.2 --hold-ms 280` |
| Sprint diagonally right | `--lx 1 --ly -0.35 --rt 1 --hold-ms 1500` |
| Shoot toward the left goal | `--buttons B --lx -1 --hold-ms 300` |
| Switch defender | `--buttons LB --hold-ms 150` |
| Pause during play | `--buttons Start --hold-ms 200` |

Holds range from 40 to 3,000 ms. Sticks use −1 to 1, triggers use 0 to 1.
Use commas for simultaneous buttons. Guide and the host exit chord Start+B
are rejected. Every request supplies a complete state. Omitted axes are zero.

## Two-minute halves

1. On a fresh profile acknowledge only the disposable autosave notice. Wait
   for Hit the Streets on the offline main menu. Choose it with A.
2. On Select Match Type, move up from 5-a-side to Custom Match and select it.
   Select slot 1. Check Timed Match, Half Length 2, Extra Time No, five
   players, goalkeeper on and normal ball. Advance with A. Choose **No** on
   Save Custom Match and verify the highlight before pressing A.
3. On Select Sides check one red pad on the left and none on the right.
   Advance. Select MLS, Chicago Fire, then MLS on the right and move one club
   right to Chivas USA. Confirm each selection separately.
4. Dismiss Tutorial Videos with A on Cancel. Check the teams, venue, difficulty
   and Kick-Off selection. Start the match. Wait through loading. A can skip
   the stadium presentation. The [default five-a-side route](SINGLE-AGENT-INPUT.md#offline-five-a-side-route)
   also works for a longer match.
5. Confirm possession from the marker, kit and ball. Either team can kick off.
   Use Start to inspect match statistics. Resume with A on Resume Match.
   At halftime wait for the same menu. Check the new attack direction.
6. After full time wait for highlights and the final statistics panel. Record
   the score, clock, team names and shots. For a reset select Restart Match,
   then confirm only the explicit restart in this disposable session. Verify
   0–0, first half and 2:00 again. A brand new session gives a fresh profile.

## Read pitch coordinates

Use an [experimental bundle](BUILDING-MACOS.md#experimental-pitch-telemetry).
Run the offline suite above with that bundle's path. After announcing the
time limit, start a single disposable session.

```sh
python3 scripts/restreet.py start --seconds 600 --telemetry \
  --app "build/macos/pitch/out/FIFA Street.app"
```

Navigate visually as above. During the match, use the new session ID and
replace `last_seq` with the last successful sequence number.

```sh
python3 scripts/restreet.py pitch --session "$id"
python3 scripts/restreet.py pitch --session "$id" --after "$last_seq"
```

The response includes `seq`, `age_ms`, `rejected`, `ball`, `candidate_slot`,
`players` and per-team `active`, `score`, `attempted` and `completed` arrays.
Each player row is `[slot,team,x,y,z]`. Slot numbers are game identifiers.
Positions in feet round to two decimals unless you pass
`--full-precision`. A missing sample at startup, a stale sample or an
unchanged sequence with `--after` returns a failure immediately. Never
reuse the last known position on failure. The data can include off-camera
players. See [scope and limits](AGENT-PITCH-STATE.md) before comparing agents.

## Two virtual controllers

In a separate authorized session with the telemetry build, run the offline
checks and start with both virtual slots enabled.

```sh
python3 scripts/restreet.py start --seconds 600 --app "$app" --dual --telemetry
```

One supervisor owns both slots through one connection. Do not start another
bridge client. Confirm `dual: true` in status. Navigate with pad 0 to
five-a-side. When the Select Sides screen shows red on the left and blue
in the middle, send one right pulse from player 1.

```sh
python3 scripts/restreet.py act --session "$id" --player 1 --buttons DPadRight --hold-ms 180
```

Observe a fresh frame. Verify red on the left and blue on the right, then
advance with pad 0. At the two league selectors check both highlights.
If both are on the desired league, one paired command can select both.

```sh
python3 scripts/restreet.py pair --session "$id" \
  --first '{"buttons":"A","hold_ms":165}' --second '{"buttons":"A","hold_ms":165}'
```

Inspect the next screen before another command. Holds must be equal.
The two state changes go out sequentially before the shared hold. They
can land on different game polls. The supervisor logs one request with
separate packet evidence for each slot. Both release to neutral.

### Local play loop

This is a **rule-based baseline**. First confirm pad 0 on team 0, pad 1
on team 1, the attacking direction, and both selected players in active
play on Adidas Z5. At kickoff use the pad of the observed starting side.
When team 0 attacks right, the following example runs for up to five
seconds. Do not run other controllers concurrently.

```sh
python3 scripts/restreet-duel.py --session "$id" --confirmed-play --home-attack right --seconds 5
```

Each cycle reads one fresh pitch sample, evaluates both sides, and sends
one pair. It targets five decisions per second for 1–15 seconds. Players
chase the ball, steer toward goal when close and can request a shot.
Check the camera and use `--flip-z` only if positive Z maps down. Goal
locations and proximity are assumptions. The loop stops on missing,
stale, paused or ambiguous state. Check the reason and a fresh frame.
An accepted command alone cannot establish movement or a shot.

For faster play, run both policies locally against the same fresh sample.
The continuous loop targets 15 updates per second. It keeps the sticks
engaged between decisions and can request sprint, tackle, pass and shot.
Run only after confirming active gameplay and direction as above.

```sh
python3 scripts/restreet-duel.py --session "$id" --confirmed-play --home-attack right --continuous --seconds 15
```

The loop replaces both pad states every update with a 350 ms expiry.
It requests neutral on exit. Require `release_all.ok`, check the stop
reason, and reassess the screen before restarting. A failed release
requires stopping input and checking the supervisor. In streaming mode
the packet values acknowledge bridge updates. The driver-read counters
remain zero because the client does not wait for each press and release.
Use the slower paired mode for that test.

For keeper attribution, identify the two players at their own goals in the
kickoff pitch sample and check the teams against the game view. Add
`--keeper-slots HOME AWAY` to the continuous command with the observed
player slot numbers, in team order. Chicago and Chivas used `--keeper-slots 0 5`
in the December 18 match. Recheck at halftime and after substitutions.
This option only affects reporting. Omit it if either role is unclear.

The built-in continuous policy aims for an open teammate when the selected
player appears to hold the ball near their own goal. Read the `keeper`
summary after release. `acknowledged_pulses` counts accepted A requests,
including retries. Each entry in `passes` requires ball travel, selection
and proximity of a new teammate candidate, and exactly one added attempt
and completion. Retries cannot count the same completion twice. This is
telemetry evidence only. The ring has no keeper role field. Outfield
players can meet the same geometry, so `passes` requires a matching
operator-supplied slot for that team. Other qualifying trajectories go
to `unconfirmed_passes`, including all when slots are omitted. These
observations cannot establish which pulse caused the pass.

Only publications through the last accepted observation are available
to this check. A phase change, pause, missing sequence, rejection or gap
over 150 ms interrupts the evidence window. An empty list means no pass
was verified. A ball still in flight at release may arrive later.

For your own local policy use the supervisor's `stream_pair` request
with `first`, `second` and `ttl_ms` (100–1500), then `release_all` in a
finally block. The shell equivalents are `restreet.py stream-pair` and
`restreet.py release`. The shared expiry controls both pads. Keep all
movement decisions local and discard stale observations. Never stream
through a menu or queue inputs while waiting on a model.

After stopping the game, inspect the last 1,024 samples at most.

```sh
python3 scripts/restreet-tempo.py --team 0 --ring "build/macos/logs/agent-play/$id/pitch.bin"
```

This counts stationary intervals when both ball and selected player move
at most one foot per second on the ground plane, the player is within
four feet of the ball and the candidate agrees. It cannot identify intent
or prove possession. The ring can wrap. The compact performance stream
omits positions. To keep longer trajectories, add `--positions` to the
[diagnostic sampler](MATCH-STUTTER.md#reproduce-with-an-isolated-diagnostic-session)
when starting it. Use a fresh private output directory. It drains the same
ring once and saves the full records in `pitch-positions.jsonl` with mode
0600. An existing positions file prevents recording. Keep this file local.

```sh
python3 scripts/restreet-tempo.py --team 0 --samples "$dir/pitch-positions.jsonl"
```

See the
[experiment plan](AGENT-EXPERIMENT.md) for comparisons.

## Verify a kickoff pass

Use a single-pad telemetry session. Follow the [five-a-side route](SINGLE-AGENT-INPUT.md#offline-five-a-side-route).
On Adidas Z5, confirm Chicago in red on the left against Chivas USA, with
the red player waiting over the ball at centre. The CPU can take the first
kickoff. In that case wait for a Chicago restart and check the screen again.
For this first-half setup only, issue one request.

```sh
python3 scripts/restreet-pass.py --session "$id" --confirmed-kickoff \
  --team 0 --lx -0.95 --ly 0.2 --hold-ms 220
```

Do not send another action while it runs. The probe suspends image capture,
checks two fresh stable kickoff samples, sends one A pulse and examines the
continuous history. Require top-level `ok`, driver reads for press and release,
a new nearby selected teammate after ball travel, both pass counters up one
and a successful resume. A predicted receiver alone proves no contact.
Observe a new image after the result. If the probe fails, inspect the reason
and the current screen before deciding whether another attempt is appropriate.

For timing analysis add `--perf-diag` to `start`. It enables runtime diagnostics,
guest frame CSV and host timing logs inside the private session. See
[match diagnostics](MATCH-STUTTER.md) for the sampler and measurement limits.

## Pause image capture

The rebuilt host can suspend guest readback, encoding and frame writes in a
supervised session. The match and controller keep running. Confirm the live
screen before pausing. Use a single operator and never navigate menus blind.

```sh
python3 scripts/restreet.py capture --session "$id" pause
python3 scripts/restreet.py capture --session "$id" resume
```

Pause waits for the worker to acknowledge a safe point between frames.
`after_frame` is the last published index there. An older host times out
without confirming suspension. While paused, `observe` refuses to serve the
old image. Resume checks that the frame index held still, waits for the worker
to drop its acknowledgement and requires a newer index. Run `observe` to
validate that frame before acting on it. If resume fails, check status and
stop the session when capture state is uncertain.

## Optional local tools

After a successful observation, the Swift fixture above leaves a Vision
reader available. Its text boxes use lower-left normalized coordinates.
OCR can miss digits, split labels and confuse a menu option with the current
screen. A phase hint never authorizes input. Check the image itself.

```sh
dir="build/macos/logs/agent-play/$id"
build/macos/restreet-screen/restreet-screen "$dir/frames/observation.png"
```

For a tentative score and clock on the English 16:9 gameplay HUD, pipe the
reader's JSON into the scoreboard parser. It requires two team abbreviations,
both scores and a valid clock on the same row. Exit 1 means unknown. The
half can be null even when the scoreboard is readable. Treat missing digits
as unknown. Never silently reuse the previous score.

```sh
build/macos/restreet-screen/restreet-screen "$dir/frames/observation.png" | \
  python3 scripts/restreet_env/scoreboard.py
```

For the telemetry interface and timing evidence see
[Playing from coordinates](AGENT-PITCH-STATE.md).

Use the **child_pid** from live status with the [metrics sampler](AGENT-PERFORMANCE.md).
For controlled comparisons use the same [opt-in bundle](BUILDING-MACOS.md#experimental-memory-routines)
for both runs. Supply `--app "$candidate" --preset normal` or
`--app "$candidate" --preset native` to start. The native marker checks that
support was built. It cannot prove which memory calls took the fast path.

## Stop and verify

```sh
python3 scripts/restreet.py stop --session "$id"
# Wait for the original start command to finish.
python3 scripts/restreet.py status --session "$id"
```

Check for exit code 0 and `forced_stop: false`. A stop acknowledgement alone
only confirms the request. The supervisor removes its temporary bundle and
socket. Keep the private session directory under ignored
`build/macos/logs/agent-play/` local. It contains actions, captures, logs,
temporary user data, session metadata and the final result. Publish only
sanitized summaries. Reaching the same kickoff UI establishes a usable reset.
Exact replay, deterministic stepping and model comparisons remain open.
