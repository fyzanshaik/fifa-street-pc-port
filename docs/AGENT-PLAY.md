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

Run these from the repository root with Python 3.9+ and Xcode tools. They
exercise synthetic fixtures and test doubles without launching the game.

```sh
python3 scripts/test-restreet-pad.py
python3 scripts/test-restreet-observation.py
python3 scripts/test-restreet-session.py
python3 scripts/test-restreet-metrics.py
python3 scripts/test-restreet-scoreboard.py
bash scripts/test-restreet-screen.sh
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
HOME, save and cache directories, and a private socket. Only pad 0 is exposed.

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

For the proposed image-free interface and timing evidence see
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
