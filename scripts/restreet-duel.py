#!/usr/bin/env python3
"""Compact dual-pad closed-loop example for an already running match.

Assume the operator visually confirmed pad 0 is team 0, pad 1 is team 1 and
the Adidas-Z5 camera where world +x points screen left, +z maps screen up
(use --flip-z if not). No captures, menus, launcher or OS input are used.
"""
import argparse
import json
import math
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import pass_evidence
from restreet_env import pitch as P
from restreet_env import session as S

HOLD_MS = 160
LOOP_PERIOD = 0.2
ACTION_RESERVE = HOLD_MS / 1000.0 + 0.03
STREAM_TTL_MS = 350
CONTINUOUS_LOOP_PERIOD = 0.066
CONTINUOUS_ACTION_RESERVE = STREAM_TTL_MS / 1000.0 + 0.03
STATUS_TIMEOUT_SECONDS = 3.0
PAIR_TIMEOUT_SECONDS = 10.0
ONLY_PHASE = 12
TEAM_SIZE = 5
MAX_AGE_MS = getattr(P, "MAX_AGE_NS", 300_000_000) / 1_000_000.0
NEAR_BALL = 6.0
SHOT_RANGE = 30.0
SHOT_PERIOD = 5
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
ALLOWED_BUTTONS = ("", "B")
ALLOWED_STREAM_BUTTONS = ("", "A", "B", "X")
REQUIRED_KEYS = (
    "ok", "seq", "monotonic_ns", "age_ms", "rejected", "tick", "play_ticks",
    "phase", "paused", "clock", "tick_fraction", "score", "attempted",
    "completed", "active", "handler", "candidate_team", "candidate_slot",
    "ball", "vector32", "players",
)


def monotonic():
    return time.monotonic()


def sleep(seconds):
    time.sleep(seconds)


def emit(payload):
    print(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                     allow_nan=False), flush=True)


def _is_int(value):
    return type(value) is int


def _is_num(value):
    return type(value) in (int, float) and math.isfinite(value)


def _int_pair(value, minimum):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    if not all(_is_int(item) and item >= minimum for item in value):
        return None
    return [int(value[0]), int(value[1])]


def _triple(value):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    if not all(_is_num(item) for item in value):
        return None
    return tuple(float(item) for item in value)


def _parse_seconds(text):
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("seconds must be between 1 and 15") from exc
    if not math.isfinite(value) or not 1.0 <= value <= 15.0:
        raise argparse.ArgumentTypeError("seconds must be between 1 and 15")
    return value


def _axis(value):
    value = round(max(-1.0, min(1.0, value)), 4)
    return 0.0 if value == 0.0 else value


def _stick_to(px, pz, tx, tz, flip_z):
    dx, dz = tx - px, tz - pz
    norm = math.hypot(dx, dz)
    if norm <= 1e-9:
        return 0.0, 0.0
    lx = -dx / norm
    ly = dz / norm
    if flip_z:
        ly = -ly
    return _axis(lx), _axis(ly)


def choose_action(team, sample, home_attack, flip_z, step):
    """Pure replaceable policy; returns stick and B only."""
    players = {}
    for slot, row_team, x, y, z in sample["players"]:
        if row_team == team:
            players[slot] = (float(x), float(y), float(z))
    active_slot = sample["active"][team]
    px, py, pz = players[active_slot]
    bx, by, bz = (float(v) for v in sample["ball"])

    def ball_distance(position):
        return math.dist(position, (bx, by, bz))

    active_distance = ball_distance((px, py, pz))
    nearest_slot = min(players, key=lambda slot: ball_distance(players[slot]))
    attack_x = (1.0 if home_attack == "left" else -1.0) * (
        1.0 if team == 0 else -1.0)
    # Telemetry exposes no pitch bounds: goals are assumed at +-GOAL_X, z=0.
    goal_x, goal_z = attack_x * GOAL_X, GOAL_Z
    goal_distance = math.hypot(goal_x - px, goal_z - pz)
    if nearest_slot == active_slot and active_distance <= NEAR_BALL:
        lx, ly = _stick_to(px, pz, goal_x, goal_z, flip_z)
    else:
        lx, ly = _stick_to(px, pz, bx, bz, flip_z)
    buttons = ""
    if (active_distance <= NEAR_BALL and goal_distance <= SHOT_RANGE
            and sample["candidate_team"] == team
            and sample["candidate_slot"] == active_slot
            and step % SHOT_PERIOD == 0):
        buttons = "B"
    return {"lx": lx, "ly": ly, "buttons": buttons}


def _open_forward_target(active_slot, origin, players, opponents,
                         attack_x, max_range):
    px, _py, _pz = origin
    target, target_distance = None, None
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
        if target is None or distance < target_distance:
            target, target_distance = pos, distance
    return target


def _attack_x(team, home_attack):
    return 1.0 if (home_attack == "left") == (team == 0) else -1.0


def _keeper_pose(team, sample, attack_x):
    """Held-ball geometry near the team's goal. The ring has no role ID."""
    slot = sample["active"][team]
    if (slot < 0 or sample["handler"] != slot or sample["candidate_team"] != team
            or sample["candidate_slot"] != slot):
        return False
    bx, by, bz = sample["ball"]
    for player, side, px, py, pz in sample["players"]:
        if player == slot and side == team:
            return (abs(px + attack_x * GOAL_X) <= KEEPER_OWN_GOAL_DEPTH
                    and KEEPER_BALL_MIN_HEIGHT <= by <= KEEPER_BALL_MAX_HEIGHT
                    and math.hypot(px - bx, pz - bz) <= KEEPER_CLOSE_XZ
                    and math.dist((px, py, pz), sample["ball"]) <= NEAR_BALL)
    return False


def choose_continuous_action(team, sample, home_attack, flip_z, step):
    """Continuous-mode policy with sprint, pass, shot and tackle."""
    players = {}
    for slot, row_team, x, y, z in sample["players"]:
        if row_team == team:
            players[slot] = (float(x), float(y), float(z))
    opponents = [
        (float(x), float(y), float(z))
        for _slot, row_team, x, y, z in sample["players"]
        if row_team != team
    ]
    active_slot = sample["active"][team]
    px, py, pz = players[active_slot]
    bx, by, bz = (float(v) for v in sample["ball"])

    def ball_distance(position):
        return math.dist(position, (bx, by, bz))

    active_distance = ball_distance((px, py, pz))
    nearest_slot = min(players, key=lambda slot: ball_distance(players[slot]))
    attack_x = _attack_x(team, home_attack)
    goal_x, goal_z = attack_x * GOAL_X, GOAL_Z
    goal_distance = math.hypot(goal_x - px, goal_z - pz)
    opponent_ball_distance = min(ball_distance(pos) for pos in opponents)
    team_ball_distance = min(ball_distance(pos) for pos in players.values())
    defending_close = (
        active_distance <= TACKLE_RANGE
        and (
            sample["candidate_team"] == 1 - team
            or opponent_ball_distance < team_ball_distance
        )
    )
    carrying = nearest_slot == active_slot and active_distance <= NEAR_BALL
    if defending_close:
        lx, ly = _stick_to(px, pz, bx, bz, flip_z)
        return {"lx": lx, "ly": ly, "buttons": "X", "rt": 0.0}
    if carrying:
        origin = (px, py, pz)
        open_target = _open_forward_target(
            active_slot, origin, players, opponents, attack_x, PASS_RANGE)
        keeper_target = None
        if _keeper_pose(team, sample, attack_x):
            keeper_target = _open_forward_target(
                active_slot, origin, players, opponents, attack_x, KEEPER_PASS_RANGE)
        lx, ly = _stick_to(px, pz, goal_x, goal_z, flip_z)
        if keeper_target is not None:
            tx, _ty, tz = keeper_target
            lx, ly = _stick_to(px, pz, tx, tz, flip_z)
            buttons = "A" if step % KEEPER_PULSE_PERIOD == 0 else ""
            return {"lx": lx, "ly": ly, "buttons": buttons, "rt": 0.0}
        defender_distance = min(math.dist(origin, pos) for pos in opponents)
        shot_ready = (
            active_distance <= NEAR_BALL
            and goal_distance <= SHOT_RANGE
            and sample["candidate_team"] == team
            and sample["candidate_slot"] == active_slot
        )
        if defender_distance <= DEFENDER_PRESSURE and open_target is not None:
            tx, _ty, tz = open_target
            lx, ly = _stick_to(px, pz, tx, tz, flip_z)
            return {"lx": lx, "ly": ly, "buttons": "A", "rt": SPRINT_RT}
        if shot_ready:
            return {"lx": lx, "ly": ly, "buttons": "B", "rt": SPRINT_RT}
        return {"lx": lx, "ly": ly, "buttons": "", "rt": SPRINT_RT}
    lx, ly = _stick_to(px, pz, bx, bz, flip_z)
    return {"lx": lx, "ly": ly, "buttons": "", "rt": SPRINT_RT}


def _check_sample(raw, state):
    if not isinstance(raw, dict) or raw.get("ok") is not True:
        return "stale", None
    if any(key not in raw for key in REQUIRED_KEYS):
        return "malformed", None
    age = raw["age_ms"]
    if not _is_num(age) or age < 0:
        return "malformed", None
    if age > MAX_AGE_MS:
        return "stale", None
    if not (
        _is_int(raw["seq"]) and raw["seq"] >= 0
        and _is_int(raw["monotonic_ns"]) and raw["monotonic_ns"] >= 0
        and _is_int(raw["rejected"]) and raw["rejected"] >= 0
        and _is_int(raw["tick"]) and raw["tick"] >= 0
        and _is_int(raw["play_ticks"]) and _is_int(raw["clock"])
        and _is_num(raw["tick_fraction"]) and _is_int(raw["handler"])
    ):
        return "malformed", None
    score = _int_pair(raw["score"], 0)
    active = _int_pair(raw["active"], -1)
    if (score is None or active is None
            or _int_pair(raw["attempted"], 0) is None
            or _int_pair(raw["completed"], 0) is None
            or _triple(raw["ball"]) is None or _triple(raw["vector32"]) is None):
        return "malformed", None
    phase, paused = raw["phase"], raw["paused"]
    if not _is_int(phase) or not _is_int(paused) or paused not in (0, 1):
        return "malformed", None
    candidate_team, candidate_slot = raw["candidate_team"], raw["candidate_slot"]
    if not (_is_int(candidate_team) and _is_int(candidate_slot)):
        return "malformed", None
    if candidate_team == -1:
        if candidate_slot != -1:
            return "malformed", None
    elif candidate_team not in (0, 1) or candidate_slot < 0:
        return "malformed", None

    raw_players = raw["players"]
    if not isinstance(raw_players, (list, tuple)):
        return "malformed", None
    players, counts = {}, {0: 0, 1: 0}
    for row in raw_players:
        if not isinstance(row, (list, tuple)) or len(row) != 5:
            return "malformed", None
        slot, player_team, x, y, z = row
        if not (_is_int(slot) and slot >= 0 and _is_int(player_team)
                and player_team in (0, 1)
                and all(_is_num(v) for v in (x, y, z))):
            return "malformed", None
        if (player_team, slot) in players:
            return "malformed", None
        players[(player_team, slot)] = (float(x), float(y), float(z))
        counts[player_team] += 1
    if (len(raw_players) != 2 * TEAM_SIZE or counts[0] != TEAM_SIZE
            or counts[1] != TEAM_SIZE):
        return "malformed", None
    for team in (0, 1):
        if active[team] < 0 or (team, active[team]) not in players:
            return "inactive_slot", None

    seq, mono = raw["seq"], raw["monotonic_ns"]
    rejected, tick = raw["rejected"], raw["tick"]
    if state["seq"] is not None and seq <= state["seq"]:
        return "stale", None
    if state["monotonic_ns"] is not None and mono <= state["monotonic_ns"]:
        return "stale", None
    if state["rejected"] is not None:
        if rejected > state["rejected"]:
            return "rejected_increased", None
        if rejected != state["rejected"]:
            return "rejected_changed", None
    if paused:
        return "paused", None
    if state["phase"] is None:
        if phase != ONLY_PHASE:
            return "unknown_phase", None
    elif phase != ONLY_PHASE or phase != state["phase"]:
        return "phase_changed", None
    if state["score"] is not None and score != state["score"]:
        return "score_changed", None
    if state["tick"] is not None and tick <= state["tick"]:
        return "stalled_tick", None
    return None, {
        "seq": seq, "monotonic_ns": mono, "rejected": rejected, "tick": tick,
        "phase": phase, "score": score, "age_ms": float(age),
    }


def _make_action(action):
    if not isinstance(action, dict) or set(action) - {"lx", "ly", "buttons"}:
        raise ValueError("invalid policy action")
    lx, ly = action.get("lx"), action.get("ly")
    buttons = action.get("buttons", "")
    if not (_is_num(lx) and _is_num(ly)
            and -1.0 <= float(lx) <= 1.0 and -1.0 <= float(ly) <= 1.0):
        raise ValueError("invalid policy stick")
    if buttons not in ALLOWED_BUTTONS:
        raise ValueError("forbidden policy button")
    return {"lx": float(lx), "ly": float(ly), "buttons": buttons,
            "hold_ms": HOLD_MS}


def _make_stream_action(action, ttl_ms):
    if not isinstance(action, dict):
        raise ValueError("invalid policy action")
    if set(action) - {"lx", "ly", "buttons", "rt"}:
        raise ValueError("invalid policy action")
    lx, ly = action.get("lx"), action.get("ly")
    buttons = action.get("buttons", "")
    rt = action.get("rt", 0.0)
    if not (_is_num(lx) and _is_num(ly)
            and -1.0 <= float(lx) <= 1.0 and -1.0 <= float(ly) <= 1.0):
        raise ValueError("invalid policy stick")
    if buttons not in ALLOWED_STREAM_BUTTONS:
        raise ValueError("forbidden policy button")
    if not _is_num(rt) or not 0.0 <= float(rt) <= 1.0:
        raise ValueError("invalid policy trigger")
    return {"lx": float(lx), "ly": float(ly), "buttons": buttons,
            "rt": float(rt), "hold_ms": ttl_ms}


def _check_pair_response(response):
    if not isinstance(response, dict) or response.get("ok") is not True:
        return False
    for key in ("first", "second"):
        result = response.get(key)
        if not isinstance(result, dict) or result.get("ok") is not True:
            return False
        driver = result.get("driver_read")
        if not isinstance(driver, dict):
            return False
        if not all(isinstance(driver.get(stage), bool)
                   for stage in ("press", "release")):
            return False
    return True


def _check_stream_response(response, ttl_ms):
    if not isinstance(response, dict) or response.get("ok") is not True:
        return False
    if response.get("error") is not None:
        return False
    for key in ("first", "second"):
        result = response.get(key)
        if not isinstance(result, dict):
            return False
        for field in ("ack_packet", "packet"):
            value = result.get(field)
            if not _is_int(value) or value < 0:
                return False
        if "ttl_ms" not in result:
            return False
        if not _is_int(result["ttl_ms"]) or result["ttl_ms"] != ttl_ms:
            return False
    return True


def _release_all(socket_path):
    try:
        response = S.send_control_request(
            socket_path, {"cmd": "release_all"},
            timeout=STATUS_TIMEOUT_SECONDS)
    except Exception as exc:
        detail = str(exc) or type(exc).__name__
        return {"ok": False, "error": f"release_all request failed: {detail}"}
    if not isinstance(response, dict):
        return {"ok": False, "error": "invalid release_all response"}
    if response.get("ok") is not True:
        error = response.get("error")
        if not isinstance(error, str) or not error:
            error = "release_all failed"
        return {"ok": False, "error": error}
    return {"ok": True, "error": None}


def _finish(summary, ok, reason, command_times):
    if len(command_times) >= 2:
        span = command_times[-1] - command_times[0]
        if span > 0:
            rate = (len(command_times) - 1) / span
            summary["cadence_hz"] = round(rate, 3)
            summary["cadence_ms"] = round(1000.0 / rate, 3)
    summary["ok"] = bool(ok)
    summary["reason"] = reason
    return summary


def _keeper_evidence(path, requests, last_seq, home_attack, keeper_slots=None):
    """Inspect the ring once, after release. Never wait for another frame."""
    report = {"scope": "telemetry_only", "acknowledged_pulses": len(requests),
              "keeper_slots": keeper_slots, "passes": [],
              "unconfirmed_passes": [], "reason": "no_request"}
    if not requests:
        return report
    first_seq = requests[0][0]
    try:
        rows = P.history(path, first_seq, last_seq)
    except (OSError, ValueError):
        report["reason"] = "history_unavailable"
        return report
    # One distribution can take several pulses. Count a completed pass only
    # once, even when several windows contain the same counter transition.
    counted = set()
    for seq, team, sent_ns, rejected in requests:
        start = seq - first_seq
        anchor = rows[start]
        key = (team, anchor["completed"][team])
        if key in counted:
            continue
        actor = anchor["active"][team]
        if anchor["rejected"] != rejected:
            report["reason"] = "rejected_changed"
            continue
        if not 0 <= sent_ns - anchor["monotonic_ns"] <= P.MAX_AGE_NS:
            report["reason"] = "stale_anchor"
            continue
        window = []
        boundary = None
        for row in rows[start:]:
            if row["phase"] != ONLY_PHASE or row["paused"]:
                boundary = "play_interrupted"
                break
            if window and row["monotonic_ns"] - window[-1]["monotonic_ns"] > 150_000_000:
                boundary = "publication_gap"
                break
            if row["monotonic_ns"] <= sent_ns and (
                    row["active"][team] != actor
                    or not _keeper_pose(team, row, _attack_x(team, home_attack))
                    or row["attempted"] != anchor["attempted"]
                    or row["completed"] != anchor["completed"]):
                window.clear()
                break
            window.append(row)
            if row["monotonic_ns"] - sent_ns > pass_evidence.MAX_WINDOW_NS:
                break
        if not window:
            report["reason"] = boundary or "anchor_changed"
            continue
        if window[-1]["monotonic_ns"] <= sent_ns:
            if report["reason"] == "no_request":
                report["reason"] = boundary or "no_post_sample"
            continue
        # A long stall can generate dozens of overlapping pulse windows.
        # Avoid decoding every player repeatedly when no attempt was recorded.
        if all(r["attempted"][team] == anchor["attempted"][team] for r in window):
            report["reason"] = boundary or "no_attempt"
            continue
        result = pass_evidence.evaluate_trajectory(window, team=team, sent_ns=sent_ns)
        report["reason"] = result["reason"]
        if result["ok"]:
            counted.add(key)
            # An outfielder can also meet the held-ball geometry. Attribute
            # a trajectory only to the operator's observed slot for this team.
            matched = keeper_slots is not None and result["actor"] == keeper_slots[team]
            report["passes" if matched else "unconfirmed_passes"].append({
                "team": team, "request_seq": seq,
                "end_seq": window[result["samples"] - 1]["seq"],
                **{k: result[k] for k in ("actor", "receiver", "ball_move",
                   "receiver_distance", "attempted_delta", "completed_delta")},
            })
    if counted:
        report["reason"] = "observed" if report["passes"] else "unconfirmed_role"
    return report


def run_duel(args, policy_fn=None):
    continuous = bool(getattr(args, "continuous", False))
    ttl_ms = STREAM_TTL_MS if continuous else HOLD_MS
    loop_period = CONTINUOUS_LOOP_PERIOD if continuous else LOOP_PERIOD
    action_reserve = (
        CONTINUOUS_ACTION_RESERVE if continuous else ACTION_RESERVE
    )
    if policy_fn is None:
        policy_fn = choose_continuous_action if continuous else choose_action
    command_times = []
    keeper_requests = []
    summary = {
        "ok": False, "session": getattr(args, "session", None),
        "commands": 0, "cadence_hz": 0.0, "cadence_ms": 0.0,
        "seq": 0, "score": None, "age_ms": None,
        "driver_reads": {
            "pad0": {"press": 0, "release": 0},
            "pad1": {"press": 0, "release": 0},
        },
        "reason": "not_started",
    }
    if not getattr(args, "confirmed_play", False):
        return _finish(summary, False, "confirmation_required", command_times)
    if args.home_attack not in ("left", "right"):
        return _finish(summary, False, "invalid_home_attack", command_times)
    if not _is_num(args.seconds) or not 1.0 <= float(args.seconds) <= 15.0:
        return _finish(summary, False, "invalid_seconds", command_times)
    try:
        session_id = S.validate_session_id(args.session)
        directory, meta = S.read_session_metadata(session_id)
    except Exception:
        return _finish(summary, False, "session_error", command_times)
    if meta.get("state") != "running":
        return _finish(summary, False, "session_not_running", command_times)
    if meta.get("dual") is not True:
        return _finish(summary, False, "dual_required", command_times)
    if meta.get("telemetry") is not True:
        return _finish(summary, False, "telemetry_required", command_times)
    try:
        remaining = S.require_live_metadata(meta, hold_ms=ttl_ms)
    except S.SessionError as exc:
        if "deadline" in str(exc):
            return _finish(summary, True, "time_budget", command_times)
        return _finish(summary, False, "session_error", command_times)
    try:
        directory, meta, socket_path = S.control_socket_path(session_id)
    except Exception:
        return _finish(summary, False, "session_error", command_times)
    if meta.get("dual") is not True:
        return _finish(summary, False, "dual_required", command_times)
    if meta.get("telemetry") is not True:
        return _finish(summary, False, "telemetry_required", command_times)
    try:
        if remaining < action_reserve:
            return _finish(summary, True, "time_budget", command_times)
        try:
            status = S.send_control_request(
                socket_path, {"cmd": "status"},
                timeout=STATUS_TIMEOUT_SECONDS)
        except Exception:
            return _finish(summary, False, "input_error", command_times)
        if not isinstance(status, dict) or status.get("ok") is not True:
            return _finish(summary, False, "status_error", command_times)
        if status.get("running") is not True:
            return _finish(summary, False, "session_not_running", command_times)
        if status.get("dual") is not True:
            return _finish(summary, False, "dual_required", command_times)

        pitch_path = directory / S.PITCH_FILE_NAME
        loop_started = monotonic()
        budget_end = loop_started + float(args.seconds)
        next_tick = loop_started
        last_seq = 0
        state = {
            "seq": None, "monotonic_ns": None, "rejected": None,
            "tick": None, "phase": None, "score": None,
        }
        ok, reason = False, "not_started"
        try:
            while True:
                now = monotonic()
                if budget_end - now < action_reserve:
                    ok, reason = True, "time_budget"
                    break
                if now < next_tick:
                    sleep(next_tick - now)
                    now = monotonic()
                    if budget_end - now < action_reserve:
                        ok, reason = True, "time_budget"
                        break
                try:
                    remaining = S.require_live_metadata(
                        meta, hold_ms=ttl_ms)
                except S.SessionError as exc:
                    ok = "deadline" in str(exc)
                    reason = "time_budget" if ok else "session_error"
                    break
                if remaining < action_reserve:
                    ok, reason = True, "time_budget"
                    break
                try:
                    read_started = monotonic()
                    raw = P.read(pitch_path, after=last_seq)
                except Exception:
                    ok, reason = False, "stale"
                    break
                if not isinstance(raw, dict):
                    ok, reason = False, "stale"
                    break
                if raw.get("ok") is not True:
                    ok = False
                    reason = (
                        "malformed"
                        if raw.get("error") == "invalid_sample"
                        else "stale"
                    )
                    break
                error, sample = _check_sample(raw, state)
                if error is not None:
                    ok, reason = False, error
                    break
                state.update(
                    seq=sample["seq"], monotonic_ns=sample["monotonic_ns"],
                    rejected=sample["rejected"], tick=sample["tick"],
                    phase=sample["phase"], score=sample["score"])
                last_seq = sample["seq"]
                summary["seq"] = sample["seq"]
                summary["score"] = list(sample["score"])
                summary["age_ms"] = sample["age_ms"]
                if budget_end - monotonic() < action_reserve:
                    ok, reason = True, "time_budget"
                    break
                step = summary["commands"]
                try:
                    if continuous:
                        first = _make_stream_action(
                            policy_fn(
                                0, raw, args.home_attack,
                                bool(getattr(args, "flip_z", False)), step),
                            ttl_ms)
                        second = _make_stream_action(
                            policy_fn(
                                1, raw, args.home_attack,
                                bool(getattr(args, "flip_z", False)), step),
                            ttl_ms)
                    else:
                        first = _make_action(
                            policy_fn(
                                0, raw, args.home_attack,
                                bool(getattr(args, "flip_z", False)), step))
                        second = _make_action(
                            policy_fn(
                                1, raw, args.home_attack,
                                bool(getattr(args, "flip_z", False)), step))
                except Exception:
                    ok, reason = False, "input_error"
                    break
                try:
                    sent_at = monotonic()
                    remaining = min(
                        budget_end - sent_at,
                        S.require_live_metadata(meta, hold_ms=ttl_ms))
                    if (
                        sample["age_ms"]
                        + (sent_at - read_started) * 1000
                        > MAX_AGE_MS
                    ):
                        ok, reason = False, "stale"
                        break
                    if remaining < action_reserve:
                        ok, reason = True, "time_budget"
                        break
                    if continuous:
                        payload = {
                            "cmd": "stream_pair", "first": first,
                            "second": second, "ttl_ms": ttl_ms,
                        }
                    else:
                        payload = {
                            "cmd": "pair", "first": first, "second": second,
                        }
                    # Use the publisher's clock domain, which can differ from
                    # Python's monotonic() on macOS after a system sleep.
                    if continuous:
                        sent_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
                    response = S.send_control_request(
                        socket_path, payload,
                        timeout=min(remaining, PAIR_TIMEOUT_SECONDS))
                except Exception:
                    ok, reason = False, "input_error"
                    break
                if continuous:
                    response_ok = _check_stream_response(response, ttl_ms)
                else:
                    response_ok = _check_pair_response(response)
                if not response_ok:
                    ok, reason = False, "input_error"
                    break
                if continuous and policy_fn is choose_continuous_action:
                    for team, action in enumerate((first, second)):
                        if action["buttons"] == "A" and _keeper_pose(
                                team, raw, _attack_x(team, args.home_attack)):
                            keeper_requests.append((raw["seq"], team, sent_ns, raw["rejected"]))
                if not continuous:
                    for pad, key in (("pad0", "first"), ("pad1", "second")):
                        driver = response[key]["driver_read"]
                        for stage in ("press", "release"):
                            if driver[stage]:
                                summary["driver_reads"][pad][stage] += 1
                summary["commands"] += 1
                command_times.append(sent_at)
                next_tick += loop_period
                now = monotonic()
                if next_tick <= now:
                    next_tick = now
        except KeyboardInterrupt:
            ok, reason = False, "interrupted"
        return _finish(summary, ok, reason, command_times)
    finally:
        if continuous:
            release = _release_all(socket_path)
            summary["release_all"] = release
            if not release["ok"]:
                if summary.get("ok") is True:
                    summary["reason"] = "release_failed"
                summary["ok"] = False
            if policy_fn is choose_continuous_action:
                summary["keeper"] = _keeper_evidence(
                    directory / S.PITCH_FILE_NAME, keeper_requests,
                    summary["seq"], args.home_attack, getattr(args, "keeper_slots", None))


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True)
    parser.add_argument("--confirmed-play", action="store_true")
    parser.add_argument("--seconds", type=_parse_seconds, default=5.0)
    parser.add_argument("--home-attack", choices=("left", "right"), required=True)
    parser.add_argument("--flip-z", action="store_true")
    parser.add_argument("--continuous", action="store_true", default=False,
                        help="stream lease-refreshed paired controls at ~15 Hz")
    parser.add_argument("--keeper-slots", type=int, nargs=2, choices=range(P.PLAYER_COUNT),
                        metavar=("HOME", "AWAY"),
                        help="keeper slots observed at kickoff, for reporting only")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        summary = run_duel(args)
    except KeyboardInterrupt:
        summary = {
            "ok": False, "session": args.session, "commands": 0,
            "cadence_hz": 0.0, "cadence_ms": 0.0, "seq": 0, "score": None,
            "age_ms": None, "driver_reads": {
                "pad0": {"press": 0, "release": 0},
                "pad1": {"press": 0, "release": 0}},
            "reason": "interrupted",
        }
    emit(summary)
    return 0 if summary.get("ok") is True else 1


if __name__ == "__main__":
    sys.exit(main())
