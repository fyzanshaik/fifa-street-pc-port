#!/usr/bin/env python3
"""Standalone Harbor post-match verifier for ReStreet match tasks.

Reads only immutable session artifacts:
  result.json, session.json, pitch-positions.jsonl / pitch-stream.jsonl,
  task-run.json, action-effects.jsonl, game.log, optional live-samples.jsonl.

Writes a deterministic verification.json and exits 0 (PASS) or 1 (FAIL).
Never launches the game or reads personal saves / binary captures.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

try:
    from restreet_env import match_task as MT
except Exception:  # pragma: no cover - allow verifier standalone path fallback
    MT = None  # type: ignore

SCHEMA_VERSION = 1

REQUIRED_SCORECARD_PRIMITIVES = (
    "short_pass",
    "through_pass",
    "lob_pass",
    "shoot",
    "switch_defender",
    "rush_keeper",
    "street_control",
    "flick_up",
    "standing_tackle",
    "skills",
)

PASS_PRIMITIVES = frozenset({
    "short_pass", "through_pass", "lob_pass", "flair_pass", "give_and_go", "clear",
})
SHOT_PRIMITIVES = frozenset({"shoot", "flair_shot"})
MOVEMENT_PRIMITIVES = frozenset({"movement", "sprint", "carry", "chase"})
DEFEND_PRIMITIVES = frozenset({"jockey", "contain"})

CONFIRM_WINDOW_MS = {
    "short_pass": 1600.0,
    "through_pass": 1900.0,
    "lob_pass": 2400.0,
    "flair_pass": 1700.0,
    "give_and_go": 1900.0,
    "clear": 2000.0,
    "shoot": 1800.0,
    "flair_shot": 1800.0,
    "switch_defender": 1200.0,
    "rush_keeper": 1700.0,
    "street_control": 1500.0,
    "flick_up": 1500.0,
    "standing_tackle": 1700.0,
    "jockey": 1200.0,
    "contain": 1200.0,
    "skills": 1600.0,
    "tactics": 2000.0,
    "movement": 1000.0,
    "sprint": 1000.0,
    "carry": 1000.0,
    "chase": 1200.0,
    "shield": 1000.0,
}

CONFIRM_METHODS = {
    "short_pass": "team attempted/completed counter delta, else ball travel with selection change",
    "through_pass": "team attempted/completed counter delta, else ball travel with selection change",
    "lob_pass": "team attempted/completed counter delta, else ball travel with selection change",
    "flair_pass": "team attempted/completed counter delta, else ball travel with selection change",
    "give_and_go": "team attempted/completed counter delta, else ball travel with selection change",
    "clear": "team attempted/completed counter delta, else ball travel with selection change",
    "shoot": "goal delta, else high-speed ball travel toward opponent goal",
    "flair_shot": "goal delta, else high-speed ball travel toward opponent goal",
    "switch_defender": "active[team] selection change",
    "rush_keeper": "active[team] selection change or own-goal player forward motion",
    "street_control": "close-touch window near ball with active/ball displacement",
    "flick_up": "ball height gain near active player",
    "standing_tackle": "candidate/possession swing to team or ball-distance contest swing",
    "jockey": "selected player planar displacement while defending",
    "contain": "selected player planar displacement while defending",
    "skills": "carried-ball active/ball lateral displacement or heading change",
    "tactics": "team formation centroid shift",
    "movement": "selected player planar displacement",
    "sprint": "selected player planar displacement",
    "carry": "selected player planar displacement",
    "chase": "selected player planar displacement",
    "shield": "selected player planar displacement or ball protection",
}

CADENCE_RE = re.compile(
    r"VulkanFrameCadence: seconds=([\d.]+) presents=(\d+) repeated=(\d+) "
    r"skipped=(\d+) new_frame_ms median=([\d.]+) p95=([\d.]+) max=([\d.]+)"
)
PRESENT_RE = re.compile(r"VulkanPresentTiming: calls=(\d+) timeouts=(\d+)")


def _is_num(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _round(value: float, digits: int = 4) -> float:
    result = round(float(value), digits)
    return 0.0 if result == 0.0 else result


def _read_json(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not path.is_file():
        return None, "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, "invalid_json: " + str(exc)
    if not isinstance(data, dict):
        return None, "expected_object"
    return data, None


def _scorecard_key(action: Any) -> str:
    if not isinstance(action, str) or not action.strip():
        return "hold"
    key = action.strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "pass": "short_pass",
        "keeper_pass": "short_pass",
        "tackle": "standing_tackle",
        "standing": "standing_tackle",
        "rush": "rush_keeper",
        "street": "street_control",
        "flick": "flick_up",
        "dribble": "carry",
        "run": "sprint",
    }
    key = aliases.get(key, key)
    if key in ("skills", "skill", "skill_move", "roulette", "ball_roll") or key.startswith("skill_"):
        return "skills"
    return key


def _load_effects(path: Path) -> Tuple[Optional[List[Dict[str, Any]]], int]:
    if not path.is_file():
        return None, 0
    rows: List[Dict[str, Any]] = []
    bad = 0
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None, 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(obj, dict):
            bad += 1
            continue
        action = obj.get("action", obj.get("primitive", obj.get("intent")))
        if not isinstance(action, str) or not action.strip():
            bad += 1
            continue
        rows.append(obj)
    return rows, bad


def _normalize_pitch_row(row: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(row, dict):
        return None
    if row.get("ok") is False:
        return None
    def pick(*keys: str) -> Any:
        for key in keys:
            if key in row and row[key] is not None:
                return row[key]
        return None
    seq = pick("seq", "q")
    mono_ns = pick("monotonic_ns", "mono_ns")
    phase = pick("phase")
    paused = pick("paused")
    score = pick("score")
    attempted = pick("attempted", "att")
    completed = pick("completed", "cmp")
    active = pick("active", "act")
    handler = pick("handler", "hnd")
    candidate_team = pick("candidate_team", "tt")
    candidate_slot = pick("candidate_slot", "ts")
    ball = pick("ball")
    players = pick("players")
    vector32 = pick("vector32")
    clock = pick("clock")
    play_ticks = pick("play_ticks", "half")
    age_ms = pick("age_ms")
    return {
        "seq": int(seq) if isinstance(seq, int) and not isinstance(seq, bool) else None,
        "mono_ns": int(mono_ns) if _is_num(mono_ns) else None,
        "phase": int(phase) if _is_num(phase) else None,
        "paused": int(paused) if _is_num(paused) else None,
        "score": score if isinstance(score, (list, tuple)) and len(score) == 2 else None,
        "attempted": attempted if isinstance(attempted, (list, tuple)) and len(attempted) == 2 else None,
        "completed": completed if isinstance(completed, (list, tuple)) and len(completed) == 2 else None,
        "active": active if isinstance(active, (list, tuple)) and len(active) == 2 else None,
        "handler": int(handler) if _is_num(handler) else None,
        "candidate_team": int(candidate_team) if _is_num(candidate_team) else None,
        "candidate_slot": int(candidate_slot) if _is_num(candidate_slot) else None,
        "ball": [float(v) for v in ball] if isinstance(ball, (list, tuple)) and len(ball) == 3
                and all(_is_num(v) for v in ball) else None,
        "players": players if isinstance(players, list) else None,
        "vector32": vector32 if isinstance(vector32, (list, tuple)) and len(vector32) == 3 else None,
        "clock": int(clock) if _is_num(clock) else None,
        "play_ticks": int(play_ticks) if _is_num(play_ticks) else None,
        "age_ms": float(age_ms) if _is_num(age_ms) else None,
        "complete": isinstance(players, list)
                    and isinstance(ball, (list, tuple)) and len(ball) == 3,
    }


def _load_pitch(session_dir: Path) -> Tuple[List[Dict[str, Any]], Optional[str], List[str]]:
    for name in ("pitch-positions.jsonl", "pitch-stream.jsonl"):
        path = session_dir / name
        if not path.is_file():
            continue
        rows: List[Dict[str, Any]] = []
        errors: List[str] = []
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            return [], name, ["read_error:" + str(exc)]
        for index, line in enumerate(text.splitlines()):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                errors.append("line_" + str(index + 1) + "_bad_json")
                continue
            normalized = _normalize_pitch_row(obj)
            if normalized is not None:
                rows.append(normalized)
        if rows and all(row["seq"] is not None for row in rows):
            rows.sort(key=lambda row: (row["seq"], row["mono_ns"] or 0))
        return rows, name, errors
    return [], None, ["missing"]


def _row_time_ns(row: Dict[str, Any]) -> Optional[int]:
    if row.get("mono_ns") is not None:
        return int(row["mono_ns"])
    seq = row.get("seq")
    if isinstance(seq, int):
        return int(seq) * 33_333_333
    return None


def _parse_game_log(path: Path) -> Tuple[Dict[str, Any], Optional[str]]:
    if not path.is_file():
        return {"present": False}, "missing"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return {"present": True}, "read_error:" + str(exc)
    windows: List[Dict[str, Any]] = []
    present_lines = 0
    present_calls = 0
    present_timeouts = 0
    for line in lines:
        cadence = CADENCE_RE.search(line)
        if cadence:
            seconds = float(cadence.group(1))
            presents = int(cadence.group(2))
            repeated = int(cadence.group(3))
            skipped = int(cadence.group(4))
            windows.append({
                "seconds": _round(seconds, 3),
                "presents": presents,
                "repeated": repeated,
                "skipped": skipped,
                "median_ms": _round(float(cadence.group(5)), 3),
                "p95_ms": _round(float(cadence.group(6)), 3),
                "max_ms": _round(float(cadence.group(7)), 3),
            })
        present = PRESENT_RE.search(line)
        if present:
            present_lines += 1
            present_calls += int(present.group(1))
            present_timeouts += int(present.group(2))
    total_seconds = sum(window["seconds"] for window in windows)
    total_presents = sum(window["presents"] for window in windows)
    total_repeated = sum(window["repeated"] for window in windows)
    total_skipped = sum(window["skipped"] for window in windows)
    new_outputs = total_presents - total_repeated
    return {
        "present": True,
        "line_count": len(lines),
        "cadence_windows": len(windows),
        "cadence_seconds": _round(total_seconds, 3),
        "total_presents": total_presents,
        "total_repeated": total_repeated,
        "total_skipped": total_skipped,
        "repeated_present_ratio": (
            _round(total_repeated / total_presents, 4) if total_presents > 0 else None
        ),
        "host_presents_per_s": (
            _round(total_presents / total_seconds, 3) if total_seconds > 0 else None
        ),
        "observed_new_outputs_per_s": (
            _round(new_outputs / total_seconds, 3) if total_seconds > 0 else None
        ),
        "windows": windows[:8],
        "present_timing_lines": present_lines,
        "present_calls": present_calls,
        "present_timeouts": present_timeouts,
    }, None


def _parse_live_samples(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {"present": False}
    count = 0
    cpu_values: List[float] = []
    rss_values: List[float] = []
    frame_meta_lines = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                count += 1
                proc = obj.get("proc")
                if isinstance(proc, dict):
                    if _is_num(proc.get("cpu_pct")):
                        cpu_values.append(float(proc["cpu_pct"]))
                    if _is_num(proc.get("rss_kib")):
                        rss_values.append(float(proc["rss_kib"]))
                if isinstance(obj.get("frame_meta"), str):
                    frame_meta_lines += 1
    except OSError:
        return {"present": True, "error": "read_error"}
    ordered_cpu = sorted(cpu_values)
    return {
        "present": True,
        "samples": count,
        "cpu_p50_pct": _round(ordered_cpu[len(ordered_cpu) // 2], 2) if ordered_cpu else None,
        "cpu_max_pct": _round(ordered_cpu[-1], 2) if ordered_cpu else None,
        "rss_max_mib": _round(max(rss_values) / 1024.0, 2) if rss_values else None,
        "frame_meta_lines": frame_meta_lines,
    }


def _team_players(row: Optional[Dict[str, Any]], team: int) -> Dict[int, Tuple[float, float, float]]:
    if not row or not isinstance(row.get("players"), list):
        return {}
    players: Dict[int, Tuple[float, float, float]] = {}
    for item in row["players"]:
        if not isinstance(item, (list, tuple)) or len(item) < 5:
            continue
        try:
            slot, row_team, x, y, z = item[0], item[1], float(item[2]), float(item[3]), float(item[4])
        except (TypeError, ValueError):
            continue
        if isinstance(slot, bool) or isinstance(row_team, bool):
            continue
        if not (_is_num(slot) and _is_num(row_team)):
            continue
        if int(row_team) == team and all(math.isfinite(v) for v in (x, y, z)):
            players[int(slot)] = (x, y, z)
    return players


def _active_slot(row: Optional[Dict[str, Any]], team: int) -> Optional[int]:
    if not row:
        return None
    active = row.get("active")
    if isinstance(active, (list, tuple)) and len(active) == 2 and _is_num(active[team]):
        value = int(active[team])
        return value if value >= 0 else None
    return None


def _ball(row: Optional[Dict[str, Any]]) -> Optional[Tuple[float, float, float]]:
    if not row:
        return None
    ball = row.get("ball")
    if isinstance(ball, (list, tuple)) and len(ball) == 3 and all(_is_num(v) for v in ball):
        return (float(ball[0]), float(ball[1]), float(ball[2]))
    return None


def _counter(row: Optional[Dict[str, Any]], field: str, team: int) -> Optional[int]:
    if not row:
        return None
    values = row.get(field)
    if isinstance(values, (list, tuple)) and len(values) == 2 and _is_num(values[team]):
        return int(values[team])
    return None


def _score(row: Optional[Dict[str, Any]]) -> Optional[List[int]]:
    if not row:
        return None
    score = row.get("score")
    if isinstance(score, (list, tuple)) and len(score) == 2 and all(_is_num(v) for v in score):
        return [int(score[0]), int(score[1])]
    return None


def _planar_dist(a: Optional[Tuple[float, float, float]], b: Optional[Tuple[float, float, float]]) -> float:
    if a is None or b is None:
        return 0.0
    return math.hypot(a[0] - b[0], a[2] - b[2])


def _find_base_index(pitch_rows: Sequence[Dict[str, Any]], fire_row: Dict[str, Any]) -> Optional[int]:
    fire_seq = fire_row.get("seq")
    if isinstance(fire_seq, int) and not isinstance(fire_seq, bool):
        best = None
        for index, row in enumerate(pitch_rows):
            seq = row.get("seq")
            if seq is None:
                continue
            if seq == fire_seq:
                return index
            if seq < fire_seq:
                best = index
        if best is not None:
            return best
    fire_time = fire_row.get("sample_mono_ns")
    if not _is_num(fire_time):
        fire_time = fire_row.get("mono_ns")
    if _is_num(fire_time):
        best = None
        for index, row in enumerate(pitch_rows):
            row_time = _row_time_ns(row)
            if row_time is None:
                continue
            if row_time <= int(fire_time):
                best = index
        if best is not None:
            return best
    return 0 if pitch_rows else None


def _collect_window(
    pitch_rows: Sequence[Dict[str, Any]],
    base_index: int,
    fire_row: Dict[str, Any],
    key: str,
) -> List[Dict[str, Any]]:
    if not pitch_rows or base_index is None or base_index >= len(pitch_rows):
        return []
    base = pitch_rows[base_index]
    fire_seq = fire_row.get("seq")
    base_time = _row_time_ns(base)
    fire_time = fire_row.get("sample_mono_ns")
    if not _is_num(fire_time):
        fire_time = fire_row.get("mono_ns")
    if _is_num(fire_time) and base_time is not None:
        fire_time_ns = max(int(fire_time), base_time)
    elif _is_num(fire_time):
        fire_time_ns = int(fire_time)
    else:
        fire_time_ns = base_time
    window_ms = CONFIRM_WINDOW_MS.get(key, 1500.0)
    window: List[Dict[str, Any]] = []
    for row in pitch_rows[base_index + 1:]:
        row_seq = row.get("seq")
        if isinstance(fire_seq, int) and isinstance(row_seq, int) and row_seq <= fire_seq:
            continue
        row_time = _row_time_ns(row)
        if fire_time_ns is not None and row_time is not None:
            if row_time <= fire_time_ns:
                continue
            if row_time - fire_time_ns > int(window_ms * 1_000_000):
                break
        if row.get("phase") is not None and row.get("phase") != 12:
            continue
        if row.get("paused") not in (None, 0):
            continue
        window.append(row)
        if len(window) >= 64:
            break
        if fire_time_ns is not None and row_time is None and len(window) >= 30:
            break
    return window


def _attack_x(home_attack: str, team: int) -> float:
    return 1.0 if (home_attack == "left") == (team == 0) else -1.0


def _confirm_fire(
    fire_row: Dict[str, Any],
    key: str,
    pitch_rows: Sequence[Dict[str, Any]],
    home_attack: str,
) -> Tuple[bool, Dict[str, Any]]:
    raw_team = fire_row.get("team")
    if raw_team in (0, 1):
        team = int(raw_team)
    elif fire_row.get("side") == "away":
        team = 1
    else:
        team = 0
    base_index = _find_base_index(pitch_rows, fire_row)
    if base_index is None:
        return False, {"reason": "no_pitch_samples"}
    base = pitch_rows[base_index]
    window = _collect_window(pitch_rows, base_index, fire_row, key)
    if not window:
        return False, {"reason": "no_window_samples", "fire_seq": fire_row.get("seq")}
    ax = _attack_x(home_attack, team)
    base_players = _team_players(base, team)
    base_active = _active_slot(base, team)
    if base_active is None and isinstance(fire_row.get("active_slot"), int):
        base_active = int(fire_row["active_slot"])
    base_pos = base_players.get(base_active) if base_active is not None else None
    base_ball = _ball(base)
    base_time = _row_time_ns(base)

    def window_active_positions(slot: Optional[int]) -> List[Tuple[float, float, float]]:
        positions = []
        if slot is None:
            return positions
        for row in window:
            pos = _team_players(row, team).get(slot)
            if pos is not None:
                positions.append(pos)
        return positions

    if key in PASS_PRIMITIVES:
        base_att = _counter(base, "attempted", team)
        base_cmp = _counter(base, "completed", team)
        if base_att is None and isinstance(fire_row.get("attempted"), (list, tuple)) and len(fire_row["attempted"]) == 2:
            base_att = int(fire_row["attempted"][team])
        if base_cmp is None and isinstance(fire_row.get("completed"), (list, tuple)) and len(fire_row["completed"]) == 2:
            base_cmp = int(fire_row["completed"][team])
        att_vals = [v for v in (_counter(row, "attempted", team) for row in window) if v is not None]
        cmp_vals = [v for v in (_counter(row, "completed", team) for row in window) if v is not None]
        att_delta = max([base_att or 0] + att_vals) - (base_att or 0) if (att_vals or base_att is not None) else 0
        cmp_delta = max([base_cmp or 0] + cmp_vals) - (base_cmp or 0) if (cmp_vals or base_cmp is not None) else 0
        if att_delta > 0 or cmp_delta > 0:
            return True, {
                "kind": "pass_counter_delta",
                "attempted_delta": int(att_delta),
                "completed_delta": int(cmp_delta),
                "fire_seq": fire_row.get("seq"),
            }
        # Fallback: ball travel away from old player + selection change.
        balls = [_ball(row) for row in window]
        balls = [b for b in balls if b is not None]
        ball_travel = 0.0
        if balls:
            origin = base_ball or balls[0]
            ball_travel = max(_planar_dist(origin, b) for b in balls)
        active_changed = any(
            _active_slot(row, team) not in (None, base_active) for row in window
        )
        if ball_travel >= 6.0 and active_changed:
            return True, {
                "kind": "pass_ball_travel",
                "ball_travel_ft": _round(ball_travel, 2),
                "active_changed": True,
                "fire_seq": fire_row.get("seq"),
            }
        return False, {
            "reason": "no_pass_delta",
            "attempted_delta": int(att_delta),
            "completed_delta": int(cmp_delta),
            "ball_travel_ft": _round(ball_travel, 2),
            "fire_seq": fire_row.get("seq"),
        }

    if key in SHOT_PRIMITIVES:
        base_score = _score(base)
        if base_score is None and isinstance(fire_row.get("score"), (list, tuple)) and len(fire_row["score"]) == 2:
            base_score = [int(fire_row["score"][0]), int(fire_row["score"][1])]
        base_team_score = base_score[team] if base_score else None
        scores = [_score(row) for row in window]
        scores = [s for s in scores if s is not None]
        if base_team_score is not None and scores:
            peak = max(s[team] for s in scores)
            if peak > base_team_score:
                return True, {
                    "kind": "goal_scored",
                    "team_score_delta": int(peak - base_team_score),
                    "fire_seq": fire_row.get("seq"),
                }
        # High-speed ball travel toward the opponent goal.
        timeline: List[Tuple[int, Tuple[float, float, float]]] = []
        if base_ball is not None and base_time is not None:
            timeline.append((base_time, base_ball))
        for row in window:
            ball = _ball(row)
            t = _row_time_ns(row)
            if ball is not None and t is not None:
                timeline.append((t, ball))
        best_speed = 0.0
        toward_goal = 0.0
        for (t0, b0), (t1, b1) in zip(timeline, timeline[1:]):
            dt = (t1 - t0) / 1e9
            if dt <= 1e-6:
                continue
            dx = b1[0] - b0[0]
            dz = b1[2] - b0[2]
            speed = math.hypot(dx, dz) / dt
            if speed > best_speed:
                best_speed = speed
                toward_goal = ax * dx
        if best_speed >= 22.0 and toward_goal > 0.5:
            return True, {
                "kind": "shot_ball_speed",
                "max_ball_speed_fps": _round(best_speed, 2),
                "toward_goal_ft": _round(toward_goal, 2),
                "fire_seq": fire_row.get("seq"),
            }
        return False, {
            "reason": "no_shot_response",
            "max_ball_speed_fps": _round(best_speed, 2),
            "toward_goal_ft": _round(toward_goal, 2),
            "fire_seq": fire_row.get("seq"),
        }

    if key in MOVEMENT_PRIMITIVES or key in DEFEND_PRIMITIVES:
        positions = window_active_positions(base_active)
        max_disp = 0.0
        if base_pos is not None:
            max_disp = max((_planar_dist(base_pos, pos) for pos in positions), default=0.0)
        threshold = 0.5 if key in DEFEND_PRIMITIVES else 0.75
        if max_disp >= threshold:
            return True, {
                "kind": "active_player_motion",
                "displacement_ft": _round(max_disp, 2),
                "fire_seq": fire_row.get("seq"),
            }
        return False, {
            "reason": "no_active_motion",
            "displacement_ft": _round(max_disp, 2),
            "fire_seq": fire_row.get("seq"),
        }

    if key == "switch_defender":
        if base_active is None:
            return False, {"reason": "unknown_base_active"}
        changes = []
        for row in window:
            slot = _active_slot(row, team)
            if slot is not None and slot != base_active:
                changes.append({"from": base_active, "to": slot, "seq": row.get("seq")})
                break
        if changes:
            return True, {"kind": "active_slot_change", **changes[0], "fire_seq": fire_row.get("seq")}
        return False, {"reason": "active_slot_unchanged", "fire_seq": fire_row.get("seq")}

    if key == "rush_keeper":
        if base_active is not None:
            for row in window:
                slot = _active_slot(row, team)
                if slot is not None and slot != base_active:
                    return True, {
                        "kind": "active_slot_change",
                        "from": base_active, "to": slot, "seq": row.get("seq"),
                        "fire_seq": fire_row.get("seq"),
                    }
        if base_players:
            own_goal_x = -ax * 60.0
            keeper_slot = min(
                base_players,
                key=lambda s: (abs(base_players[s][0] - own_goal_x), s),
            )
            keeper_pos = base_players[keeper_slot]
            kpositions = window_active_positions(keeper_slot)
            max_disp = max((_planar_dist(keeper_pos, pos) for pos in kpositions), default=0.0)
            if max_disp >= 1.5:
                return True, {
                    "kind": "own_goal_player_motion",
                    "slot": keeper_slot, "displacement_ft": _round(max_disp, 2),
                    "fire_seq": fire_row.get("seq"),
                }
        return False, {"reason": "no_keeper_response", "fire_seq": fire_row.get("seq")}

    if key == "street_control":
        near = False
        if base_ball is not None and base_pos is not None and math.dist(base_pos, base_ball) <= 6.0:
            near = True
        balls = [_ball(row) for row in window]
        balls = [b for b in balls if b is not None]
        positions = window_active_positions(base_active)
        near = near or any(
            base_active is not None and _team_players(row, team).get(base_active) is not None
            and _ball(row) is not None
            and math.dist(_team_players(row, team)[base_active], _ball(row)) <= 6.0
            for row in window
        )
        ball_disp = max((_planar_dist(base_ball, b) for b in balls), default=0.0)
        active_disp = max((_planar_dist(base_pos, pos) for pos in positions), default=0.0)
        if near and (ball_disp >= 0.5 or active_disp >= 0.5):
            return True, {
                "kind": "close_control_touch",
                "ball_displacement_ft": _round(ball_disp, 2),
                "active_displacement_ft": _round(active_disp, 2),
                "fire_seq": fire_row.get("seq"),
            }
        return False, {
            "reason": "no_close_control_response",
            "near_ball": near,
            "ball_displacement_ft": _round(ball_disp, 2),
            "active_displacement_ft": _round(active_disp, 2),
            "fire_seq": fire_row.get("seq"),
        }

    if key == "flick_up":
        if base_ball is None:
            return False, {"reason": "no_base_ball"}
        base_h = base_ball[1]
        heights = [_ball(row)[1] for row in window if _ball(row) is not None]
        max_h = max(heights) if heights else base_h
        if max_h - base_h >= 1.0:
            return True, {
                "kind": "ball_height_gain",
                "base_height_ft": _round(base_h, 2),
                "max_height_ft": _round(max_h, 2),
                "fire_seq": fire_row.get("seq"),
            }
        return False, {
            "reason": "no_ball_lift",
            "base_height_ft": _round(base_h, 2),
            "max_height_ft": _round(max_h, 2),
            "fire_seq": fire_row.get("seq"),
        }

    if key == "standing_tackle":
        base_candidate = base.get("candidate_team")
        if base_candidate is None and isinstance(fire_row.get("candidate_team"), int):
            base_candidate = int(fire_row["candidate_team"])
        for row in window:
            cand = row.get("candidate_team")
            if cand == team and base_candidate != team:
                return True, {
                    "kind": "candidate_swing",
                    "from": base_candidate, "to": cand, "seq": row.get("seq"),
                    "fire_seq": fire_row.get("seq"),
                }
        base_players_all = base.get("players")
        if base_ball is not None and isinstance(base_players_all, list):
            base_team_d = min((math.dist(pos, base_ball) for pos in base_players.values()), default=999.0)
            base_opp_d = min(
                (math.dist(pos, base_ball) for pos in _team_players(base, 1 - team).values()),
                default=999.0,
            )
            for row in window:
                ball = _ball(row)
                if ball is None:
                    continue
                team_d = min(
                    (math.dist(pos, ball) for pos in _team_players(row, team).values()),
                    default=999.0,
                )
                opp_d = min(
                    (math.dist(pos, ball) for pos in _team_players(row, 1 - team).values()),
                    default=999.0,
                )
                if base_opp_d < base_team_d and team_d <= opp_d + 0.1:
                    return True, {
                        "kind": "ball_win_swing",
                        "team_dist_ft": _round(team_d, 2),
                        "opp_dist_ft": _round(opp_d, 2),
                        "fire_seq": fire_row.get("seq"),
                    }
        return False, {"reason": "no_tackle_swing", "fire_seq": fire_row.get("seq")}

    if key == "skills":
        positions = window_active_positions(base_active)
        balls = [_ball(row) for row in window]
        balls = [b for b in balls if b is not None]
        active_disp = max((_planar_dist(base_pos, pos) for pos in positions), default=0.0)
        ball_disp = max((_planar_dist(base_ball, b) for b in balls), default=0.0)
        near = False
        if base_ball is not None and base_pos is not None and math.dist(base_pos, base_ball) <= 6.0:
            near = True
        if not near:
            for row in window:
                if base_active is None:
                    break
                pos = _team_players(row, team).get(base_active)
                ball = _ball(row)
                if pos is not None and ball is not None and math.dist(pos, ball) <= 6.0:
                    near = True
                    break
        if near and (active_disp >= 0.9 or ball_disp >= 1.2):
            return True, {
                "kind": "skill_motion_carried_ball",
                "active_displacement_ft": _round(active_disp, 2),
                "ball_displacement_ft": _round(ball_disp, 2),
                "fire_seq": fire_row.get("seq"),
            }
        # Heading change fallback.
        points: List[Tuple[float, float]] = []
        if base_pos is not None:
            points.append((base_pos[0], base_pos[2]))
        for pos in positions[:6]:
            points.append((pos[0], pos[2]))
        if len(points) >= 3:
            v1 = (points[1][0] - points[0][0], points[1][1] - points[0][1])
            v2 = (points[-1][0] - points[1][0], points[-1][1] - points[1][1])
            m1 = math.hypot(*v1)
            m2 = math.hypot(*v2)
            if m1 >= 0.4 and m2 >= 0.4:
                cosang = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (m1 * m2)))
                angle = math.degrees(math.acos(cosang))
                if angle >= 20.0:
                    return True, {
                        "kind": "heading_change",
                        "angle_deg": _round(angle, 2),
                        "fire_seq": fire_row.get("seq"),
                    }
        return False, {
            "reason": "no_skill_motion",
            "near_ball": near,
            "active_displacement_ft": _round(active_disp, 2),
            "ball_displacement_ft": _round(ball_disp, 2),
            "fire_seq": fire_row.get("seq"),
        }

    if key == "tactics":
        base_team = _team_players(base, team)
        if not base_team:
            return False, {"reason": "no_team_positions"}
        base_cx = sum(p[0] for p in base_team.values()) / len(base_team)
        base_cz = sum(p[2] for p in base_team.values()) / len(base_team)
        max_shift = 0.0
        for row in window:
            team_pos = _team_players(row, team)
            if len(team_pos) < 2:
                continue
            cx = sum(p[0] for p in team_pos.values()) / len(team_pos)
            cz = sum(p[2] for p in team_pos.values()) / len(team_pos)
            shift = math.hypot(cx - base_cx, cz - base_cz)
            if shift > max_shift:
                max_shift = shift
        if max_shift >= 0.75:
            return True, {
                "kind": "formation_centroid_shift",
                "shift_ft": _round(max_shift, 2),
                "fire_seq": fire_row.get("seq"),
            }
        return False, {
            "reason": "no_formation_shift",
            "shift_ft": _round(max_shift, 2),
            "fire_seq": fire_row.get("seq"),
        }

    if key == "shield":
        positions = window_active_positions(base_active)
        max_disp = max((_planar_dist(base_pos, pos) for pos in positions), default=0.0)
        balls = [_ball(row) for row in window if _ball(row) is not None]
        ball_disp = max((_planar_dist(base_ball, b) for b in balls), default=0.0)
        if max_disp >= 0.5 or (base_ball is not None and ball_disp >= 0.5):
            return True, {
                "kind": "shield_motion",
                "active_displacement_ft": _round(max_disp, 2),
                "ball_displacement_ft": _round(ball_disp, 2),
                "fire_seq": fire_row.get("seq"),
            }
        return False, {"reason": "no_shield_response", "fire_seq": fire_row.get("seq")}

    return False, {"reason": "no_empirical_rule", "fire_seq": fire_row.get("seq")}


def _percentile(values: Sequence[float], fraction: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    index = int(math.ceil(fraction * len(ordered))) - 1
    index = max(0, min(len(ordered) - 1, index))
    return ordered[index]


def _aggregate_tier2(task_run: Dict[str, Any]) -> Dict[str, Any]:
    agents = task_run.get("agents")
    if not isinstance(agents, dict):
        agents = {}
    totals = {
        "calls": 0,
        "responses": 0,
        "accepted": 0,
        "rejected": 0,
        "stale_dropped": 0,
        "if_closed_used": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "estimated_cost_usd": 0.0,
        "shed": 0,
    }
    per_agent: Dict[str, Dict[str, Any]] = {}
    rtt_p50s: List[float] = []
    rtt_p95s: List[float] = []
    for side in ("home", "away"):
        summary = agents.get(side)
        if not isinstance(summary, dict):
            continue
        t2 = summary.get("tier2") if isinstance(summary.get("tier2"), dict) else summary
        calls = int(t2.get("calls", t2.get("tier2_calls", 0)) or 0)
        responses = int(t2.get("responses", 0) or 0)
        accepted = int(t2.get("accepted", 0) or 0)
        rejected = int(t2.get("rejected", 0) or 0)
        stale = int(t2.get("stale_dropped", 0) or 0)
        if_closed = int(t2.get("if_closed_used", 0) or 0)
        cost = float(t2.get("estimated_cost_usd", t2.get("cost_usd", 0.0)) or 0.0)
        breaker = t2.get("breaker") if isinstance(t2.get("breaker"), dict) else {}
        shed = int(breaker.get("shed", 0) or 0)
        rtt_p50 = t2.get("rtt_p50_ms")
        rtt_p95 = t2.get("rtt_p95_ms")
        t1 = summary.get("tier1") or {}
        per_agent[side] = {
            "model": t2.get("model"),
            "model_controlled_pct": t1.get("model_controlled_pct"),
            "model_controlled_ticks": t1.get("model_controlled_ticks"),
            "fallback_ticks": t1.get("fallback_ticks"),
            "drop_reasons": t2.get("drop_reasons", {}),
            "pending_coalesced": t2.get("pending_coalesced"),
            "kind": summary.get("kind"),
            "enabled": bool(t2.get("enabled", summary.get("kind") in ("decision2", "llm"))),
            "calls": calls,
            "responses": responses,
            "accepted": accepted,
            "rejected": rejected,
            "stale_dropped": stale,
            "accept_rate": _round(accepted / responses, 4) if responses > 0 else 0.0,
            "stale_drop_rate": _round(stale / responses, 4) if responses > 0 else 0.0,
            "rtt_p50_ms": _round(float(rtt_p50), 3) if _is_num(rtt_p50) else None,
            "rtt_p95_ms": _round(float(rtt_p95), 3) if _is_num(rtt_p95) else None,
            "estimated_cost_usd": _round(cost, 8),
            "shed": shed,
        }
        totals["calls"] += calls
        totals["responses"] += responses
        totals["accepted"] += accepted
        totals["rejected"] += rejected
        totals["stale_dropped"] += stale
        totals["if_closed_used"] += if_closed
        totals["input_tokens"] += int(t2.get("input_tokens", 0) or 0)
        totals["output_tokens"] += int(t2.get("output_tokens", 0) or 0)
        totals["estimated_cost_usd"] += cost
        totals["shed"] += shed
        if _is_num(rtt_p50):
            rtt_p50s.append(float(rtt_p50))
        if _is_num(rtt_p95):
            rtt_p95s.append(float(rtt_p95))
    responses = totals["responses"]
    totals["accept_rate"] = _round(totals["accepted"] / responses, 4) if responses > 0 else 0.0
    totals["stale_drop_rate"] = _round(totals["stale_dropped"] / responses, 4) if responses > 0 else 0.0
    totals["rtt_p50_ms"] = _round(max(rtt_p50s), 3) if rtt_p50s else 0.0
    totals["rtt_p95_ms"] = _round(max(rtt_p95s), 3) if rtt_p95s else 0.0
    totals["estimated_cost_usd"] = _round(totals["estimated_cost_usd"], 8)
    totals["per_agent"] = per_agent
    return totals


def _active_sample_mode(row: Dict[str, Any], mode: str) -> bool:
    if row.get("phase") != 12 or (row.get("age_ms") or 0) > 300:
        return False
    if row.get("paused") not in (None, 0):
        return False
    active = row.get("active")
    if not isinstance(active, (list, tuple)) or len(active) != 2:
        return False
    if not (_is_num(active[0]) and _is_num(active[1])):
        return False
    if active[0] < 0:
        return False
    if mode in ("ai-vs-ai", "human-vs-ai") and active[1] < 0:
        return False
    return True


def _possession_team(row: Dict[str, Any]) -> Optional[int]:
    ball = _ball(row)
    if ball is not None and isinstance(row.get("players"), list):
        best_team = None
        best_dist = 999.0
        for team in (0, 1):
            for pos in _team_players(row, team).values():
                dist = math.dist(pos, ball)
                if dist < best_dist:
                    best_dist = dist
                    best_team = team
        if best_team is not None:
            return best_team
    cand = row.get("candidate_team")
    if cand in (0, 1):
        return int(cand)
    return None


def _check(check_id: str, ok: bool, required: bool, detail: str,
           metrics: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "id": check_id,
        "ok": bool(ok),
        "required": bool(required),
        "detail": detail,
    }
    if metrics:
        entry["metrics"] = metrics
    return entry


def _check_model_trace(path: Path, effects: List[Dict[str, Any]], agents: Dict[str, Any]) -> bool:
    """Each submission has one outcome. Only accepted IDs may drive model actions."""
    pending = set()
    resolved = set()
    accepted = set()
    try:
        with path.open(encoding="utf-8") as source:
            for line in source:
                row = json.loads(line)
                if not isinstance(row, dict):
                    return False
                event = row.get("event")
                if event not in ("model_request", "model_result"):
                    continue
                key = (row.get("side"), row.get("request_id"))
                if key[0] not in agents or type(key[1]) is not int:
                    return False
                if event == "model_request":
                    if key in pending or key in resolved:
                        return False
                    pending.add(key)
                else:
                    if key not in pending:
                        return False
                    pending.remove(key)
                    resolved.add(key)
                    if row.get("status") == "accepted":
                        accepted.add(key)
                    elif row.get("status") not in ("rejected", "coalesced", "completion_dropped", "unconsumed"):
                        return False
    except (OSError, ValueError):
        return False
    for side, agent in agents.items():
        stats = agent.get("tier2") or {}
        if (sum(k[0] == side for k in resolved) != stats.get("submitted", 0)
                or sum(k[0] == side for k in accepted) != stats.get("accepted", 0)):
            return False
    return not pending and all(
        (row.get("side"), row.get("request_id")) in accepted
        for row in effects if row.get("intent_active") is True
    )


def _trial_config(data: Dict[str, Any]) -> Dict[str, Any]:
    # Normalize omitted defaults from earlier runs. Credentials and billing
    # metadata are not part of the match conditions.
    config = MT.MatchTaskSpec.from_dict(data).to_dict()
    for side in ("home_agent", "away_agent"):
        for key in ("api_key_file", "input_usd_per_million", "output_usd_per_million"):
            config[side].pop(key, None)
    return config


def verify_session(
    session_dir: Any,
    spec: Optional[Any] = None,
) -> Dict[str, Any]:
    """Verify one immutable session directory and return deterministic report."""
    session_dir = Path(session_dir)
    failures: List[str] = []
    notes: List[str] = [
        "Verifier reads immutable local artifacts only and never launches the game.",
        "Shot and primitive confirmations are telemetry heuristics, not ground truth intent.",
    ]
    checks: List[Dict[str, Any]] = []

    result_json, result_error = _read_json(session_dir / "result.json")
    session_json, session_error = _read_json(session_dir / "session.json")
    task_run, task_run_error = _read_json(session_dir / "task-run.json")
    if task_run is None:
        task_run = {}
    effects_path = session_dir / "action-effects.jsonl"
    effects_rows, effects_bad = _load_effects(effects_path)
    pitch_rows, pitch_file, pitch_errors = _load_pitch(session_dir)
    game_log, game_log_error = _parse_game_log(session_dir / "game.log")
    live_samples = _parse_live_samples(session_dir / "live-samples.jsonl")

    artifacts_ok = (
        result_json is not None and session_json is not None
        and task_run_error is None and effects_rows is not None
        and bool(pitch_rows) and game_log.get("present") is True
        and not pitch_errors and not effects_bad
    )
    checks.append(_check(
        "artifacts_complete", artifacts_ok, True,
        "required session artifacts present and parseable",
        {
            "result_json": result_json is not None,
            "session_json": session_json is not None,
            "task_run_json": task_run_error is None,
            "action_effects": effects_rows is not None,
            "action_effects_malformed_lines": effects_bad,
            "pitch_file": pitch_file,
            "pitch_rows": len(pitch_rows),
            "pitch_errors": pitch_errors[:5],
            "game_log": game_log.get("present") is True,
        },
    ))

    # Resolve task spec: explicit spec > embedded task_run.task_spec > defaults.
    if spec is not None and not isinstance(spec, (dict,)):
        if MT is not None and hasattr(spec, "to_dict"):
            spec_dict = spec.to_dict()
        else:
            spec_dict = dict(spec)  # type: ignore[arg-type]
    elif isinstance(spec, dict):
        spec_dict = spec
    elif isinstance(task_run.get("task_spec"), dict):
        spec_dict = task_run["task_spec"]
    else:
        spec_dict = {}
    mode = str(spec_dict.get("mode", task_run.get("mode", "ai-vs-ai")))
    match_type = str(spec_dict.get("match_type", task_run.get("match_type", "five-a-side")))
    task_id = str(spec_dict.get("task_id", task_run.get("task_id", "unknown-task")))
    verification = spec_dict.get("verification") if isinstance(spec_dict.get("verification"), dict) else {}
    require_clean_exit = bool(verification.get("require_clean_exit", True))
    require_both_pads_active = bool(verification.get("require_both_pads_active", True))
    min_active_seconds = float(verification.get("min_active_seconds", 5.0))
    min_commands = int(verification.get("min_commands", 20))
    max_decision_gap_ms = float(verification.get("max_decision_gap_ms", 1000.0))
    min_verified_primitives = int(verification.get("min_verified_primitives", 1))

    session_id = (session_json or {}).get("session_id")
    embedded = task_run.get("task_spec") or {}
    identity_ok = (
        bool(session_id) and session_id == task_run.get("session_id")
        and session_id == (result_json or {}).get("session_id")
        and task_run.get("task_id") == task_id and task_run.get("mode") == mode
        and task_run.get("match_type") == match_type
    )
    if spec is not None:
        identity_ok = identity_ok and _trial_config(embedded) == _trial_config(spec_dict)
    checks.append(_check("trial_identity", identity_ok, True,
                         "session, runner, result and requested match configuration agree"))
    checks.append(_check("runner_ok", task_run.get("ok") is True, True,
                         "task runner reported success"))
    if spec_dict.get("full_match"):
        checks.append(_check("full_time", task_run.get("saw_second_half_active") is True
                             and task_run.get("exit_reason") == "full_time", True,
                             "second-half play and full-time exit recorded"))

    session_state = session_json.get("state") if session_json else None
    session_exited = session_state == "exited"
    checks.append(_check(
        "session_exited", session_exited, True,
        "session.json records clean session exit",
        {"state": session_state},
    ))

    # Clean exit check.
    exit_code = result_json.get("exit_code") if result_json else None
    forced_stop = result_json.get("forced_stop") if result_json else None
    result_ok = result_json.get("ok") if result_json else None
    stop_reason = result_json.get("stop_reason") if result_json else None
    clean_exit = (
        result_json is not None
        and exit_code == 0
        and forced_stop is False
        and result_ok is True
    )
    checks.append(_check(
        "clean_exit", clean_exit, require_clean_exit,
        "game exit code 0 with forced_stop false",
        {
            "result_error": result_error,
            "exit_code": exit_code,
            "forced_stop": forced_stop,
            "stop_reason": stop_reason,
            "ok": result_ok,
        },
    ))

    # Pad activity / isolation checks.
    dual = session_json.get("dual") if session_json else None
    session_human_ai = bool(session_json and session_json.get("human_ai") is True)
    home_active_seen = False
    away_active_seen = False
    active_samples: List[Dict[str, Any]] = []
    active_ns = 0
    previous_ns = None
    for row in pitch_rows:
        active = row.get("active")
        if row.get("phase") == 12 and isinstance(active, (list, tuple)) and len(active) == 2:
            if _is_num(active[0]) and int(active[0]) >= 0:
                home_active_seen = True
            if _is_num(active[1]) and int(active[1]) >= 0:
                away_active_seen = True
        if _active_sample_mode(row, mode):
            active_samples.append(row)
            current_ns = row.get("mono_ns")
            # Only adjacent, fresh samples establish continuous active time.
            if previous_ns is not None and current_ns is not None:
                delta = current_ns - previous_ns
                if 0 < delta <= 300_000_000:
                    active_ns += delta
            previous_ns = current_ns
        else:
            previous_ns = None
    if mode == "ai-vs-ai":
        pad_isolation_ok = dual is True
        pads_active = pad_isolation_ok and home_active_seen and away_active_seen
        pad_detail = "dual session with active[0]>=0 and active[1]>=0 observed"
    elif mode == "human-vs-ai":
        pad_isolation_ok = session_human_ai
        pads_active = pad_isolation_ok and home_active_seen and away_active_seen
        pad_detail = "human_ai session with active[0]>=0 and active[1]>=0 observed"
    else:
        pad_isolation_ok = dual is False
        pads_active = pad_isolation_ok and home_active_seen
        pad_detail = "single-pad agent-cpu session with pad 0 active and pad 1 isolated"
    pad_required = (
        require_both_pads_active if mode in ("ai-vs-ai", "human-vs-ai") else True
    )
    checks.append(_check(
        "pads_active_and_isolated", pads_active, pad_required,
        pad_detail,
        {
            "mode": mode,
            "session_dual": dual,
            "session_human_ai": session_human_ai,
            "pad_isolation_ok": pad_isolation_ok,
            "home_active_seen": home_active_seen,
            "away_active_seen": away_active_seen,
        },
    ))

    # Zero missed releases check from task-run immutable summary.
    releases_sent = task_run.get("releases_sent")
    release_all_ok = task_run.get("release_all_ok")
    zero_missed_releases = (
        isinstance(releases_sent, int) and releases_sent >= 1
        and release_all_ok is True
    )
    checks.append(_check(
        "zero_missed_releases", zero_missed_releases, True,
        "task-run records release_all on exit with ok=true and >=1 releases",
        {"releases_sent": releases_sent, "release_all_ok": release_all_ok},
    ))

    # Active duration from telemetry samples.
    active_seconds = _round(active_ns / 1e9, 3)
    min_active_ok = active_seconds >= min_active_seconds
    checks.append(_check(
        "active_seconds", min_active_ok, True,
        "active phase-12 play duration meets min_active_seconds",
        {
            "active_seconds": active_seconds,
            "active_samples": len(active_samples),
            "min_active_seconds": min_active_seconds,
        },
    ))

    # Commands check.
    commands = task_run.get("commands")
    effect_commands = set()
    home_effect_rows = 0
    away_effect_rows = 0
    for row in effects_rows or []:
        if isinstance(row.get("command_index"), int):
            effect_commands.add(row["command_index"])
        if row.get("team") == 1 or (row.get("team") not in (0, 1)
                                    and row.get("side") == "away"):
            away_effect_rows += 1
        else:
            home_effect_rows += 1
    commands_value = commands if isinstance(commands, int) else 0
    commands_ok = commands_value >= min_commands and (effects_rows is not None)
    checks.append(_check(
        "min_commands", commands_ok, True,
        "streamed command count meets min_commands",
        {
            "commands": commands_value,
            "min_commands": min_commands,
            "action_effect_rows": len(effects_rows or []),
            "home_effect_rows": home_effect_rows,
            "away_effect_rows": away_effect_rows,
            "distinct_effect_commands": len(effect_commands),
            "effect_parse_errors": effects_bad,
        },
    ))

    # Decision cadence check from task-run (per-command runner measurement).
    gap_p50 = task_run.get("decision_gap_p50_ms")
    gap_p95 = task_run.get("decision_gap_p95_ms")
    gap_max = task_run.get("decision_gap_max_ms")
    gap_count = task_run.get("decision_gap_count")
    if not (_is_num(gap_max) and isinstance(gap_count, int) and gap_count >= 1):
        # Fallback: compute from distinct effect command times if present.
        times_by_cmd: Dict[int, float] = {}
        for row in effects_rows or []:
            cmd = row.get("command_index")
            t = row.get("t_mono_ms")
            if isinstance(cmd, int) and _is_num(t):
                if cmd not in times_by_cmd or float(t) < times_by_cmd[cmd]:
                    times_by_cmd[cmd] = float(t)
        ordered_times = [times_by_cmd[k] for k in sorted(times_by_cmd)]
        gaps = [b - a for a, b in zip(ordered_times, ordered_times[1:]) if b >= a]
        gap_count = len(gaps)
        gap_p50 = _percentile(gaps, 0.50) if gaps else None
        gap_p95 = _percentile(gaps, 0.95) if gaps else None
        gap_max = max(gaps) if gaps else None
    gap_ok = _is_num(gap_max) and float(gap_max) <= max_decision_gap_ms
    checks.append(_check(
        "decision_cadence", gap_ok, True,
        "maximum active decision gap within max_decision_gap_ms",
        {
            "decision_gap_p50_ms": round(float(gap_p50), 3) if _is_num(gap_p50) else None,
            "decision_gap_p95_ms": round(float(gap_p95), 3) if _is_num(gap_p95) else None,
            "decision_gap_max_ms": round(float(gap_max), 3) if _is_num(gap_max) else None,
            "decision_gap_count": gap_count if isinstance(gap_count, int) else None,
            "max_decision_gap_ms": max_decision_gap_ms,
        },
    ))

    # Game log active FPS / repeated-present health.
    new_output_rate = game_log.get("observed_new_outputs_per_s")
    repeated_ratio = game_log.get("repeated_present_ratio")
    present_timeouts = game_log.get("present_timeouts", 0)
    game_log_ok = (
        game_log.get("present") is True
        and game_log.get("cadence_windows", 0) > 0
        and game_log.get("total_presents", 0) > 0
        and _is_num(new_output_rate) and float(new_output_rate) > 0.0
        and _is_num(repeated_ratio) and float(repeated_ratio) < 1.0
        and (game_log.get("present_timing_lines", 0) == 0 or present_timeouts == 0)
    )
    checks.append(_check(
        "game_log_health", game_log_ok, True,
        "game.log shows active frame cadence, new outputs and no present timeouts",
        {
            "error": game_log_error,
            "cadence_windows": game_log.get("cadence_windows", 0),
            "host_presents_per_s": game_log.get("host_presents_per_s"),
            "observed_new_outputs_per_s": new_output_rate,
            "repeated_present_ratio": repeated_ratio,
            "present_timing_lines": game_log.get("present_timing_lines", 0),
            "present_timeouts": present_timeouts,
        },
    ))

    # ---- Empirical control-interface scorecard -------------------------
    home_attack = str(task_run.get("home_attack_final")
                      or spec_dict.get("home_attack")
                      or "left")
    if home_attack not in ("left", "right"):
        home_attack = "left"
    scorecard: Dict[str, Dict[str, Any]] = {}

    def ensure_primitive(key: str) -> Dict[str, Any]:
        if key not in scorecard:
            scorecard[key] = {
                "fired": 0,
                "confirmed": 0,
                "unconfirmed": 0,
                "confirmed_rate": 0.0,
                "fired_by_team": {"home": 0, "away": 0},
                "confirmed_by_team": {"home": 0, "away": 0},
                "method": CONFIRM_METHODS.get(key, "no_empirical_rule"),
                "evidence": [],
            }
        return scorecard[key]

    for key in REQUIRED_SCORECARD_PRIMITIVES:
        ensure_primitive(key)
    for row in effects_rows or []:
        action = row.get("action", row.get("primitive", row.get("intent")))
        key = _scorecard_key(action)
        entry = ensure_primitive(key)
        if row.get("team") in (0, 1):
            team_side = "home" if row["team"] == 0 else "away"
        else:
            team_side = "away" if row.get("side") == "away" else "home"
        entry["fired"] += 1
        entry["fired_by_team"][team_side] += 1
        confirmed, evidence = _confirm_fire(row, key, pitch_rows, home_attack)
        if confirmed:
            entry["confirmed"] += 1
            entry["confirmed_by_team"][team_side] += 1
        if len(entry["evidence"]) < 5:
            record = {"confirmed": bool(confirmed), "command_index": row.get("command_index")}
            record.update(evidence)
            entry["evidence"].append(record)
    ordered_keys = list(REQUIRED_SCORECARD_PRIMITIVES) + sorted(
        key for key in scorecard if key not in REQUIRED_SCORECARD_PRIMITIVES
    )
    primitives_report: Dict[str, Any] = {}
    for key in ordered_keys:
        entry = scorecard[key]
        entry["unconfirmed"] = entry["fired"] - entry["confirmed"]
        entry["confirmed_rate"] = (
            _round(entry["confirmed"] / entry["fired"], 4) if entry["fired"] > 0 else 0.0
        )
        primitives_report[key] = entry
    verified_required = [
        key for key in REQUIRED_SCORECARD_PRIMITIVES
        if primitives_report[key]["confirmed"] > 0
    ]
    verified_all = [
        key for key in ordered_keys if primitives_report[key]["confirmed"] > 0
    ]
    primitives_fired_count = sum(
        1 for key in ordered_keys if primitives_report[key]["fired"] > 0
    )
    primitives_ok = len(verified_required) >= min_verified_primitives
    checks.append(_check(
        "min_verified_primitives", primitives_ok, True,
        "empirically confirmed required control primitives meet threshold",
        {
            "verified_required_primitives": verified_required,
            "verified_primitive_count": len(verified_required),
            "verified_all_count": len(verified_all),
            "primitives_fired_count": primitives_fired_count,
            "min_verified_primitives": min_verified_primitives,
        },
    ))

    # ---- Gameplay & match scorecard ------------------------------------
    final_score = _score(active_samples[-1]) if active_samples else None
    score_ok = final_score is not None and all(v >= 0 for v in final_score)
    checks.append(_check("observed_score", score_ok, True,
                         "score observed in the last active pitch sample"))
    goal_diff = final_score[0] - final_score[1] if score_ok else None
    winner = None
    if score_ok:
        winner = "home" if goal_diff > 0 else ("away" if goal_diff < 0 else "draw")

    possession_counts = {"home": 0, "away": 0}
    possession_transitions = {"home": 0, "away": 0}
    prev_possession: Optional[int] = None
    for row in active_samples:
        team = _possession_team(row)
        if team not in (0, 1):
            continue
        side = "home" if team == 0 else "away"
        possession_counts[side] += 1
        if prev_possession is not None and prev_possession != team:
            possession_transitions[side] += 1
        prev_possession = team
    total_possession = possession_counts["home"] + possession_counts["away"]
    possession_pct = {
        "home": _round(100.0 * possession_counts["home"] / total_possession, 2) if total_possession else 0.0,
        "away": _round(100.0 * possession_counts["away"] / total_possession, 2) if total_possession else 0.0,
    }

    last_counter_row = active_samples[-1] if active_samples else None
    passes: Dict[str, Any] = {}
    for index, side in ((0, "home"), (1, "away")):
        attempts = _counter(last_counter_row, "attempted", index) or 0
        completions = _counter(last_counter_row, "completed", index) or 0
        passes[side] = {
            "attempted": attempts,
            "completed": completions,
            "completion_pct": _round(100.0 * completions / attempts, 2) if attempts > 0 else None,
        }

    def _by_team(key: str, field: str, side: str) -> int:
        entry = primitives_report.get(key)
        if not isinstance(entry, dict):
            return 0
        return int((entry.get(field) or {}).get(side, 0) or 0)

    shots_fired = {
        side: sum(_by_team(key, "fired_by_team", side) for key in ("shoot", "flair_shot"))
        for side in ("home", "away")
    }
    shots_confirmed = {
        side: sum(_by_team(key, "confirmed_by_team", side) for key in ("shoot", "flair_shot"))
        for side in ("home", "away")
    }
    tackles_fired = {
        side: _by_team("standing_tackle", "fired_by_team", side)
        for side in ("home", "away")
    }
    tackles_confirmed = {
        side: _by_team("standing_tackle", "confirmed_by_team", side)
        for side in ("home", "away")
    }
    halves_played = 2 if int(task_run.get("halftime_swaps", 0) or 0) >= 1 else 1
    tier2 = _aggregate_tier2(task_run)
    if "model_trace_version" in task_run:
        trace_ok = task_run["model_trace_version"] == 1 and _check_model_trace(
            session_dir / "task-events.jsonl", effects_rows or [], task_run.get("agents", {}))
        checks.append(_check("model_trace", trace_ok, True,
                             "model submissions, outcomes and action IDs agree"))
    else:
        notes.append("Legacy session without request IDs. Model attribution uses aggregate evidence.")
    for side in ("home", "away"):
        kind = (spec_dict.get(side + "_agent") or {}).get("kind")
        if kind not in ("decision2", "llm"):
            continue
        stats = tier2["per_agent"].get(side, {})
        applied = any(row.get("side") == side and row.get("intent_active") is True
                      for row in effects_rows or [])
        checks.append(_check(
            side + "_model_participation",
            stats.get("kind") == kind and stats.get("accepted", 0) > 0 and applied,
            True, "model had an accepted decision and a recorded model-controlled action",
        ))
    gameplay_scorecard = {
        "final_score": {"home": final_score[0], "away": final_score[1]} if score_ok else None,
        "goal_diff_home": goal_diff,
        "winner": winner,
        "active_seconds": active_seconds,
        "active_samples": len(active_samples),
        "halves_played": halves_played,
        "halftime_swaps": int(task_run.get("halftime_swaps", 0) or 0),
        "active_segments": task_run.get("active_segments"),
        "commands_by_side": {"home": home_effect_rows, "away": away_effect_rows},
        "possession_pct": possession_pct,
        "possession_samples": possession_counts,
        "passes": passes,
        "shots": {"fired": shots_fired, "confirmed": shots_confirmed},
        "tackles": {"fired": tackles_fired, "confirmed": tackles_confirmed},
        "recoveries": possession_transitions,
        "decision_cadence": {
            "p50_ms": round(float(gap_p50), 3) if _is_num(gap_p50) else None,
            "p95_ms": round(float(gap_p95), 3) if _is_num(gap_p95) else None,
            "max_ms": round(float(gap_max), 3) if _is_num(gap_max) else None,
            "count": gap_count if isinstance(gap_count, int) else None,
        },
        "ipc": {
            "mode": task_run.get("ipc_mode"),
            "p50_ms": task_run.get("ipc_p50_ms"),
            "p95_ms": task_run.get("ipc_p95_ms"),
            "max_ms": task_run.get("ipc_max_ms"),
            "connects": task_run.get("ipc_connects"),
            "fallbacks": task_run.get("ipc_fallbacks"),
        },
        "tier2": tier2,
    }

    environment = {
        "result_ok": result_ok,
        "exit_code": exit_code,
        "forced_stop": forced_stop,
        "stop_reason": stop_reason,
        "elapsed_seconds": result_json.get("elapsed_seconds") if result_json else None,
        "session_state": session_state,
        "dual": dual,
        "human_ai": session_human_ai,
        "session_human_ai": session_human_ai,
        "telemetry": session_json.get("telemetry") if session_json else None,
        "preset": session_json.get("preset") if session_json else None,
        "pads_active": pads_active,
        "home_active_seen": home_active_seen,
        "away_active_seen": away_active_seen,
        "missed_releases": 0 if zero_missed_releases else 1,
        "releases_sent": releases_sent,
        "release_all_ok": release_all_ok,
        "commands": commands_value,
        "game_log": game_log,
        "live_samples": live_samples,
    }

    failures = [
        check["id"] for check in checks
        if check["required"] and not check["ok"]
    ]
    verdict = "PASS" if not failures else "FAIL"
    control_test = (spec_dict.get("home_agent") or {}).get("kind") == "control_showcase"
    evaluated_side = "away" if mode == "human-vs-ai" else "home"
    reward = 0.0
    if not failures:
        if control_test or winner == evaluated_side:
            reward = 1.0
        elif winner == "draw":
            reward = 0.5
    notes.append(
        "Control confirmations use per-primitive telemetry windows; unconfirmed means no "
        "matching state response was observed inside the window, not necessarily a broken control."
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "verdict": verdict,
        "reward": reward,
        "objective": "control_coverage" if control_test else evaluated_side + "_result",
        "task_id": task_id,
        "session_id": (
            session_json.get("session_id") if session_json
            else task_run.get("session_id")
        ),
        "mode": mode,
        "match_type": match_type,
        "checks": checks,
        "failures": failures,
        "environment": environment,
        "gameplay_scorecard": gameplay_scorecard,
        "control_scorecard": {
            "primitives": primitives_report,
            "verified_primitives": verified_required,
            "verified_primitives_all": verified_all,
            "primitives_fired": primitives_fired_count,
            "primitives_confirmed": len(verified_required),
        },
        "notes": notes,
    }


def verify_and_write(
    session_dir: Any,
    spec: Optional[Any] = None,
    output: Optional[Any] = None,
) -> Dict[str, Any]:
    session_dir = Path(session_dir)
    report = verify_session(session_dir, spec=spec)
    out_path = Path(output) if output is not None else session_dir / "verification.json"
    out_path.write_text(
        json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-dir", required=True)
    parser.add_argument("--spec", default=None)
    parser.add_argument("--output", default=None)
    parser.add_argument("--reward-dir", type=Path, help="Write Harbor reward and report here")
    args = parser.parse_args(argv)
    if args.reward_dir:
        args.reward_dir.mkdir(parents=True, exist_ok=True)
        reward_path = args.reward_dir / "reward.txt"
        reward_path.write_text("0\n", encoding="utf-8")
        if not args.output:
            args.output = args.reward_dir / "verification.json"
    try:
        spec = MT.load_task_spec(args.spec) if args.spec else None
        report = verify_and_write(args.session_dir, spec=spec, output=args.output)
    except Exception as exc:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "verdict": "FAIL",
            "failures": ["verifier_exception"],
            "error": type(exc).__name__ + ": " + str(exc),
        }
        try:
            out_path = (Path(args.output) if args.output
                        else Path(args.session_dir) / "verification.json")
            if out_path.parent.is_dir():
                out_path.write_text(
                    json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8",
                )
        except OSError:
            pass
        print(json.dumps(payload, sort_keys=True), flush=True)
        return 1
    if args.reward_dir:
        reward_path.write_text(str(report["reward"]) + "\n", encoding="utf-8")
    print(json.dumps(report, sort_keys=True), flush=True)
    return 0 if report.get("verdict") == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
