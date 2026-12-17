# Single-agent input (`agent-cpu`) — experimental report

Status: **A full [custom match and restart](AGENT-PLAY.md) and a partial
five-a-side match have been played through the virtual pad on Apple Silicon.** The short smoke test verifies a different, narrower property.
See the [observed route](#offline-five-a-side-route) for gameplay evidence.

## Repeating the check

Follow the [offline prerequisites and live procedure](../AGENTS.md#repeatable-agent-smoke-check).
The default invocation of `python3 scripts/run-macos-agent-check.py` checks the
app, linked game inputs, host mode and absence of another instance. With
`--live` it launches a temporary copy with fresh saves and cache and sends
one D-pad Down pulse. The 90-second limit includes shutdown. Local session
directories under `build/macos/logs/agent-check/` contain the result, logs and
latest image. Keep these private.

The receiver replies with `Peek`, which leaves the packet number unchanged.
Only a device-state read advances it on a changed sample. The test checks
the neutral, pressed and released packets on one connection and verifies
that the second slot is refused. This does not prove that a menu or player
reacted. The capture verifier requires increasing indices and at least two
distinct, nonblack RGB images. It recomputes the checksum and rejects
inconsistent image/metadata pairs. After release the runner samples the current
index and waits for a newer valid nonblack capture. Use a new directory for
every session. The blinking title prompt can differ even when both runs pass.

## What changed

A third opt-in mode, `agent-cpu`, exposes **exactly one** virtual Xbox 360 pad on
guest user 0 and drops every foreign device. This assignment policy gives guest
user 1 no input device. Team assignment and CPU-opponent setup remain separate
game configuration and have not been verified in-game.

| Mode | Virtual pads | Foreign devices |
|---|---|---|
| `ai-ai` (default) | user 0 **and** user 1 | dropped |
| `human-ai` | user 1 only | follow the SDK default (physical pads by ordinal; keyboard/synthetic devices on user 0) |
| `agent-cpu` | user 0 only | dropped |

- [control_protocol.h](../Installer/recomp-template/src/control_protocol.h)
  adds `Mode::kAgentCpu`; `ModeName` returns `"agent-cpu"`; `PlayerBridged`
  exposes only player 0 for it.
- `ModeFromName` adds a runtime-free parser. Unset,
  empty or unrecognised text still yields `ai-ai`, so normal play and the older
  modes are unchanged.
- [control_bridge.cpp](../Installer/recomp-template/src/control_bridge.cpp)
  makes the driver's `PlayerFor` respect `PlayerBridged`. A pad the mode does
  not expose is reported `X_ERROR_DEVICE_NOT_CONNECTED`, matching
  `EnumerateDevices`. The live probe exercises the rebuilt driver.
- `InstallControlBridge` uses `ModeFromName` instead of its old local parser.
- No wire-format change: the protocol version stays 1 and the 24-byte request /
  16-byte response layout is untouched.

The server already refuses a non-bridged slot before touching any state
([control_bridge_server.cpp](../Installer/recomp-template/src/control_bridge_server.cpp)),
so an `agent-cpu` command for player 1 returns
`player_not_bridged` and leaves both pads as they were.

## Using it

Use a [Mac build](BUILDING-MACOS.md#virtual-gamepad-bridge-macos) with the
updated host. An older installed app may lack this mode. Check it with
`python3 scripts/run-macos-agent-check.py --app "$HOME/Applications/FIFA Street.app"`.

Input isolation applies to menus as well as gameplay. In an `agent-cpu` launch,
normal keyboard/physical-controller navigation is excluded; manual setup means
owner-driven commands through virtual pad 0. There is no implemented in-session
handover from human controls to agent controls.

```sh
RESTREET_CONTROL_SOCKET=/tmp/restreet-control/ctl.sock RESTREET_CONTROL_MODE=agent-cpu \
  "build/macos/out/FIFA Street.app/Contents/MacOS/fifastreet" \
  --game_data_root="/path/to/GameData"
```

The socket is created mode 0600; a newly created parent directory is set to 0700,
while existing directories keep their permissions. With the socket variable
unset, the bridge is absent and the default input factory is unchanged.

`scripts/probe-virtual-input.sh` is the older two-player probe. Use
`scripts/run-macos-agent-check.py` for a bounded single-pad test.

## Tool-input mapping

Input is controller state, not OS keyboard events. The existing CLI
(`scripts/gamepad-macos.py`) already covers the raw contract; it was **not**
modified. One connection-scoped request sets the whole pad:

| Field | CLI flag | Range |
|---|---|---|
| Buttons | `--buttons A,X` / `--button Start` | XInput bitmask |
| Left / right trigger | `--lt`, `--rt` | 0.0–1.0 → 0–255 |
| Left / right stick | `--lx --ly --rx --ry` | -1.0–1.0 → -32767–32767 |
| Hold | `--hold` seconds (`0` = until Ctrl-C) | clamped to 10 min |

```sh
# One bounded action: A + X, left stick hard right, left trigger half, 0.5 s.
scripts/gamepad-macos.py --socket /tmp/restreet-control/ctl.sock \
  state --player 0 --buttons A,X --lx 1.0 --lt 0.5 --hold 0.5

# Release through a fresh connection when the server is available.
scripts/gamepad-macos.py --socket /tmp/restreet-control/ctl.sock release --player 0 --all
```

CLI commands: `state` replaces the pad, `press` ORs buttons in, and `release`
clears buttons (`--all` clears everything). The protocol also supports `ping`;
the CLI does not expose it as a subcommand.

### Client lifetime limits (important for an agent loop)

- The server services **one client at a time**:
  `ReceiverLoop` handles a client until it disconnects before accepting the next.
  A second concurrent client can queue at the socket but is not serviced until
  the first closes; it can exceed the CLI's 3 s timeout. A separate `release`
  CLI cannot preempt another CLI's held action. Stop that holding client to
  trigger disconnect release, or send release through the same owning
  connection. One persistent broker should own the socket and issue every command.
- State is **connection-scoped**: a command lives while its connection is open
  and, with `--hold`, no longer than the hold. Disconnect clears everything the
  connection set, so a crashed tool cannot leave a button stuck.
- A response acknowledges **adapter state**, not that gameplay consumed the
  action. Do not treat `ok` as proof that the guest acted on it.
- Non-bridged slots are refused without side effects; they are the correct
  failure signal for a two-slot design later.

The future environment contract (proposed, not implemented here) is a bounded
`observe()` / `act(action, observation_id)` pair over the same raw layer, with
the runner owning one socket, rejecting stale actions by `observation_id`,
applying one outstanding request with a deadline, and releasing on timeout or
disconnect. See [AGENT-ENVIRONMENT-DESIGN.md](AGENT-ENVIRONMENT-DESIGN.md) §5.

## Test evidence (offline, no game)

All run from the repository root on the owner's Mac:

```sh
bash scripts/test-macos-virtual-input.sh
python3 scripts/test-macos-gamepad-cli.py
/usr/bin/clang++ -std=gnu++23 -Wall -Wextra -fsyntax-only \
  -isystem ReXGlue/include -isystem ReXGlue/thirdparty/fmt/include \
  -isystem ReXGlue/thirdparty/spdlog/include -isystem ReXGlue/thirdparty/simde \
  Installer/recomp-template/src/control_bridge.cpp
git diff --check
```

Results:

- `test-macos-virtual-input.sh`: `All virtual-gamepad bridge behavioral tests
  passed` and `OK virtual-gamepad bridge behavioral tests passed`, then
  `OK gamepad CLI wire-format fixture passed`. New checks cover mode parsing/
  default preservation, single-pad selection policy for `agent-cpu`, foreign-input
  exclusion in assignment, a full buttons/triggers/sticks sample on slot 0,
  rejection of slot 1 without perturbing slot 0, explicit release, and release
  on disconnect. The `ai-ai` and `human-ai` cases from the existing test still
  pass unchanged.
- `test-macos-gamepad-cli.py`: `OK gamepad CLI wire-format fixture passed`. A
  test-double server asserts the exact request frames the CLI emits for
  `state` (buttons, both triggers, four stick axes), `press` and `release --all`,
  and that each bounded connection closes.
- `control_bridge.cpp` syntax check: exit 0 (the SDK-facing file is not compiled
  by the fixture, so it is checked directly against the pinned headers).
- `git diff --check`: clean.

Prerequisites and honesty notes: the C++ fixture needs the pinned
`ReXGlue/include` checkout present (it was, locally); no SDK library, GPU,
generated guest code or game data is used. No game binary was launched, no input
was injected into the game, and no app was built or installed. These checks
prove codec/state/routing/CLI behavior, not guest behavior.

## Offline five-a-side route

On 17 December 2026 we ran a separate four-minute exploration at `6111d3b`
after preflight. The app was a disposable copy with its own HOME, user and
cache directories. Capture ran at 500 ms with `agent-cpu`, default timing and
native memory hooks off. We inspected guest frames locally and used
`python3 scripts/gamepad-macos.py --socket "$socket" state --buttons Start --hold 0.18`
and similar one-shot commands. Each connection closed after its hold.

Use the visible state to decide every action. **Never replay a queue of A
presses by elapsed time.** A brief loading screen can be blank. The last
guest image may persist while the next screen loads. Wait for a fresh image
and check the selection. Stop at unexpected prompts, sign-ins or agreements.

| Visible state | Action on slot 0 |
|---|---|
| Press Start | Start |
| Information about autosave in the disposable profile | A on Okay |
| Offline main menu | A on Hit the Streets |
| Select Match Type | A on 5-a-side |
| Select Sides | Check one active red pad on the left, none on the right, then A |
| Left league and club | A on MLS, then A on Chicago Fire after the club grid opens |
| Right league and club | A on MLS, D-pad Right from Chicago Fire to Chivas USA, then A after confirming |
| Tutorial Videos | A on Cancel |
| Match Setup | A on Kick-Off. Wait through match loading and the intro |
| First half, Chicago at center | Aim left and press A to pass back, then steer right with RT to sprint. B shoots in possession |
| During play | Start opens pause statistics. A on Resume Match returns to play |

During this run the tutorial image persisted after the first A and the next
A led to match loading. The intermediate Kick-Off highlight was visible behind
the dialog. A was also pressed during the stadium introduction. We have not
established which transitions require input on every launch.

### Observed outcomes

- At capture 269 Chicago's Oduro had the kickoff. A with left stick
  `(-0.95, 0.2)` for 280 ms preceded Pardo receiving the ball at 2:57.
  A two-second rightward sprint with `(0.9, -0.4)` and RT moved him across
  midfield. B with `(1, 0.3)` for 320 ms was followed by a change of play.
- Chivas took possession and attacked without a second virtual pad. At
  frame 347 the pause panel showed Chicago Fire 0–0 Chivas USA, adidas Z5,
  2:24 remaining, one Chicago pass and one shot on target. The aggregate
  statistics cannot attribute a shot to an individual input with certainty.
- Frame 361 showed play resumed at 2:22. The process exited 0 before the
  deadline, with last recorded frame 373. No game images are published.

This was the initial partial match. A later [custom match](AGENT-PLAY.md)
used a persistent connection and reached the final score and restart. See
[the engineering record](../LOG/PROGRESS.md) for results and limits.
