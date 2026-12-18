#!/usr/bin/env python3
"""Google Gemini Decisions adapter and tactical input formatters for FIFA Street.

Pure Python 3.9+ with no third-party dependencies. Supports the official
``google.genai`` Decisions API client when installed and a stdlib urllib REST
fallback otherwise. The ``mock`` mode returns the exact Decisions API response
schema and never reads API-key environment variables.
"""

from __future__ import annotations

import base64
import json
import math
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


MODELS = ("gemini-decision-2", "gemini-decision-1")
DEFAULT_MODEL = "gemini-decision-2"
DEFAULT_REST_ENDPOINT_TEMPLATE = (
    "https://generativelanguage.googleapis.com/v1beta/decisions"
)

GOAL_X = 60.0
GOAL_Z = 0.0
NEAR_BALL = 6.0
SHOT_RANGE = 30.0
PASS_RANGE = 30.0
PASS_AHEAD_MIN = 1.0
DEFENDER_PRESSURE = 4.0
OPEN_RADIUS = 3.0
TACKLE_RANGE = 3.0
KEEPER_OWN_GOAL_DEPTH = 20.0
KEEPER_BALL_MIN_HEIGHT = 1.5
KEEPER_BALL_MAX_HEIGHT = 6.0
KEEPER_CLOSE_XZ = 3.0
KEEPER_PASS_RANGE = 80.0
SPRINT_RT = 0.85

CONFIDENCE_GATE = 0.60
FALLBACK_CONFIDENCE_GATE = 0.50
CONTROL_GATE = 0.35
CONTROL_CONFIDENCE_GATE = 0.65

DECISION_INTERVAL_S = 0.2
MATCH_SECONDS = 360.0
DECISIONS_PER_MATCH = int(round(MATCH_SECONDS / DECISION_INTERVAL_S))
USD_PER_MILLION_INPUT_TOKENS = 0.10
CHARS_PER_TOKEN = 4.0
MAX_QUESTION_KEYS = 64

IMAGE_TOKEN_ESTIMATES = {
    "low": 258,
    "medium": 516,
    "high": 1032,
    "ultra_high": 2064,
}

ACTION_DESCRIPTIONS = {
    "pass": "Pass to a teammate with A; favor an open forward lane and safe angle.",
    "shoot": "Strike at goal now with B from shooting range.",
    "carry": "Dribble toward goal into space with the stick; keep the ball and advance.",
    "shield": "Protect the ball by turning away from the nearest defender; no button press.",
    "tackle": "Challenge the ball carrier now with X.",
    "contain": "Jockey and stay goal-side without committing to a tackle.",
    "keeper_pass": "Keeper distributes quickly with A to an open forward teammate.",
    "hold": "Keeper keeps possession briefly and does not pass yet.",
    "clear": "Keeper clears the ball safely upfield with A.",
    "chase": "Chase the loose ball at sprint speed.",
}
ACTION_FALLBACK_DESCRIPTIONS = {
    "pass": "Fallback pass to an open teammate if the primary action closes.",
    "shoot": "Fallback shot if the primary action closes.",
    "carry": "Fallback carry into space if the primary action closes.",
    "shield": "Fallback shield: turn away from pressure and keep the ball.",
    "tackle": "Fallback challenge if the ball remains reachable.",
    "contain": "Fallback contain: jockey safely without committing.",
    "keeper_pass": "Fallback quick keeper distribution if the primary closes.",
    "hold": "Fallback keep possession briefly.",
    "clear": "Fallback safe clearance.",
    "chase": "Fallback chase the loose ball.",
}
CONTROL_ACTIONS = {"pass", "shoot", "carry", "shield", "keeper_pass", "clear"}
LEGAL_ACTION_ORDER = (
    "pass",
    "shoot",
    "carry",
    "shield",
    "tackle",
    "contain",
    "keeper_pass",
    "hold",
    "clear",
    "chase",
)
SITUATION_ORDER = (
    "kickoff",
    "open_attack",
    "pressured_carry",
    "shooting_zone",
    "keeper_hold",
    "defending_tackle",
    "chasing",
)
OPTION_QUALITY_CRITERIA = [
    "Poor: no safe option, high turnover or foul risk.",
    "Limited: only a low-value safe action.",
    "Good: a clear positive action such as an open pass, clean tackle, or quality shot chance.",
    "Excellent: immediate goal-scoring or ball-winning chance.",
]


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _round(value: float, digits: int = 1) -> float:
    result = round(float(value), digits)
    return 0.0 if result == 0.0 else result


def _axis(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    value = _clamp(value, -1.0, 1.0)
    return 0.0 if value == 0.0 else value


def attack_x(team: int, home_attack: str = "left") -> float:
    if home_attack not in ("left", "right"):
        raise ValueError("home_attack must be 'left' or 'right'")
    if team not in (0, 1):
        raise ValueError("team must be 0 or 1")
    return 1.0 if (home_attack == "left") == (team == 0) else -1.0


def _pair(value: Any, default: Tuple[int, int] = (-1, -1)) -> Tuple[int, int]:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            return int(value[0]), int(value[1])
        except (TypeError, ValueError):
            pass
    return default


def _triple(value: Any) -> Optional[Tuple[float, float, float]]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    try:
        result = (float(value[0]), float(value[1]), float(value[2]))
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in result):
        return None
    return result


def _point_segment_distance(
    px: float, pz: float, ax: float, az: float, bx: float, bz: float
) -> float:
    dx, dz = bx - ax, bz - az
    length_sq = dx * dx + dz * dz
    if length_sq <= 1e-12:
        return math.hypot(px - ax, pz - az)
    t = ((px - ax) * dx + (pz - az) * dz) / length_sq
    t = _clamp(t, 0.0, 1.0)
    return math.hypot(px - (ax + t * dx), pz - (az + t * dz))


def _stick_from_attack_delta(
    forward_delta: float, lateral_delta: float, ax: float, flip_z: bool
) -> Tuple[float, float]:
    world_dx = ax * forward_delta
    world_dz = lateral_delta
    norm = math.hypot(world_dx, world_dz)
    if norm <= 1e-9:
        return 0.0, 0.0
    lx = _axis(-world_dx / norm)
    ly = _axis(world_dz / norm)
    if flip_z:
        ly = _axis(-ly)
    return lx, ly


def _snapshot_points(
    snapshot: Dict[str, Any],
    history: Optional[Sequence[Dict[str, Any]]],
    cur_ns: Optional[float],
    cur_ball: Tuple[float, float, float],
) -> List[Tuple[float, Dict[str, Any]]]:
    items: List[Tuple[float, Dict[str, Any]]] = []
    if cur_ns is not None:
        items.append((cur_ns, snapshot))
    if history:
        for item in history:
            if not isinstance(item, dict):
                continue
            ns = item.get("monotonic_ns")
            if not _finite(ns):
                continue
            if cur_ns is not None and float(ns) == cur_ns:
                continue
            if _triple(item.get("ball")) is None:
                continue
            items.append((float(ns), item))
    if cur_ns is None:
        return []
    filtered = []
    for ns, item in items:
        if ns > cur_ns:
            continue
        if cur_ns - ns > 500_000_000:
            continue
        filtered.append((ns, item))
    filtered.sort(key=lambda pair: pair[0])
    # Deduplicate identical timestamps, keeping the latest occurrence.
    deduped: List[Tuple[float, Dict[str, Any]]] = []
    for ns, item in filtered:
        if deduped and abs(deduped[-1][0] - ns) <= 1e-6:
            deduped[-1] = (ns, item)
        else:
            deduped.append((ns, item))
    return deduped[-3:]


def build_context(
    snapshot: Dict[str, Any],
    team: int,
    home_attack: str = "left",
    history: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Convert a native pitch sample and a short history window into tactical features."""
    if team not in (0, 1):
        raise ValueError("team must be 0 or 1")
    ax = attack_x(team, home_attack)
    players = snapshot.get("players")
    if not isinstance(players, (list, tuple)):
        raise ValueError("snapshot.players must be a list")

    teams: Dict[int, Dict[int, Tuple[float, float, float]]] = {0: {}, 1: {}}
    for row in players:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        try:
            slot = int(row[0])
            row_team = int(row[1])
            position = (float(row[2]), float(row[3]), float(row[4]))
        except (TypeError, ValueError):
            continue
        if row_team not in (0, 1) or not all(math.isfinite(v) for v in position):
            continue
        teams[row_team][slot] = position
    if not teams[team]:
        raise ValueError("snapshot has no players for team")

    ball = _triple(snapshot.get("ball"))
    if ball is None:
        raise ValueError("snapshot.ball must be three finite numbers")
    bx, by, bz = ball
    vector32 = _triple(snapshot.get("vector32")) or (0.0, 0.0, 0.0)

    teammates_all = teams[team]
    opponents = teams[1 - team]
    if not opponents:
        raise ValueError("snapshot has no opponents")

    def ball_distance(position: Tuple[float, float, float]) -> float:
        return math.dist(position, ball)

    active_pair = _pair(snapshot.get("active"), (-1, -1))
    requested_active = active_pair[team]
    if requested_active in teammates_all:
        active_slot = requested_active
    else:
        active_slot = min(
            teammates_all,
            key=lambda slot: (ball_distance(teammates_all[slot]), slot),
        )
    active_pos = teammates_all[active_slot]
    px, py, pz = active_pos
    active_to_ball = ball_distance(active_pos)

    team_nearest_slot = min(
        teammates_all,
        key=lambda slot: (ball_distance(teammates_all[slot]), slot),
    )
    team_ball_distance = ball_distance(teammates_all[team_nearest_slot])
    opponent_ball_distance = min(ball_distance(pos) for pos in opponents.values())
    carrying = team_nearest_slot == active_slot and active_to_ball <= NEAR_BALL

    handler = snapshot.get("handler", -1)
    candidate_team, candidate_slot = _pair(
        snapshot.get("candidate"), (-1, -1)
    )
    if "candidate_team" in snapshot or "candidate_slot" in snapshot:
        candidate_team = int(snapshot.get("candidate_team", -1))
        candidate_slot = int(snapshot.get("candidate_slot", -1))

    keeper_pose = bool(
        handler == active_slot
        and candidate_team == team
        and candidate_slot == active_slot
        and abs(px + ax * GOAL_X) <= KEEPER_OWN_GOAL_DEPTH
        and KEEPER_BALL_MIN_HEIGHT <= by <= KEEPER_BALL_MAX_HEIGHT
        and math.hypot(px - bx, pz - bz) <= KEEPER_CLOSE_XZ
        and active_to_ball <= NEAR_BALL
    )
    defending_close = bool(
        active_to_ball <= TACKLE_RANGE
        and (
            candidate_team == 1 - team
            or opponent_ball_distance < team_ball_distance
        )
    )

    goal_x, goal_z = ax * GOAL_X, GOAL_Z
    goal_distance = math.hypot(goal_x - px, goal_z - pz)
    shot_ready = bool(
        active_to_ball <= NEAR_BALL
        and goal_distance <= SHOT_RANGE
        and candidate_team == team
        and candidate_slot == active_slot
    )

    pass_max_range = KEEPER_PASS_RANGE if keeper_pose else PASS_RANGE
    nearest_def_dist = min(math.dist(active_pos, pos) for pos in opponents.values())

    teammates: List[Dict[str, Any]] = []
    for slot, pos in teammates_all.items():
        if slot == active_slot:
            continue
        tx, ty, tz = pos
        forward = ax * (tx - px)
        lateral = tz - pz
        distance = math.dist(active_pos, pos)
        if abs(forward) <= 1e-9 and abs(lateral) <= 1e-9:
            angle = 0.0
        else:
            angle = math.degrees(math.atan2(lateral, forward))
        defender_clearance = min(math.dist(pos, opp) for opp in opponents.values())
        lane_clearance = min(
            _point_segment_distance(opp_x, opp_z, px, pz, tx, tz)
            for opp_x, _opp_y, opp_z in opponents.values()
        )
        lane_openness = _clamp(lane_clearance / OPEN_RADIUS, 0.0, 1.0)
        pass_legal = bool(
            forward > PASS_AHEAD_MIN and distance <= pass_max_range
        )
        teammates.append(
            {
                "slot": int(slot),
                "fwd": _round(ax * tx, 1),
                "lat": _round(tz, 1),
                "forward": _round(forward, 1),
                "lateral": _round(lateral, 1),
                "distance": _round(distance, 1),
                "angle": int(round(angle)),
                "defender_clearance": _round(defender_clearance, 1),
                "lane_openness": _round(lane_openness, 2),
                "pass_legal": pass_legal,
            }
        )
    teammates.sort(key=lambda item: (item["distance"], item["slot"]))

    defenders: List[Dict[str, Any]] = []
    for slot, pos in opponents.items():
        ox, oy, oz = pos
        defenders.append(
            {
                "slot": int(slot),
                "fwd": _round(ax * ox, 1),
                "lat": _round(oz, 1),
                "forward": _round(ax * (ox - px), 1),
                "lateral": _round(oz - pz, 1),
                "distance": _round(math.dist(active_pos, pos), 1),
                "to_ball": _round(ball_distance(pos), 1),
            }
        )
    defenders.sort(key=lambda item: (item["distance"], item["slot"]))

    open_target_slot: Optional[int] = None
    open_target_distance: Optional[float] = None
    for mate in teammates:
        if mate["forward"] <= PASS_AHEAD_MIN:
            continue
        if mate["distance"] > pass_max_range:
            continue
        if mate["defender_clearance"] < OPEN_RADIUS:
            continue
        if (
            open_target_distance is None
            or mate["distance"] < open_target_distance
            or (
                mate["distance"] == open_target_distance
                and mate["slot"] < open_target_slot
            )
        ):
            open_target_slot = mate["slot"]
            open_target_distance = mate["distance"]
    pass_candidates = [mate["slot"] for mate in teammates if mate["pass_legal"]]

    play_ticks = snapshot.get("play_ticks", 0)
    try:
        play_ticks_num = int(play_ticks)
    except (TypeError, ValueError):
        play_ticks_num = 0
    early_kickoff = (
        play_ticks_num <= 30 and abs(bx) <= 12.0 and abs(bz) <= 12.0
    )

    if defending_close:
        situation = "defending_tackle"
    elif keeper_pose:
        situation = "keeper_hold"
    elif early_kickoff:
        situation = "kickoff"
    elif carrying and shot_ready:
        situation = "shooting_zone"
    elif carrying and nearest_def_dist <= DEFENDER_PRESSURE:
        situation = "pressured_carry"
    elif carrying:
        situation = "open_attack"
    else:
        situation = "chasing"

    if defending_close:
        legal_actions = ["tackle", "contain"]
    elif keeper_pose:
        if pass_candidates:
            legal_actions = ["keeper_pass", "hold"]
        else:
            legal_actions = ["hold", "clear"]
    elif carrying:
        legal_set = {"carry", "shield"}
        if pass_candidates:
            legal_set.add("pass")
        if shot_ready:
            legal_set.add("shoot")
        legal_actions = [
            action for action in LEGAL_ACTION_ORDER if action in legal_set
        ]
    else:
        legal_actions = ["chase", "contain"]

    # History/velocity window.
    cur_ns = snapshot.get("monotonic_ns")
    cur_ns_f = float(cur_ns) if _finite(cur_ns) else None
    points = _snapshot_points(snapshot, history, cur_ns_f, ball)
    vel_source = "vector32"
    vx, vy, vz = vector32
    samples_count = 1
    lookback_ms = 0.0
    active_speed = 0.0
    if len(points) >= 2:
        prev_ns, prev_snapshot = points[-2]
        last_ns, _last_snapshot = points[-1]
        dt = (last_ns - prev_ns) / 1e9
        prev_ball = _triple(prev_snapshot.get("ball"))
        if dt > 1e-6 and prev_ball is not None:
            vx = (bx - prev_ball[0]) / dt
            vy = (by - prev_ball[1]) / dt
            vz = (bz - prev_ball[2]) / dt
            if all(math.isfinite(v) for v in (vx, vy, vz)):
                vel_source = "history"
            else:
                vx, vy, vz = vector32
        prev_team_players: Dict[int, Tuple[float, float, float]] = {}
        for row in prev_snapshot.get("players", []):
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                continue
            try:
                if int(row[1]) == team and int(row[0]) == active_slot:
                    prev_team_players[active_slot] = (
                        float(row[2]),
                        float(row[3]),
                        float(row[4]),
                    )
            except (TypeError, ValueError):
                continue
        if active_slot in prev_team_players and dt > 1e-6:
            active_speed = math.dist(active_pos, prev_team_players[active_slot]) / dt
    if cur_ns_f is not None and points:
        samples_count = len(points)
        lookback_ms = max(0.0, (cur_ns_f - points[0][0]) / 1e6)
    speed = math.sqrt(vx * vx + vy * vy + vz * vz)

    score_pair = _pair(snapshot.get("score"), (0, 0))
    score = {
        "home": int(score_pair[0]),
        "away": int(score_pair[1]),
        "us": int(score_pair[team]),
        "opp": int(score_pair[1 - team]),
    }
    clock = snapshot.get("clock", 0)
    if not _finite(clock):
        clock = 0

    context: Dict[str, Any] = {
        "seq": snapshot.get("seq", 0),
        "tick": snapshot.get("tick", 0),
        "clock": clock,
        "play_ticks": play_ticks_num,
        "phase": snapshot.get("phase", 12),
        "team": team,
        "home_attack": home_attack,
        "attack_x": ax,
        "attacking_side": "right" if ax > 0 else "left",
        "score": score,
        "situation": situation,
        "window": {
            "samples": samples_count,
            "lookback_ms": _round(lookback_ms, 1),
            "active_speed": _round(active_speed, 1),
            "velocity_source": vel_source,
        },
        "ball": {
            "fwd": _round(ax * bx, 1),
            "lat": _round(bz, 1),
            "h": _round(by, 1),
            "vel_fwd": _round(ax * vx, 1),
            "vel_lat": _round(vz, 1),
            "vel_h": _round(vy, 1),
            "speed": _round(speed, 1),
        },
        "active": {
            "slot": int(active_slot),
            "fwd": _round(ax * px, 1),
            "lat": _round(pz, 1),
            "to_ball": _round(active_to_ball, 1),
            "nearest_def": _round(nearest_def_dist, 1),
        },
        "teammates": teammates,
        "defenders": defenders,
        "goal": {"fwd": GOAL_X, "lat": GOAL_Z},
        "goal_distance": _round(goal_distance, 1),
        "carrying": carrying,
        "keeper_pose": keeper_pose,
        "defending_close": defending_close,
        "shot_ready": shot_ready,
        "open_target": open_target_slot,
        "pass_candidates": pass_candidates,
        "legal_actions": legal_actions,
        "candidate": {"team": candidate_team, "slot": candidate_slot},
        "handler": handler,
    }
    return context


def baseline_decision(context: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic rule-based tactical baseline mirroring the local policy order."""
    legal = context["legal_actions"]
    if context.get("defending_close"):
        action, target = "tackle", None
    elif context.get("keeper_pose"):
        if context.get("open_target") is not None:
            action, target = "keeper_pass", context["open_target"]
        else:
            action, target = "hold", None
    elif context.get("carrying"):
        defenders = context.get("defenders") or []
        nearest = defenders[0]["distance"] if defenders else 99.0
        if nearest <= DEFENDER_PRESSURE and context.get("open_target") is not None:
            action, target = "pass", context["open_target"]
        elif context.get("shot_ready"):
            action, target = "shoot", None
        else:
            action, target = "carry", None
    else:
        action, target = "chase", None
    if action not in legal:
        action = legal[0]
        target = None
    if action not in ("pass", "keeper_pass"):
        target = None
    return {"action": action, "target_slot": target}


def default_fallback_action(
    context: Dict[str, Any], primary: Optional[str] = None
) -> str:
    legal = list(context["legal_actions"])
    if context.get("defending_close"):
        preferred = ["contain", "tackle"]
    elif context.get("keeper_pose"):
        preferred = ["hold", "keeper_pass", "clear"]
    elif context.get("carrying"):
        preferred = ["shield", "carry", "pass", "shoot"]
    else:
        preferred = ["contain", "chase"]
    for action in preferred:
        if action in legal and action != primary:
            return action
    for action in legal:
        if action != primary:
            return action
    return legal[0]


def build_questions(context: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Build a ramp-style decomposed Decisions API question map for one context."""
    legal = list(context["legal_actions"])
    if len(legal) < 2:
        raise ValueError("context must expose at least two legal actions")
    situation = context["situation"]

    questions: Dict[str, Dict[str, Any]] = {}
    questions["has_control"] = {
        "type": "noul",
        "instructions": (
            "Does our team clearly control the ball right now? Yes means our active "
            "player is nearest to the ball within 6 m or our keeper is holding it, "
            "so a controlled action is available."
        ),
        "criteria": {
            "true_description": "Our team can attempt a controlled action now.",
            "false_description": "The ball is loose, contested, or controlled by the opponent.",
        },
    }
    questions["action"] = {
        "type": "choice",
        "instructions": (
            "Situation " + situation + ". What is the best immediate action for our "
            "active player? Pick by field advantage, safety, and ball retention."
        ),
        "criteria": {
            action: ACTION_DESCRIPTIONS.get(action, action + " action.")
            for action in legal
        },
    }

    pass_candidates = list(context.get("pass_candidates") or [])
    if len(pass_candidates) >= 2:
        mate_by_slot = {mate["slot"]: mate for mate in context.get("teammates", [])}
        criteria: Dict[str, str] = {}
        for slot in pass_candidates:
            mate = mate_by_slot.get(slot)
            if mate is None:
                criteria["slot_" + str(slot)] = "Teammate slot " + str(slot) + "."
            else:
                criteria["slot_" + str(slot)] = (
                    "slot " + str(slot)
                    + ": d=" + str(mate["distance"]) + "m"
                    + " angle=" + str(mate["angle"]) + "deg"
                    + " clearance=" + str(mate["defender_clearance"]) + "m"
                    + " lane=" + str(mate["lane_openness"])
                )
        questions["pass_target"] = {
            "type": "choice",
            "instructions": (
                "If our team passes, which teammate is the best target? Favor "
                "forward progress, an open lane, and safe defender clearance."
            ),
            "criteria": criteria,
        }

    questions["if_closed"] = {
        "type": "choice",
        "instructions": (
            "If the ball moves, pressure arrives, or the primary action or target "
            "closes before it executes, which fallback action is safest?"
        ),
        "criteria": {
            action: ACTION_FALLBACK_DESCRIPTIONS.get(
                action, "Safe fallback: " + action + "."
            )
            for action in legal
        },
    }
    questions["option_quality"] = {
        "type": "score",
        "instructions": (
            "Rate the quality of the best available action for our team right now "
            "from the worst level to the best level."
        ),
        "criteria": list(OPTION_QUALITY_CRITERIA),
    }
    validate_questions(questions)
    return questions


def validate_questions(questions: Any) -> None:
    if not isinstance(questions, dict) or not questions:
        raise ValueError("questions must be a non-empty map")
    for key, question in questions.items():
        if not isinstance(key, str) or not (1 <= len(key) <= MAX_QUESTION_KEYS):
            raise ValueError("invalid question key")
        if not all(ch.isalnum() or ch in "_-" for ch in key) or not key.isascii():
            raise ValueError("invalid question key")
        if not isinstance(question, dict):
            raise ValueError("question " + key + " must be an object")
        qtype = question.get("type")
        instructions = question.get("instructions")
        if qtype not in ("noul", "choice", "score"):
            raise ValueError("invalid question type for " + key)
        if not isinstance(instructions, str) or not instructions.strip():
            raise ValueError("missing instructions for " + key)
        criteria = question.get("criteria") if qtype in ("choice", "score") else question.get("criteria")
        if qtype == "choice":
            if not isinstance(criteria, dict) or not (2 <= len(criteria) <= 255):
                raise ValueError("choice criteria must map 2 to 255 options for " + key)
            for option, description in criteria.items():
                if not isinstance(option, str) or not option.strip():
                    raise ValueError("invalid choice option for " + key)
                if option != option.strip() or any(ord(ch) < 32 for ch in option):
                    raise ValueError("invalid choice option for " + key)
                if not isinstance(description, str):
                    raise ValueError("choice description must be a string for " + key)
        elif qtype == "score":
            if not isinstance(criteria, list) or not (2 <= len(criteria) <= 255):
                raise ValueError("score criteria must be a list of 2 to 255 levels for " + key)
            for level in criteria:
                if not isinstance(level, str) or not level.strip():
                    raise ValueError("invalid score level for " + key)
        elif criteria is not None:
            if not isinstance(criteria, dict):
                raise ValueError("noul criteria must be an object for " + key)
            for field in ("true_description", "false_description"):
                if field in criteria and not isinstance(criteria[field], str):
                    raise ValueError("noul criteria must contain strings for " + key)


def _answer_confidence(answer: Any) -> float:
    if not isinstance(answer, dict):
        return 0.0
    value = answer.get("confidence")
    if _finite(value):
        return _clamp(float(value), 0.0, 1.0)
    probabilities = answer.get("probabilities")
    if isinstance(probabilities, dict) and probabilities:
        values = [float(v) for v in probabilities.values() if _finite(v)]
        if values:
            return _clamp(max(values), 0.0, 1.0)
    noul = answer.get("noul")
    if _finite(noul):
        return _clamp(max(float(noul), 1.0 - float(noul)), 0.0, 1.0)
    return 0.0


def _choice_from_answer(answer: Any) -> Optional[str]:
    if not isinstance(answer, dict):
        return None
    if answer.get("type") not in (None, "choice"):
        return None
    choice = answer.get("choice")
    return choice if isinstance(choice, str) else None


def _parse_target_slot(answer: Any) -> Optional[int]:
    choice = _choice_from_answer(answer)
    if choice is None:
        return None
    if choice.startswith("slot_"):
        choice = choice[len("slot_"):]
    try:
        return int(choice)
    except (TypeError, ValueError):
        return None


def _find_teammate(context: Dict[str, Any], slot: Optional[int]) -> Optional[Dict[str, Any]]:
    if slot is None:
        return None
    for mate in context.get("teammates", []):
        if mate.get("slot") == slot:
            return mate
    return None


def _best_pass_target(context: Dict[str, Any]) -> Optional[int]:
    candidates = list(context.get("pass_candidates") or [])
    if not candidates:
        return None
    open_target = context.get("open_target")
    if open_target in candidates:
        return int(open_target)
    options = []
    for slot in candidates:
        mate = _find_teammate(context, slot)
        if mate is None:
            continue
        options.append(
            (
                -mate.get("defender_clearance", 0.0),
                -mate.get("lane_openness", 0.0),
                mate.get("distance", 999.0),
                slot,
            )
        )
    if not options:
        return int(candidates[0])
    options.sort()
    return int(options[0][3])


def _target_is_marked(context: Dict[str, Any], slot: Optional[int]) -> bool:
    mate = _find_teammate(context, slot)
    if mate is None:
        return False
    return mate.get("defender_clearance", 99.0) < OPEN_RADIUS


def _resolve_core(
    decision_answers: Dict[str, Any], context: Dict[str, Any]
) -> Dict[str, Any]:
    answers = decision_answers if isinstance(decision_answers, dict) else {}
    legal = list(context.get("legal_actions") or [])
    action_answer = answers.get("action")
    action_choice = _choice_from_answer(action_answer)
    action_conf = _answer_confidence(action_answer)

    source = "action"
    gate_reason: Optional[str] = None
    confidence = action_conf
    chosen: Optional[str] = None

    if action_choice in legal and action_conf >= CONFIDENCE_GATE:
        chosen = action_choice
    else:
        if action_choice not in legal:
            gate_reason = "invalid_action"
        else:
            gate_reason = "low_confidence"
        if_closed_answer = answers.get("if_closed")
        fallback_choice = _choice_from_answer(if_closed_answer)
        fallback_conf = _answer_confidence(if_closed_answer)
        if (
            fallback_choice in legal
            and fallback_conf >= FALLBACK_CONFIDENCE_GATE
            and fallback_choice != action_choice
        ):
            chosen = fallback_choice
            confidence = fallback_conf
            source = "if_closed"
        else:
            chosen = default_fallback_action(
                context, primary=action_choice if action_choice in legal else None
            )
            confidence = 0.0
            source = "default_fallback"
            gate_reason = gate_reason + "->default"

    # Scope gate: a high-confidence "no control" answer rejects control actions.
    if source == "action" and chosen in CONTROL_ACTIONS:
        control_answer = answers.get("has_control")
        if isinstance(control_answer, dict):
            noul = control_answer.get("noul")
            control_conf = _answer_confidence(control_answer)
            if (
                _finite(noul)
                and control_conf >= CONTROL_CONFIDENCE_GATE
                and float(noul) < CONTROL_GATE
            ):
                previous = chosen
                fallback_choice = _choice_from_answer(answers.get("if_closed"))
                fallback_conf = _answer_confidence(answers.get("if_closed"))
                if (
                    fallback_choice in legal
                    and fallback_conf >= FALLBACK_CONFIDENCE_GATE
                    and fallback_choice != previous
                ):
                    chosen = fallback_choice
                    confidence = fallback_conf
                    source = "if_closed"
                else:
                    chosen = default_fallback_action(context, primary=previous)
                    confidence = 0.0
                    source = "default_fallback"
                gate_reason = "control_gate"

    target_slot: Optional[int] = None
    target_confidence: Optional[float] = None
    target_marked = False

    def choose_target(use_answer: bool) -> Optional[int]:
        nonlocal target_confidence
        if use_answer:
            target_answer = answers.get("pass_target")
            target_conf = _answer_confidence(target_answer)
            answer_slot = _parse_target_slot(target_answer)
            if (
                answer_slot in (context.get("pass_candidates") or [])
                and target_conf >= FALLBACK_CONFIDENCE_GATE
            ):
                target_confidence = target_conf
                return int(answer_slot)
        return _best_pass_target(context)

    if chosen in ("pass", "keeper_pass"):
        target_slot = choose_target(use_answer=(source == "action"))
        target_marked = _target_is_marked(context, target_slot)
        if source == "action" and target_marked:
            previous = chosen
            fallback_choice = _choice_from_answer(answers.get("if_closed"))
            fallback_conf = _answer_confidence(answers.get("if_closed"))
            if (
                fallback_choice in legal
                and fallback_conf >= FALLBACK_CONFIDENCE_GATE
                and fallback_choice != previous
            ):
                chosen = fallback_choice
                confidence = fallback_conf
                source = "if_closed"
            else:
                chosen = default_fallback_action(context, primary=previous)
                confidence = 0.0
                source = "default_fallback"
            gate_reason = "if_closed_marked"
            target_slot = None
            target_marked = False
            target_confidence = None
            if chosen in ("pass", "keeper_pass"):
                target_slot = choose_target(use_answer=False)
                target_marked = _target_is_marked(context, target_slot)

    return {
        "action": chosen,
        "action_source": source,
        "action_confidence": float(confidence),
        "gate_reason": gate_reason,
        "target_slot": target_slot,
        "target_confidence": target_confidence,
        "target_marked": target_marked,
        "legal_actions": legal,
    }


def resolve_decision(
    decision_answers: Dict[str, Any], context: Dict[str, Any]
) -> Dict[str, Any]:
    """Resolve calibrated answers into action, target, gate reason and controller state."""
    resolved = _resolve_core(decision_answers, context)
    resolved["controller"] = _controller_for_action(
        resolved["action"],
        resolved["target_slot"],
        context,
        context.get("home_attack", "left"),
        False,
    )
    return resolved


def _controller_for_action(
    action: str,
    target_slot: Optional[int],
    context: Dict[str, Any],
    home_attack: str,
    flip_z: bool,
) -> Dict[str, Any]:
    ctx_home = context.get("home_attack")
    if ctx_home in ("left", "right") and ctx_home != home_attack:
        raise ValueError("home_attack does not match context")
    ax = context.get("attack_x")
    if not _finite(ax):
        ax = attack_x(int(context.get("team", 0)), home_attack)
    ax = float(ax)
    active = context["active"]
    ball = context["ball"]
    goal = context.get("goal") or {"fwd": GOAL_X, "lat": GOAL_Z}

    if action == "shoot":
        lx, ly = _stick_from_attack_delta(
            goal["fwd"] - active["fwd"], goal["lat"] - active["lat"], ax, flip_z
        )
        return {"lx": lx, "ly": ly, "buttons": "B", "rt": SPRINT_RT}
    if action in ("pass", "keeper_pass"):
        mate = _find_teammate(context, target_slot)
        if mate is None:
            lx, ly = 0.0, 0.0
        else:
            lx, ly = _stick_from_attack_delta(
                mate["forward"], mate["lateral"], ax, flip_z
            )
        return {
            "lx": lx,
            "ly": ly,
            "buttons": "A",
            "rt": 0.0 if action == "keeper_pass" else SPRINT_RT,
        }
    if action == "carry":
        lx, ly = _stick_from_attack_delta(
            goal["fwd"] - active["fwd"], goal["lat"] - active["lat"], ax, flip_z
        )
        return {"lx": lx, "ly": ly, "buttons": "", "rt": SPRINT_RT}
    if action == "shield":
        defenders = context.get("defenders") or []
        if defenders:
            nearest = defenders[0]
            lx, ly = _stick_from_attack_delta(
                -nearest.get("forward", 0.0),
                -nearest.get("lateral", 0.0),
                ax,
                flip_z,
            )
        else:
            lx, ly = 0.0, 0.0
        return {"lx": lx, "ly": ly, "buttons": "", "rt": 0.0}
    if action == "tackle":
        lx, ly = _stick_from_attack_delta(
            ball["fwd"] - active["fwd"], ball["lat"] - active["lat"], ax, flip_z
        )
        return {"lx": lx, "ly": ly, "buttons": "X", "rt": 0.0}
    if action == "contain":
        lx, ly = _stick_from_attack_delta(
            ball["fwd"] - active["fwd"], ball["lat"] - active["lat"], ax, flip_z
        )
        return {"lx": lx, "ly": ly, "buttons": "", "rt": 0.0}
    if action == "chase":
        lx, ly = _stick_from_attack_delta(
            ball["fwd"] - active["fwd"], ball["lat"] - active["lat"], ax, flip_z
        )
        return {"lx": lx, "ly": ly, "buttons": "", "rt": SPRINT_RT}
    if action == "clear":
        lx, ly = _stick_from_attack_delta(
            goal["fwd"] - active["fwd"], goal["lat"] - active["lat"], ax, flip_z
        )
        return {"lx": lx, "ly": ly, "buttons": "A", "rt": 0.0}
    if action == "hold":
        return {"lx": 0.0, "ly": 0.0, "buttons": "", "rt": 0.0}
    return {"lx": 0.0, "ly": 0.0, "buttons": "", "rt": 0.0}


def assemble_controller_action(
    decision_answers: Dict[str, Any],
    context: Dict[str, Any],
    home_attack: str,
    flip_z: bool,
) -> Dict[str, Any]:
    """Deterministically map calibrated Decisions API answers to controller state."""
    resolved = _resolve_core(decision_answers, context)
    return _controller_for_action(
        resolved["action"],
        resolved["target_slot"],
        context,
        home_attack,
        flip_z,
    )

def tactical_features(context: Dict[str, Any]) -> Dict[str, Any]:
    """Minimal tactical feature projection shared by the text and JSON formatters."""
    ball = context["ball"]
    active = context["active"]
    window = context["window"]
    open_target = context.get("open_target")
    teammates = []
    for mate in context.get("teammates", []):
        teammates.append(
            {
                "slot": mate["slot"],
                "distance": mate["distance"],
                "angle": mate["angle"],
                "defender_clearance": mate["defender_clearance"],
                "lane_openness": mate["lane_openness"],
            }
        )
    defenders = []
    for defender in (context.get("defenders") or [])[:3]:
        defenders.append(
            {
                "slot": defender["slot"],
                "distance": defender["distance"],
                "to_ball": defender["to_ball"],
            }
        )
    return {
        "seq": context.get("seq"),
        "clock": context.get("clock"),
        "team": context.get("team"),
        "attacks": context.get("attacking_side"),
        "situation": context.get("situation"),
        "score": {
            "us": context.get("score", {}).get("us"),
            "opp": context.get("score", {}).get("opp"),
        },
        "window": {
            "samples": window.get("samples"),
            "lookback_ms": window.get("lookback_ms"),
            "active_speed": window.get("active_speed"),
        },
        "ball": {
            "fwd": ball.get("fwd"),
            "lat": ball.get("lat"),
            "h": ball.get("h"),
            "vel_fwd": ball.get("vel_fwd"),
            "vel_lat": ball.get("vel_lat"),
            "vel_h": ball.get("vel_h"),
            "speed": ball.get("speed"),
        },
        "active": {
            "slot": active.get("slot"),
            "fwd": active.get("fwd"),
            "lat": active.get("lat"),
            "to_ball": active.get("to_ball"),
            "nearest_def": active.get("nearest_def"),
        },
        "goal_distance": context.get("goal_distance"),
        "teammates": teammates,
        "defenders": defenders,
        "legal_actions": list(context.get("legal_actions") or []),
        "open_target": open_target,
        "pass_targets": list(context.get("pass_candidates") or []),
    }


def _unsigned_deg(value: Any) -> str:
    number = int(value)
    prefix = "+" if number > 0 else ""
    return prefix + str(number)


def _signed_num(value: Any) -> str:
    number = float(value)
    if number == 0.0:
        return "0"
    return ("+" if number > 0 else "") + (("%.1f" % number).rstrip("0").rstrip("."))


def encode_image_block(
    image_path: Any, resolution: str = "low"
) -> Dict[str, Any]:
    """Read a PNG/JPEG file and return a Decisions API inline image content block."""
    if resolution not in IMAGE_TOKEN_ESTIMATES:
        raise ValueError("unsupported image resolution")
    path = Path(image_path)
    data = path.read_bytes()
    if not data:
        raise ValueError("image is empty")
    mime = None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    else:
        suffix = path.suffix.lower()
        if suffix == ".png":
            mime = "image/png"
        elif suffix in (".jpg", ".jpeg"):
            mime = "image/jpeg"
    if mime is None:
        raise ValueError("unsupported image format; expected PNG or JPEG")
    encoded = base64.b64encode(data).decode("ascii")
    return {
        "type": "image",
        "data": encoded,
        "mime_type": mime,
        "resolution": resolution,
    }


def _attach_image_and_return(
    text: str,
    image_path: Any,
    image_mode: str,
    image_resolution: str,
) -> Any:
    if image_path is None:
        return text
    if image_mode not in ("hybrid", "visual_only"):
        raise ValueError("image_mode must be 'hybrid' or 'visual_only'")
    block = encode_image_block(image_path, image_resolution)
    if image_mode == "visual_only":
        return [block]
    return [{"type": "text", "text": text}, block]


def format_tactical_text(
    context: Dict[str, Any],
    *,
    image_path: Any = None,
    image_mode: str = "hybrid",
    image_resolution: str = "low",
) -> Any:
    """Ultra-compact football-grounded text representation."""
    features = tactical_features(context)
    ball = features["ball"]
    active = features["active"]
    window = features["window"]
    score = features["score"]
    direction = "+x" if context.get("attack_x", 1.0) > 0 else "-x"
    lines = []
    lines.append(
        "RESTREET | score us "
        + str(score["us"])
        + "-"
        + str(score["opp"])
        + " opp | clock "
        + str(features["clock"])
        + " | team "
        + str(features["team"])
        + " attacks "
        + str(features["attacks"])
        + " ("
        + direction
        + ") | situation "
        + str(features["situation"])
        + " | seq "
        + str(features["seq"])
    )
    lines.append(
        "Ball: fwd "
        + str(ball["fwd"])
        + "m lat "
        + str(ball["lat"])
        + "m h "
        + str(ball["h"])
        + "m | vel fwd "
        + _signed_num(ball["vel_fwd"])
        + " lat "
        + _signed_num(ball["vel_lat"])
        + " h "
        + _signed_num(ball["vel_h"])
        + " m/s speed "
        + str(ball["speed"])
        + " | window "
        + str(window["samples"])
        + " samples/"
        + str(window["lookback_ms"])
        + "ms active_v "
        + str(window["active_speed"])
        + " m/s"
    )
    lines.append(
        "Active: slot "
        + str(active["slot"])
        + " fwd "
        + str(active["fwd"])
        + "m lat "
        + str(active["lat"])
        + "m | to_ball "
        + str(active["to_ball"])
        + "m | nearest_def "
        + str(active["nearest_def"])
        + "m | goal_dist "
        + str(features["goal_distance"])
        + "m"
    )
    mate_parts = []
    for mate in features["teammates"]:
        mate_parts.append(
            "s"
            + str(mate["slot"])
            + " d="
            + str(mate["distance"])
            + "m ang="
            + _unsigned_deg(mate["angle"])
            + "deg clr="
            + str(mate["defender_clearance"])
            + "m lane="
            + ("%.2f" % float(mate["lane_openness"]))
        )
    lines.append("Teammates(by dist): " + (" ; ".join(mate_parts) if mate_parts else "none"))
    defender_parts = []
    for defender in features["defenders"]:
        defender_parts.append(
            "s"
            + str(defender["slot"])
            + " d="
            + str(defender["distance"])
            + "m to_ball="
            + str(defender["to_ball"])
            + "m"
        )
    lines.append(
        "Defenders(nearest): "
        + (" ; ".join(defender_parts) if defender_parts else "none")
    )
    open_target = features["open_target"]
    pass_targets = features["pass_targets"]
    lines.append(
        "Legal: "
        + ",".join(features["legal_actions"])
        + " | open_target "
        + ("slot " + str(open_target) if open_target is not None else "none")
        + " | pass_targets "
        + (
            ",".join("slot " + str(slot) for slot in pass_targets)
            if pass_targets
            else "none"
        )
    )
    return _attach_image_and_return(
        "\n".join(lines), image_path, image_mode, image_resolution
    )


def format_compact_json(
    context: Dict[str, Any],
    *,
    image_path: Any = None,
    image_mode: str = "hybrid",
    image_resolution: str = "low",
) -> Any:
    """Minimal structured JSON representation of the same tactical features."""
    payload = json.dumps(
        tactical_features(context),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return _attach_image_and_return(
        payload, image_path, image_mode, image_resolution
    )


def _grid_cell(
    fwd: float, lat: float, cols: int = 25, rows: int = 11
) -> Tuple[int, int]:
    clamped_fwd = _clamp(float(fwd), -60.0, 60.0)
    clamped_lat = _clamp(float(lat), -30.0, 30.0)
    col = int(round((clamped_fwd + 60.0) / 120.0 * (cols - 1)))
    row = int(round((30.0 - clamped_lat) / 60.0 * (rows - 1)))
    return max(0, min(rows - 1, row)), max(0, min(cols - 1, col))


def format_ascii_pitch(
    context: Dict[str, Any],
    *,
    image_path: Any = None,
    image_mode: str = "hybrid",
    image_resolution: str = "low",
) -> Any:
    """Compact 2D ASCII tactical grid with a 3-line summary header."""
    features = tactical_features(context)
    ball = features["ball"]
    active = features["active"]
    window = features["window"]
    score = features["score"]
    cols, rows = 25, 11
    grid = [[" "] * cols for _ in range(rows)]
    for defender in context.get("defenders", []):
        r, c = _grid_cell(defender.get("fwd", 0.0), defender.get("lat", 0.0), cols, rows)
        grid[r][c] = "x"
    for mate in context.get("teammates", []):
        r, c = _grid_cell(mate.get("fwd", 0.0), mate.get("lat", 0.0), cols, rows)
        grid[r][c] = "t"
    r, c = _grid_cell(active.get("fwd", 0.0), active.get("lat", 0.0), cols, rows)
    grid[r][c] = "A"
    rb, cb = _grid_cell(ball.get("fwd", 0.0), ball.get("lat", 0.0), cols, rows)
    if grid[rb][cb] == " ":
        grid[rb][cb] = "o"
    elif grid[rb][cb] == "A":
        grid[rb][cb] = "@"
    else:
        grid[rb][cb] = "*"
    direction = "+x" if context.get("attack_x", 1.0) > 0 else "-x"
    header = [
        "team "
        + str(features["team"])
        + " vs opp | score us "
        + str(score["us"])
        + "-"
        + str(score["opp"])
        + " | clock "
        + str(features["clock"])
        + " | attacks "
        + str(features["attacks"])
        + " ("
        + direction
        + ") | situation "
        + str(features["situation"])
        + " | seq "
        + str(features["seq"]),
        "ball fwd "
        + str(ball["fwd"])
        + "m lat "
        + str(ball["lat"])
        + "m h "
        + str(ball["h"])
        + "m vel("
        + _signed_num(ball["vel_fwd"])
        + ","
        + _signed_num(ball["vel_lat"])
        + ","
        + _signed_num(ball["vel_h"])
        + ") speed "
        + str(ball["speed"])
        + " | active slot "
        + str(active["slot"])
        + " fwd "
        + str(active["fwd"])
        + " lat "
        + str(active["lat"])
        + " to_ball "
        + str(active["to_ball"])
        + " nearest_def "
        + str(active["nearest_def"])
        + " | window "
        + str(window["samples"])
        + "f/"
        + str(window["lookback_ms"])
        + "ms active_v "
        + str(window["active_speed"]),
        "pitch fwd -60..+60 L->R lat +30..-30 T->B | A active t mate x opp o ball @ active+ball * ball+player | legal "
        + ",".join(features["legal_actions"])
        + " | open_target "
        + (
            "slot " + str(features["open_target"])
            if features["open_target"] is not None
            else "none"
        ),
    ]
    body = "\n".join("".join(row) for row in grid)
    return _attach_image_and_return(
        "\n".join(header) + "\n" + body,
        image_path,
        image_mode,
        image_resolution,
    )


FORMATTERS = {
    "tactical_text": format_tactical_text,
    "compact_json": format_compact_json,
    "ascii_pitch": format_ascii_pitch,
}
FORMAT_NAMES = tuple(FORMATTERS.keys())
tactical_text = format_tactical_text
compact_json = format_compact_json
ascii_pitch = format_ascii_pitch


def build_input(
    format_name: str,
    context: Dict[str, Any],
    *,
    image_path: Any = None,
    image_mode: str = "hybrid",
    image_resolution: str = "low",
) -> Any:
    if format_name not in FORMATTERS:
        raise ValueError("unknown format_name: " + str(format_name))
    return FORMATTERS[format_name](
        context,
        image_path=image_path,
        image_mode=image_mode,
        image_resolution=image_resolution,
    )


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, int(math.ceil(len(text) / CHARS_PER_TOKEN)))


def input_text_chars(input_payload: Any) -> int:
    if isinstance(input_payload, str):
        return len(input_payload)
    if isinstance(input_payload, (list, tuple)):
        total = 0
        for block in input_payload:
            if isinstance(block, dict) and block.get("type") == "text":
                total += len(str(block.get("text", "")))
        return total
    return len(str(input_payload))


def estimate_input_tokens(input_payload: Any) -> int:
    if isinstance(input_payload, str):
        return estimate_text_tokens(input_payload)
    if isinstance(input_payload, (list, tuple)):
        total = 0
        for block in input_payload:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                total += estimate_text_tokens(str(block.get("text", "")))
            elif block_type == "image":
                total += IMAGE_TOKEN_ESTIMATES.get(
                    str(block.get("resolution", "low")), IMAGE_TOKEN_ESTIMATES["low"]
                )
            else:
                total += estimate_text_tokens(json.dumps(block, separators=(",", ":")))
        return total
    return estimate_text_tokens(str(input_payload))


def estimate_usage(
    input_payload: Any, questions: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    question_text = json.dumps(
        questions, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    text_tokens = 0
    image_tokens = 0
    if isinstance(input_payload, str):
        text_tokens += estimate_text_tokens(input_payload)
    elif isinstance(input_payload, (list, tuple)):
        for block in input_payload:
            if isinstance(block, dict) and block.get("type") == "text":
                text_tokens += estimate_text_tokens(str(block.get("text", "")))
            elif isinstance(block, dict) and block.get("type") == "image":
                image_tokens += IMAGE_TOKEN_ESTIMATES.get(
                    str(block.get("resolution", "low")),
                    IMAGE_TOKEN_ESTIMATES["low"],
                )
    text_tokens += estimate_text_tokens(question_text)
    modalities = []
    if text_tokens:
        modalities.append({"modality": "text", "tokens": text_tokens})
    if image_tokens:
        modalities.append({"modality": "image", "tokens": image_tokens})
    total = text_tokens + image_tokens
    return {
        "total_input_tokens": total,
        "input_tokens_by_modality": modalities,
        "total_output_tokens": 0,
        "total_tokens": total,
    }


def estimate_request_tokens(
    input_payload: Any, questions: Dict[str, Dict[str, Any]]
) -> int:
    return estimate_usage(input_payload, questions)["total_input_tokens"]


# ---------------------------------------------------------------------------
# Mock Decisions API answers
# ---------------------------------------------------------------------------

def _choice_answer(
    criteria: Dict[str, str], chosen_key: str, confidence: float
) -> Dict[str, Any]:
    keys = sorted(criteria.keys())
    if chosen_key not in criteria:
        chosen_key = keys[0]
    count = len(keys)
    minimum = 1.0 / float(count)
    confidence = _clamp(float(confidence), minimum, 1.0)
    probabilities: Dict[str, float] = {}
    remaining = max(0.0, 1.0 - confidence)
    other_keys = [key for key in keys if key != chosen_key]
    if other_keys:
        each = remaining / float(len(other_keys))
        for key in other_keys:
            probabilities[key] = each
        probabilities[chosen_key] = confidence
        total = sum(probabilities.values())
        probabilities[other_keys[-1]] += 1.0 - total
    else:
        probabilities[chosen_key] = 1.0
        confidence = 1.0
    return {
        "type": "choice",
        "choice": chosen_key,
        "probabilities": probabilities,
        "confidence": float(confidence),
    }


def _score_answer(
    criteria: Sequence[str], level: int, confidence: Optional[float] = None
) -> Dict[str, Any]:
    count = len(criteria)
    level = int(_clamp(level, 0, count - 1))
    if confidence is None:
        probabilities = {str(index): 1.0 / float(count) for index in range(count)}
        probabilities[str(count - 1)] += 1.0 - sum(probabilities.values())
    else:
        confidence = _clamp(float(confidence), 1.0 / float(count), 1.0)
        probabilities = {}
        other_indices = [index for index in range(count) if index != level]
        remaining = max(0.0, 1.0 - confidence)
        each = remaining / float(len(other_indices)) if other_indices else 0.0
        for index in other_indices:
            probabilities[str(index)] = each
        probabilities[str(level)] = confidence
        total = sum(probabilities.values())
        probabilities[str(level)] += 1.0 - total
    score = sum(float(key) * float(value) for key, value in probabilities.items())
    max_prob = max(float(value) for value in probabilities.values())
    legend = {str(index): str(criteria[index]) for index in range(count)}
    return {
        "type": "score",
        "score": float(score),
        "legend": legend,
        "probabilities": probabilities,
        "confidence": float(max_prob if confidence is None else confidence),
    }


def _noul_answer(probability: float) -> Dict[str, Any]:
    probability = _clamp(float(probability), 0.0, 1.0)
    return {
        "type": "noul",
        "noul": float(probability),
        "confidence": float(max(probability, 1.0 - probability)),
    }


def _generic_mock_answer(question: Dict[str, Any]) -> Dict[str, Any]:
    qtype = question["type"]
    if qtype == "noul":
        return _noul_answer(0.72)
    criteria = question["criteria"]
    if qtype == "choice":
        keys = sorted(criteria.keys())
        return _choice_answer(criteria, keys[0], 0.62)
    return _score_answer(criteria, len(criteria) // 2, None)


def _option_slot_key(slot: int) -> str:
    return "slot_" + str(slot)


def mock_decision_answers(
    context: Dict[str, Any], questions: Dict[str, Dict[str, Any]]
) -> Dict[str, Dict[str, Any]]:
    """Deterministic mock answers aligned with the tactical baseline."""
    baseline = baseline_decision(context)
    baseline_action = baseline["action"]
    fallback_action = default_fallback_action(context, primary=baseline_action)
    answers: Dict[str, Dict[str, Any]] = {}
    control = bool(context.get("carrying") or context.get("keeper_pose"))
    action_confidences = {
        "kickoff": 0.78,
        "open_attack": 0.82,
        "pressured_carry": 0.80,
        "shooting_zone": 0.86,
        "keeper_hold": 0.78,
        "defending_tackle": 0.76,
        "chasing": 0.72,
    }
    action_conf = action_confidences.get(context.get("situation"), 0.78)
    for key, question in questions.items():
        qtype = question["type"]
        if qtype == "noul":
            if key == "has_control":
                answers[key] = _noul_answer(0.96 if control else 0.04)
            else:
                answers[key] = _generic_mock_answer(question)
        elif qtype == "choice":
            criteria = question["criteria"]
            if key == "action":
                chosen = baseline_action if baseline_action in criteria else sorted(criteria)[0]
                answers[key] = _choice_answer(criteria, chosen, action_conf)
            elif key == "if_closed":
                chosen = fallback_action if fallback_action in criteria else sorted(criteria)[0]
                answers[key] = _choice_answer(criteria, chosen, 0.74)
            elif key == "pass_target":
                open_target = context.get("open_target")
                slot = open_target if open_target is not None else _best_pass_target(context)
                chosen_key = _option_slot_key(slot) if slot is not None else sorted(criteria)[0]
                if chosen_key not in criteria:
                    chosen_key = sorted(criteria)[0]
                answers[key] = _choice_answer(criteria, chosen_key, 0.80)
            else:
                answers[key] = _generic_mock_answer(question)
        elif qtype == "score":
            criteria = question["criteria"]
            if key == "option_quality":
                situation = context.get("situation")
                level_map = {
                    "kickoff": 1,
                    "open_attack": 2,
                    "pressured_carry": 2 if context.get("open_target") is not None else 1,
                    "shooting_zone": 3,
                    "keeper_hold": 2 if context.get("open_target") is not None else 1,
                    "defending_tackle": 2 if context.get("legal_actions") else 1,
                    "chasing": 1,
                }
                level = min(len(criteria) - 1, max(0, level_map.get(situation, 1)))
                answers[key] = _score_answer(criteria, level, 0.74)
            else:
                answers[key] = _generic_mock_answer(question)
        else:
            answers[key] = _generic_mock_answer(question)
    return answers


def generic_mock_answers(
    questions: Dict[str, Dict[str, Any]]
) -> Dict[str, Dict[str, Any]]:
    return {key: _generic_mock_answer(question) for key, question in questions.items()}


# ---------------------------------------------------------------------------
# Google Decisions API client
# ---------------------------------------------------------------------------

def _to_plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _to_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(item) for item in value]
    for method_name in ("model_dump", "to_dict", "dict"):
        method = getattr(value, method_name, None)
        if callable(method):
            try:
                return _to_plain(method())
            except TypeError:
                try:
                    return _to_plain(method(exclude_none=True))
                except Exception:
                    pass
            except Exception:
                pass
    if hasattr(value, "__dict__"):
        return {
            key: _to_plain(item)
            for key, item in vars(value).items()
            if not key.startswith("_")
        }
    return str(value)


def _usage_int(usage: Dict[str, Any], *names: str) -> Optional[int]:
    for name in names:
        value = usage.get(name)
        if _finite(value):
            return int(value)
    return None


def _sanitize_error(message: Any, api_key: Optional[str]) -> str:
    text = str(message)
    if api_key:
        text = text.replace(api_key, "<redacted>")
    text = " ".join(text.split())
    if len(text) > 300:
        text = text[:297] + "..."
    return text


def _http_status(response: Any) -> Optional[int]:
    if response is None:
        return None
    status = getattr(response, "status", None)
    if status is None:
        getcode = getattr(response, "getcode", None)
        if callable(getcode):
            try:
                status = getcode()
            except Exception:
                status = None
    if _finite(status):
        return int(status)
    return None


def _normalize_answer(
    key: str, question: Dict[str, Any], raw: Any
) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("answer for " + key + " must be an object")
    qtype = question["type"]
    raw_type = raw.get("type")
    if raw_type is not None and raw_type != qtype:
        raise ValueError("answer type mismatch for " + key)
    if qtype == "noul":
        noul = raw.get("noul")
        if not _finite(noul) or not (0.0 <= float(noul) <= 1.0):
            raise ValueError("invalid noul answer for " + key)
        confidence = raw.get("confidence")
        if confidence is None:
            confidence = max(float(noul), 1.0 - float(noul))
        if not _finite(confidence):
            raise ValueError("invalid confidence for " + key)
        return {
            "type": "noul",
            "noul": float(noul),
            "confidence": _clamp(float(confidence), 0.0, 1.0),
        }
    if qtype == "choice":
        choice = raw.get("choice")
        criteria = question["criteria"]
        if not isinstance(choice, str) or choice not in criteria:
            raise ValueError("invalid choice answer for " + key)
        probabilities_raw = raw.get("probabilities")
        if not isinstance(probabilities_raw, dict):
            raise ValueError("missing choice probabilities for " + key)
        probabilities = {}
        for option, probability in probabilities_raw.items():
            if not _finite(probability):
                raise ValueError("invalid probability for " + key)
            probabilities[str(option)] = float(probability)
        confidence = raw.get("confidence", probabilities.get(choice))
        if not _finite(confidence):
            raise ValueError("invalid confidence for " + key)
        return {
            "type": "choice",
            "choice": choice,
            "probabilities": probabilities,
            "confidence": _clamp(float(confidence), 0.0, 1.0),
        }
    criteria = question["criteria"]
    score = raw.get("score")
    if not _finite(score):
        raise ValueError("invalid score answer for " + key)
    probabilities_raw = raw.get("probabilities")
    if not isinstance(probabilities_raw, dict):
        raise ValueError("missing score probabilities for " + key)
    probabilities = {}
    for level, probability in probabilities_raw.items():
        if not _finite(probability):
            raise ValueError("invalid score probability for " + key)
        probabilities[str(level)] = float(probability)
    legend_raw = raw.get("legend")
    if isinstance(legend_raw, dict):
        legend = {str(level): str(text) for level, text in legend_raw.items()}
    else:
        legend = {str(index): str(text) for index, text in enumerate(criteria)}
    confidence = raw.get("confidence")
    if confidence is None:
        confidence = max(probabilities.values()) if probabilities else 0.0
    if not _finite(confidence):
        raise ValueError("invalid confidence for " + key)
    return {
        "type": "score",
        "score": float(score),
        "legend": legend,
        "probabilities": probabilities,
        "confidence": _clamp(float(confidence), 0.0, 1.0),
    }


def _normalize_usage(
    response: Dict[str, Any],
    input_payload: Any,
    questions: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, Any], str]:
    estimated = estimate_usage(input_payload, questions)
    raw = response.get("usage")
    if not isinstance(raw, dict):
        return estimated, "estimated"
    total_input = _usage_int(raw, "total_input_tokens", "totalInputTokens")
    if total_input is None:
        return estimated, "estimated"
    total_output = _usage_int(raw, "total_output_tokens", "totalOutputTokens") or 0
    total_tokens = _usage_int(raw, "total_tokens", "totalTokens")
    if total_tokens is None:
        total_tokens = total_input + total_output
    modalities_raw = raw.get("input_tokens_by_modality") or raw.get(
        "inputTokensByModality"
    )
    modalities: List[Dict[str, Any]] = []
    if isinstance(modalities_raw, list):
        for item in modalities_raw:
            if not isinstance(item, dict):
                continue
            modality = item.get("modality")
            tokens = item.get("tokens")
            if isinstance(modality, str) and _finite(tokens):
                modalities.append({"modality": modality, "tokens": int(tokens)})
    if not modalities:
        modalities = list(estimated["input_tokens_by_modality"])
    return {
        "total_input_tokens": int(total_input),
        "input_tokens_by_modality": modalities,
        "total_output_tokens": int(total_output),
        "total_tokens": int(total_tokens),
    }, "api"


class GoogleDecisionClient:
    """Mock or live Google Gemini Decisions API client.

    Live mode reads ``GEMINI_API_KEY`` or ``GOOGLE_API_KEY`` from the environment
    only when needed. REST mode performs one urllib request per call with a strict
    timeout and measures round-trip time around the network operation.
    """

    def __init__(
        self,
        mode: str = "mock",
        model: str = DEFAULT_MODEL,
        api_key: Optional[str] = None,
        timeout_s: float = 5.0,
        transport: str = "auto",
        endpoint_template: str = DEFAULT_REST_ENDPOINT_TEMPLATE,
        sdk_client: Any = None,
    ) -> None:
        if mode not in ("mock", "live"):
            raise ValueError("mode must be 'mock' or 'live'")
        if model not in MODELS:
            raise ValueError("unsupported model: " + str(model))
        if transport not in ("auto", "sdk", "rest"):
            raise ValueError("transport must be 'auto', 'sdk', or 'rest'")
        if not _finite(timeout_s) or float(timeout_s) <= 0.0:
            raise ValueError("timeout_s must be positive")
        self.mode = mode
        self.model = model
        self._api_key = api_key
        self.timeout_s = float(timeout_s)
        self.transport = transport
        self.endpoint_template = endpoint_template
        self.sdk_client = sdk_client

    def _resolve_api_key(self) -> Optional[str]:
        if self.mode != "live":
            return None
        if self._api_key:
            return str(self._api_key)
        for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            value = os.environ.get(name)
            if value and value.strip():
                return value.strip()
        return None

    def _error_result(
        self,
        transport: str,
        model: str,
        error: str,
        http_status: Optional[int],
        rtt_ms: float,
    ) -> Dict[str, Any]:
        return {
            "ok": False,
            "mode": self.mode,
            "transport": transport,
            "model": model,
            "answers": {},
            "usage": {
                "total_input_tokens": 0,
                "input_tokens_by_modality": [],
                "total_output_tokens": 0,
                "total_tokens": 0,
            },
            "usage_source": "estimated",
            "http_status": http_status,
            "rtt_ms": round(float(rtt_ms), 3),
            "error": error,
        }

    def create_decision(
        self,
        model: Optional[str] = None,
        input: Any = None,
        questions: Optional[Dict[str, Dict[str, Any]]] = None,
        *,
        mock_context: Optional[Dict[str, Any]] = None,
        mock_answers: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        chosen_model = model or self.model
        if chosen_model not in MODELS:
            raise ValueError("unsupported model: " + str(chosen_model))
        if input is None or (isinstance(input, str) and not input.strip()):
            raise ValueError("input must be non-empty")
        if questions is None:
            raise ValueError("questions are required")
        validate_questions(questions)

        if self.mode == "mock":
            return self._create_mock(
                chosen_model,
                input,
                questions,
                mock_context=mock_context,
                mock_answers=mock_answers,
            )

        api_key = self._resolve_api_key()
        if not api_key:
            return self._error_result(
                "none", chosen_model, "missing_api_key", None, 0.0
            )
        if self.transport == "rest":
            return self._create_rest(chosen_model, input, questions, api_key)
        if self.transport == "sdk":
            return self._create_sdk(chosen_model, input, questions, api_key)
        # auto: prefer SDK when available or injected, otherwise REST fallback.
        if self.sdk_client is not None:
            return self._create_sdk(chosen_model, input, questions, api_key)
        try:
            import google.genai  # noqa: F401
        except Exception:
            return self._create_rest(chosen_model, input, questions, api_key)
        return self._create_sdk(chosen_model, input, questions, api_key)

    def _create_mock(
        self,
        model: str,
        input_payload: Any,
        questions: Dict[str, Dict[str, Any]],
        *,
        mock_context: Optional[Dict[str, Any]] = None,
        mock_answers: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        start = time.perf_counter()
        if mock_answers is not None:
            answers = {
                key: _to_plain(mock_answers[key])
                for key in questions
                if key in mock_answers
            }
            for key, question in questions.items():
                if key not in answers:
                    answers[key] = _generic_mock_answer(question)
        elif mock_context is not None:
            answers = mock_decision_answers(mock_context, questions)
        else:
            answers = generic_mock_answers(questions)
        usage = estimate_usage(input_payload, questions)
        rtt_ms = (time.perf_counter() - start) * 1000.0
        return {
            "ok": True,
            "mode": "mock",
            "transport": "mock",
            "model": model,
            "answers": answers,
            "usage": usage,
            "usage_source": "mock_estimate",
            "http_status": 200,
            "rtt_ms": round(rtt_ms, 3),
            "error": None,
        }

    def _normalize_response(
        self,
        response: Any,
        transport: str,
        model: str,
        input_payload: Any,
        questions: Dict[str, Dict[str, Any]],
        http_status: Optional[int],
        rtt_ms: float,
    ) -> Dict[str, Any]:
        plain = _to_plain(response)
        if not isinstance(plain, dict):
            return self._error_result(
                transport,
                model,
                "invalid_response: response is not an object",
                http_status,
                rtt_ms,
            )
        raw_answers = plain.get("answers")
        if not isinstance(raw_answers, dict):
            return self._error_result(
                transport,
                model,
                "invalid_response: missing answers",
                http_status,
                rtt_ms,
            )
        try:
            answers = {
                key: _normalize_answer(key, question, raw_answers.get(key))
                for key, question in questions.items()
            }
            usage, usage_source = _normalize_usage(plain, input_payload, questions)
        except (ValueError, TypeError) as exc:
            return self._error_result(
                transport,
                model,
                "invalid_response: " + _sanitize_error(exc, None),
                http_status,
                rtt_ms,
            )
        return {
            "ok": True,
            "mode": self.mode,
            "transport": transport,
            "model": model,
            "answers": answers,
            "usage": usage,
            "usage_source": usage_source,
            "http_status": http_status,
            "rtt_ms": round(float(rtt_ms), 3),
            "error": None,
        }

    def _create_rest(
        self,
        model: str,
        input_payload: Any,
        questions: Dict[str, Dict[str, Any]],
        api_key: str,
    ) -> Dict[str, Any]:
        endpoint = self.endpoint_template.format(model=model)
        body = {
            "model": model,
            "input": input_payload,
            "questions": questions,
        }
        encoded = json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=encoded,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            method="POST",
        )
        start = time.perf_counter()
        http_status: Optional[int] = None
        raw_body: Optional[bytes] = None
        error_message: Optional[str] = None
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                http_status = _http_status(response)
                raw_body = response.read()
        except urllib.error.HTTPError as exc:
            http_status = int(exc.code) if _finite(exc.code) else None
            try:
                raw_body = exc.read()
            except Exception:
                raw_body = None
            detail = ""
            if raw_body:
                try:
                    parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
                    if isinstance(parsed, dict):
                        error_obj = parsed.get("error")
                        if isinstance(error_obj, dict):
                            detail = str(error_obj.get("message") or "")
                        elif error_obj is not None:
                            detail = str(error_obj)
                except Exception:
                    detail = raw_body.decode("utf-8", errors="replace")
            base = "HTTP " + str(http_status or exc.code)
            if detail:
                base += ": " + detail
            elif getattr(exc, "reason", None):
                base += ": " + str(exc.reason)
            error_message = _sanitize_error(base, api_key)
        except Exception as exc:
            rtt_ms = (time.perf_counter() - start) * 1000.0
            return self._error_result(
                "rest",
                model,
                "request_failed: "
                + _sanitize_error(type(exc).__name__ + ": " + str(exc), api_key),
                http_status,
                rtt_ms,
            )
        rtt_ms = (time.perf_counter() - start) * 1000.0
        if error_message is not None:
            return self._error_result(
                "rest", model, error_message, http_status, rtt_ms
            )
        try:
            response_json = json.loads(
                (raw_body or b"").decode("utf-8", errors="replace")
            )
        except Exception as exc:
            return self._error_result(
                "rest",
                model,
                "invalid_json: " + _sanitize_error(exc, api_key),
                http_status,
                rtt_ms,
            )
        return self._normalize_response(
            response_json,
            "rest",
            model,
            input_payload,
            questions,
            http_status,
            rtt_ms,
        )

    def _create_sdk(
        self,
        model: str,
        input_payload: Any,
        questions: Dict[str, Dict[str, Any]],
        api_key: str,
    ) -> Dict[str, Any]:
        start = time.perf_counter()
        try:
            client = self.sdk_client
            if client is None:
                from google import genai  # type: ignore

                http_options = {
                    "api_version": "v1beta",
                    "timeout": int(max(1.0, self.timeout_s * 1000.0)),
                }
                try:
                    client = genai.Client(api_key=api_key, http_options=http_options)
                except TypeError:
                    client = genai.Client(http_options=http_options)
            response = client.decisions.create(
                model=model, input=input_payload, questions=questions
            )
            rtt_ms = (time.perf_counter() - start) * 1000.0
        except Exception as exc:
            rtt_ms = (time.perf_counter() - start) * 1000.0
            return self._error_result(
                "sdk",
                model,
                "request_failed: "
                + _sanitize_error(type(exc).__name__ + ": " + str(exc), api_key),
                None,
                rtt_ms,
            )
        return self._normalize_response(
            response,
            "sdk",
            model,
            input_payload,
            questions,
            200,
            rtt_ms,
        )
