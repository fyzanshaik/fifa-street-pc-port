#!/usr/bin/env python3
"""Semantic football control and tactical recognition for FIFA Street (Mac).

Python 3.9 standard library only. World and controller conventions match
``scripts/restreet-env/predictive_control.py`` and ``scripts/restreet-duel.py``:

- Adidas Z5 world axes in feet: X and Z span the pitch, Y is height.
- Side walls |Z| = 40 ft, end walls |X| ~ 63 ft, goals at X = +/-60, Z = 0.
- World +X points screen left and world +Z points screen up.
- Left stick: ``lx = -dx / norm``, ``ly = dz / norm`` (negate ``ly`` with
  ``flip_z``). Right-stick skill arcs are transformed from player-local
  ``(forward, right)`` using the tracked player heading.
- Attack side "left" means the team attacks +X; "right" means -X.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

try:
    from . import pad as _pad
except ImportError:  # pragma: no cover - direct script import fallback
    import sys
    from pathlib import Path

    _SCRIPTS = str(Path(__file__).resolve().parent.parent)
    if _SCRIPTS not in sys.path:
        sys.path.insert(0, _SCRIPTS)
    from restreet_env import pad as _pad


TICK_MS = 50
ACTION_HZ = 20
SIM_HZ = 60.0
ONLY_PHASE = 12

NEAR_BALL = 6.0
TACKLE_RADIUS = 3.0
GOAL_X = 60.0
GOAL_Z = 0.0
GOAL_HALF_WIDTH = 10.0
SHOT_RANGE = 30.0
WALL_X = 63.0
WALL_Z = 40.0
WALL_MARGIN = 4.5
PASS_SPEED_FT_S = 42.0
AIRBORNE_Y = 2.2
KEEPER_OWN_GOAL_DEPTH = 20.0
KEEPER_BALL_MIN_HEIGHT = 1.5
KEEPER_BALL_MAX_HEIGHT = 6.0
KEEPER_CLOSE_XZ = 3.0
CORNER_TARGET_Z = GOAL_HALF_WIDTH * 0.65
PASS_POWER_MIN = 0.4
SHOOT_POWER_MIN = 0.6
MAX_POWER = 1.0

MIN_DT_S = 0.015
MAX_DT_S = 0.20
JITTER_REL_TOL = 0.25
TAU_BALL_S = 0.055
TAU_PLAYER_S = 0.085
MAX_PLAYER_SPEED = 24.0
MAX_BALL_SPEED = 105.0
MAX_PLAYER_TELEPORT = 45.0
MAX_BALL_TELEPORT = 135.0
BOUNCE_DOT_THRESHOLD = -0.35
BOUNCE_WALL_DIST = 3.5
HEADING_MIN_SPEED = 0.6

MIN_LANE_CLEARANCE = 2.5
LANE_CLEARANCE_CAP = 10.0
LEAD_GAIN = 0.70
MAX_LEAD_FT = 6.0
MIN_FLIGHT_S = 0.08
MAX_FLIGHT_S = 1.2
PASS_LEAD_LANE_SAMPLES = (0.0, 0.5, 1.0)

ROLES = ("GK", "FIXO", "LW", "RW", "PIVOT")
ROLE_DESCRIPTIONS = {
    "GK": "goalkeeper, deepest player guarding own goal",
    "FIXO": "deepest outfielder, last defender / pivot outlet",
    "LW": "negative-Z wing",
    "RW": "positive-Z wing",
    "PIVOT": "highest attacker, furthest forward toward opponent goal",
}

SKILL_ARCS: Dict[str, Tuple[Tuple[float, float], ...]] = {
    "ball_roll_left": ((0.5, -0.87), (0.0, -1.0)),
    "ball_roll_right": ((0.5, 0.87), (0.0, 1.0)),
    "stepover": ((1.0, 0.0), (0.7, 0.7), (1.0, 0.0)),
    "roulette": ((0.0, 1.0), (1.0, 0.0), (0.0, -1.0), (-1.0, 0.0)),
    "elastico": ((0.3, 0.95), (0.95, 0.3), (0.3, -0.95)),
    "heel_flick": ((-0.9, 0.0), (-0.2, 0.0)),
}
SKILL_NAMES = tuple(SKILL_ARCS)

PASS_ACTIONS = (
    "short_pass",
    "through_pass",
    "lob_pass",
    "flair_pass",
    "give_and_go",
)
SHOOT_ACTIONS = ("shoot", "flair_shot")
PASS_IMPULSE_FT_S = 15.0
SHOOT_SPEED_FT_S = 30.0
LOB_MIN_HEIGHT_FT = 3.5
FLICK_MIN_HEIGHT_FT = 2.0
SWITCH_WINDOW_MS = 350.0
RUSH_WINDOW_MS = 600.0
RUSH_MIN_MOVE_FT = 4.0
VERIFY_MAX_TICKS = 40
VERIFY_MIN_TICKS = 15

_BUTTON_WIRE = {
    "": "",
    "a": "A",
    "b": "B",
    "x": "X",
    "y": "Y",
    "lb": "LB",
    "lshoulder": "LB",
    "rb": "RB",
    "rshoulder": "RB",
    "dpadup": "DPadUp",
    "dpaddown": "DPadDown",
    "dpadleft": "DPadLeft",
    "dpadright": "DPadRight",
    "leftthumb": "lthumb",
    "lthumb": "lthumb",
    "l3": "lthumb",
    "rightthumb": "rthumb",
    "rthumb": "rthumb",
    "r3": "rthumb",
    "start": "Start",
    "back": "Back",
    "guide": "Guide",
}

FULL_STREAM_FIELDS = ("lx", "ly", "rx", "ry", "lt", "rt", "buttons", "hold_ms")


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("{} must be a number".format(name))
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("{} must be finite".format(name))
    return number


def _axis(value: float) -> float:
    number = round(max(-1.0, min(1.0, float(value))), 4)
    return 0.0 if number == 0.0 else number


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _clamp_interior(x: float, z: float, margin: float = WALL_MARGIN) -> Tuple[float, float]:
    max_x = GOAL_X - margin
    max_z = WALL_Z - margin
    return _clamp(x, -max_x, max_x), _clamp(z, -max_z, max_z)


def _canonical_buttons(buttons: Any) -> str:
    if not isinstance(buttons, str):
        raise ValueError("buttons must be a comma-separated string")
    tokens: List[str] = []
    seen = set()
    for raw in buttons.split(","):
        token = raw.strip()
        if not token:
            continue
        key = token.lower()
        wire = _BUTTON_WIRE.get(key)
        if wire is None:
            raise ValueError("unknown button: {}".format(token))
        if wire in seen:
            continue
        seen.add(wire)
        tokens.append(wire)
    return ",".join(tokens)


def make_full_stream_action(
    buttons: str = "",
    hold_ms: int = TICK_MS,
    lx: float = 0.0,
    ly: float = 0.0,
    rx: float = 0.0,
    ry: float = 0.0,
    lt: float = 0.0,
    rt: float = 0.0,
    *,
    label: str = "test",
) -> Dict[str, Any]:
    """Build and validate a complete pad state for stream_pair-style use.

    Accepts all wire button aliases, including ``LeftThumb``/``RightThumb``
    (emitted as pad-compatible ``lthumb``/``rthumb``) and comma-separated
    combinations. Guide and Start+B are rejected by ``pad``.
    """
    action = {
        "lx": round(_finite(lx, "lx"), 4),
        "ly": round(_finite(ly, "ly"), 4),
        "rx": round(_finite(rx, "rx"), 4),
        "ry": round(_finite(ry, "ry"), 4),
        "lt": round(_finite(lt, "lt"), 4),
        "rt": round(_finite(rt, "rt"), 4),
        "buttons": _canonical_buttons(buttons),
        "hold_ms": hold_ms,
    }
    for key in ("lx", "ly", "rx", "ry", "lt", "rt"):
        if action[key] == 0.0:
            action[key] = 0.0
    _pad._validate_action_dict(action, label)
    return action


def _stick_to(px: float, pz: float, tx: float, tz: float, flip_z: bool) -> Tuple[float, float]:
    dx = tx - px
    dz = tz - pz
    norm = math.hypot(dx, dz)
    if norm <= 1e-9:
        return 0.0, 0.0
    lx = -dx / norm
    ly = -dz / norm if flip_z else dz / norm
    return _axis(lx), _axis(ly)


def attack_x_from(
    attack_dir: Any = "left",
    team: Optional[int] = None,
    home_attack: Optional[str] = None,
) -> float:
    """Resolve the tracked team's attack direction into a world X sign."""
    if home_attack is not None:
        if home_attack not in ("left", "right"):
            raise ValueError("home_attack must be 'left' or 'right'")
        if team not in (0, 1):
            raise ValueError("team must be 0 or 1")
        return 1.0 if (home_attack == "left") == (team == 0) else -1.0
    if isinstance(attack_dir, bool):
        raise ValueError("attack_dir must be 'left', 'right', '+x' or '-x'")
    if isinstance(attack_dir, (int, float)):
        value = float(attack_dir)
        if value == 1.0 or value == -1.0:
            return value
        raise ValueError("attack_dir must be 'left', 'right', '+x' or '-x'")
    if isinstance(attack_dir, str):
        key = attack_dir.strip().lower()
        if key in ("left", "+x", "positive_x", "pos_x"):
            return 1.0
        if key in ("right", "-x", "negative_x", "neg_x"):
            return -1.0
    raise ValueError("attack_dir must be 'left', 'right', '+x' or '-x'")


def transform_local_to_camera(
    forward: float,
    right: float,
    hx: float,
    hz: float,
    flip_z: bool = False,
) -> Tuple[float, float]:
    """Rotate a player-local (forward, right) vector into camera right-stick axes."""
    norm = math.hypot(hx, hz)
    if norm <= 1e-9:
        hx, hz, norm = 1.0, 0.0, 1.0
    hx /= norm
    hz /= norm
    dx = forward * hx - right * hz
    dz = forward * hz + right * hx
    mag = math.hypot(dx, dz)
    if mag > 1.0:
        dx /= mag
        dz /= mag
    rx = -dx
    ry = -dz if flip_z else dz
    return _axis(rx), _axis(ry)


@dataclass(frozen=True)
class PassLane:
    target_slot: int
    target_role: str
    aim_x: float
    aim_z: float
    distance: float
    clearance: float
    receiver_open: float
    forward_gain: float
    open: bool
    score: float


@dataclass(frozen=True)
class ShootingWindow:
    open_score: float
    open: bool
    in_range: bool
    best_corner: str
    target_x: float
    target_z: float
    distance: float
    lane_clearance: float
    keeper_distance: float
    keeper_slot: int
    top_target_z: float
    bottom_target_z: float

    @property
    def openness(self) -> float:
        return self.open_score


@dataclass
class PlayerTrack:
    slot: int
    team: int
    x: float
    y: float
    z: float
    vx: float
    vz: float
    speed: float
    hx: float
    hz: float
    role: str
    distance_to_ball: float
    marker_distance: float
    is_active: bool

    @property
    def heading(self) -> Tuple[float, float]:
        return (self.hx, self.hz)

    @property
    def position(self) -> Tuple[float, float, float]:
        return (self.x, self.y, self.z)


@dataclass
class TacticalSnapshot:
    team: int
    attack_x: float
    seq: Optional[int]
    tick: Optional[int]
    monotonic_ns: Optional[int]
    phase: Optional[int]
    paused: int
    is_play: bool
    score: Tuple[int, int]
    attempted: Tuple[int, int]
    completed: Tuple[int, int]
    active: Tuple[int, int]
    handler: int
    candidate_team: int
    candidate_slot: int
    ball: Tuple[float, float, float]
    ball_velocity: Tuple[float, float, float]
    ball_speed: float
    airborne: bool
    possession: str
    possession_team: int
    owner_slot: int
    carrier_slot: int
    players: List[PlayerTrack]
    teams: Dict[int, Dict[int, PlayerTrack]]
    teammates: Dict[int, PlayerTrack]
    opponents: Dict[int, PlayerTrack]
    passing_lanes: Dict[int, PassLane]
    shooting: ShootingWindow
    defensive_danger: float
    dt_s: float
    sample_count: int

    @property
    def danger(self) -> float:
        return self.defensive_danger

    @property
    def roles(self) -> Dict[int, Dict[int, str]]:
        return {
            team: {slot: player.role for slot, player in team_players.items()}
            for team, team_players in self.teams.items()
        }

    def role_of(self, team: int, slot: int) -> Optional[str]:
        player = self.teams.get(team, {}).get(slot)
        return player.role if player is not None else None

    def open_lanes(self) -> List[PassLane]:
        return [lane for lane in self.passing_lanes.values() if lane.open]


def _assign_roles(
    positions: Mapping[int, Tuple[float, float]],
    attack_x: float,
    previous: Mapping[int, str],
) -> Dict[int, str]:
    items = [
        (int(slot), float(x), float(z))
        for slot, (x, z) in positions.items()
    ]
    if not items:
        return {}

    def gk_key(item: Tuple[int, float, float]) -> Tuple[float, int]:
        slot, x, _z = item
        bonus = 5.0 if previous.get(slot) == "GK" else 0.0
        return (attack_x * x - bonus, slot)

    gk = min(items, key=gk_key)
    roles = {gk[0]: "GK"}
    outfield = [item for item in items if item[0] != gk[0]]
    if not outfield:
        return roles

    def depth_key(item: Tuple[int, float, float]) -> Tuple[float, int]:
        slot, x, _z = item
        bonus = -2.5 if previous.get(slot) == "FIXO" else (
            2.5 if previous.get(slot) == "PIVOT" else 0.0
        )
        return (attack_x * x + bonus, slot)

    fixo = min(outfield, key=depth_key)
    roles[fixo[0]] = "FIXO"
    remaining = [item for item in outfield if item[0] != fixo[0]]
    if not remaining:
        return roles

    def pivot_key(item: Tuple[int, float, float]) -> Tuple[float, int]:
        slot, x, _z = item
        bonus = 2.5 if previous.get(slot) == "PIVOT" else (
            -2.5 if previous.get(slot) == "FIXO" else 0.0
        )
        return (-(attack_x * x + bonus), slot)

    if len(remaining) >= 2:
        pivot = min(remaining, key=pivot_key)
        roles[pivot[0]] = "PIVOT"
        remaining = [item for item in remaining if item[0] != pivot[0]]

    if len(remaining) == 1:
        slot, _x, z = remaining[0]
        roles[slot] = "LW" if z <= 0.0 else "RW"
        return roles

    if remaining:
        def wing_key(item: Tuple[int, float, float]) -> Tuple[float, int]:
            slot, _x, z = item
            bonus = -1.5 if previous.get(slot) == "LW" else (
                1.5 if previous.get(slot) == "RW" else 0.0
            )
            return (z + bonus, slot)

        ranked = sorted(remaining, key=wing_key)
        left = ranked[0]
        right = ranked[-1]
        roles[left[0]] = "LW"
        if right[0] != left[0]:
            roles[right[0]] = "RW"
        for item in ranked[1:-1]:
            slot, _x, z = item
            roles.setdefault(slot, "LW" if z <= 0.0 else "RW")
    return roles


def _compute_pass_lanes(
    carrier: PlayerTrack,
    teammates: Mapping[int, PlayerTrack],
    opponents: Mapping[int, PlayerTrack],
    attack_x: float,
) -> Dict[int, PassLane]:
    lanes: Dict[int, PassLane] = {}
    cx, cz = carrier.x, carrier.z
    opp_list = tuple(opponents.values())
    for slot, target in teammates.items():
        if slot == carrier.slot:
            continue
        dx = target.x - cx
        dz = target.z - cz
        distance = math.hypot(dx, dz)
        flight = distance / PASS_SPEED_FT_S
        if flight < MIN_FLIGHT_S:
            flight = MIN_FLIGHT_S
        elif flight > MAX_FLIGHT_S:
            flight = MAX_FLIGHT_S
        lead = LEAD_GAIN * flight
        dlx = target.vx * lead
        dlz = target.vz * lead
        lead_mag = math.hypot(dlx, dlz)
        if lead_mag > MAX_LEAD_FT:
            scale = MAX_LEAD_FT / lead_mag
            dlx *= scale
            dlz *= scale
        aim_x = target.x + dlx
        aim_z = target.z + dlz
        max_x = GOAL_X - WALL_MARGIN
        max_z = WALL_Z - WALL_MARGIN
        if aim_x > max_x:
            aim_x = max_x
        elif aim_x < -max_x:
            aim_x = -max_x
        if aim_z > max_z:
            aim_z = max_z
        elif aim_z < -max_z:
            aim_z = -max_z
        sx = aim_x - cx
        sz = aim_z - cz
        clearance = 999.0
        for opponent in opp_list:
            for fraction in PASS_LEAD_LANE_SAMPLES:
                travel = flight * fraction
                gap = math.hypot(
                    opponent.x + opponent.vx * travel - (cx + sx * fraction),
                    opponent.z + opponent.vz * travel - (cz + sz * fraction),
                )
                if gap < clearance:
                    clearance = gap
        receiver_open = target.marker_distance
        forward_gain = attack_x * (aim_x - cx)
        occluded = clearance < MIN_LANE_CLEARANCE
        aimed_distance = math.hypot(sx, sz)
        distance_penalty = 0.0
        if aimed_distance < 5.0:
            distance_penalty = 0.35 * (5.0 - aimed_distance) / 5.0
        elif aimed_distance > 24.0:
            distance_penalty = 0.25 * (aimed_distance - 24.0) / 12.0
        clear_term = min(clearance, LANE_CLEARANCE_CAP) / LANE_CLEARANCE_CAP
        open_term = (receiver_open if receiver_open < 10.0 else 10.0) / 10.0
        forward_term = max(-0.5, min(1.5, forward_gain / 18.0))
        score = 1.8 * clear_term + 1.0 * open_term + 0.9 * forward_term - distance_penalty
        if occluded:
            score -= 3.0
        lanes[slot] = PassLane(
            target_slot=slot,
            target_role=target.role,
            aim_x=round(aim_x, 4),
            aim_z=round(aim_z, 4),
            distance=distance,
            clearance=clearance,
            receiver_open=receiver_open,
            forward_gain=forward_gain,
            open=not occluded,
            score=score,
        )
    return lanes


def _compute_shooting_window(
    shooter: Optional[PlayerTrack],
    opponents: Mapping[int, PlayerTrack],
    attack_x: float,
) -> ShootingWindow:
    goal_x = attack_x * GOAL_X
    goalkeeper: Optional[PlayerTrack] = None
    goalkeeper_distance = 999.0
    opp_list = tuple(opponents.values())
    for opponent in opp_list:
        goal_distance = math.hypot(opponent.x - goal_x, opponent.z - GOAL_Z)
        if goal_distance < goalkeeper_distance or (
            goal_distance == goalkeeper_distance
            and (goalkeeper is None or opponent.slot < goalkeeper.slot)
        ):
            goalkeeper = opponent
            goalkeeper_distance = goal_distance

    if shooter is None:
        distance = 999.0
        sx, sz = 0.0, 0.0
    else:
        distance = math.hypot(goal_x - shooter.x, GOAL_Z - shooter.z)
        sx, sz = shooter.x, shooter.z

    def evaluate_corner(target_z: float) -> Tuple[float, float, float, float, float]:
        tx = goal_x
        tz = target_z
        lane_clearance = 999.0
        abx = tx - sx
        abz = tz - sz
        ab2 = abx * abx + abz * abz
        for opponent in opp_list:
            if goalkeeper is not None and opponent.slot == goalkeeper.slot and (
                opponent.team == goalkeeper.team
            ):
                continue
            if ab2 <= 1e-12:
                gap = math.hypot(opponent.x - sx, opponent.z - sz)
            else:
                param = ((opponent.x - sx) * abx + (opponent.z - sz) * abz) / ab2
                param = _clamp(param, 0.0, 1.0)
                gap = math.hypot(
                    opponent.x - (sx + abx * param),
                    opponent.z - (sz + abz * param),
                )
            if gap < lane_clearance:
                lane_clearance = gap
        if goalkeeper is None:
            keeper_distance = 18.0
        else:
            keeper_distance = math.hypot(goalkeeper.x - tx, goalkeeper.z - tz)
        score = (
            0.6 * min(lane_clearance, LANE_CLEARANCE_CAP) / LANE_CLEARANCE_CAP
            + 0.4 * min(keeper_distance, 12.0) / 12.0
        )
        return score, lane_clearance, keeper_distance, tx, tz

    top_score, top_clear, top_keeper, top_tx, top_tz = evaluate_corner(
        CORNER_TARGET_Z
    )
    bottom_score, bottom_clear, bottom_keeper, bottom_tx, bottom_tz = evaluate_corner(
        -CORNER_TARGET_Z
    )
    if top_score >= bottom_score:
        best_corner = "top"
        best_score, lane_clearance, keeper_distance, tx, tz = (
            top_score, top_clear, top_keeper, top_tx, top_tz
        )
    else:
        best_corner = "bottom"
        best_score, lane_clearance, keeper_distance, tx, tz = (
            bottom_score, bottom_clear, bottom_keeper, bottom_tx, bottom_tz
        )
    in_range = shooter is not None and distance <= SHOT_RANGE
    return ShootingWindow(
        open_score=best_score,
        open=bool(in_range and lane_clearance >= MIN_LANE_CLEARANCE),
        in_range=in_range,
        best_corner=best_corner,
        target_x=tx,
        target_z=tz,
        distance=distance,
        lane_clearance=lane_clearance,
        keeper_distance=keeper_distance,
        keeper_slot=goalkeeper.slot if goalkeeper is not None else -1,
        top_target_z=top_tz,
        bottom_target_z=bottom_tz,
    )


def _compute_defensive_danger(
    opponents: Mapping[int, PlayerTrack],
    ball: Tuple[float, float, float],
    possession_team: int,
    team: int,
    attack_x: float,
) -> float:
    if not opponents:
        return 0.0
    own_goal_x = -attack_x * GOAL_X
    bx, _by, bz = ball
    nearest_opponent_goal = 999.0
    for opponent in opponents.values():
        gap = math.hypot(opponent.x - own_goal_x, opponent.z - GOAL_Z)
        if gap < nearest_opponent_goal:
            nearest_opponent_goal = gap
    goal_proximity = _clamp(1.0 - nearest_opponent_goal / 50.0, 0.0, 1.0)
    ball_proximity = _clamp(1.0 - math.hypot(bx - own_goal_x, bz - GOAL_Z) / 65.0, 0.0, 1.0)
    if possession_team == 1 - team:
        possession_factor = 1.0
    elif possession_team == -1:
        possession_factor = 0.75
    elif possession_team == team:
        possession_factor = 0.3
    else:
        possession_factor = 0.1
    danger = (
        0.65 * goal_proximity * possession_factor
        + 0.35 * ball_proximity * (0.4 + 0.6 * possession_factor)
    )
    if danger < 0.0:
        return 0.0
    if danger > 1.0:
        return 1.0
    return danger


class TacticalTracker:
    """Tracks all 10 players and derives per-tick tactical state and roles."""

    def __init__(
        self,
        team: int = 0,
        attack_dir: Any = "left",
        *,
        flip_z: bool = False,
        home_attack: Optional[str] = None,
    ) -> None:
        if team not in (0, 1) or isinstance(team, bool):
            raise ValueError("team must be 0 or 1")
        self.team = int(team)
        self.attack_x = attack_x_from(attack_dir, team=team, home_attack=home_attack)
        self.flip_z = bool(flip_z)
        self.stats: Dict[str, int] = {
            "updates": 0,
            "resets": 0,
            "jitter_clamps": 0,
            "ball_spikes": 0,
            "player_spikes": 0,
            "bounces": 0,
        }
        self._seq: Optional[int] = None
        self._mono_ns: Optional[int] = None
        self._tick: Optional[int] = None
        self._phase: Optional[int] = None
        self._score: Optional[Tuple[int, int]] = None
        self._ball_pos: Optional[Tuple[float, float, float]] = None
        self._player_pos: Dict[Tuple[int, int], Tuple[float, float]] = {}
        self._player_y: Dict[Tuple[int, int], float] = {}
        self._player_vel: Dict[Tuple[int, int], Tuple[float, float]] = {}
        self._player_heading: Dict[Tuple[int, int], Tuple[float, float]] = {}
        self._roles: Dict[Tuple[int, int], str] = {}
        self.ball_vel: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self.last_dt_s = 0.0
        self._sample_count = 0
        self.last_snapshot: Optional[TacticalSnapshot] = None

    def reset(self) -> None:
        self._seq = None
        self._mono_ns = None
        self._tick = None
        self._phase = None
        self._score = None
        self._ball_pos = None
        self._player_pos = {}
        self._player_y = {}
        self._player_vel = {}
        self._player_heading = {}
        self._roles = {}
        self.ball_vel = (0.0, 0.0, 0.0)
        self.last_dt_s = 0.0
        self.last_snapshot = None

    def _team_attack_x(self, team: int) -> float:
        return self.attack_x if team == self.team else -self.attack_x

    def _fallback_heading(self, team: int) -> Tuple[float, float]:
        return (self._team_attack_x(team), 0.0)

    def update(self, sample: Mapping[str, Any]) -> TacticalSnapshot:
        if not isinstance(sample, Mapping):
            raise ValueError("sample must be a mapping")
        raw_ball = sample.get("ball")
        if not isinstance(raw_ball, (list, tuple)) or len(raw_ball) != 3:
            raise ValueError("sample.ball must be three numbers")
        bx, by, bz = (float(raw_ball[0]), float(raw_ball[1]), float(raw_ball[2]))
        if not all(math.isfinite(v) for v in (bx, by, bz)):
            raise ValueError("sample.ball must be finite")

        phase = sample.get("phase")
        paused_raw = sample.get("paused", 0)
        paused = int(paused_raw) if isinstance(paused_raw, (int, bool)) else 0
        seq = sample.get("seq")
        mono_ns = sample.get("monotonic_ns")
        tick = sample.get("tick")
        raw_score = sample.get("score", (0, 0))
        try:
            score = (int(raw_score[0]), int(raw_score[1]))
        except (TypeError, ValueError, IndexError):
            score = (0, 0)

        if self._seq is not None and seq == self._seq and self.last_snapshot is not None:
            return self.last_snapshot

        raw_players: Dict[Tuple[int, int], Tuple[float, float, float]] = {}
        raw_rows = sample.get("players", ())
        if isinstance(raw_rows, (list, tuple)):
            for row in raw_rows:
                if not isinstance(row, (list, tuple)) or len(row) < 5:
                    continue
                try:
                    slot = int(row[0])
                    row_team = int(row[1])
                    x, y, z = float(row[2]), float(row[3]), float(row[4])
                except (TypeError, ValueError):
                    continue
                if row_team not in (0, 1) or not all(
                    math.isfinite(v) for v in (x, y, z)
                ):
                    continue
                raw_players[(row_team, slot)] = (x, y, z)

        active_raw = sample.get("active", (-1, -1))
        try:
            active = (int(active_raw[0]), int(active_raw[1]))
        except (TypeError, ValueError, IndexError):
            active = (-1, -1)

        is_play = phase == ONLY_PHASE and paused == 0
        need_reset = (
            self._seq is None
            or self._phase != phase
            or self._score != score
            or paused != 0
            or not is_play
            or seq is None
            or not isinstance(seq, int)
            or seq <= self._seq
            or seq - self._seq > 2
            or not isinstance(mono_ns, int)
            or self._mono_ns is None
            or mono_ns <= self._mono_ns
            or not isinstance(tick, int)
            or self._tick is None
            or tick <= self._tick
        )

        dt_eff = 0.0
        if not need_reset:
            dt_mono = (mono_ns - self._mono_ns) * 1e-9
            dt_tick = (tick - self._tick) / SIM_HZ
            if dt_mono <= 0.0 or dt_mono > MAX_DT_S:
                need_reset = True
            elif dt_tick > 0.0 and (
                dt_mono < MIN_DT_S
                or abs(dt_mono - dt_tick) / dt_tick > JITTER_REL_TOL
            ):
                dt_eff = dt_tick
                self.stats["jitter_clamps"] += 1
            else:
                dt_eff = dt_mono if dt_mono >= MIN_DT_S else MIN_DT_S

        if need_reset:
            if self._seq is not None and is_play:
                self.stats["resets"] += 1
            self._ball_pos = (bx, by, bz)
            self.ball_vel = (0.0, 0.0, 0.0)
            self._player_pos = {
                key: (pos[0], pos[2]) for key, pos in raw_players.items()
            }
            self._player_y = {key: pos[1] for key, pos in raw_players.items()}
            self._player_vel = {key: (0.0, 0.0) for key in raw_players}
            self._player_heading = {
                key: self._fallback_heading(key[0]) for key in raw_players
            }
            self.last_dt_s = 0.0
            self._seq = seq if isinstance(seq, int) else None
            self._mono_ns = mono_ns if isinstance(mono_ns, int) else None
            self._tick = tick if isinstance(tick, int) else None
            self._phase = phase
            self._score = score
            dt_eff = 0.0
        else:
            alpha_ball = (
                1.0
                if self.last_dt_s == 0.0
                else 1.0 - math.exp(-dt_eff / TAU_BALL_S)
            )
            pbx, pby, pbz = self._ball_pos  # type: ignore[misc]
            rvx = (bx - pbx) / dt_eff
            rvy = (by - pby) / dt_eff
            rvz = (bz - pbz) / dt_eff
            raw_ball_speed = math.sqrt(rvx * rvx + rvy * rvy + rvz * rvz)
            if raw_ball_speed > MAX_BALL_TELEPORT:
                self.stats["ball_spikes"] += 1
            else:
                if raw_ball_speed > MAX_BALL_SPEED:
                    scale = MAX_BALL_SPEED / raw_ball_speed
                    rvx *= scale
                    rvy *= scale
                    rvz *= scale
                    raw_ball_speed = MAX_BALL_SPEED
                obvx, obvy, obvz = self.ball_vel
                old_speed = math.hypot(obvx, obvz)
                near_wall = (
                    abs(bx) >= WALL_X - BOUNCE_WALL_DIST
                    or abs(bz) >= WALL_Z - BOUNCE_WALL_DIST
                )
                if near_wall and old_speed > 4.0 and raw_ball_speed > 4.0:
                    raw_h = math.hypot(rvx, rvz)
                    if raw_h > 0.0:
                        dot = (obvx * rvx + obvz * rvz) / (old_speed * raw_h)
                        if dot < BOUNCE_DOT_THRESHOLD:
                            alpha_ball = 1.0
                            self.stats["bounces"] += 1
                self.ball_vel = (
                    obvx + alpha_ball * (rvx - obvx),
                    obvy + alpha_ball * (rvy - obvy),
                    obvz + alpha_ball * (rvz - obvz),
                )
            self._ball_pos = (bx, by, bz)

            alpha_player = (
                1.0
                if self.last_dt_s == 0.0
                else 1.0 - math.exp(-dt_eff / TAU_PLAYER_S)
            )
            new_pos: Dict[Tuple[int, int], Tuple[float, float]] = {}
            new_y: Dict[Tuple[int, int], float] = {}
            new_vel: Dict[Tuple[int, int], Tuple[float, float]] = {}
            new_heading = dict(self._player_heading)
            for key, (fx, fy, fz) in raw_players.items():
                new_pos[key] = (fx, fz)
                new_y[key] = fy
                previous = self._player_pos.get(key)
                if previous is None:
                    new_vel[key] = (0.0, 0.0)
                    new_heading[key] = self._fallback_heading(key[0])
                    continue
                pvx = (fx - previous[0]) / dt_eff
                pvz = (fz - previous[1]) / dt_eff
                raw_speed = math.hypot(pvx, pvz)
                if raw_speed > MAX_PLAYER_TELEPORT:
                    self.stats["player_spikes"] += 1
                    velocity = self._player_vel.get(key, (0.0, 0.0))
                else:
                    if raw_speed > MAX_PLAYER_SPEED:
                        scale = MAX_PLAYER_SPEED / raw_speed
                        pvx *= scale
                        pvz *= scale
                    old_vx, old_vz = self._player_vel.get(key, (0.0, 0.0))
                    velocity = (
                        old_vx + alpha_player * (pvx - old_vx),
                        old_vz + alpha_player * (pvz - old_vz),
                    )
                new_vel[key] = velocity
                speed = math.hypot(velocity[0], velocity[1])
                if speed >= HEADING_MIN_SPEED:
                    new_heading[key] = (velocity[0] / speed, velocity[1] / speed)
                elif key not in new_heading:
                    new_heading[key] = self._fallback_heading(key[0])
            for key in list(new_heading):
                if key not in raw_players:
                    new_heading.pop(key, None)
            self._player_pos = new_pos
            self._player_y = new_y
            self._player_vel = new_vel
            self._player_heading = new_heading
            self._seq = seq
            self._mono_ns = mono_ns
            self._tick = tick
            self._phase = phase
            self._score = score
            self.last_dt_s = dt_eff

        self.stats["updates"] += 1
        self._sample_count += 1
        snapshot = self._build_snapshot(
            sample=sample,
            ball=(bx, by, bz),
            raw_players=raw_players,
            active=active,
            is_play=is_play,
            paused=paused,
            score=score,
            seq=seq if isinstance(seq, int) else None,
            tick=tick if isinstance(tick, int) else None,
            mono_ns=mono_ns if isinstance(mono_ns, int) else None,
            phase=phase,
            dt_eff=dt_eff,
        )
        self.last_snapshot = snapshot
        return snapshot

    def _build_snapshot(
        self,
        *,
        sample: Mapping[str, Any],
        ball: Tuple[float, float, float],
        raw_players: Mapping[Tuple[int, int], Tuple[float, float, float]],
        active: Tuple[int, int],
        is_play: bool,
        paused: int,
        score: Tuple[int, int],
        seq: Optional[int],
        tick: Optional[int],
        mono_ns: Optional[int],
        phase: Optional[int],
        dt_eff: float,
    ) -> TacticalSnapshot:
        teams_positions: Dict[int, Dict[int, Tuple[float, float, float]]] = {0: {}, 1: {}}
        for (team, slot), pos in raw_players.items():
            teams_positions[team][slot] = pos

        roles_by_key: Dict[Tuple[int, int], str] = {}
        for team in (0, 1):
            team_attack_x = self._team_attack_x(team)
            positions_2d = {
                slot: (pos[0], pos[2])
                for slot, pos in teams_positions[team].items()
            }
            previous = {
                slot: role
                for (prev_team, slot), role in self._roles.items()
                if prev_team == team and slot in positions_2d
            }
            assigned = _assign_roles(positions_2d, team_attack_x, previous)
            for slot, role in assigned.items():
                roles_by_key[(team, slot)] = role
        for (team, slot), role in roles_by_key.items():
            self._roles[(team, slot)] = role

        bx, by, bz = ball
        raw_tracks: List[PlayerTrack] = []
        for (team, slot), (x, y, z) in raw_players.items():
            vx, vz = self._player_vel.get((team, slot), (0.0, 0.0))
            hx, hz = self._player_heading.get(
                (team, slot), self._fallback_heading(team)
            )
            raw_tracks.append(
                PlayerTrack(
                    slot=slot,
                    team=team,
                    x=x,
                    y=y,
                    z=z,
                    vx=vx,
                    vz=vz,
                    speed=math.hypot(vx, vz),
                    hx=hx,
                    hz=hz,
                    role=roles_by_key.get((team, slot), "FIXO"),
                    distance_to_ball=math.sqrt(
                        (x - bx) * (x - bx) + (y - by) * (y - by) + (z - bz) * (z - bz)
                    ),
                    marker_distance=999.0,
                    is_active=(
                        active[team] >= 0 and active[team] == slot
                    ),
                )
            )
        teams: Dict[int, Dict[int, PlayerTrack]] = {0: {}, 1: {}}
        for track in raw_tracks:
            teams[track.team][track.slot] = track
        for team in (0, 1):
            opp_list = tuple(teams[1 - team].values())
            for track in teams[team].values():
                if not opp_list:
                    track.marker_distance = 999.0
                    continue
                tx, tz = track.x, track.z
                best = 999.0
                for opp in opp_list:
                    gap = math.hypot(tx - opp.x, tz - opp.z)
                    if gap < best:
                        best = gap
                track.marker_distance = best

        teammates = teams[self.team]
        opponents = teams[1 - self.team]
        active_tracked = active[self.team]
        active_slot_valid = active_tracked if active_tracked in teammates else -1

        possession, possession_team, owner_slot = self._possession(
            sample=sample,
            teams=teams,
            ball=ball,
        )

        carrier_slot = -1
        if teammates:
            nearest_slot = -1
            nearest_distance = float("inf")
            for slot, track in teammates.items():
                distance = track.distance_to_ball
                if distance < nearest_distance or (
                    distance == nearest_distance and slot < nearest_slot
                ):
                    nearest_distance = distance
                    nearest_slot = slot
            if nearest_distance <= NEAR_BALL:
                carrier_slot = nearest_slot
            elif active_slot_valid >= 0:
                carrier_slot = active_slot_valid
            else:
                carrier_slot = nearest_slot

        carrier = teammates.get(carrier_slot) if carrier_slot >= 0 else None
        passing_lanes = (
            _compute_pass_lanes(carrier, teammates, opponents, self.attack_x)
            if carrier is not None
            else {}
        )
        shooter = teammates.get(active_slot_valid) if active_slot_valid >= 0 else carrier
        shooting = _compute_shooting_window(shooter, opponents, self.attack_x)
        defensive_danger = _compute_defensive_danger(
            opponents=opponents,
            ball=ball,
            possession_team=possession_team,
            team=self.team,
            attack_x=self.attack_x,
        )
        bvx, bvy, bvz = self.ball_vel
        active_pair = (
            active[0] if active[0] in teams[0] else -1,
            active[1] if active[1] in teams[1] else -1,
        )
        attempted_raw = sample.get("attempted", (0, 0))
        completed_raw = sample.get("completed", (0, 0))
        try:
            attempted = (int(attempted_raw[0]), int(attempted_raw[1]))
        except (TypeError, ValueError, IndexError):
            attempted = (0, 0)
        try:
            completed = (int(completed_raw[0]), int(completed_raw[1]))
        except (TypeError, ValueError, IndexError):
            completed = (0, 0)
        try:
            handler = int(sample.get("handler", -1))
        except (TypeError, ValueError):
            handler = -1
        try:
            candidate_team = int(sample.get("candidate_team", -1))
            candidate_slot = int(sample.get("candidate_slot", -1))
        except (TypeError, ValueError):
            candidate_team, candidate_slot = -1, -1

        return TacticalSnapshot(
            team=self.team,
            attack_x=self.attack_x,
            seq=seq,
            tick=tick,
            monotonic_ns=mono_ns,
            phase=phase,
            paused=paused,
            is_play=is_play,
            score=score,
            attempted=attempted,
            completed=completed,
            active=active_pair,
            handler=handler,
            candidate_team=candidate_team,
            candidate_slot=candidate_slot,
            ball=ball,
            ball_velocity=(bvx, bvy, bvz),
            ball_speed=math.sqrt(bvx * bvx + bvy * bvy + bvz * bvz),
            airborne=bool(by > AIRBORNE_Y),
            possession=possession,
            possession_team=possession_team,
            owner_slot=owner_slot,
            carrier_slot=carrier_slot,
            players=raw_tracks,
            teams=teams,
            teammates=teammates,
            opponents=opponents,
            passing_lanes=passing_lanes,
            shooting=shooting,
            defensive_danger=defensive_danger,
            dt_s=dt_eff,
            sample_count=self._sample_count,
        )

    def _possession(
        self,
        *,
        sample: Mapping[str, Any],
        teams: Mapping[int, Mapping[int, PlayerTrack]],
        ball: Tuple[float, float, float],
    ) -> Tuple[str, int, int]:
        bx, by, bz = ball
        try:
            handler = int(sample.get("handler", -1))
            candidate_team = int(sample.get("candidate_team", -1))
            candidate_slot = int(sample.get("candidate_slot", -1))
        except (TypeError, ValueError):
            handler, candidate_team, candidate_slot = -1, -1, -1

        if handler >= 0 and candidate_team in (0, 1) and candidate_slot == handler:
            keeper = teams[candidate_team].get(handler)
            if keeper is not None:
                team_attack_x = self._team_attack_x(candidate_team)
                own_goal_x = -team_attack_x * GOAL_X
                if (
                    abs(keeper.x - own_goal_x) <= KEEPER_OWN_GOAL_DEPTH
                    and KEEPER_BALL_MIN_HEIGHT <= by <= KEEPER_BALL_MAX_HEIGHT
                    and math.hypot(keeper.x - bx, keeper.z - bz) <= KEEPER_CLOSE_XZ
                    and keeper.distance_to_ball <= NEAR_BALL
                ):
                    return "keeper_hold", candidate_team, handler

        nearest: Dict[int, Tuple[float, int]] = {}
        for team in (0, 1):
            best_distance = float("inf")
            best_slot = -1
            for slot, track in teams[team].items():
                distance = track.distance_to_ball
                if distance < best_distance or (
                    distance == best_distance and slot < best_slot
                ):
                    best_distance = distance
                    best_slot = slot
            nearest[team] = (best_distance, best_slot)

        if nearest[0][0] > NEAR_BALL and nearest[1][0] > NEAR_BALL:
            return "loose", -1, -1
        if nearest[0][0] <= NEAR_BALL and nearest[1][0] <= NEAR_BALL:
            if abs(nearest[0][0] - nearest[1][0]) < 0.5:
                return "loose", -1, -1
        if nearest[0][0] <= nearest[1][0]:
            owner_team, owner_slot = 0, nearest[0][1]
        else:
            owner_team, owner_slot = 1, nearest[1][1]
        possession = "ours" if owner_team == self.team else "theirs"
        return possession, owner_team, owner_slot


def _power_value(power: Any, low: float, name: str = "power") -> float:
    number = _finite(power, name)
    if number < low - 1e-9 or number > MAX_POWER + 1e-9:
        raise ValueError("{} must be within {}..{}".format(name, low, MAX_POWER))
    return _clamp(number, low, MAX_POWER)


def _positive_ticks(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("{} must be a positive integer".format(name))
    return value


class ActionCompiler:
    """Compiles semantic football intents into 20 Hz stream_pair state ticks."""

    def __init__(
        self,
        team: int = 0,
        attack_dir: Any = "left",
        *,
        flip_z: bool = False,
        home_attack: Optional[str] = None,
        tracker: Optional[TacticalTracker] = None,
    ) -> None:
        if tracker is not None:
            self.tracker = tracker
            self.team = tracker.team
            self.attack_x = tracker.attack_x
            self.flip_z = bool(tracker.flip_z)
        else:
            if team not in (0, 1) or isinstance(team, bool):
                raise ValueError("team must be 0 or 1")
            self.team = int(team)
            self.attack_x = attack_x_from(attack_dir, team=team, home_attack=home_attack)
            self.flip_z = bool(flip_z)
            self.tracker = TacticalTracker(
                team=self.team,
                attack_dir=self.attack_x,
                flip_z=self.flip_z,
            )
        self._snapshot: Optional[TacticalSnapshot] = None

    def observe(self, sample: Mapping[str, Any]) -> TacticalSnapshot:
        snapshot = self.tracker.update(sample)
        self._snapshot = snapshot
        return snapshot

    def set_snapshot(self, snapshot: Optional[TacticalSnapshot]) -> None:
        self._snapshot = snapshot

    def snapshot(self, snapshot: Optional[TacticalSnapshot] = None) -> Optional[TacticalSnapshot]:
        if snapshot is not None:
            return snapshot
        if self._snapshot is not None:
            return self._snapshot
        return self.tracker.last_snapshot

    def _tick(
        self,
        *,
        buttons: str = "",
        lx: float = 0.0,
        ly: float = 0.0,
        rx: float = 0.0,
        ry: float = 0.0,
        lt: float = 0.0,
        rt: float = 0.0,
        hold_ms: int = TICK_MS,
    ) -> Dict[str, Any]:
        return make_full_stream_action(
            buttons=buttons,
            hold_ms=hold_ms,
            lx=_axis(lx),
            ly=_axis(ly),
            rx=_axis(rx),
            ry=_axis(ry),
            lt=_axis(lt),
            rt=_axis(rt),
            label="test",
        )

    def _release(self) -> Dict[str, Any]:
        return self._tick()

    def _active_track(
        self, snapshot: Optional[TacticalSnapshot]
    ) -> Optional[PlayerTrack]:
        snap = self.snapshot(snapshot)
        if snap is None:
            return None
        team_map = snap.teammates
        active_slot = snap.active[self.team] if self.team < len(snap.active) else -1
        track = team_map.get(active_slot)
        if track is not None:
            return track
        if snap.carrier_slot in team_map:
            return team_map[snap.carrier_slot]
        if not team_map:
            return None
        return min(
            team_map.values(),
            key=lambda player: (player.distance_to_ball, player.slot),
        )

    def _target_track(
        self,
        snapshot: Optional[TacticalSnapshot],
        target_slot: Any,
    ) -> Optional[PlayerTrack]:
        if isinstance(target_slot, bool) or not isinstance(target_slot, int):
            raise ValueError("target_slot must be an integer")
        if target_slot < 0:
            raise ValueError("target_slot must be non-negative")
        snap = self.snapshot(snapshot)
        if snap is None:
            return None
        target = snap.teammates.get(target_slot)
        if target is None:
            raise ValueError("unknown teammate slot: {}".format(target_slot))
        return target

    def _aim_point(
        self,
        snapshot: Optional[TacticalSnapshot],
        tx: float,
        tz: float,
    ) -> Tuple[float, float]:
        track = self._active_track(snapshot)
        if track is None:
            return 0.0, 0.0
        return _stick_to(track.x, track.z, tx, tz, self.flip_z)

    def _goal_corner(
        self,
        corner: Any,
        snapshot: Optional[TacticalSnapshot],
    ) -> Tuple[str, float, float]:
        snap = self.snapshot(snapshot)
        if not isinstance(corner, str):
            raise ValueError("corner must be 'auto', 'top' or 'bottom'")
        key = corner.strip().lower()
        if key not in ("auto", "top", "bottom"):
            raise ValueError("corner must be 'auto', 'top' or 'bottom'")
        if key == "auto":
            key = snap.shooting.best_corner if snap is not None else "top"
        target_z = CORNER_TARGET_Z if key == "top" else -CORNER_TARGET_Z
        return key, self.attack_x * GOAL_X, target_z

    def _move_stick(self, direction: Any) -> Tuple[float, float]:
        if isinstance(direction, (tuple, list)) and len(direction) == 2:
            return _axis(_finite(direction[0], "direction lx")), _axis(
                _finite(direction[1], "direction ly")
            )
        if not isinstance(direction, str):
            raise ValueError("direction must be a string or (lx, ly) stick tuple")
        key = direction.strip().lower().replace("-", "_").replace(" ", "_")
        if key in ("forward", "up"):
            local_f, local_r = 1.0, 0.0
        elif key in ("back", "backward", "down"):
            local_f, local_r = -1.0, 0.0
        elif key == "left":
            local_f, local_r = 0.0, -1.0
        elif key == "right":
            local_f, local_r = 0.0, 1.0
        elif key in ("forward_left", "up_left"):
            local_f, local_r = 1.0, -1.0
        elif key in ("forward_right", "up_right"):
            local_f, local_r = 1.0, 1.0
        elif key in ("back_left", "down_left", "backward_left"):
            local_f, local_r = -1.0, -1.0
        elif key in ("back_right", "down_right", "backward_right"):
            local_f, local_r = -1.0, 1.0
        else:
            raise ValueError("unknown move direction: {}".format(direction))
        dx = local_f * self.attack_x
        dz = local_r * self.attack_x
        lx, ly = _stick_to(0.0, 0.0, dx, dz, self.flip_z)
        return lx, ly

    def move(
        self,
        direction: Any = "forward",
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        ticks: int = 1,
        rt: float = 0.0,
        lt: float = 0.0,
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        ticks = _positive_ticks(ticks, "ticks")
        lx, ly = self._move_stick(direction)
        ticks_out = [
            self._tick(
                buttons="",
                lx=lx,
                ly=ly,
                lt=_axis(_finite(lt, "lt")),
                rt=_axis(_finite(rt, "rt")),
            )
            for _ in range(ticks)
        ]
        if release:
            ticks_out.append(self._release())
        return ticks_out

    def sprint(
        self,
        direction: Any = "forward",
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        ticks: int = 4,
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        return self.move(
            direction,
            snapshot,
            ticks=ticks,
            rt=1.0,
            release=release,
        )

    def street_control(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        ticks: int = 4,
        direction: Optional[Any] = None,
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        ticks = _positive_ticks(ticks, "ticks")
        if direction is not None:
            lx, ly = self._move_stick(direction)
        else:
            snap = self.snapshot(snapshot)
            if snap is not None:
                lx, ly = self._aim_point(snap, self.attack_x * GOAL_X, GOAL_Z)
            else:
                lx, ly = self._move_stick("forward")
        ticks_out = [
            self._tick(buttons="", lx=lx, ly=ly, lt=1.0, rt=0.0)
            for _ in range(ticks)
        ]
        if release:
            ticks_out.append(self._release())
        return ticks_out

    def stand_on_ball(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        pulse_ticks: int = 2,
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        pulse_ticks = _positive_ticks(pulse_ticks, "pulse_ticks")
        ticks = [self._tick(buttons="rthumb") for _ in range(pulse_ticks)]
        if release:
            ticks.append(self._release())
        return ticks

    def _pass_charge_ticks(self, power: float, low: float, high: float) -> int:
        span = max(high - low, 1e-9)
        fraction = (power - low) / span
        if low >= 0.6:
            return int(_clamp(round(2 + fraction * 3), 2, 5))
        return int(_clamp(round(1 + fraction * 2), 1, 3))

    def _compile_pass(
        self,
        action: str,
        target_slot: int,
        power: float,
        snapshot: Optional[TacticalSnapshot],
        *,
        buttons: str = "A",
        charge_ticks: Optional[int] = None,
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        p = _power_value(power, PASS_POWER_MIN)
        snap = self.snapshot(snapshot)
        target = self._target_track(snap, target_slot)
        lx, ly = 0.0, 0.0
        if snap is not None and target is not None:
            if action == "short_pass" and target_slot in snap.passing_lanes:
                lane = snap.passing_lanes[target_slot]
                aim_x, aim_z = lane.aim_x, lane.aim_z
            elif action == "through_pass":
                lead = 5.0 + 5.0 * p
                aim_x = target.x + self.attack_x * lead + target.vx * 0.35
                aim_z = target.z + target.vz * 0.35
                aim_x, aim_z = _clamp_interior(aim_x, aim_z, margin=3.0)
            elif action == "lob_pass":
                track = self._active_track(snap)
                origin_x = track.x if track is not None else target.x
                origin_z = track.z if track is not None else target.z
                flight = _clamp(
                    math.hypot(target.x - origin_x, target.z - origin_z)
                    / PASS_SPEED_FT_S,
                    MIN_FLIGHT_S,
                    0.8,
                )
                aim_x = target.x + target.vx * flight * (0.35 + 0.25 * p)
                aim_z = target.z + target.vz * flight * (0.35 + 0.25 * p)
                aim_x, aim_z = _clamp_interior(aim_x, aim_z, margin=3.0)
            else:
                if target_slot in snap.passing_lanes:
                    lane = snap.passing_lanes[target_slot]
                    aim_x, aim_z = lane.aim_x, lane.aim_z
                else:
                    aim_x = target.x + target.vx * (0.2 + 0.3 * p)
                    aim_z = target.z + target.vz * (0.2 + 0.3 * p)
                    aim_x, aim_z = _clamp_interior(aim_x, aim_z)
            lx, ly = self._aim_point(snap, aim_x, aim_z)
        if charge_ticks is None:
            if action in ("through_pass", "lob_pass"):
                fraction = (p - PASS_POWER_MIN) / (MAX_POWER - PASS_POWER_MIN)
                charge_ticks = int(_clamp(round(2 + fraction * 2), 2, 4))
            else:
                charge_ticks = self._pass_charge_ticks(p, PASS_POWER_MIN, MAX_POWER)
        charge_ticks = _positive_ticks(charge_ticks, "charge_ticks")
        ticks = [
            self._tick(buttons=buttons, lx=lx, ly=ly)
            for _ in range(charge_ticks)
        ]
        if release:
            ticks.append(self._release())
        return ticks

    def short_pass(
        self,
        target_slot: int,
        power: float = 0.5,
        snapshot: Optional[TacticalSnapshot] = None,
    ) -> List[Dict[str, Any]]:
        return self._compile_pass(
            "short_pass", target_slot, power, snapshot, buttons="A"
        )

    def through_pass(
        self,
        target_slot: int,
        power: float = 0.7,
        snapshot: Optional[TacticalSnapshot] = None,
    ) -> List[Dict[str, Any]]:
        return self._compile_pass(
            "through_pass", target_slot, power, snapshot, buttons="Y"
        )

    def lob_pass(
        self,
        target_slot: int,
        power: float = 0.7,
        snapshot: Optional[TacticalSnapshot] = None,
    ) -> List[Dict[str, Any]]:
        return self._compile_pass(
            "lob_pass", target_slot, power, snapshot, buttons="X"
        )

    def flair_pass(
        self,
        target_slot: int,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        power: float = 0.6,
    ) -> List[Dict[str, Any]]:
        return self._compile_pass(
            "flair_pass",
            target_slot,
            _power_value(power, PASS_POWER_MIN),
            snapshot,
            buttons="LB,A",
            charge_ticks=2,
        )

    def give_and_go(
        self,
        target_slot: int,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        power: float = 0.6,
        run_ticks: int = 4,
    ) -> List[Dict[str, Any]]:
        power = _power_value(power, PASS_POWER_MIN)
        run_ticks = _positive_ticks(run_ticks, "run_ticks")
        ticks = self._compile_pass(
            "give_and_go",
            target_slot,
            power,
            snapshot,
            buttons="LB,A",
            charge_ticks=2,
            release=True,
        )
        lx, ly = self._move_stick("forward")
        ticks.extend(
            self._tick(buttons="", lx=lx, ly=ly, rt=1.0)
            for _ in range(run_ticks)
        )
        ticks.append(self._release())
        return ticks

    def flick_up(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        pulse_ticks: int = 2,
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        pulse_ticks = _positive_ticks(pulse_ticks, "pulse_ticks")
        ticks = [self._tick(buttons="RB") for _ in range(pulse_ticks)]
        if release:
            ticks.append(self._release())
        return ticks

    def set_tactics(
        self,
        mode: str,
        snapshot: Optional[TacticalSnapshot] = None,
    ) -> List[Dict[str, Any]]:
        if not isinstance(mode, str):
            raise ValueError("tactics mode must be a string")
        key = mode.strip().lower().replace("_", "").replace("-", "")
        mapping = {
            "up": "DPadUp",
            "dpadup": "DPadUp",
            "down": "DPadDown",
            "dpaddown": "DPadDown",
            "left": "DPadLeft",
            "dpadleft": "DPadLeft",
            "right": "DPadRight",
            "dpadright": "DPadRight",
        }
        button = mapping.get(key)
        if button is None:
            raise ValueError("unknown tactics mode: {}".format(mode))
        return [self._tick(buttons=button), self._release()]

    def _compile_shot(
        self,
        action: str,
        corner: str,
        power: float,
        snapshot: Optional[TacticalSnapshot],
        buttons: str,
    ) -> List[Dict[str, Any]]:
        p = _power_value(power, SHOOT_POWER_MIN)
        snap = self.snapshot(snapshot)
        _corner, target_x, target_z = self._goal_corner(corner, snap)
        lx, ly = self._aim_point(snap, target_x, target_z)
        fraction = (p - SHOOT_POWER_MIN) / (MAX_POWER - SHOOT_POWER_MIN)
        charge_ticks = int(_clamp(round(2 + fraction * 3), 2, 5))
        ticks = [
            self._tick(buttons=buttons, lx=lx, ly=ly)
            for _ in range(charge_ticks)
        ]
        ticks.append(self._release())
        return ticks

    def shoot(
        self,
        corner: str = "auto",
        power: float = 0.8,
        snapshot: Optional[TacticalSnapshot] = None,
    ) -> List[Dict[str, Any]]:
        return self._compile_shot("shoot", corner, power, snapshot, "B")

    def flair_shot(
        self,
        corner: str = "auto",
        power: float = 0.85,
        snapshot: Optional[TacticalSnapshot] = None,
    ) -> List[Dict[str, Any]]:
        return self._compile_shot("flair_shot", corner, power, snapshot, "LB,B")

    def _compile_skill(
        self,
        name: str,
        snapshot: Optional[TacticalSnapshot],
        *,
        with_lt: bool = True,
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        snap = self.snapshot(snapshot)
        track = self._active_track(snap)
        if track is not None:
            hx, hz = track.hx, track.hz
        else:
            hx, hz = self.attack_x, 0.0
        if math.hypot(hx, hz) <= 1e-9:
            hx, hz = self.attack_x, 0.0
        ticks = []
        for local_forward, local_right in SKILL_ARCS[name]:
            rx, ry = transform_local_to_camera(
                local_forward, local_right, hx, hz, self.flip_z
            )
            ticks.append(
                self._tick(
                    buttons="",
                    rx=rx,
                    ry=ry,
                    lt=1.0 if with_lt else 0.0,
                )
            )
        if release:
            ticks.append(self._release())
        return ticks

    def ball_roll_left(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        with_lt: bool = True,
    ) -> List[Dict[str, Any]]:
        return self._compile_skill("ball_roll_left", snapshot, with_lt=with_lt)

    def ball_roll_right(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        with_lt: bool = True,
    ) -> List[Dict[str, Any]]:
        return self._compile_skill("ball_roll_right", snapshot, with_lt=with_lt)

    def stepover(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        with_lt: bool = True,
    ) -> List[Dict[str, Any]]:
        return self._compile_skill("stepover", snapshot, with_lt=with_lt)

    def roulette(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        with_lt: bool = True,
    ) -> List[Dict[str, Any]]:
        return self._compile_skill("roulette", snapshot, with_lt=with_lt)

    def elastico(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        with_lt: bool = True,
    ) -> List[Dict[str, Any]]:
        return self._compile_skill("elastico", snapshot, with_lt=with_lt)

    def heel_flick(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        with_lt: bool = True,
    ) -> List[Dict[str, Any]]:
        return self._compile_skill("heel_flick", snapshot, with_lt=with_lt)

    def _active_and_ball(
        self, snapshot: Optional[TacticalSnapshot]
    ) -> Tuple[Optional[TacticalSnapshot], Optional[PlayerTrack]]:
        snap = self.snapshot(snapshot)
        return snap, self._active_track(snap)

    def jockey(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        ticks: int = 4,
        standoff: float = 4.0,
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        ticks = _positive_ticks(ticks, "ticks")
        snap, track = self._active_and_ball(snapshot)
        lx = ly = 0.0
        if snap is not None and track is not None:
            bx, _by, bz = snap.ball
            own_goal_x = -self.attack_x * GOAL_X
            gx = own_goal_x - bx
            gz = GOAL_Z - bz
            norm = math.hypot(gx, gz)
            if norm <= 1e-9:
                ux, uz = -self.attack_x, 0.0
            else:
                ux, uz = gx / norm, gz / norm
            target_x, target_z = _clamp_interior(
                bx + ux * standoff, bz + uz * standoff
            )
            lx, ly = _stick_to(track.x, track.z, target_x, target_z, self.flip_z)
        elif snap is not None:
            lx, ly = _stick_to(0.0, 0.0, -self.attack_x, 0.0, self.flip_z)
        else:
            lx, ly = self._move_stick("back")
        ticks_out = [
            self._tick(buttons="", lx=lx, ly=ly, lt=1.0, rt=0.0)
            for _ in range(ticks)
        ]
        if release:
            ticks_out.append(self._release())
        return ticks_out

    def contain_press(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        ticks: int = 4,
        mode: str = "A",
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        ticks = _positive_ticks(ticks, "ticks")
        snap, track = self._active_and_ball(snapshot)
        if not isinstance(mode, str):
            raise ValueError("contain mode must be a string")
        mode_key = mode.strip().lower().replace(" ", "")
        if mode_key in ("a",):
            buttons, lt, rt = "A", 0.0, 0.85
        elif mode_key in ("lt_rt", "lt+rt", "ltrt"):
            buttons, lt, rt = "", 1.0, 1.0
        elif mode_key in ("both", "a_lt_rt", "a+lt+rt"):
            buttons, lt, rt = "A", 1.0, 1.0
        else:
            raise ValueError("unknown contain mode: {}".format(mode))
        lx = ly = 0.0
        if snap is not None and track is not None:
            bx, _by, bz = snap.ball
            lx, ly = _stick_to(track.x, track.z, bx, bz, self.flip_z)
        ticks_out = [
            self._tick(buttons=buttons, lx=lx, ly=ly, lt=lt, rt=rt)
            for _ in range(ticks)
        ]
        if release:
            ticks_out.append(self._release())
        return ticks_out

    def standing_tackle(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        pulse_ticks: int = 2,
        approach_ticks: Optional[int] = None,
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        pulse_ticks = _positive_ticks(pulse_ticks, "pulse_ticks")
        snap, track = self._active_and_ball(snapshot)
        lx = ly = 0.0
        distance = None
        if snap is not None and track is not None:
            bx, by, bz = snap.ball
            lx, ly = _stick_to(track.x, track.z, bx, bz, self.flip_z)
            distance = math.sqrt(
                (track.x - bx) ** 2 + (track.y - by) ** 2 + (track.z - bz) ** 2
            )
        if distance is None:
            approach = 0
        elif distance <= TACKLE_RADIUS:
            approach = 0
        elif approach_ticks is not None:
            approach = int(_positive_ticks(approach_ticks, "approach_ticks"))
        else:
            approach = int(
                _clamp(math.ceil((distance - TACKLE_RADIUS) / 2.5), 1, 4)
            )
        ticks: List[Dict[str, Any]] = []
        for _ in range(approach):
            ticks.append(self._tick(buttons="", lx=lx, ly=ly, rt=0.85))
        for _ in range(pulse_ticks):
            ticks.append(self._tick(buttons="X", lx=lx, ly=ly, rt=0.0))
        if release:
            ticks.append(self._release())
        return ticks

    def switch_defender(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
    ) -> List[Dict[str, Any]]:
        return [self._tick(buttons="LB"), self._release()]

    def rush_keeper(
        self,
        snapshot: Optional[TacticalSnapshot] = None,
        *,
        ticks: int = 6,
        release: bool = True,
    ) -> List[Dict[str, Any]]:
        ticks = _positive_ticks(ticks, "ticks")
        snap, track = self._active_and_ball(snapshot)
        lx = ly = 0.0
        if snap is not None and track is not None:
            bx, _by, bz = snap.ball
            lx, ly = _stick_to(track.x, track.z, bx, bz, self.flip_z)
        ticks_out = [
            self._tick(buttons="Y", lx=lx, ly=ly, rt=0.85)
            for _ in range(ticks)
        ]
        if release:
            ticks_out.append(self._release())
        return ticks_out

    def compile(
        self,
        action: Any,
        snapshot: Optional[TacticalSnapshot] = None,
        **params: Any
    ) -> List[Dict[str, Any]]:
        if isinstance(action, Mapping):
            request = dict(action)
            if "action" not in request:
                raise ValueError("action mapping requires an 'action' key")
            name = request.pop("action")
            request.update(params)
            params = request
        else:
            name = action
        if not isinstance(name, str) or not name.strip():
            raise ValueError("action must be a non-empty string")
        key = name.strip().lower()
        aliases = {
            "pass": "short_pass",
            "tackle": "standing_tackle",
            "keeper_rush": "rush_keeper",
            "stand_on_ball": "stand_on_ball",
        }
        key = aliases.get(key, key)
        if key.startswith("skill_"):
            key = key[len("skill_"):]
        if key not in (
            "move",
            "sprint",
            "street_control",
            "stand_on_ball",
            "short_pass",
            "through_pass",
            "lob_pass",
            "flair_pass",
            "give_and_go",
            "flick_up",
            "set_tactics",
            "shoot",
            "flair_shot",
            "ball_roll_left",
            "ball_roll_right",
            "stepover",
            "roulette",
            "elastico",
            "heel_flick",
            "jockey",
            "contain_press",
            "standing_tackle",
            "switch_defender",
            "rush_keeper",
        ):
            raise ValueError("unknown semantic action: {}".format(action))
        method = getattr(self, key)
        if "snapshot" in params:
            snapshot = params.pop("snapshot")
        if key in ("stand_on_ball", "set_tactics", "switch_defender", "flick_up"):
            return method(**params)
        return method(snapshot=snapshot, **params)


def _normalize_roster(
    players: Any,
    team: Optional[int] = None,
) -> List[Tuple[int, str]]:
    if players is None:
        return []
    if isinstance(players, TacticalSnapshot):
        team = players.team if team is None else team
        return sorted(
            (slot, track.role)
            for slot, track in players.teams.get(team, {}).items()
        )
    if isinstance(players, Mapping):
        if "teams" in players and isinstance(players.get("teams"), Mapping):
            return _normalize_roster(players.get("teams", {}).get(team, {}))
        roster: List[Tuple[int, str]] = []
        for slot, value in players.items():
            if isinstance(value, PlayerTrack):
                if team is None or value.team == team:
                    roster.append((int(slot), value.role))
            elif isinstance(value, Mapping):
                if team is not None and value.get("team") not in (None, team):
                    continue
                role = value.get("role", "UNKNOWN")
                roster.append((int(value.get("slot", slot)), str(role)))
            else:
                roster.append((int(slot), str(value)))
        return sorted(roster)
    if isinstance(players, (list, tuple)):
        roster = []
        fallback_slot = 0
        for item in players:
            if isinstance(item, PlayerTrack):
                if team is None or item.team == team:
                    roster.append((item.slot, item.role))
            elif isinstance(item, Mapping):
                if team is not None and item.get("team") not in (None, team):
                    continue
                slot = int(item.get("slot", fallback_slot))
                roster.append((slot, str(item.get("role", "UNKNOWN"))))
                fallback_slot = slot + 1
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                roster.append((int(item[0]), str(item[1])))
                fallback_slot = int(item[0]) + 1
            elif isinstance(item, str):
                roster.append((fallback_slot, item))
                fallback_slot += 1
        return sorted(roster)
    return []


def build_agent_warmup_prompt(
    team: int,
    side: Any,
    venue: Any,
    attack_dir: Any,
    players: Any,
) -> str:
    """Build the once-per-kickoff system prompt / action tool specification."""
    if team not in (0, 1) or isinstance(team, bool):
        raise ValueError("team must be 0 or 1")
    attack_x = attack_x_from(attack_dir, team=team)
    direction_word = "left (world +X)" if attack_x > 0 else "right (world -X)"
    roster = _normalize_roster(players, team=team)
    by_role: Dict[str, List[int]] = {role: [] for role in ROLES}
    extras: List[Tuple[int, str]] = []
    for slot, role in roster:
        if role in by_role:
            by_role[role].append(slot)
        else:
            extras.append((slot, role))

    roster_lines = []
    for role in ROLES:
        slots = by_role[role]
        slot_text = ", ".join(str(slot) for slot in slots) if slots else "unassigned"
        roster_lines.append(
            "- {} (slot {}): {}".format(role, slot_text, ROLE_DESCRIPTIONS[role])
        )
    for slot, role in extras:
        roster_lines.append("- {} (slot {}): unassigned role".format(role, slot))

    action_lines = [
        "- move(direction=\"forward\"|\"back\"|\"left\"|\"right\", ticks=1): "
        "team-relative left-stick movement; forward attacks toward the opponent goal.",
        "- sprint(direction=\"forward\", ticks=4): move with RT=1.0 sprint.",
        "- street_control(ticks=4): hold LT=1.0 close ball control / shielding.",
        "- stand_on_ball(): pulse RightThumb to stand on the ball.",
        "- short_pass(target_slot, power=0.5 [0.4..1.0]): aim lead pass, charge A 1-3 ticks, release.",
        "- through_pass(target_slot, power=0.7 [0.4..1.0]): aim into run space ahead of teammate, charge Y 2-4 ticks, release.",
        "- lob_pass(target_slot, power=0.7 [0.4..1.0]): aim lifted pass, charge X 2-4 ticks, release.",
        "- flair_pass(target_slot): LB+A flair pass, 2 ticks, release.",
        "- give_and_go(target_slot): LB+A pass then sprint forward.",
        "- flick_up(): pulse RB to lift the ball.",
        "- set_tactics(mode=\"up\"|\"down\"|\"left\"|\"right\"): single DPad taps.",
        "- shoot(corner=\"auto\"|\"top\"|\"bottom\", power=0.8 [0.6..1.0]): aim goal corner, charge B 2-5 ticks, release.",
        "- flair_shot(corner=\"auto\"|\"top\"|\"bottom\", power=0.85 [0.6..1.0]): LB+B charged flair shot.",
        "- ball_roll_left(), ball_roll_right(), stepover(), roulette(), elastico(), heel_flick(): "
        "LT + heading-relative right-stick street skill arcs.",
        "- jockey(ticks=4): LT=1.0 goal-side defensive positioning.",
        "- contain_press(ticks=4, mode=\"A\"|\"lt_rt\"): A press or LT+RT contain press toward the ball.",
        "- standing_tackle(pulse_ticks=2): approach and X timed pulse when within 3.0 ft of the ball.",
        "- switch_defender(): LB single-tick tap to switch active defender.",
        "- rush_keeper(ticks=6): hold Y on defense when the ball breaks through.",
    ]

    return "\n".join(
        [
            "FIFA Street Football Control & Tactical Interface",
            "",
            "MATCH CONTEXT",
            "- Team: team {}".format(team),
            "- Side: {}".format(side),
            "- Venue: {}".format(venue),
            "- Attacking direction: {} (attack_x={:+.0f})".format(
                direction_word, attack_x
            ),
            "",
            "ROSTER AND ROLES (team-local formation labels)",
            *roster_lines,
            "- Role order: GK (goalkeeper), FIXO (deepest outfielder), LW (negative-Z wing), "
            "RW (positive-Z wing), PIVOT (highest attacker).",
            "",
            "COORDINATES AND CONTROLS",
            "- Pitch is measured in feet: X spans -63..63, Z spans -40..40, Y is height; "
            "goals sit at X=+/-60, Z=0 with a 20 ft mouth (|Z|<=10).",
            "- World +X is screen left, world +Z is screen up. Left stick mapping: "
            "lx = -dx / norm, ly = dz / norm.",
            "- Team-relative forward is world {:+.0f} on X; left/right are relative to the attack direction.".format(
                attack_x
            ),
            "- The semantic action compiler emits complete 20 Hz (50 ms) controller states, "
            "handles charge and clean release edges, and transforms heading-relative skills.",
            "- Raw controller restrictions handled by the compiler: no Guide button and no Start+B.",
            "",
            "SEMANTIC ACTION TOOL SPECIFICATION",
            *action_lines,
            "",
            "RESPONSE JSON SCHEMA",
            "Return exactly one JSON object describing the next semantic action:",
            '{',
            '  "action": "<semantic action name>",',
            '  "target_slot": <teammate slot integer, only for passes>,',
            '  "power": <float: 0.4..1.0 for passes, 0.6..1.0 for shots>,',
            '  "corner": "auto" | "top" | "bottom",',
            '  "direction": "forward" | "back" | "left" | "right",',
            '  "mode": "up" | "down" | "left" | "right" | "A" | "lt_rt",',
            '  "ticks": <positive integer>',
            '}',
            "Include only fields relevant to the chosen action. Use target_slot only for an existing teammate; "
            "use corner=\"top\" for the +Z (screen upper) goal corner and \"bottom\" for -Z. "
            "Do not emit raw controller states or unsupported actions.",
        ]
    )


def _sample_ball(sample: Mapping[str, Any]) -> Optional[Tuple[float, float, float]]:
    ball = sample.get("ball")
    if not isinstance(ball, (list, tuple)) or len(ball) != 3:
        return None
    try:
        values = (float(ball[0]), float(ball[1]), float(ball[2]))
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in values):
        return None
    return values


def _sample_pair(
    sample: Mapping[str, Any], key: str, default: Tuple[int, int] = (0, 0)
) -> Tuple[int, int]:
    raw = sample.get(key)
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        try:
            return (int(raw[0]), int(raw[1]))
        except (TypeError, ValueError):
            pass
    return default


def _sample_players(
    sample: Mapping[str, Any]
) -> Dict[Tuple[int, int], Tuple[float, float, float]]:
    players: Dict[Tuple[int, int], Tuple[float, float, float]] = {}
    rows = sample.get("players")
    if not isinstance(rows, (list, tuple)):
        return players
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        try:
            slot = int(row[0])
            team = int(row[1])
            x, y, z = float(row[2]), float(row[3]), float(row[4])
        except (TypeError, ValueError):
            continue
        if team not in (0, 1) or not all(math.isfinite(v) for v in (x, y, z)):
            continue
        players[(team, slot)] = (x, y, z)
    return players


def _sample_time_ns(sample: Mapping[str, Any]) -> Optional[int]:
    value = sample.get("monotonic_ns")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _sample_vector_velocity(
    sample: Mapping[str, Any], ball: Tuple[float, float, float]
) -> Optional[Tuple[float, float, float]]:
    vector = sample.get("vector32")
    if not isinstance(vector, (list, tuple)) or len(vector) < 3:
        return None
    try:
        vx, vy, vz = float(vector[0]), float(vector[1]), float(vector[2])
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (vx, vy, vz)):
        return None
    if abs(vx - ball[0]) < 1e-3 and abs(vy - ball[1]) < 1e-3 and abs(vz - ball[2]) < 1e-3:
        return None
    speed = math.sqrt(vx * vx + vy * vy + vz * vz)
    if speed <= 0.0 or speed > MAX_BALL_TELEPORT:
        return None
    return (vx, vy, vz)


def _owner_from_players(
    players: Mapping[Tuple[int, int], Tuple[float, float, float]],
    ball: Tuple[float, float, float],
) -> Tuple[int, int]:
    best: Dict[int, Tuple[float, int]] = {}
    for (team, slot), (x, y, z) in players.items():
        distance = math.sqrt(
            (x - ball[0]) ** 2 + (y - ball[1]) ** 2 + (z - ball[2]) ** 2
        )
        previous = best.get(team)
        if previous is None or (distance, slot) < previous:
            best[team] = (distance, slot)
    if not best:
        return -1, -1
    if all(value[0] > NEAR_BALL for value in best.values()):
        return -1, -1
    if len(best) == 2 and abs(best[0][0] - best[1][0]) < 0.5:
        return -1, -1
    team = min(best, key=lambda side: (best[side][0], side))
    return team, best[team][1]


def _action_kind(action_name: str) -> str:
    key = action_name.strip().lower()
    if key.startswith("skill_"):
        key = key[len("skill_"):]
    if key in PASS_ACTIONS:
        return "pass"
    if key in SHOOT_ACTIONS:
        return "shoot"
    if key == "switch_defender":
        return "switch"
    if key == "rush_keeper":
        return "rush"
    if key == "flick_up":
        return "flick"
    if key in ("street_control", "jockey"):
        return key
    if key in ("standing_tackle", "tackle"):
        return "tackle"
    if key in SKILL_NAMES:
        return "skill"
    return "unsupported"


@dataclass
class _FiredRecord:
    tick: Optional[int]
    seq: Optional[int]
    team: int
    actor_slot: int
    action_name: str
    target_slot: Optional[int]
    start_ball: Tuple[float, float, float]
    start_attempted: Tuple[int, int]
    start_completed: Tuple[int, int]
    start_active: Tuple[int, int]
    start_players: Optional[Dict[Tuple[int, int], Tuple[float, float, float]]] = None
    start_score: Optional[Tuple[int, int]] = None
    start_ns: Optional[int] = None
    start_possession_team: Optional[int] = None
    attack_x: float = 1.0
    kind: str = "unsupported"
    samples_seen: int = 0
    max_ball_speed: float = 0.0
    max_ball_y: float = 0.0
    max_ball_height_near_team: float = 0.0
    goalward_shot: bool = False
    confirmed: bool = False
    resolution: str = "pending"
    evidence: Dict[str, Any] = None  # type: ignore[assignment]
    tight_streak: int = 0
    baseline_players: Optional[Dict[Tuple[int, int], Tuple[float, float, float]]] = None
    first_score: Optional[Tuple[int, int]] = None
    keeper_slot: int = -1
    keeper_start: Optional[Tuple[float, float]] = None
    actor_start: Optional[Tuple[float, float]] = None
    actor_start_marker: Optional[float] = None
    skill_actor_slot: int = -1
    max_marker_delta: float = 0.0
    max_lateral: float = 0.0
    last_ball_velocity: Optional[Tuple[float, float, float]] = None

    def __post_init__(self) -> None:
        if self.evidence is None:
            self.evidence = {}
        if self.max_ball_y == 0.0:
            self.max_ball_y = self.start_ball[1]

    def slot_from_active(self) -> int:
        if self.team in (0, 1) and len(self.start_active) >= 2:
            return self.start_active[self.team]
        return -1


class ActionEffectVerifier:
    """Empirical verifier mapping semantic actions to observed telemetry effects."""

    def __init__(
        self,
        team: int = 0,
        attack_dir: Any = "left",
        *,
        flip_z: bool = False,
        home_attack: Optional[str] = None,
        window_min_ticks: int = VERIFY_MIN_TICKS,
        window_max_ticks: int = VERIFY_MAX_TICKS,
    ) -> None:
        if team not in (0, 1) or isinstance(team, bool):
            raise ValueError("team must be 0 or 1")
        self.team = int(team)
        self.attack_x = attack_x_from(attack_dir, team=team, home_attack=home_attack)
        self.flip_z = bool(flip_z)
        self.window_min_ticks = int(window_min_ticks)
        self.window_max_ticks = int(window_max_ticks)
        self.records: List[_FiredRecord] = []
        self._pending: List[_FiredRecord] = []
        self._last_ball: Optional[Tuple[float, float, float]] = None
        self._last_ns: Optional[int] = None
        self._last_tick: Optional[int] = None
        self._last_seq: Optional[int] = None
        self._last_ball_velocity: Optional[Tuple[float, float, float]] = None

    def _team_attack_x(self, team: int) -> float:
        return self.attack_x if team == self.team else -self.attack_x

    def reset(self) -> None:
        self.records.clear()
        self._pending.clear()
        self._last_ball = None
        self._last_ns = None
        self._last_tick = None
        self._last_seq = None
        self._last_ball_velocity = None

    def _remember_sample(self, sample: Mapping[str, Any]) -> None:
        ball = _sample_ball(sample)
        if ball is None:
            return
        seq = sample.get("seq")
        tick = sample.get("tick")
        if isinstance(seq, int) and isinstance(self._last_seq, int):
            if seq <= self._last_seq:
                return
        elif isinstance(tick, int) and isinstance(self._last_tick, int):
            if tick <= self._last_tick:
                return
        if self._last_ball is not None and isinstance(tick, int) and isinstance(self._last_tick, int):
            if tick == self._last_tick and isinstance(seq, int) and seq == self._last_seq:
                return
        self._last_ball = ball
        self._last_ns = _sample_time_ns(sample)
        self._last_tick = tick if isinstance(tick, int) else None
        self._last_seq = seq if isinstance(seq, int) else None

    def record(
        self,
        tick: Optional[int],
        seq: Optional[int],
        team: int,
        actor_slot: int,
        action_name: str,
        target_slot: Optional[int] = None,
        start_ball: Optional[Sequence[float]] = None,
        start_attempted: Optional[Sequence[int]] = None,
        start_completed: Optional[Sequence[int]] = None,
        start_active: Optional[Sequence[int]] = None,
        *,
        start_players: Optional[Mapping[Tuple[int, int], Sequence[float]]] = None,
        start_score: Optional[Sequence[int]] = None,
        start_ns: Optional[int] = None,
    ) -> _FiredRecord:
        if team not in (0, 1):
            raise ValueError("team must be 0 or 1")
        if not isinstance(action_name, str) or not action_name.strip():
            raise ValueError("action_name must be a non-empty string")
        ball = tuple(float(v) for v in (start_ball or (0.0, 0.0, 0.0)))
        attempted = tuple(int(v) for v in (start_attempted or (0, 0)))
        completed = tuple(int(v) for v in (start_completed or (0, 0)))
        active = tuple(int(v) for v in (start_active or (-1, -1)))
        players_clean = None
        if start_players is not None:
            players_clean = {
                (int(key[0]), int(key[1])): (
                    float(value[0]),
                    float(value[1]),
                    float(value[2]),
                )
                for key, value in start_players.items()
            }
        score_clean = (
            (int(start_score[0]), int(start_score[1]))
            if start_score is not None
            else None
        )
        name = action_name.strip()
        kind = _action_kind(name)
        record = _FiredRecord(
            tick=tick if isinstance(tick, int) else None,
            seq=seq if isinstance(seq, int) else None,
            team=int(team),
            actor_slot=int(actor_slot),
            action_name=name,
            target_slot=int(target_slot) if isinstance(target_slot, int) else None,
            start_ball=(ball[0], ball[1], ball[2]),
            start_attempted=(attempted[0], attempted[1]),
            start_completed=(completed[0], completed[1]),
            start_active=(active[0], active[1]),
            start_players=players_clean,
            start_score=score_clean,
            start_ns=start_ns,
            attack_x=self._team_attack_x(team),
            kind=kind,
            start_possession_team=(
                _owner_from_players(players_clean, (ball[0], ball[1], ball[2]))[0]
                if players_clean is not None
                else None
            ),
        )
        if kind == "rush" and players_clean is not None:
            self._initialize_keeper(record, players_clean)
        if kind == "skill" and players_clean is not None:
            self._initialize_skill(record, players_clean)
        self.records.append(record)
        self._pending.append(record)
        return record

    def record_from_sample(
        self,
        action_name: str,
        sample: Mapping[str, Any],
        *,
        team: Optional[int] = None,
        actor_slot: Optional[int] = None,
        target_slot: Optional[int] = None,
    ) -> _FiredRecord:
        tracked_team = self.team if team is None else int(team)
        active = _sample_pair(sample, "active", (-1, -1))
        if actor_slot is None:
            actor_slot = active[tracked_team] if tracked_team in (0, 1) else -1
        ball = _sample_ball(sample) or (0.0, 0.0, 0.0)
        attempted = _sample_pair(sample, "attempted", (0, 0))
        completed = _sample_pair(sample, "completed", (0, 0))
        score = _sample_pair(sample, "score", (0, 0))
        players = _sample_players(sample)
        start_ns = _sample_time_ns(sample)
        if start_ns is None:
            raw_ns = sample.get("monotonic_ns")
            if isinstance(raw_ns, int) and not isinstance(raw_ns, bool):
                start_ns = raw_ns
        record = self.record(
            sample.get("tick") if isinstance(sample.get("tick"), int) else None,
            sample.get("seq") if isinstance(sample.get("seq"), int) else None,
            tracked_team,
            actor_slot,
            action_name,
            target_slot,
            ball,
            attempted,
            completed,
            active,
            start_players=players,
            start_score=score,
            start_ns=start_ns,
        )
        self._remember_sample(sample)
        return record

    def _initialize_keeper(
        self,
        record: _FiredRecord,
        players: Mapping[Tuple[int, int], Tuple[float, float, float]],
    ) -> None:
        team_players = {
            slot: (x, z)
            for (team, slot), (x, _y, z) in players.items()
            if team == record.team
        }
        if not team_players:
            return
        keeper_slot = min(
            team_players,
            key=lambda slot: (record.attack_x * team_players[slot][0], slot),
        )
        record.keeper_slot = keeper_slot
        record.keeper_start = team_players[keeper_slot]

    def _initialize_skill(
        self,
        record: _FiredRecord,
        players: Mapping[Tuple[int, int], Tuple[float, float, float]],
    ) -> None:
        team_players = {
            slot: (x, z)
            for (team, slot), (x, _y, z) in players.items()
            if team == record.team
        }
        if not team_players:
            return
        if record.actor_slot in team_players:
            slot = record.actor_slot
        else:
            slot = min(
                team_players,
                key=lambda key: (
                    math.hypot(
                        team_players[key][0] - record.start_ball[0],
                        team_players[key][1] - record.start_ball[2],
                    ),
                    key,
                ),
            )
        record.skill_actor_slot = slot
        record.actor_start = team_players[slot]
        opponents = [
            (x, z)
            for (team, _slot), (x, _y, z) in players.items()
            if team != record.team
        ]
        if opponents:
            record.actor_start_marker = min(
                math.hypot(x - record.actor_start[0], z - record.actor_start[1])
                for x, z in opponents
            )

    def _sample_elapsed_ms(
        self, record: _FiredRecord, sample: Mapping[str, Any], sample_index: int
    ) -> float:
        sample_ns = _sample_time_ns(sample)
        if record.start_ns is not None and sample_ns is not None:
            return max(0.0, (sample_ns - record.start_ns) / 1_000_000.0)
        sample_tick = sample.get("tick")
        if (
            isinstance(sample_tick, int)
            and isinstance(record.tick, int)
            and sample_tick > record.tick
        ):
            return max(0.0, (sample_tick - record.tick) * 1000.0 / SIM_HZ)
        return max(0.0, sample_index * (1000.0 / 30.0))

    def _advance_ball_velocity(
        self,
        record: _FiredRecord,
        sample: Mapping[str, Any],
        sample_index: int,
        global_velocity: Optional[Tuple[float, float, float]],
        sample_dt_s: Optional[float],
    ) -> Optional[Tuple[float, float, float]]:
        ball = _sample_ball(sample)
        if ball is None:
            return global_velocity
        velocity = global_velocity
        speed = (
            math.sqrt(velocity[0] ** 2 + velocity[1] ** 2 + velocity[2] ** 2)
            if velocity is not None
            else 0.0
        )
        if sample_index == 1:
            dt = sample_dt_s
            if dt is None or dt <= 0.0:
                elapsed = self._sample_elapsed_ms(record, sample, sample_index)
                dt = elapsed / 1000.0 if elapsed > 0.0 else 0.0
            if dt > 0.0:
                dx = ball[0] - record.start_ball[0]
                dy = ball[1] - record.start_ball[1]
                dz = ball[2] - record.start_ball[2]
                vx, vy, vz = dx / dt, dy / dt, dz / dt
                start_speed = math.sqrt(vx * vx + vy * vy + vz * vz)
                if start_speed <= MAX_BALL_TELEPORT and start_speed > speed:
                    velocity = (vx, vy, vz)
                    speed = start_speed
        if speed > record.max_ball_speed:
            record.max_ball_speed = speed
        if velocity is not None and speed > SHOOT_SPEED_FT_S:
            if velocity[0] * record.attack_x > 0.0:
                record.goalward_shot = True
        if ball[1] > record.max_ball_y:
            record.max_ball_y = ball[1]
        return velocity

    def observe(self, sample: Mapping[str, Any]) -> List[_FiredRecord]:
        """Ingest one telemetry sample and resolve any newly complete effects."""
        if not isinstance(sample, Mapping):
            raise ValueError("sample must be a mapping")
        ball = _sample_ball(sample)
        sample_ns = _sample_time_ns(sample)
        sample_tick = sample.get("tick") if isinstance(sample.get("tick"), int) else None
        sample_seq = sample.get("seq") if isinstance(sample.get("seq"), int) else None
        global_velocity: Optional[Tuple[float, float, float]] = None
        sample_dt_s: Optional[float] = None
        if ball is not None and self._last_ball is not None:
            if sample_ns is not None and self._last_ns is not None:
                dt = (sample_ns - self._last_ns) / 1e9
            elif sample_tick is not None and self._last_tick is not None:
                dt = (sample_tick - self._last_tick) / SIM_HZ
            else:
                dt = None
            if dt is not None and 0.0 < dt <= MAX_DT_S:
                vx = (ball[0] - self._last_ball[0]) / dt
                vy = (ball[1] - self._last_ball[1]) / dt
                vz = (ball[2] - self._last_ball[2]) / dt
                speed = math.sqrt(vx * vx + vy * vy + vz * vz)
                if speed <= MAX_BALL_TELEPORT:
                    global_velocity = (vx, vy, vz)
                    sample_dt_s = dt
                else:
                    global_velocity = (0.0, 0.0, 0.0)
                    sample_dt_s = dt
                if speed < 0.01:
                    vector_velocity = _sample_vector_velocity(sample, ball)
                    if vector_velocity is not None:
                        global_velocity = vector_velocity
                if global_velocity == (0.0, 0.0, 0.0):
                    vector_velocity = _sample_vector_velocity(sample, ball)
                    if vector_velocity is not None:
                        global_velocity = vector_velocity

        resolved: List[_FiredRecord] = []
        players: Optional[Dict[Tuple[int, int], Tuple[float, float, float]]] = None
        attempted = _sample_pair(sample, "attempted", (0, 0))
        completed = _sample_pair(sample, "completed", (0, 0))
        active = _sample_pair(sample, "active", (-1, -1))
        score = _sample_pair(sample, "score", (0, 0))
        previous_interval_velocity = self._last_ball_velocity

        for record in list(self._pending):
            if record.seq is not None and sample_seq is not None:
                if sample_seq <= record.seq:
                    continue
            elif record.tick is not None and sample_tick is not None:
                if sample_tick <= record.tick:
                    continue
            record.samples_seen += 1
            if players is None:
                players = _sample_players(sample)
            if ball is None:
                continue
            elapsed_ms = self._sample_elapsed_ms(record, sample, record.samples_seen)
            velocity = self._advance_ball_velocity(
                record, sample, record.samples_seen, global_velocity, sample_dt_s
            )
            if record.baseline_players is None and players:
                record.baseline_players = players
            if record.first_score is None:
                record.first_score = score
            self._evaluate_record(
                record=record,
                sample=sample,
                ball=ball,
                velocity=velocity,
                players=players,
                attempted=attempted,
                completed=completed,
                active=active,
                score=score,
                elapsed_ms=elapsed_ms,
                global_velocity=global_velocity,
                previous_ball_velocity=previous_interval_velocity,
            )
            delta_ticks = record.samples_seen
            if record.tick is not None and sample_tick is not None:
                delta_ticks = max(0, sample_tick - record.tick)
            if record.confirmed:
                record.resolution = "confirmed"
                self._pending.remove(record)
                resolved.append(record)
            elif (
                delta_ticks > self.window_max_ticks
                or record.samples_seen > self.window_max_ticks
            ):
                record.resolution = "window_expired"
                record.evidence.setdefault("reason", "window_expired")
                self._pending.remove(record)
                resolved.append(record)

        self._remember_sample(sample)
        if global_velocity is not None:
            self._last_ball_velocity = global_velocity
        return resolved

    def process(self, sample: Mapping[str, Any]) -> List[_FiredRecord]:
        return self.observe(sample)

    def update(self, sample: Mapping[str, Any]) -> List[_FiredRecord]:
        return self.observe(sample)

    def record_action(self, action_name: str, sample: Mapping[str, Any], **kwargs: Any) -> _FiredRecord:
        return self.record_from_sample(action_name, sample, **kwargs)

    def verify(self, samples: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
        for sample in samples:
            self.observe(sample)
        return self.finalize()

    def _evaluate_record(
        self,
        *,
        record: _FiredRecord,
        sample: Mapping[str, Any],
        ball: Tuple[float, float, float],
        velocity: Optional[Tuple[float, float, float]],
        players: Mapping[Tuple[int, int], Tuple[float, float, float]],
        attempted: Tuple[int, int],
        completed: Tuple[int, int],
        active: Tuple[int, int],
        score: Tuple[int, int],
        elapsed_ms: float,
        global_velocity: Optional[Tuple[float, float, float]] = None,
        previous_ball_velocity: Optional[Tuple[float, float, float]] = None,
    ) -> None:
        if record.confirmed:
            return
        kind = record.kind
        team = record.team
        attack_x = record.attack_x
        bx, by, bz = ball

        if kind == "pass":
            attempted_delta = attempted[team] - record.start_attempted[team]
            completed_delta = completed[team] - record.start_completed[team]
            impulse_ok = record.max_ball_speed > PASS_IMPULSE_FT_S
            height_ok = True
            if record.action_name.strip().lower() == "lob_pass":
                height_ok = record.max_ball_y > LOB_MIN_HEIGHT_FT
            if (
                impulse_ok
                and attempted_delta >= 1
                and completed_delta >= 1
                and height_ok
            ):
                record.confirmed = True
                record.evidence = {
                    "reason": "pass_impulse_and_counters",
                    "ball_speed": round(record.max_ball_speed, 3),
                    "attempted_delta": attempted_delta,
                    "completed_delta": completed_delta,
                    "max_ball_y": round(record.max_ball_y, 3),
                }

        elif kind == "shoot":
            base_score = record.start_score if record.start_score is not None else record.first_score
            score_delta = 0
            if base_score is not None:
                score_delta = score[team] - base_score[team]
            if score_delta >= 1:
                record.confirmed = True
                record.evidence = {
                    "reason": "score_delta",
                    "score_delta": score_delta,
                    "ball_speed": round(record.max_ball_speed, 3),
                }
            elif record.goalward_shot:
                record.confirmed = True
                record.evidence = {
                    "reason": "goalward_shot_speed",
                    "ball_speed": round(record.max_ball_speed, 3),
                }

        elif kind == "switch":
            start_slot = record.slot_from_active()
            current_slot = active[team] if team in (0, 1) else -1
            if (
                current_slot >= 0
                and current_slot != start_slot
                and elapsed_ms <= SWITCH_WINDOW_MS
            ):
                record.confirmed = True
                record.evidence = {
                    "reason": "active_slot_changed",
                    "from_slot": start_slot,
                    "to_slot": current_slot,
                    "elapsed_ms": round(elapsed_ms, 3),
                }

        elif kind == "rush":
            if players and record.keeper_slot < 0:
                self._initialize_keeper(record, players)
            if record.keeper_slot >= 0 and record.keeper_start is not None:
                keeper = players.get((team, record.keeper_slot))
            else:
                keeper = None
            if keeper is None:
                team_players = {
                    slot: (x, z)
                    for (row_team, slot), (x, _y, z) in players.items()
                    if row_team == team
                }
                if team_players:
                    record.keeper_slot = min(
                        team_players,
                        key=lambda slot: (attack_x * team_players[slot][0], slot),
                    )
                    record.keeper_start = team_players[record.keeper_slot]
                    keeper = (record.keeper_start[0], 0.0, record.keeper_start[1])
            if (
                keeper is not None
                and record.keeper_start is not None
                and elapsed_ms <= RUSH_WINDOW_MS
            ):
                start_x, start_z = record.keeper_start
                moved_x = keeper[0] - start_x
                moved_z = keeper[2] - start_z
                moved_total = math.hypot(moved_x, moved_z)
                dx = record.start_ball[0] - start_x
                dz = record.start_ball[2] - start_z
                direction_norm = math.hypot(dx, dz)
                if direction_norm > 1e-9:
                    toward = (moved_x * dx + moved_z * dz) / direction_norm
                else:
                    toward = moved_total
                if (
                    moved_total >= RUSH_MIN_MOVE_FT
                    and toward >= RUSH_MIN_MOVE_FT
                ):
                    record.confirmed = True
                    record.evidence = {
                        "reason": "keeper_rushed_toward_ball",
                        "moved_ft": round(moved_total, 3),
                        "toward_ft": round(toward, 3),
                        "elapsed_ms": round(elapsed_ms, 3),
                    }

        elif kind == "flick":
            if by >= FLICK_MIN_HEIGHT_FT and by - record.start_ball[1] >= 1.0:
                if record.actor_slot >= 0 and (team, record.actor_slot) in players:
                    actor = players[(team, record.actor_slot)]
                    near = math.hypot(actor[0] - bx, actor[2] - bz) <= NEAR_BALL
                else:
                    near = any(
                        row_team == team
                        and math.hypot(x - bx, z - bz) <= NEAR_BALL
                        for (row_team, _slot), (x, _y, z) in players.items()
                    )
                if near:
                    record.confirmed = True
                    record.evidence = {
                        "reason": "ball_lifted_near_carrier",
                        "ball_y": round(by, 3),
                        "start_ball_y": round(record.start_ball[1], 3),
                    }

        elif kind in ("street_control", "jockey"):
            team_players = {
                slot: (x, z)
                for (row_team, slot), (x, _y, z) in players.items()
                if row_team == team
            }
            if not team_players:
                record.tight_streak = 0
                return
            if record.actor_slot in team_players:
                slot = record.actor_slot
            else:
                slot = min(
                    team_players,
                    key=lambda key: (
                        math.hypot(team_players[key][0] - bx, team_players[key][1] - bz),
                        key,
                    ),
                )
            ax, az = team_players[slot]
            distance = math.hypot(ax - bx, az - bz)
            if kind == "street_control":
                condition = distance <= 4.0
            else:
                goal_side = attack_x * (ax - bx) <= 0.5
                condition = distance <= 6.0 and goal_side
            if condition:
                record.tight_streak += 1
            else:
                record.tight_streak = 0
            if record.tight_streak >= 2:
                record.confirmed = True
                record.evidence = {
                    "reason": "tight_positioning_streak",
                    "slot": slot,
                    "distance_ft": round(distance, 3),
                    "streak": record.tight_streak,
                }

        elif kind == "tackle":
            if players:
                team_players = {
                    slot: (x, z)
                    for (row_team, slot), (x, _y, z) in players.items()
                    if row_team == team
                }
                if record.actor_slot in team_players:
                    slot = record.actor_slot
                elif team_players:
                    slot = min(
                        team_players,
                        key=lambda key: (
                            math.hypot(
                                team_players[key][0] - record.start_ball[0],
                                team_players[key][1] - record.start_ball[2],
                            ),
                            key,
                        ),
                    )
                else:
                    slot = -1
                if slot >= 0:
                    ax, az = team_players[slot]
                    distance = math.hypot(ax - bx, az - bz)
                    if distance <= TACKLE_RADIUS:
                        record.confirmed = True
                        record.evidence = {
                            "reason": "defender_within_tackle_radius",
                            "slot": slot,
                            "distance_ft": round(distance, 3),
                        }
            if not record.confirmed:
                current_owner, _owner_slot = _owner_from_players(players, ball)
                start_owner = record.start_possession_team
                if start_owner is None:
                    if record.baseline_players is not None:
                        start_owner = _owner_from_players(
                            record.baseline_players, record.start_ball
                        )[0]
                    else:
                        start_owner = current_owner if record.samples_seen == 1 else None
                if current_owner == team and start_owner is not None and start_owner != team:
                    record.confirmed = True
                    record.evidence = {
                        "reason": "possession_flipped",
                        "from_team": start_owner,
                        "to_team": current_owner,
                    }
            if not record.confirmed:
                current_velocity = global_velocity or velocity
                if current_velocity is not None and previous_ball_velocity is not None:
                    prev_speed = math.sqrt(
                        sum(component * component for component in previous_ball_velocity)
                    )
                    cur_speed = math.sqrt(
                        sum(component * component for component in current_velocity)
                    )
                    dot = sum(
                        a * b
                        for a, b in zip(previous_ball_velocity, current_velocity)
                    )
                    deflected = (
                        abs(cur_speed - prev_speed) >= 8.0
                        or (
                            prev_speed > 4.0
                            and cur_speed > 4.0
                            and dot / (prev_speed * cur_speed) < 0.3
                        )
                    )
                    near_team = any(
                        row_team == team
                        and math.hypot(x - bx, z - bz) <= 4.0
                        for (row_team, _slot), (x, _y, z) in players.items()
                    )
                    if deflected and near_team:
                        record.confirmed = True
                        record.evidence = {
                            "reason": "ball_deflected_near_defender",
                            "speed_change": round(cur_speed - prev_speed, 3),
                        }

        elif kind == "skill":
            if not players:
                return
            if record.skill_actor_slot < 0:
                self._initialize_skill(record, players)
            if record.skill_actor_slot < 0:
                return
            actor = players.get((team, record.skill_actor_slot))
            if actor is None:
                return
            if record.actor_start is None:
                record.actor_start = (actor[0], actor[2])
            team_players = {
                slot: (x, z)
                for (row_team, slot), (x, _y, z) in players.items()
                if row_team == team
            }
            team_ball_distance = min(
                (
                    math.hypot(px - bx, pz - bz)
                    for px, pz in team_players.values()
                ),
                default=999.0,
            )
            other_ball_distance = min(
                (
                    math.hypot(x - bx, z - bz)
                    for (row_team, _slot), (x, _y, z) in players.items()
                    if row_team != team
                ),
                default=999.0,
            )
            retaining = (
                team_ball_distance <= NEAR_BALL
                and team_ball_distance <= other_ball_distance + 0.5
            )
            if not retaining:
                return
            lateral = abs(actor[2] - record.actor_start[1])
            if lateral > record.max_lateral:
                record.max_lateral = lateral
            opponents = [
                (x, z)
                for (row_team, _slot), (x, _y, z) in players.items()
                if row_team != team
            ]
            if opponents:
                marker = min(
                    math.hypot(x - actor[0], z - actor[2])
                    for x, z in opponents
                )
                if record.actor_start_marker is not None:
                    delta = marker - record.actor_start_marker
                    if delta > record.max_marker_delta:
                        record.max_marker_delta = delta
            if record.max_lateral >= 2.5 or record.max_marker_delta >= 1.5:
                record.confirmed = True
                record.evidence = {
                    "reason": "lateral_juke_or_marker_separation",
                    "lateral_ft": round(record.max_lateral, 3),
                    "marker_separation_ft": round(record.max_marker_delta, 3),
                }

        if velocity is not None:
            record.last_ball_velocity = velocity

    def finalize(self) -> Dict[str, Dict[str, Any]]:
        for record in list(self._pending):
            record.resolution = "window_expired"
            record.evidence.setdefault("reason", "window_expired")
        self._pending.clear()
        return self.summary()

    def summary(self) -> Dict[str, Dict[str, Any]]:
        result: Dict[str, Dict[str, Any]] = {}
        for record in self.records:
            entry = result.get(record.action_name)
            if entry is None:
                entry = {
                    "fired": 0,
                    "confirmed": 0,
                    "rate": 0.0,
                    "examples": [],
                }
                result[record.action_name] = entry
            entry["fired"] += 1
            if record.confirmed:
                entry["confirmed"] += 1
            if len(entry["examples"]) < 5:
                entry["examples"].append(
                    {
                        "seq": record.seq,
                        "tick": record.tick,
                        "action": record.action_name,
                        "target_slot": record.target_slot,
                        "actor_slot": record.actor_slot,
                        "confirmed": bool(record.confirmed),
                        "resolution": record.resolution,
                        "evidence": dict(record.evidence),
                    }
                )
        for entry in result.values():
            fired = entry["fired"]
            entry["rate"] = round(entry["confirmed"] / fired, 4) if fired else 0.0
        return result

    report = summary


ACTION_CATALOG = [
    {"name": "movement", "category": "movement", "buttons": "", "description": "Left stick planar movement"},
    {"name": "sprint", "category": "movement", "buttons": "", "description": "Left stick + RT sprint"},
    {"name": "street_control", "category": "dribbling", "buttons": "", "description": "LT Street Ball Control close dribble/shield"},
    {"name": "stand_on_ball", "category": "dribbling", "buttons": "rthumb", "description": "Right-stick click stand on ball"},
    {"name": "short_pass", "category": "passing", "buttons": "A", "description": "Aimed lead ground pass (charged A)"},
    {"name": "through_pass", "category": "passing", "buttons": "Y", "description": "Lead through pass into open space (charged Y)"},
    {"name": "lob_pass", "category": "passing", "buttons": "X", "description": "Lofted pass over defenders (charged X)"},
    {"name": "flair_pass", "category": "passing", "buttons": "LB,A", "description": "Flair / nutmeg pass (LB+A)"},
    {"name": "give_and_go", "category": "passing", "buttons": "LB,A", "description": "One-two pass and sprint forward"},
    {"name": "flick_up", "category": "skills", "buttons": "RB", "description": "Flick ball up / juggle (RB)"},
    {"name": "shoot", "category": "shooting", "buttons": "B", "description": "Corner-aimed charged shot (B)"},
    {"name": "flair_shot", "category": "shooting", "buttons": "LB,B", "description": "Flair / finesse charged shot (LB+B)"},
    {"name": "ball_roll_left", "category": "skills", "buttons": "", "description": "Heading-relative right-stick ball roll left (+LT)"},
    {"name": "ball_roll_right", "category": "skills", "buttons": "", "description": "Heading-relative right-stick ball roll right (+LT)"},
    {"name": "stepover", "category": "skills", "buttons": "", "description": "Heading-relative right-stick stepover arc (+LT)"},
    {"name": "roulette", "category": "skills", "buttons": "", "description": "Heading-relative 360 right-stick roulette (+LT)"},
    {"name": "elastico", "category": "skills", "buttons": "", "description": "Heading-relative right-stick elastico (+LT)"},
    {"name": "heel_flick", "category": "skills", "buttons": "", "description": "Heading-relative right-stick heel flick (+LT)"},
    {"name": "jockey", "category": "defense", "buttons": "", "description": "Goal-side defensive jockey (LT)"},
    {"name": "contain_press", "category": "defense", "buttons": "A", "description": "Contain and press ball carrier"},
    {"name": "standing_tackle", "category": "defense", "buttons": "X", "description": "Timed standing tackle (X)"},
    {"name": "switch_defender", "category": "defense", "buttons": "LB", "description": "Switch active defender (LB)"},
    {"name": "rush_keeper", "category": "defense", "buttons": "Y", "description": "Rush goalkeeper off line (hold Y)"},
    {"name": "set_tactics", "category": "team", "buttons": "DPadUp", "description": "Switch team tactical mentality (DPad)"},
]
