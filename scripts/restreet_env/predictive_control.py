"""Design A4: Predictive & Speculative Pre-Aimed Control for ReStreet (30 Hz).

Pure-stdlib, drop-in replacement for ``restreet-duel.py:choose_continuous_action``.
Adds five capabilities over the memoryless, position-only baseline:

1. Exponentially-smoothed velocity estimator (``VelocityEstimator``) resilient to
   ``monotonic_ns`` jitter, sequence gaps, score changes, pauses, and phase resets.
2. Closed-form + wall-aware damped ball-interception solver (``solve_interception``).
3. Ray-segment passing-lane occlusion scorer and velocity-lead aim offset
   (``evaluate_pass_lane``, ``choose_best_pass_target``).
4. Speculative pre-aim during incoming ball travel (without premature button press).
5. Adidas Z5 wall-aware carry lane planner (preserving exact keeper distribution safety).

Coordinate convention matches ``scripts/restreet-duel.py``:
- Adidas Z5 world axes in feet: X and Z span the pitch, Y is height.
- Verified match bounds: side walls |Z| = 40.0 ft, end walls/goals |X| ~ 60.0-63.9 ft.
- Stick mapping: ``lx = -dx / norm``, ``ly = dz / norm`` (negate ``ly`` when ``flip_z``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# ---- Shared baseline constants (aligned with scripts/restreet-duel.py) ----
ONLY_PHASE = 12
NEAR_BALL = 6.0
SHOT_RANGE = 30.0
GOAL_X = 60.0
GOAL_Z = 0.0
SPRINT_RT = 0.85
TACKLE_RANGE = 3.0
PASS_RANGE = 30.0
PASS_AHEAD_MIN = 1.0
DEFENDER_PRESSURE = 4.0
OPEN_RADIUS = 3.0
KEEPER_OWN_GOAL_DEPTH = 20.0
KEEPER_BALL_MIN_HEIGHT = 1.5
KEEPER_BALL_MAX_HEIGHT = 6.0
KEEPER_CLOSE_XZ = 3.0
KEEPER_PASS_RANGE = 80.0
KEEPER_PULSE_PERIOD = 2

# ---- Adidas Z5 wall geometry (verified from 15,679-sample match log) ----
WALL_X = 63.0          # Playable end-wall bound (goal net at ~±65 ft)
WALL_Z = 40.0          # Side-wall glass bound (observed max |z| = 39.93 ft)
GOAL_HALF_WIDTH = 10.0 # Approximate goal-mouth half-width around z = 0
WALL_MARGIN = 4.5      # Soft interior buffer for carry lanes & lead clamping
WALL_RESTITUTION = 0.65

# ---- Velocity estimator parameters ----
SIM_HZ = 60.0                # Observed dt_ticks=2 -> mean 33.25 ms (~60 Hz ticks)
MIN_DT_S = 0.015             # Lower clamp for valid monotonic_ns dt
MAX_DT_S = 0.20              # Reset gap threshold
JITTER_REL_TOL = 0.25        # If |dt_mono - dt_tick|/dt_tick > 25%, prefer dt_tick
TAU_BALL_S = 0.055           # Fast EMA time constant for ball (kicks/bounces)
TAU_PLAYER_S = 0.085         # Smoother EMA time constant for players
MAX_PLAYER_SPEED = 24.0      # Physical player sprint clamp (ft/s; p99 = 21.44)
MAX_BALL_SPEED = 105.0       # Physical ball speed clamp (ft/s; max = 104.3)
MAX_PLAYER_TELEPORT = 45.0   # Reject raw single-step jumps above this speed (ft/s)
MAX_BALL_TELEPORT = 135.0    # Reject raw single-step ball teleports (ft/s)
BOUNCE_DOT_THRESHOLD = -0.35 # Snap EMA when ball reverses direction near a wall
BOUNCE_WALL_DIST = 3.5       # Distance from wall to enable bounce snap

# ---- Interception solver parameters ----
PLAYER_INTERCEPT_SPEED = 20.0  # Effective sprint closing speed (ft/s)
BALL_DRAG_PER_S = 0.85         # Ground/turf rolling drag factor per second
INTERCEPT_HORIZON_S = 1.8      # Max lookahead window (s)
MIN_LEAD_SPEED = 1.5           # Ignore tiny ball speeds when solving intercept

# ---- Passing-lane occlusion & lead-pass parameters ----
PASS_SPEED_FT_S = 42.0         # Nominal ground pass speed (ft/s)
MIN_FLIGHT_S = 0.08
MAX_FLIGHT_S = 1.2
LEAD_GAIN = 0.70               # Conservative velocity lead fraction
MAX_LEAD_FT = 6.0              # Cap lead offset to prevent over-leading cuts
MIN_LANE_CLEARANCE = 2.5       # Hard occlusion reject for outfield passes (ft)
OUTLET_MIN_FORWARD = -2.0      # Allow slight lateral/back outlet under heavy press
LANE_CLEARANCE_CAP = 10.0      # Saturating clearance reward (ft)

# ---- Speculative pre-aim parameters ----
PRE_AIM_DIST = 12.0            # Max active distance to begin pre-aiming (ft)
PRE_AIM_WINDOW_S = 0.55        # Max time-to-arrival to pre-aim (s)
PRE_AIM_LOCK_RADIUS = 2.8      # Must be within this radius of intercept point to pivot
PRE_AIM_MIN_CLOSE_SPEED = 1.5  # Min radial closing speed (ft/s) if not yet candidate

# ---- Carry lane planner parameters ----
CARRY_LOOKAHEAD_FT = 10.0
CARRY_ANGLES_RAD = (
    0.0, 0.35, -0.35, 0.72, -0.72, 1.15, -1.15, 1.65, -1.65
)
_CARRY_TRIG = tuple((math.cos(a), math.sin(a)) for a in CARRY_ANGLES_RAD)


def _axis(value: float) -> float:
    v = round(max(-1.0, min(1.0, value)), 4)
    return 0.0 if v == 0.0 else v


def _stick_to(px: float, pz: float, tx: float, tz: float, flip_z: bool) -> Tuple[float, float]:
    dx = tx - px
    dz = tz - pz
    norm = math.hypot(dx, dz)
    if norm <= 1e-9:
        return 0.0, 0.0
    lx = -dx / norm
    ly = -dz / norm if flip_z else dz / norm
    return _axis(lx), _axis(ly)


def _attack_x(team: int, home_attack: str) -> float:
    return 1.0 if (home_attack == "left") == (team == 0) else -1.0


def _clamp_interior(x: float, z: float, margin: float = WALL_MARGIN) -> Tuple[float, float]:
    """Clamp a pass-lead or target point inside Adidas Z5 safe interior."""
    max_x = GOAL_X - margin
    max_z = WALL_Z - margin
    cx = max(-max_x, min(max_x, x))
    cz = max(-max_z, min(max_z, z))
    return cx, cz


def reflect_ball_position(
    bx: float, bz: float, bvx: float, bvz: float, t: float
) -> Tuple[float, float, bool]:
    """Project ball position at time ``t`` with drag and Adidas Z5 wall reflection."""
    if t <= 0.0:
        return bx, bz, False
    # Exponential drag integral: integral_0^t exp(-k*s) ds = (1 - exp(-k*t)) / k
    k = BALL_DRAG_PER_S
    scale = (1.0 - math.exp(-k * t)) / k if k > 1e-6 else t
    x = bx + bvx * scale
    z = bz + bvz * scale
    bounced = False

    # Side walls (|z| <= WALL_Z)
    if z > WALL_Z:
        x_excess = z - WALL_Z
        z = WALL_Z - WALL_RESTITUTION * x_excess
        bounced = True
    elif z < -WALL_Z:
        x_excess = -WALL_Z - z
        z = -WALL_Z + WALL_RESTITUTION * x_excess
        bounced = True

    # End walls (|x| <= WALL_X; allow slightly deeper inside goal mouth)
    limit_x = WALL_X if abs(z) > GOAL_HALF_WIDTH else WALL_X + 2.0
    if x > limit_x:
        x = limit_x - WALL_RESTITUTION * (x - limit_x)
        bounced = True
    elif x < -limit_x:
        x = -limit_x + WALL_RESTITUTION * (-limit_x - x)
        bounced = True

    return (
        max(-WALL_X, min(WALL_X, x)),
        max(-WALL_Z, min(WALL_Z, z)),
        bounced,
    )


def _keeper_pose(team: int, sample: dict, attack_x: float) -> bool:
    """Held-ball geometry near the team's goal (matches restreet-duel.py exactly)."""
    slot = sample["active"][team]
    if (
        slot < 0
        or sample["handler"] != slot
        or sample["candidate_team"] != team
        or sample["candidate_slot"] != slot
    ):
        return False
    bx, by, bz = sample["ball"]
    for player, side, px, py, pz in sample["players"]:
        if player == slot and side == team:
            return (
                abs(px + attack_x * GOAL_X) <= KEEPER_OWN_GOAL_DEPTH
                and KEEPER_BALL_MIN_HEIGHT <= by <= KEEPER_BALL_MAX_HEIGHT
                and math.hypot(px - bx, pz - bz) <= KEEPER_CLOSE_XZ
                and math.dist((px, py, pz), (bx, by, bz)) <= NEAR_BALL
            )
    return False


def _baseline_open_forward_target(
    active_slot: int,
    origin: Tuple[float, float, float],
    players: Dict[int, Tuple[float, float, float]],
    opponents: List[Tuple[float, float, float]],
    attack_x: float,
    max_range: float,
) -> Optional[Tuple[int, Tuple[float, float, float]]]:
    """Exact baseline target selection used as safety fallback for keepers."""
    px = origin[0]
    target_slot = None
    target_pos = None
    target_distance = None
    for slot, pos in players.items():
        if slot == active_slot:
            continue
        if attack_x * (pos[0] - px) <= PASS_AHEAD_MIN:
            continue
        distance = math.dist(origin, pos)
        if distance > max_range:
            continue
        if min(math.dist(pos, opp) for opp in opponents) < OPEN_RADIUS:
            continue
        if target_pos is None or distance < target_distance:
            target_slot, target_pos, target_distance = slot, pos, distance
    if target_slot is None:
        return None
    return target_slot, target_pos


def point_to_segment_distance(
    px: float, pz: float, ax: float, az: float, bx: float, bz: float
) -> Tuple[float, float]:
    """Return ``(perp_distance, param_s)`` from point P to segment A->B."""
    abx = bx - ax
    abz = bz - az
    ab2 = abx * abx + abz * abz
    if ab2 <= 1e-12:
        return math.hypot(px - ax, pz - az), 0.0
    s = ((px - ax) * abx + (pz - az) * abz) / ab2
    if s < 0.0:
        s = 0.0
    elif s > 1.0:
        s = 1.0
    cx = ax + s * abx
    cz = az + s * abz
    return math.hypot(px - cx, pz - cz), s


@dataclass
class EstimatorStats:
    updates: int = 0
    resets: int = 0
    jitter_clamps: int = 0
    ball_bounces_snapped: int = 0
    player_spikes_rejected: int = 0
    ball_spikes_rejected: int = 0


class VelocityEstimator:
    """Time-aware exponentially-smoothed velocity filter for ball and 10 players.

    Handles ``monotonic_ns`` jitter by validating ``dt_mono`` against ``dt_tick / 60 Hz``
    and resets cleanly on phase changes, pauses, score changes, sequence gaps, or
    non-monotonic timestamps.
    """

    def __init__(
        self,
        tau_ball: float = TAU_BALL_S,
        tau_player: float = TAU_PLAYER_S,
    ) -> None:
        self.tau_ball = tau_ball
        self.tau_player = tau_player
        self.stats = EstimatorStats()
        self.reset(count_reset=False)

    def reset(self, count_reset: bool = True) -> None:
        if count_reset:
            self.stats.resets += 1
        self._seq: Optional[int] = None
        self._mono_ns: Optional[int] = None
        self._tick: Optional[int] = None
        self._phase: Optional[int] = None
        self._score: Optional[Tuple[int, int]] = None
        self._ball_pos: Optional[Tuple[float, float, float]] = None
        self.ball_vel: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._player_pos: Dict[Tuple[int, int], Tuple[float, float]] = {}
        self.player_vel: Dict[Tuple[int, int], Tuple[float, float]] = {}
        self.last_dt_s: float = 0.0

    def update(self, sample: dict) -> float:
        """Ingest one snapshot and return effective ``dt`` used (0.0 on reset/seed)."""
        phase = sample.get("phase")
        paused = sample.get("paused", 0)
        seq = sample.get("seq")
        mono_ns = sample.get("monotonic_ns")
        tick = sample.get("tick")
        raw_score = sample.get("score")
        score = (int(raw_score[0]), int(raw_score[1])) if raw_score is not None else None
        raw_ball = sample["ball"]
        bx, by, bz = float(raw_ball[0]), float(raw_ball[1]), float(raw_ball[2])
        raw_players = sample["players"]

        if phase != ONLY_PHASE or paused != 0:
            if self._seq is not None:
                self.reset()
            return 0.0

        # Idempotent if called twice for the same sequence (e.g. team 0 then team 1)
        if self._seq is not None and seq == self._seq:
            return self.last_dt_s

        need_reset = (
            self._seq is None
            or self._phase != phase
            or self._score != score
            or seq <= self._seq
            or seq - self._seq > 2
            or mono_ns <= self._mono_ns
            or tick <= self._tick
        )

        dt_eff = 0.0
        if not need_reset:
            dt_mono = (mono_ns - self._mono_ns) * 1e-9
            dt_tick = (tick - self._tick) / SIM_HZ
            if dt_mono <= 0.0 or dt_mono > MAX_DT_S:
                need_reset = True
            else:
                if dt_tick > 0.0 and (
                    dt_mono < MIN_DT_S
                    or abs(dt_mono - dt_tick) / dt_tick > JITTER_REL_TOL
                ):
                    dt_eff = dt_tick
                    self.stats.jitter_clamps += 1
                else:
                    dt_eff = dt_mono if dt_mono >= MIN_DT_S else MIN_DT_S

        if need_reset:
            if self._seq is not None:
                self.stats.resets += 1
            self._ball_pos = (bx, by, bz)
            self.ball_vel = (0.0, 0.0, 0.0)
            self._player_pos = {
                (int(row_team), int(slot)): (float(x), float(z))
                for slot, row_team, x, _y, z in raw_players
            }
            self.player_vel = {key: (0.0, 0.0) for key in self._player_pos}
            self._seq = seq
            self._mono_ns = mono_ns
            self._tick = tick
            self._phase = phase
            self._score = score
            self.last_dt_s = 0.0
            self.stats.updates += 1
            return 0.0

        # ---- Update ball velocity ----
        alpha_ball = 1.0 if self.last_dt_s == 0.0 else (1.0 - math.exp(-dt_eff / self.tau_ball))
        pbx, pby, pbz = self._ball_pos  # type: ignore[misc]
        rvx = (bx - pbx) / dt_eff
        rvy = (by - pby) / dt_eff
        rvz = (bz - pbz) / dt_eff
        raw_bspeed = math.hypot(rvx, rvz)

        if raw_bspeed > MAX_BALL_TELEPORT:
            self.stats.ball_spikes_rejected += 1
        else:
            if raw_bspeed > MAX_BALL_SPEED:
                scale = MAX_BALL_SPEED / raw_bspeed
                rvx *= scale
                rvz *= scale
            obvx, obvy, obvz = self.ball_vel
            old_spd = math.hypot(obvx, obvz)
            # Snap on sharp wall rebound instead of smearing velocity through EMA lag
            near_wall = (
                abs(bx) >= WALL_X - BOUNCE_WALL_DIST
                or abs(bz) >= WALL_Z - BOUNCE_WALL_DIST
            )
            if near_wall and old_spd > 4.0 and raw_bspeed > 4.0:
                dot_norm = (obvx * rvx + obvz * rvz) / (old_spd * min(raw_bspeed, MAX_BALL_SPEED))
                if dot_norm < BOUNCE_DOT_THRESHOLD:
                    alpha_ball = 1.0
                    self.stats.ball_bounces_snapped += 1
            nbvx = obvx + alpha_ball * (rvx - obvx)
            nbvy = obvy + alpha_ball * (rvy - obvy)
            nbvz = obvz + alpha_ball * (rvz - obvz)
            self.ball_vel = (nbvx, nbvy, nbvz)

        self._ball_pos = (bx, by, bz)

        # ---- Update player velocities ----
        alpha_p = 1.0 if self.last_dt_s == 0.0 else (1.0 - math.exp(-dt_eff / self.tau_player))
        new_ppos: Dict[Tuple[int, int], Tuple[float, float]] = {}
        new_pvel: Dict[Tuple[int, int], Tuple[float, float]] = {}
        for slot, row_team, x, _y, z in raw_players:
            key = (int(row_team), int(slot))
            fx, fz = float(x), float(z)
            new_ppos[key] = (fx, fz)
            prev = self._player_pos.get(key)
            if prev is None:
                new_pvel[key] = (0.0, 0.0)
                continue
            pvx = (fx - prev[0]) / dt_eff
            pvz = (fz - prev[1]) / dt_eff
            pspd = math.hypot(pvx, pvz)
            if pspd > MAX_PLAYER_TELEPORT:
                self.stats.player_spikes_rejected += 1
                new_pvel[key] = self.player_vel.get(key, (0.0, 0.0))
                continue
            if pspd > MAX_PLAYER_SPEED:
                scale = MAX_PLAYER_SPEED / pspd
                pvx *= scale
                pvz *= scale
            ovx, ovz = self.player_vel.get(key, (0.0, 0.0))
            new_pvel[key] = (
                ovx + alpha_p * (pvx - ovx),
                ovz + alpha_p * (pvz - ovz),
            )
        self._player_pos = new_ppos
        self.player_vel = new_pvel

        self._seq = seq
        self._mono_ns = mono_ns
        self._tick = tick
        self._phase = phase
        self._score = score
        self.last_dt_s = dt_eff
        self.stats.updates += 1
        return dt_eff

    def get_player_vel(self, team: int, slot: int) -> Tuple[float, float]:
        return self.player_vel.get((team, slot), (0.0, 0.0))


@dataclass(frozen=True)
class InterceptSolution:
    ix: float
    iz: float
    t_intercept: float
    bounced: bool
    reachable: bool


def solve_interception(
    px: float,
    pz: float,
    bx: float,
    bz: float,
    bvx: float,
    bvz: float,
    player_speed: float = PLAYER_INTERCEPT_SPEED,
    horizon_s: float = INTERCEPT_HORIZON_S,
) -> InterceptSolution:
    """Solve earliest player-ball interception time with wall reflection & drag.

    Starts from the closed-form quadratic ``||(b + v_b t) - p||^2 = (v_p t)^2``,
    then applies two fixed-point refinements using damped wall-reflected ball motion.
    """
    bspeed = math.hypot(bvx, bvz)
    rx = bx - px
    rz = bz - pz
    r2 = rx * rx + rz * rz
    dist = math.sqrt(r2)
    if dist <= 0.35:
        return InterceptSolution(bx, bz, 0.0, False, True)
    if bspeed < MIN_LEAD_SPEED:
        t = min(horizon_s, dist / max(player_speed, 1e-6))
        return InterceptSolution(bx, bz, t, False, dist <= player_speed * horizon_s)

    # Closed-form constant-velocity quadratic: a t^2 + b t + c = 0
    a = bvx * bvx + bvz * bvz - player_speed * player_speed
    b_half = rx * bvx + rz * bvz
    c = r2
    t_lin: Optional[float] = None
    if abs(a) < 1e-6:
        if b_half < -1e-6:
            t_cand = -c / (2.0 * b_half)
            if 0.0 <= t_cand <= horizon_s:
                t_lin = t_cand
    else:
        disc = b_half * b_half - a * c
        if disc >= 0.0:
            sqrt_d = math.sqrt(disc)
            t1 = (-b_half - sqrt_d) / a
            t2 = (-b_half + sqrt_d) / a
            candidates = [t for t in (t1, t2) if 0.0 <= t <= horizon_s]
            if candidates:
                t_lin = min(candidates)

    if t_lin is None:
        # Check if a wall rebound brings the ball back into reachable range
        best_bounce: Optional[InterceptSolution] = None
        for t_probe in (0.20, 0.40, 0.65, 0.95, 1.30, 1.65):
            if t_probe > horizon_s:
                break
            qx, qz, qb = reflect_ball_position(bx, bz, bvx, bvz, t_probe)
            if not qb:
                continue
            dq = math.hypot(qx - px, qz - pz)
            if dq <= player_speed * t_probe:
                best_bounce = InterceptSolution(qx, qz, t_probe, True, True)
                break
        if best_bounce is not None:
            return best_bounce
        # Closest approach within horizon when ball outruns player
        vv = bvx * bvx + bvz * bvz
        t_closest = max(0.0, min(horizon_s, -(rx * bvx + rz * bvz) / max(vv, 1e-6)))
        ix, iz, bounced = reflect_ball_position(bx, bz, bvx, bvz, t_closest)
        reachable = math.hypot(ix - px, iz - pz) <= player_speed * max(t_closest, 1e-6)
        return InterceptSolution(ix, iz, t_closest, bounced, reachable)

    # Refine t with damped, wall-reflected ball trajectory (2 fast iterations)
    t_est = t_lin
    ix, iz, bounced = reflect_ball_position(bx, bz, bvx, bvz, t_est)
    for _ in range(2):
        d = math.hypot(ix - px, iz - pz)
        t_new = max(0.0, min(horizon_s, d / max(player_speed, 1e-6)))
        t_est = 0.5 * (t_est + t_new)
        ix, iz, bounced = reflect_ball_position(bx, bz, bvx, bvz, t_est)
    d_final = math.hypot(ix - px, iz - pz)
    return InterceptSolution(
        ix, iz, t_est, bounced, d_final <= player_speed * horizon_s
    )


@dataclass(frozen=True)
class PassOption:
    slot: int
    raw_x: float
    raw_z: float
    aim_x: float
    aim_z: float
    lead_offset_ft: float
    flight_time_s: float
    min_clearance: float
    receiver_open: float
    forward_gain: float
    score: float
    occluded: bool


def evaluate_pass_lane(
    origin_x: float,
    origin_z: float,
    slot: int,
    tx: float,
    tz: float,
    tvx: float,
    tvz: float,
    opponents: List[Tuple[float, float, float, float]],  # (ox, oz, ovx, ovz)
    attack_x: float,
    min_clearance_thresh: float = MIN_LANE_CLEARANCE,
) -> PassOption:
    """Evaluate a pass lane using ray-segment occlusion and velocity-lead aiming."""
    base_dist = math.hypot(tx - origin_x, tz - origin_z)
    flight_t = max(MIN_FLIGHT_S, min(MAX_FLIGHT_S, base_dist / PASS_SPEED_FT_S))

    # Lead moving teammate, capped and clamped inside Adidas Z5 safe interior
    dlx = tvx * flight_t * LEAD_GAIN
    dlz = tvz * flight_t * LEAD_GAIN
    lead_mag = math.hypot(dlx, dlz)
    if lead_mag > MAX_LEAD_FT:
        scale = MAX_LEAD_FT / lead_mag
        dlx *= scale
        dlz *= scale
        lead_mag = MAX_LEAD_FT
    aim_x, aim_z = _clamp_interior(tx + dlx, tz + dlz)
    lead_mag = math.hypot(aim_x - tx, aim_z - tz)

    # Check ray-segment occlusion against both current and mid-flight opponent positions
    mid_t = 0.5 * flight_t
    min_clear = 999.0
    receiver_open = 999.0
    for ox, oz, ovx, ovz in opponents:
        d_now, _ = point_to_segment_distance(ox, oz, origin_x, origin_z, aim_x, aim_z)
        if d_now < min_clear:
            min_clear = d_now
        px_mid = ox + ovx * mid_t
        pz_mid = oz + ovz * mid_t
        d_mid, _ = point_to_segment_distance(
            px_mid, pz_mid, origin_x, origin_z, aim_x, aim_z
        )
        if d_mid < min_clear:
            min_clear = d_mid
        d_recv = math.hypot(aim_x - ox, aim_z - oz)
        if d_recv < receiver_open:
            receiver_open = d_recv

    occluded = min_clear < min_clearance_thresh
    forward_gain = attack_x * (aim_x - origin_x)

    # Smooth utility score: strongly favor clear lanes, forward gain, openness, crisp range
    clear_term = min(min_clear, LANE_CLEARANCE_CAP) / LANE_CLEARANCE_CAP
    open_term = min(receiver_open, 10.0) / 10.0
    fwd_term = max(-0.5, min(1.5, forward_gain / 18.0))
    # Prefer crisp 8-22 ft passes over hospital passes (<5 ft) or Hail Marys (>28 ft)
    dist = math.hypot(aim_x - origin_x, aim_z - origin_z)
    dist_penalty = 0.0
    if dist < 5.0:
        dist_penalty = 0.35 * (5.0 - dist) / 5.0
    elif dist > 24.0:
        dist_penalty = 0.25 * (dist - 24.0) / 12.0
    score = 1.8 * clear_term + 1.0 * open_term + 0.9 * fwd_term - dist_penalty
    if occluded:
        score -= 3.0

    return PassOption(
        slot=slot,
        raw_x=tx,
        raw_z=tz,
        aim_x=aim_x,
        aim_z=aim_z,
        lead_offset_ft=lead_mag,
        flight_time_s=flight_t,
        min_clearance=min_clear,
        receiver_open=receiver_open,
        forward_gain=forward_gain,
        score=score,
        occluded=occluded,
    )


def choose_best_pass_target(
    active_slot: int,
    px: float,
    pz: float,
    players: Dict[int, Tuple[float, float, float]],
    player_vels: Dict[Tuple[int, int], Tuple[float, float]],
    opponents_pv: List[Tuple[float, float, float, float]],
    team: int,
    attack_x: float,
    max_range: float,
    min_forward: float = PASS_AHEAD_MIN,
    allow_occluded_fallback: bool = False,
) -> Optional[PassOption]:
    """Select the best occlusion-checked, lead-aimed pass option."""
    best_open: Optional[PassOption] = None
    best_any: Optional[PassOption] = None
    for slot, pos in players.items():
        if slot == active_slot:
            continue
        tx, _ty, tz = pos
        if attack_x * (tx - px) <= min_forward:
            continue
        dist = math.hypot(tx - px, tz - pz)
        if dist > max_range:
            continue
        tvx, tvz = player_vels.get((team, slot), (0.0, 0.0))
        opt = evaluate_pass_lane(
            px, pz, slot, tx, tz, tvx, tvz, opponents_pv, attack_x
        )
        if opt.receiver_open < OPEN_RADIUS and not allow_occluded_fallback:
            continue
        if best_any is None or opt.min_clearance > best_any.min_clearance:
            best_any = opt
        if not opt.occluded:
            if best_open is None or opt.score > best_open.score:
                best_open = opt
    if best_open is not None:
        return best_open
    if allow_occluded_fallback:
        return best_any
    return None


def wall_distance(px: float, pz: float, attack_x: float) -> float:
    """Minimum distance to Adidas Z5 side walls or end walls (outside goal mouth)."""
    d_side = WALL_Z - abs(pz)
    if abs(pz) <= GOAL_HALF_WIDTH:
        # Goal mouth is open on the attacking end wall
        if attack_x * px > 0.0:
            return d_side
    d_end = GOAL_X - abs(px)
    return min(d_side, d_end)


def choose_carry_target(
    px: float,
    pz: float,
    attack_x: float,
    opponents_pv: List[Tuple[float, float, float, float]],
    lookahead_ft: float = CARRY_LOOKAHEAD_FT,
) -> Tuple[float, float]:
    """Choose a wall-aware, defender-evading forward carry target on Adidas Z5."""
    gx = attack_x * GOAL_X
    gz = GOAL_Z
    gdx = gx - px
    gdz = gz - pz
    gnorm = math.hypot(gdx, gdz)
    if gnorm <= 1e-6:
        ux0, uz0 = attack_x, 0.0
    else:
        ux0, uz0 = gdx / gnorm, gdz / gnorm

    best_score = -1e9
    best_tx = gx
    best_tz = gz
    for ca, sa in _CARRY_TRIG:
        ux = ux0 * ca - uz0 * sa
        uz = ux0 * sa + uz0 * ca
        tx = px + ux * lookahead_ft
        tz = pz + uz * lookahead_ft

        # Goal progression
        score = 1.2 * (ux * ux0 + uz * uz0)

        # Wall clearance penalty: steer inside away from side glass and end walls
        side_clear = WALL_Z - abs(tz)
        if side_clear < WALL_MARGIN:
            pen = (WALL_MARGIN - side_clear) / WALL_MARGIN
            score -= 2.2 * pen * pen
        end_clear = GOAL_X - abs(tx)
        if abs(tz) > GOAL_HALF_WIDTH and end_clear < WALL_MARGIN:
            pen = (WALL_MARGIN - end_clear) / WALL_MARGIN
            score -= 2.2 * pen * pen

        # Defender avoidance along projected carry ray
        min_opp = 999.0
        for ox, oz, ovx, ovz in opponents_pv:
            d, _ = point_to_segment_distance(
                ox + ovx * 0.25, oz + ovz * 0.25, px, pz, tx, tz
            )
            if d < min_opp:
                min_opp = d
        if min_opp < 6.0:
            pen = (6.0 - min_opp) / 6.0
            score -= 1.8 * pen * pen

        if score > best_score:
            best_score = score
            best_tx = tx
            best_tz = tz

    return best_tx, best_tz


@dataclass
class TickDebug:
    mode: str = "chase"           # chase | pre_aim | carry | pass | shot | tackle | keeper_pass | keeper_hold
    intercept: Optional[InterceptSolution] = None
    pass_option: Optional[PassOption] = None
    pre_aimed: bool = False
    wall_dist: float = 0.0
    aim_x: float = 0.0
    aim_z: float = 0.0


class PredictiveController:
    """Stateful 30 Hz controller implementing Design A4."""

    def __init__(self, team_specific_estimators: bool = False) -> None:
        self.estimator = VelocityEstimator()
        self.last_debug: Dict[int, TickDebug] = {}
        self._team_specific = team_specific_estimators
        self._estimators: Dict[int, VelocityEstimator] = {}

    def reset(self) -> None:
        self.estimator.reset(count_reset=False)
        for est in self._estimators.values():
            est.reset(count_reset=False)
        self.last_debug.clear()

    def _get_estimator(self, team: int) -> VelocityEstimator:
        if not self._team_specific:
            return self.estimator
        est = self._estimators.get(team)
        if est is None:
            est = VelocityEstimator()
            self._estimators[team] = est
        return est

    def choose_action(
        self,
        team: int,
        sample: dict,
        home_attack: str,
        flip_z: bool,
        step: int,
    ) -> dict:
        """Drop-in replacement for ``choose_continuous_action``."""
        est = self._get_estimator(team)
        est.update(sample)

        players: Dict[int, Tuple[float, float, float]] = {}
        opponents: List[Tuple[float, float, float]] = []
        opponents_pv: List[Tuple[float, float, float, float]] = []
        for slot, row_team, x, y, z in sample["players"]:
            fx, fy, fz = float(x), float(y), float(z)
            if row_team == team:
                players[slot] = (fx, fy, fz)
            else:
                opponents.append((fx, fy, fz))
                ovx, ovz = est.get_player_vel(row_team, slot)
                opponents_pv.append((fx, fz, ovx, ovz))

        active_slot = sample["active"][team]
        px, py, pz = players[active_slot]
        pvx, pvz = est.get_player_vel(team, active_slot)
        bx, by, bz = (float(v) for v in sample["ball"])
        bvx, _bvy, bvz = est.ball_vel

        active_dist = math.hypot(px - bx, pz - bz)
        active_dist_3d = math.dist((px, py, pz), (bx, by, bz))
        nearest_slot = min(
            players,
            key=lambda s: math.dist(players[s], (bx, by, bz)),
        )
        team_ball_dist = math.dist(players[nearest_slot], (bx, by, bz))
        opp_ball_dist = min(math.dist(o, (bx, by, bz)) for o in opponents)

        attack_x = _attack_x(team, home_attack)
        goal_x, goal_z = attack_x * GOAL_X, GOAL_Z
        goal_dist = math.hypot(goal_x - px, goal_z - pz)
        wdist = wall_distance(px, pz, attack_x)

        defending_close = active_dist_3d <= TACKLE_RANGE and (
            sample["candidate_team"] == 1 - team or opp_ball_dist < team_ball_dist
        )
        carrying = nearest_slot == active_slot and active_dist_3d <= NEAR_BALL

        # 1. Close defending tackle (intercept short lead for moving ball)
        if defending_close:
            sol = solve_interception(px, pz, bx, bz, bvx, bvz, horizon_s=0.35)
            lx, ly = _stick_to(px, pz, sol.ix, sol.iz, flip_z)
            self.last_debug[team] = TickDebug(
                mode="tackle", intercept=sol, wall_dist=wdist, aim_x=sol.ix, aim_z=sol.iz
            )
            return {"lx": lx, "ly": ly, "buttons": "X", "rt": 0.0}

        # 2. Carrying / keeper / pass / shot / wall-aware carry lane
        if carrying:
            # 2a. Keeper distribution safety: preserve pulse cadence, rt=0.0, fallback
            if _keeper_pose(team, sample, attack_x):
                keeper_opt = choose_best_pass_target(
                    active_slot, px, pz, players, est.player_vel, opponents_pv,
                    team, attack_x, KEEPER_PASS_RANGE,
                    min_forward=PASS_AHEAD_MIN,
                    allow_occluded_fallback=True,
                )
                if keeper_opt is not None:
                    lx, ly = _stick_to(px, pz, keeper_opt.aim_x, keeper_opt.aim_z, flip_z)
                    buttons = "A" if step % KEEPER_PULSE_PERIOD == 0 else ""
                    self.last_debug[team] = TickDebug(
                        mode="keeper_pass" if buttons == "A" else "keeper_hold",
                        pass_option=keeper_opt,
                        wall_dist=wdist,
                        aim_x=keeper_opt.aim_x,
                        aim_z=keeper_opt.aim_z,
                    )
                    return {"lx": lx, "ly": ly, "buttons": buttons, "rt": 0.0}
                # Fallback to exact baseline open target if needed
                base_kp = _baseline_open_forward_target(
                    active_slot, (px, py, pz), players, opponents, attack_x, KEEPER_PASS_RANGE
                )
                if base_kp is not None:
                    _bslot, (tx, _ty, tz) = base_kp
                    lx, ly = _stick_to(px, pz, tx, tz, flip_z)
                    buttons = "A" if step % KEEPER_PULSE_PERIOD == 0 else ""
                    self.last_debug[team] = TickDebug(
                        mode="keeper_pass" if buttons == "A" else "keeper_hold",
                        wall_dist=wdist, aim_x=tx, aim_z=tz,
                    )
                    return {"lx": lx, "ly": ly, "buttons": buttons, "rt": 0.0}

            # 2b. Outfield pass under pressure (ray-segment occlusion + lead aim)
            defender_dist = min(math.hypot(ox - px, oz - pz) for ox, oz, _vx, _vz in opponents_pv)
            pass_opt = choose_best_pass_target(
                active_slot, px, pz, players, est.player_vel, opponents_pv,
                team, attack_x, PASS_RANGE,
                min_forward=PASS_AHEAD_MIN,
                allow_occluded_fallback=False,
            )
            if pass_opt is None and defender_dist <= DEFENDER_PRESSURE:
                # Lateral/safe outlet pass when pinned by a defender
                pass_opt = choose_best_pass_target(
                    active_slot, px, pz, players, est.player_vel, opponents_pv,
                    team, attack_x, PASS_RANGE,
                    min_forward=OUTLET_MIN_FORWARD,
                    allow_occluded_fallback=False,
                )

            shot_ready = (
                active_dist_3d <= NEAR_BALL
                and goal_dist <= SHOT_RANGE
                and sample["candidate_team"] == team
                and sample["candidate_slot"] == active_slot
            )
            if defender_dist <= DEFENDER_PRESSURE and pass_opt is not None:
                lx, ly = _stick_to(px, pz, pass_opt.aim_x, pass_opt.aim_z, flip_z)
                self.last_debug[team] = TickDebug(
                    mode="pass", pass_option=pass_opt, wall_dist=wdist,
                    aim_x=pass_opt.aim_x, aim_z=pass_opt.aim_z,
                )
                return {"lx": lx, "ly": ly, "buttons": "A", "rt": SPRINT_RT}

            if shot_ready:
                # Subtle shot aim away from nearest goalkeeper/defender blocking center
                lx, ly = _stick_to(px, pz, goal_x, goal_z, flip_z)
                self.last_debug[team] = TickDebug(
                    mode="shot", wall_dist=wdist, aim_x=goal_x, aim_z=goal_z
                )
                return {"lx": lx, "ly": ly, "buttons": "B", "rt": SPRINT_RT}

            # Wall-aware open carry lane
            cx, cz = choose_carry_target(px, pz, attack_x, opponents_pv)
            lx, ly = _stick_to(px, pz, cx, cz, flip_z)
            self.last_debug[team] = TickDebug(
                mode="carry", pass_option=pass_opt, wall_dist=wdist, aim_x=cx, aim_z=cz
            )
            return {"lx": lx, "ly": ly, "buttons": "", "rt": SPRINT_RT}

        # 3. Off-ball: interception solver + speculative pre-aim on incoming ball
        sol = solve_interception(px, pz, bx, bz, bvx, bvz)
        is_candidate = (
            sample["candidate_team"] == team
            and sample["candidate_slot"] == active_slot
        )
        if active_dist > 1e-6:
            closing_speed = -((bx - px) * (bvx - pvx) + (bz - pz) * (bvz - pvz)) / active_dist
        else:
            closing_speed = 0.0
        intercept_dist = math.hypot(sol.ix - px, sol.iz - pz)
        # Also detect a ball traveling directly onto the player's line so they
        # can hold position, cushion the touch, and pre-aim while the ball arrives.
        bspeed2 = bvx * bvx + bvz * bvz
        on_ball_line = False
        if bspeed2 > MIN_LEAD_SPEED * MIN_LEAD_SPEED:
            rx_b, rz_b = px - bx, pz - bz
            t_pass = (rx_b * bvx + rz_b * bvz) / bspeed2
            if 0.0 < t_pass <= PRE_AIM_WINDOW_S:
                d_perp = math.hypot(px - (bx + bvx * t_pass), pz - (bz + bvz * t_pass))
                if d_perp <= PRE_AIM_LOCK_RADIUS:
                    on_ball_line = True

        should_pre_aim = (
            active_dist <= PRE_AIM_DIST
            and (is_candidate or closing_speed >= PRE_AIM_MIN_CLOSE_SPEED)
            and (
                (sol.t_intercept <= PRE_AIM_WINDOW_S and intercept_dist <= PRE_AIM_LOCK_RADIUS)
                or on_ball_line
            )
        )
        if should_pre_aim:
            defender_dist = min(math.hypot(ox - px, oz - pz) for ox, oz, _vx, _vz in opponents_pv)
            pass_opt = choose_best_pass_target(
                active_slot, px, pz, players, est.player_vel, opponents_pv,
                team, attack_x, PASS_RANGE,
                min_forward=PASS_AHEAD_MIN,
                allow_occluded_fallback=False,
            )
            if defender_dist <= DEFENDER_PRESSURE + 1.5 and pass_opt is not None:
                tx, tz = pass_opt.aim_x, pass_opt.aim_z
            elif goal_dist <= SHOT_RANGE:
                tx, tz = goal_x, goal_z
            else:
                tx, tz = choose_carry_target(px, pz, attack_x, opponents_pv)
            lx, ly = _stick_to(px, pz, tx, tz, flip_z)
            self.last_debug[team] = TickDebug(
                mode="pre_aim", intercept=sol, pass_option=pass_opt,
                pre_aimed=True, wall_dist=wdist, aim_x=tx, aim_z=tz,
            )
            return {"lx": lx, "ly": ly, "buttons": "", "rt": 0.0}

        # Chase predicted intercept point (clamped inside Adidas Z5 bounds)
        lx, ly = _stick_to(px, pz, sol.ix, sol.iz, flip_z)
        self.last_debug[team] = TickDebug(
            mode="chase", intercept=sol, pre_aimed=False,
            wall_dist=wdist, aim_x=sol.ix, aim_z=sol.iz,
        )
        return {"lx": lx, "ly": ly, "buttons": "", "rt": SPRINT_RT}


# Convenience module-level controller for functional drop-in use
_DEFAULT_CONTROLLER = PredictiveController()


def reset_default_controller() -> None:
    _DEFAULT_CONTROLLER.reset()


def choose_predictive_action(
    team: int, sample: dict, home_attack: str, flip_z: bool, step: int
) -> dict:
    """Module-level drop-in signature matching ``choose_continuous_action``."""
    return _DEFAULT_CONTROLLER.choose_action(team, sample, home_attack, flip_z, step)
