#!/usr/bin/env python3
"""Offline and live benchmark for the Google Gemini Decision Models adapter.

Extracts diverse real tactical situations from a recorded pitch trace, fills
missing situations with deterministic synthetic fallbacks, and compares the
tactical_text, compact_json, and ascii_pitch input representations.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import decision_model as dm  # noqa: E402


DEFAULT_TRACE = (
    "build/macos/logs/agent-play/20261218-080500-053d9d/pitch-positions.jsonl"
)
DEFAULT_JSON_OUT = HERE / "decision-bench-results.json"
CORE_SITUATIONS = (
    "kickoff",
    "open_attack",
    "pressured_carry",
    "shooting_zone",
    "keeper_hold",
    "defending_tackle",
)
ALL_SITUATIONS = CORE_SITUATIONS + ("chasing",)
EXPERIMENT_SCHEMA = "restreet-decision-bench-v1"


def _round_percentile(sorted_values: Sequence[float], percentile: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    position = (len(sorted_values) - 1) * percentile
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return float(sorted_values[lower])
    fraction = position - lower
    return float(
        sorted_values[lower] * (1.0 - fraction)
        + sorted_values[upper] * fraction
    )


def _latency_stats(values: Sequence[float]) -> Dict[str, Any]:
    clean = [float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(v)]
    if not clean:
        return {
            "count": 0,
            "mean_ms": None,
            "min_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "max_ms": None,
        }
    ordered = sorted(clean)
    return {
        "count": len(ordered),
        "mean_ms": round(sum(ordered) / len(ordered), 3),
        "min_ms": round(ordered[0], 3),
        "p50_ms": round(_round_percentile(ordered, 0.50), 3),
        "p95_ms": round(_round_percentile(ordered, 0.95), 3),
        "max_ms": round(ordered[-1], 3),
    }


def _make_synthetic_snapshot(
    situation: str,
    home_attack: str,
    seq: int,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    ax = dm.attack_x(0, home_attack)
    cases: Dict[str, Dict[str, Any]] = {
        "kickoff": {
            "team0": {0: (-10.0, 0.0), 1: (12.0, 8.0), 2: (15.0, -8.0),
                      3: (-6.0, 10.0), 4: (0.5, 0.0)},
            "opp": {5: (12.0, 12.0), 6: (12.0, -12.0), 7: (20.0, 5.0),
                    8: (25.0, -5.0), 9: (30.0, 0.0)},
            "ball": (0.0, 0.0, 0.4),
            "active0": 4,
            "handler": 4,
            "candidate_team": 0,
            "candidate_slot": 4,
            "play_ticks": 2,
            "clock": 0,
        },
        "open_attack": {
            "team0": {0: (-20.0, 0.0), 1: (22.0, 8.0), 2: (24.0, -4.0),
                      3: (2.0, 0.0), 4: (10.5, 2.0)},
            "opp": {5: (30.0, 10.0), 6: (35.0, -8.0), 7: (40.0, 3.0),
                    8: (25.0, 18.0), 9: (50.0, -15.0)},
            "ball": (10.0, 2.0, 0.4),
            "active0": 4,
            "handler": 4,
            "candidate_team": 0,
            "candidate_slot": 4,
            "play_ticks": 200,
            "clock": 50,
        },
        "pressured_carry": {
            "team0": {0: (-25.0, 0.0), 1: (22.0, 0.0), 2: (20.0, -10.0),
                      3: (0.0, -5.0), 4: (10.5, 5.2)},
            "opp": {5: (30.0, 12.0), 6: (35.0, -8.0), 7: (45.0, 5.0),
                    8: (12.3, 5.5), 9: (20.0, 18.0)},
            "ball": (10.0, 5.0, 0.4),
            "active0": 4,
            "handler": 4,
            "candidate_team": 0,
            "candidate_slot": 4,
            "play_ticks": 220,
            "clock": 55,
        },
        "shooting_zone": {
            "team0": {0: (-30.0, 0.0), 1: (45.0, -8.0), 2: (35.0, 12.0),
                      3: (20.0, 0.0), 4: (40.5, 2.0)},
            "opp": {5: (46.0, 10.0), 6: (50.0, -10.0), 7: (35.0, 16.0),
                    8: (33.0, -5.0), 9: (55.0, 0.0)},
            "ball": (40.0, 2.0, 0.4),
            "active0": 4,
            "handler": 4,
            "candidate_team": 0,
            "candidate_slot": 4,
            "play_ticks": 300,
            "clock": 75,
        },
        "keeper_hold": {
            "team0": {0: (-58.0, 0.0), 1: (20.0, 10.0), 2: (0.0, 0.0),
                      3: (-20.0, -5.0), 4: (-45.0, 10.0)},
            "opp": {5: (10.0, 10.0), 6: (25.0, -5.0), 7: (35.0, 5.0),
                    8: (45.0, -10.0), 9: (50.0, 0.0)},
            "ball": (-58.0, 0.5, 2.7),
            "active0": 0,
            "handler": 0,
            "candidate_team": 0,
            "candidate_slot": 0,
            "play_ticks": 2600,
            "clock": 450,
        },
        "defending_tackle": {
            "team0": {0: (-30.0, 0.0), 1: (20.0, 8.0), 2: (10.0, -10.0),
                      3: (-5.0, 0.0), 4: (12.0, 5.2)},
            "opp": {5: (30.0, 10.0), 6: (25.0, -8.0), 7: (40.0, 5.0),
                    8: (10.1, 5.1), 9: (20.0, 16.0)},
            "ball": (10.0, 5.0, 0.4),
            "active0": 4,
            "handler": 8,
            "candidate_team": 0,
            "candidate_slot": 4,
            "play_ticks": 400,
            "clock": 100,
        },
        "chasing": {
            "team0": {0: (-25.0, 0.0), 1: (-5.0, 10.0), 2: (-10.0, -8.0),
                      3: (12.0, 8.0), 4: (5.0, 0.0)},
            "opp": {5: (30.0, 10.0), 6: (25.0, -8.0), 7: (40.0, 5.0),
                    8: (21.0, 1.0), 9: (15.0, 16.0)},
            "ball": (20.0, 0.0, 0.4),
            "active0": 4,
            "handler": 8,
            "candidate_team": 0,
            "candidate_slot": 4,
            "play_ticks": 500,
            "clock": 125,
        },
    }
    case = cases[situation]
    ball_fwd, ball_lat, ball_height = case["ball"]
    velocity_fwd = 4.0

    def raw_position(fwd: float, lat: float) -> List[float]:
        return [ax * fwd, 0.0, lat]

    players: List[List[Any]] = []
    for slot in range(0, 5):
        fwd, lat = case["team0"][slot]
        raw = raw_position(fwd, lat)
        players.append([slot, 0, raw[0], raw[1], raw[2]])
    for slot in range(5, 10):
        fwd, lat = case["opp"][slot]
        raw = raw_position(fwd, lat)
        players.append([slot, 1, raw[0], raw[1], raw[2]])

    def build(seq_value: int, ball_fwd_value: float, offsets: Optional[Dict[int, Tuple[float, float]]] = None) -> Dict[str, Any]:
        current_players = []
        for slot, team, x, y, z in players:
            current_players.append([slot, team, x, y, z])
        if offsets:
            for index, row in enumerate(current_players):
                if row[0] in offsets:
                    df, dl = offsets[row[0]]
                    row[2] += ax * df
                    row[4] += dl
        ball_raw = [ax * ball_fwd_value, ball_height, ball_lat]
        return {
            "ok": True,
            "seq": seq_value,
            "monotonic_ns": 10_000_000_000 + seq_value * 1_000_000,
            "age_ms": 10.0,
            "rejected": 0,
            "tick": seq_value * 2,
            "play_ticks": case["play_ticks"],
            "phase": 12,
            "paused": 0,
            "clock": case["clock"],
            "tick_fraction": 0.0,
            "score": [0, 0],
            "attempted": [0, 0],
            "completed": [0, 0],
            "active": [case["active0"], 5],
            "handler": case["handler"],
            "candidate_team": case["candidate_team"],
            "candidate_slot": case["candidate_slot"],
            "ball": ball_raw,
            "vector32": [ax * velocity_fwd, 0.0, 0.0],
            "players": current_players,
        }

    dt = 0.04
    current = build(seq, ball_fwd)
    previous = build(
        seq - 1,
        ball_fwd - velocity_fwd * dt,
    )
    previous["monotonic_ns"] = current["monotonic_ns"] - 40_000_000
    previous["tick"] = current["tick"] - 2
    previous["play_ticks"] = max(0, case["play_ticks"] - 2)
    return current, [previous]


def _pick_team(snapshot: Dict[str, Any]) -> int:
    candidate_team = snapshot.get("candidate_team")
    if candidate_team in (0, 1):
        return int(candidate_team)
    active = snapshot.get("active")
    if isinstance(active, (list, tuple)) and len(active) == 2:
        if active[0] != -1:
            return 0
        if active[1] != -1:
            return 1
    return 0


def _valid_trace_row(row: Any) -> bool:
    if not isinstance(row, dict) or row.get("ok") is not True:
        return False
    if row.get("phase") != 12 or row.get("paused") not in (0, False):
        return False
    players = row.get("players")
    if not isinstance(players, list) or len(players) < 2:
        return False
    has_position = False
    for item in players:
        if not isinstance(item, (list, tuple)) or len(item) < 5:
            continue
        try:
            x = float(item[2])
            z = float(item[4])
        except (TypeError, ValueError):
            continue
        if math.isfinite(x) and math.isfinite(z) and (abs(x) > 0.01 or abs(z) > 0.01):
            has_position = True
            break
    return has_position


def load_trace_rows(trace_path: Any) -> List[Dict[str, Any]]:
    if not trace_path:
        return []
    path = Path(trace_path)
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if _valid_trace_row(row):
                    rows.append(row)
    except OSError:
        return []
    return rows


def _select_evenly(indices: Sequence[int], count: int) -> List[int]:
    if count <= 0 or not indices:
        return []
    if len(indices) <= count:
        return list(indices)
    if count == 1:
        return [indices[len(indices) // 2]]
    picked: List[int] = []
    for position in range(count):
        index = int(round(position * (len(indices) - 1) / float(count - 1)))
        value = indices[index]
        if value not in picked:
            picked.append(value)
    return picked


def extract_scenarios(
    trace_path: Any,
    per_situation: int = 2,
    home_attack: str = "left",
    include_synthetic: bool = True,
) -> List[Dict[str, Any]]:
    """Extract evenly spaced real scenarios by situation; synthesize missing ones."""
    if per_situation < 1:
        raise ValueError("per_situation must be >= 1")
    rows = load_trace_rows(trace_path)
    teams: List[int] = []
    tags: List[str] = []
    for row in rows:
        team = _pick_team(row)
        try:
            context = dm.build_context(row, team, home_attack)
        except (ValueError, TypeError):
            tags.append("")
            teams.append(team)
            continue
        tags.append(context["situation"])
        teams.append(team)

    indices_by_situation: Dict[str, List[int]] = {name: [] for name in ALL_SITUATIONS}
    for index, tag in enumerate(tags):
        if tag in indices_by_situation:
            indices_by_situation[tag].append(index)

    scenarios: List[Dict[str, Any]] = []
    for situation in ALL_SITUATIONS:
        indices = indices_by_situation[situation]
        selected = _select_evenly(indices, per_situation)
        for number, row_index in enumerate(selected):
            history = rows[max(0, row_index - 2): row_index + 1]
            context = dm.build_context(
                rows[row_index],
                teams[row_index],
                home_attack,
                history=history,
            )
            scenarios.append(
                {
                    "id": situation + "-trace-" + str(number),
                    "situation": situation,
                    "source": "trace",
                    "team": context["team"],
                    "home_attack": home_attack,
                    "trace_index": row_index,
                    "context": context,
                }
            )
        if not selected and include_synthetic:
            for number in range(per_situation):
                seq = 9000 + ALL_SITUATIONS.index(situation) * 100 + number
                snapshot, previous = _make_synthetic_snapshot(
                    situation, home_attack, seq
                )
                context = dm.build_context(
                    snapshot, 0, home_attack, history=previous
                )
                scenarios.append(
                    {
                        "id": situation + "-synthetic-" + str(number),
                        "situation": situation,
                        "source": "synthetic",
                        "team": context["team"],
                        "home_attack": home_attack,
                        "trace_index": None,
                        "context": context,
                    }
                )
    return scenarios


def _mean(values: Sequence[float]) -> Optional[float]:
    clean = [float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(v)]
    if not clean:
        return None
    return sum(clean) / float(len(clean))


def _cost_per_match_usd(tokens_per_call: float) -> float:
    return (
        float(tokens_per_call)
        * dm.DECISIONS_PER_MATCH
        / 1_000_000.0
        * dm.USD_PER_MILLION_INPUT_TOKENS
    )


def _summarize_calls(
    calls: Sequence[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    summaries: Dict[str, Dict[str, Any]] = {}
    for format_name in dm.FORMAT_NAMES:
        subset = [call for call in calls if call["format"] == format_name]
        ok_calls = [call for call in subset if call.get("ok")]
        error_calls = [call for call in subset if not call.get("ok")]
        input_chars = [call["input_chars"] for call in subset]
        input_tokens = [call["input_est_tokens"] for call in subset]
        request_tokens = [call["request_est_tokens"] for call in subset]
        format_us = [call["format_us"] for call in subset]
        assemble_us = [call["assemble_us"] for call in subset]
        local_us = [call["local_us"] for call in subset]

        agree_calls = [call for call in ok_calls if call.get("agree_action")]
        pass_baseline_calls = [
            call
            for call in ok_calls
            if call.get("baseline_action") in ("pass", "keeper_pass")
        ]
        pass_decisions_agree = [
            call
            for call in pass_baseline_calls
            if call.get("agree_target") is True
        ]
        exact_agree = [
            call
            for call in ok_calls
            if call.get("agree_action") is True
            and (
                call.get("baseline_action") not in ("pass", "keeper_pass")
                or call.get("agree_target") is True
            )
        ]

        mean_input_tokens = _mean(input_tokens) or 0.0
        mean_request_tokens = _mean(request_tokens) or 0.0
        action_confidences = [
            call["action_confidence"]
            for call in ok_calls
            if isinstance(call.get("action_confidence"), (int, float))
        ]
        confidence_agree = [
            call["action_confidence"]
            for call in agree_calls
            if isinstance(call.get("action_confidence"), (int, float))
        ]
        confidence_disagree = [
            call["action_confidence"]
            for call in ok_calls
            if call.get("agree_action") is False
            and isinstance(call.get("action_confidence"), (int, float))
        ]
        high_conf = [
            call
            for call in ok_calls
            if isinstance(call.get("action_confidence"), (int, float))
            and call["action_confidence"] >= 0.75
        ]
        low_conf = [
            call
            for call in ok_calls
            if isinstance(call.get("action_confidence"), (int, float))
            and call["action_confidence"] < 0.75
        ]
        high_conf_agree = [call for call in high_conf if call.get("agree_action")]
        low_conf_agree = [call for call in low_conf if call.get("agree_action")]

        control_calls = [
            call
            for call in ok_calls
            if isinstance(call.get("has_control_noul"), (int, float))
        ]
        control_correct = [
            call
            for call in control_calls
            if (call["has_control_noul"] >= 0.5) == bool(call.get("has_control_truth"))
        ]
        control_brier = [
            (float(call["has_control_noul"]) - (1.0 if call.get("has_control_truth") else 0.0)) ** 2
            for call in control_calls
        ]
        quality_scores = [
            call["option_quality_score"]
            for call in ok_calls
            if isinstance(call.get("option_quality_score"), (int, float))
        ]
        fallback_calls = [
            call for call in ok_calls if call.get("action_source") != "action"
        ]
        if_closed_calls = [
            call for call in ok_calls if call.get("action_source") == "if_closed"
        ]
        default_calls = [
            call for call in ok_calls if call.get("action_source") == "default_fallback"
        ]
        statuses = Counter(
            str(call.get("http_status")) for call in subset if call.get("http_status") is not None
        )
        errors = Counter(
            str(call.get("error")) for call in subset if call.get("error")
        )
        transports = Counter(
            str(call.get("transport")) for call in subset if call.get("transport")
        )
        api_tokens = [
            call.get("usage_input_tokens")
            for call in subset
            if call.get("usage_source") == "api"
            and isinstance(call.get("usage_input_tokens"), (int, float))
        ]
        rtt_ok = [
            call.get("rtt_ms")
            for call in subset
            if call.get("ok") and isinstance(call.get("rtt_ms"), (int, float))
        ]
        rtt_all = [
            call.get("rtt_ms")
            for call in subset
            if isinstance(call.get("rtt_ms"), (int, float))
        ]

        summary = {
            "scenarios": len({call["scenario_id"] for call in subset}),
            "calls": len(subset),
            "ok_calls": len(ok_calls),
            "error_calls": len(error_calls),
            "error_rate": round(len(error_calls) / float(len(subset)), 4) if subset else 0.0,
            "input_chars": {
                "mean": round(_mean(input_chars) or 0.0, 1),
                "min": min(input_chars) if input_chars else 0,
                "max": max(input_chars) if input_chars else 0,
            },
            "input_est_tokens_per_call": round(mean_input_tokens, 1),
            "question_est_tokens_per_call": round(
                _mean([call["question_est_tokens"] for call in subset]) or 0.0, 1
            ),
            "request_est_tokens_per_call": round(mean_request_tokens, 1),
            "estimated_cost_per_match_input_usd": round(
                _cost_per_match_usd(mean_input_tokens), 6
            ),
            "estimated_cost_per_match_total_usd": round(
                _cost_per_match_usd(mean_request_tokens), 6
            ),
            "api_input_tokens_per_call": (
                round(_mean(api_tokens), 1) if api_tokens else None
            ),
            "estimated_cost_per_match_api_usd": (
                round(_cost_per_match_usd(_mean(api_tokens) or 0.0), 6)
                if api_tokens
                else None
            ),
            "local_overhead_us": {
                "format_mean": round(_mean(format_us) or 0.0, 2),
                "assemble_mean": round(_mean(assemble_us) or 0.0, 2),
                "total_mean": round(_mean(local_us) or 0.0, 2),
                "format_p95": round(
                    _round_percentile(sorted(format_us), 0.95), 2
                ) if format_us else 0.0,
                "assemble_p95": round(
                    _round_percentile(sorted(assemble_us), 0.95), 2
                ) if assemble_us else 0.0,
            },
            "baseline_agreement": {
                "action_rate": round(
                    len(agree_calls) / float(len(ok_calls)), 4
                ) if ok_calls else None,
                "exact_decision_rate": round(
                    len(exact_agree) / float(len(ok_calls)), 4
                ) if ok_calls else None,
                "pass_decision_rate": round(
                    len(pass_decisions_agree) / float(len(pass_baseline_calls)), 4
                ) if pass_baseline_calls else None,
                "counted_ok_calls": len(ok_calls),
                "pass_baseline_calls": len(pass_baseline_calls),
            },
            "confidence_calibration": {
                "mean_action_confidence": round(_mean(action_confidences), 4)
                if action_confidences
                else None,
                "mean_confidence_when_agree": round(_mean(confidence_agree), 4)
                if confidence_agree
                else None,
                "mean_confidence_when_disagree": round(_mean(confidence_disagree), 4)
                if confidence_disagree
                else None,
                "high_confidence_calls": len(high_conf),
                "high_confidence_agreement": round(
                    len(high_conf_agree) / float(len(high_conf)), 4
                ) if high_conf else None,
                "low_confidence_calls": len(low_conf),
                "low_confidence_agreement": round(
                    len(low_conf_agree) / float(len(low_conf)), 4
                ) if low_conf else None,
                "has_control_accuracy": round(
                    len(control_correct) / float(len(control_calls)), 4
                ) if control_calls else None,
                "has_control_brier": round(_mean(control_brier), 4)
                if control_brier
                else None,
                "option_quality_score_mean": round(_mean(quality_scores), 3)
                if quality_scores
                else None,
            },
            "gating": {
                "fallback_rate": round(
                    len(fallback_calls) / float(len(ok_calls)), 4
                ) if ok_calls else None,
                "if_closed_rate": round(
                    len(if_closed_calls) / float(len(ok_calls)), 4
                ) if ok_calls else None,
                "default_fallback_rate": round(
                    len(default_calls) / float(len(ok_calls)), 4
                ) if ok_calls else None,
                "action_source_counts": dict(
                    sorted(Counter(call.get("action_source") for call in ok_calls).items())
                ),
            },
            "action_counts": dict(
                sorted(Counter(call.get("action") for call in ok_calls).items())
            ),
            "http_statuses": dict(sorted(statuses.items())),
            "errors": dict(errors.most_common(5)),
            "transports": dict(sorted(transports.items())),
            "rtt_ms_ok": {
                key: value for key, value in _latency_stats(rtt_ok).items()
            },
            "rtt_ms_all": {
                key: value for key, value in _latency_stats(rtt_all).items()
            },
        }
        summaries[format_name] = summary
    return summaries


def _cross_format_consistency(calls: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    by_scenario: Dict[str, Dict[str, str]] = {}
    for call in calls:
        scenario_id = call["scenario_id"]
        by_scenario.setdefault(scenario_id, {})
        if call["format"] not in by_scenario[scenario_id]:
            by_scenario[scenario_id][call["format"]] = call.get("action")
    consistent = 0
    comparison_count = 0
    for scenario_id, actions in by_scenario.items():
        distinct = {value for value in actions.values() if value is not None}
        if len(actions) >= 2:
            comparison_count += 1
            if len(distinct) == 1:
                consistent += 1
    return {
        "scenarios_compared": comparison_count,
        "consistent_scenarios": consistent,
        "rate": round(consistent / float(comparison_count), 4)
        if comparison_count
        else None,
        "actions_by_scenario": {
            scenario_id: dict(sorted(actions.items()))
            for scenario_id, actions in sorted(by_scenario.items())
        },
    }


def _repeat_consistency(calls: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    by_key: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for call in calls:
        key = (call["scenario_id"], call["format"])
        by_key.setdefault(key, []).append(call)
    repeat_groups = [
        group for group in by_key.values() if len(group) > 1
    ]
    if not repeat_groups:
        return {
            "groups_compared": 0,
            "action_consistent_groups": 0,
            "controller_consistent_groups": 0,
            "action_rate": None,
            "controller_rate": None,
        }
    action_consistent = 0
    controller_consistent = 0
    for group in repeat_groups:
        actions = {call.get("action") for call in group}
        if len(actions) == 1:
            action_consistent += 1
        controllers = {
            json.dumps(call.get("controller"), sort_keys=True) for call in group
        }
        if len(controllers) == 1:
            controller_consistent += 1
    count = len(repeat_groups)
    return {
        "groups_compared": count,
        "action_consistent_groups": action_consistent,
        "controller_consistent_groups": controller_consistent,
        "action_rate": round(action_consistent / float(count), 4),
        "controller_rate": round(controller_consistent / float(count), 4),
    }


def run_benchmark(
    trace_path: Any = DEFAULT_TRACE,
    mode: str = "mock",
    model: str = dm.DEFAULT_MODEL,
    per_situation: int = 2,
    home_attack: str = "left",
    transport: str = "auto",
    timeout_s: float = 5.0,
    repeats: int = 1,
    flip_z: bool = False,
    client: Optional[Any] = None,
) -> Dict[str, Any]:
    """Run the scenario extraction, format comparison and optional live calls."""
    if mode not in ("mock", "live"):
        raise ValueError("mode must be 'mock' or 'live'")
    if model not in dm.MODELS:
        raise ValueError("unsupported model")
    if repeats < 1:
        raise ValueError("repeats must be >= 1")
    scenarios = extract_scenarios(
        trace_path, per_situation=per_situation, home_attack=home_attack
    )
    if client is None:
        client = dm.GoogleDecisionClient(
            mode=mode,
            model=model,
            timeout_s=timeout_s,
            transport=transport,
        )
    calls: List[Dict[str, Any]] = []
    scenario_meta: List[Dict[str, Any]] = []
    for scenario in scenarios:
        context = scenario["context"]
        baseline = dm.baseline_decision(context)
        questions = dm.build_questions(context)
        scenario_meta.append(
            {
                "id": scenario["id"],
                "situation": scenario["situation"],
                "source": scenario["source"],
                "seq": context.get("seq"),
                "clock": context.get("clock"),
                "team": context.get("team"),
                "legal_actions": list(context["legal_actions"]),
                "baseline_action": baseline["action"],
                "baseline_target": baseline["target_slot"],
                "open_target": context.get("open_target"),
                "pass_targets": list(context.get("pass_candidates") or []),
                "window": dict(context.get("window") or {}),
            }
        )
        for format_name in dm.FORMAT_NAMES:
            format_start = time.perf_counter_ns()
            model_input = dm.FORMATTERS[format_name](context)
            format_us = (time.perf_counter_ns() - format_start) / 1000.0
            input_chars = dm.input_text_chars(model_input)
            input_tokens = dm.estimate_input_tokens(model_input)
            question_tokens = dm.estimate_text_tokens(
                json.dumps(
                    questions,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                )
            )
            request_tokens = input_tokens + question_tokens
            for repeat_index in range(repeats):
                result = client.create_decision(
                    model=model,
                    input=model_input,
                    questions=questions,
                    mock_context=context if mode == "mock" else None,
                )
                answers = result.get("answers") if isinstance(result, dict) else {}
                if not isinstance(answers, dict):
                    answers = {}
                assemble_start = time.perf_counter_ns()
                controller = dm.assemble_controller_action(
                    answers, context, home_attack, flip_z
                )
                assemble_us = (time.perf_counter_ns() - assemble_start) / 1000.0
                resolved = dm.resolve_decision(answers, context)
                baseline_action = baseline["action"]
                target_required = baseline_action in ("pass", "keeper_pass")
                agree_target = (
                    bool(
                        resolved["action"] == baseline_action
                        and resolved["target_slot"] == baseline["target_slot"]
                    )
                    if target_required
                    else None
                )
                has_control_answer = answers.get("has_control")
                has_control_noul = (
                    has_control_answer.get("noul")
                    if isinstance(has_control_answer, dict)
                    else None
                )
                has_control_conf = (
                    has_control_answer.get("confidence")
                    if isinstance(has_control_answer, dict)
                    else None
                )
                quality_answer = answers.get("option_quality")
                quality_score = (
                    quality_answer.get("score")
                    if isinstance(quality_answer, dict)
                    else None
                )
                usage = result.get("usage") if isinstance(result, dict) else {}
                if not isinstance(usage, dict):
                    usage = {}
                call = {
                    "scenario_id": scenario["id"],
                    "situation": scenario["situation"],
                    "source": scenario["source"],
                    "format": format_name,
                    "repeat": repeat_index,
                    "ok": bool(result.get("ok")) if isinstance(result, dict) else False,
                    "error": result.get("error") if isinstance(result, dict) else "client_error",
                    "http_status": result.get("http_status") if isinstance(result, dict) else None,
                    "rtt_ms": result.get("rtt_ms") if isinstance(result, dict) else None,
                    "transport": result.get("transport") if isinstance(result, dict) else None,
                    "model": result.get("model") if isinstance(result, dict) else None,
                    "input_chars": input_chars,
                    "input_est_tokens": input_tokens,
                    "question_est_tokens": question_tokens,
                    "request_est_tokens": request_tokens,
                    "usage_input_tokens": usage.get("total_input_tokens"),
                    "usage_source": result.get("usage_source") if isinstance(result, dict) else None,
                    "format_us": round(format_us, 2),
                    "assemble_us": round(assemble_us, 2),
                    "local_us": round(format_us + assemble_us, 2),
                    "action": resolved["action"],
                    "action_source": resolved["action_source"],
                    "action_confidence": resolved["action_confidence"],
                    "target_slot": resolved["target_slot"],
                    "target_marked": resolved["target_marked"],
                    "gate_reason": resolved["gate_reason"],
                    "baseline_action": baseline_action,
                    "baseline_target": baseline["target_slot"],
                    "agree_action": resolved["action"] == baseline_action,
                    "agree_target": agree_target,
                    "has_control_noul": has_control_noul,
                    "has_control_confidence": has_control_conf,
                    "has_control_truth": bool(
                        context.get("carrying") or context.get("keeper_pose")
                    ),
                    "option_quality_score": quality_score,
                    "controller": controller,
                }
                calls.append(call)

    summaries = _summarize_calls(calls)
    http_statuses: Counter = Counter()
    errors: Counter = Counter()
    transports_used: Counter = Counter()
    for call in calls:
        if call.get("http_status") is not None:
            http_statuses[str(call["http_status"])] += 1
        if call.get("error"):
            errors[str(call["error"])] += 1
        if call.get("transport"):
            transports_used[str(call["transport"])] += 1

    situation_counts = Counter(scenario["situation"] for scenario in scenarios)
    source_counts = Counter(scenario["source"] for scenario in scenarios)
    results = {
        "schema": EXPERIMENT_SCHEMA,
        "generated_unix": round(time.time(), 3),
        "mode": mode,
        "model": model,
        "transport_requested": transport if mode == "live" else "mock",
        "trace": str(trace_path) if trace_path else None,
        "assumptions": {
            "match_seconds": dm.MATCH_SECONDS,
            "decision_interval_s": dm.DECISION_INTERVAL_S,
            "decisions_per_match": dm.DECISIONS_PER_MATCH,
            "usd_per_million_input_tokens": dm.USD_PER_MILLION_INPUT_TOKENS,
            "token_estimator": "ceil(chars/4) over input text and serialized questions",
        },
        "scenarios": {
            "total": len(scenarios),
            "by_situation": dict(sorted(situation_counts.items())),
            "by_source": dict(sorted(source_counts.items())),
            "items": scenario_meta,
        },
        "summary": summaries,
        "overall": {
            "calls": len(calls),
            "errors": sum(1 for call in calls if not call.get("ok")),
            "http_statuses": dict(sorted(http_statuses.items())),
            "error_counts": dict(errors.most_common(5)),
            "transports": dict(sorted(transports_used.items())),
            "cross_format_consistency": _cross_format_consistency(calls),
            "repeat_consistency": _repeat_consistency(calls),
        },
        "calls": calls,
    }
    return results


def render_markdown(results: Dict[str, Any]) -> str:
    lines: List[str] = []
    mode = results["mode"]
    model = results["model"]
    lines.append(
        "# Gemini Decision Models Benchmark (" + mode + ", " + model + ")"
    )
    lines.append("")
    scenarios = results["scenarios"]
    lines.append(
        "Scenarios: "
        + str(scenarios["total"])
        + " ("
        + ", ".join(
            name + "=" + str(count)
            for name, count in scenarios["by_source"].items()
        )
        + "); situations: "
        + ", ".join(
            name + "=" + str(count)
            for name, count in scenarios["by_situation"].items()
        )
    )
    assumptions = results["assumptions"]
    lines.append(
        "Assumptions: "
        + str(assumptions["decisions_per_match"])
        + " decisions per 6-minute match ("
        + str(assumptions["decision_interval_s"])
        + "s cadence), $"
        + str(assumptions["usd_per_million_input_tokens"])
        + "/1M input tokens, tokens estimated as ceil(chars/4)."
    )
    lines.append("")
    lines.append("## Format summary")
    lines.append("")
    lines.append(
        "| Format | Mean chars | Est tokens/call | Request tokens | Est $/match input | Est $/match total | Format us | Assemble us | Baseline action | Exact decision | Pass decision | Fallback | Mean action conf |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")

    def fmt_optional(value: Any, digits: int = 4) -> str:
        if value is None:
            return "n/a"
        if isinstance(value, float):
            if digits == 0:
                return str(int(round(value)))
            return ("%." + str(digits) + "f") % value
        return str(value)

    summaries = results["summary"]
    for format_name in dm.FORMAT_NAMES:
        summary = summaries[format_name]
        agreement = summary["baseline_agreement"]
        calibration = summary["confidence_calibration"]
        gating = summary["gating"]
        lines.append(
            "| "
            + format_name
            + " | "
            + fmt_optional(summary["input_chars"]["mean"], 1)
            + " | "
            + fmt_optional(summary["input_est_tokens_per_call"], 1)
            + " | "
            + fmt_optional(summary["request_est_tokens_per_call"], 1)
            + " | "
            + fmt_optional(summary["estimated_cost_per_match_input_usd"], 6)
            + " | "
            + fmt_optional(summary["estimated_cost_per_match_total_usd"], 6)
            + " | "
            + fmt_optional(summary["local_overhead_us"]["format_mean"], 2)
            + " | "
            + fmt_optional(summary["local_overhead_us"]["assemble_mean"], 2)
            + " | "
            + fmt_optional(agreement["action_rate"], 4)
            + " | "
            + fmt_optional(agreement["exact_decision_rate"], 4)
            + " | "
            + fmt_optional(agreement["pass_decision_rate"], 4)
            + " | "
            + fmt_optional(gating["fallback_rate"], 4)
            + " | "
            + fmt_optional(calibration["mean_action_confidence"], 4)
            + " |"
        )

    if mode == "live":
        lines.append("")
        lines.append("## Live latency and HTTP status")
        lines.append("")
        lines.append(
            "| Format | Calls | OK | Errors | p50 ms | p95 ms | max ms | API tokens/call | HTTP statuses | Error samples |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---|---|")
        for format_name in dm.FORMAT_NAMES:
            summary = summaries[format_name]
            rtt = summary["rtt_ms_ok"]
            lines.append(
                "| "
                + format_name
                + " | "
                + str(summary["calls"])
                + " | "
                + str(summary["ok_calls"])
                + " | "
                + str(summary["error_calls"])
                + " | "
                + fmt_optional(rtt["p50_ms"], 3)
                + " | "
                + fmt_optional(rtt["p95_ms"], 3)
                + " | "
                + fmt_optional(rtt["max_ms"], 3)
                + " | "
                + fmt_optional(summary["api_input_tokens_per_call"], 1)
                + " | "
                + json.dumps(summary["http_statuses"], sort_keys=True)
                + " | "
                + json.dumps(summary["errors"], sort_keys=True)
                + " |"
            )

    lines.append("")
    lines.append("## Calibration and consistency")
    lines.append("")
    lines.append(
        "| Format | has_control acc | has_control Brier | High-conf calls | High-conf agreement | Low-conf calls | Low-conf agreement | Option quality mean | Actions |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for format_name in dm.FORMAT_NAMES:
        summary = summaries[format_name]
        calibration = summary["confidence_calibration"]
        lines.append(
            "| "
            + format_name
            + " | "
            + fmt_optional(calibration["has_control_accuracy"], 4)
            + " | "
            + fmt_optional(calibration["has_control_brier"], 4)
            + " | "
            + str(calibration["high_confidence_calls"])
            + " | "
            + fmt_optional(calibration["high_confidence_agreement"], 4)
            + " | "
            + str(calibration["low_confidence_calls"])
            + " | "
            + fmt_optional(calibration["low_confidence_agreement"], 4)
            + " | "
            + fmt_optional(calibration["option_quality_score_mean"], 3)
            + " | "
            + json.dumps(summary["action_counts"], sort_keys=True)
            + " |"
        )
    cross = results["overall"]["cross_format_consistency"]
    repeat = results["overall"]["repeat_consistency"]
    lines.append("")
    lines.append(
        "- Cross-format action consistency: "
        + fmt_optional(cross["rate"], 4)
        + " ("
        + str(cross["consistent_scenarios"])
        + "/"
        + str(cross["scenarios_compared"])
        + " scenarios)"
    )
    lines.append(
        "- Repeat action consistency: "
        + fmt_optional(repeat["action_rate"], 4)
        + " ("
        + str(repeat["action_consistent_groups"])
        + "/"
        + str(repeat["groups_compared"])
        + " groups)"
    )
    lines.append(
        "- Errors: "
        + str(results["overall"]["errors"])
        + "/"
        + str(results["overall"]["calls"])
        + " calls; HTTP statuses: "
        + json.dumps(results["overall"]["http_statuses"], sort_keys=True)
    )
    lines.append("")
    lines.append("## Scenario sample")
    lines.append("")
    lines.append("| Situation | Source | Seq | Baseline action | Baseline target | Legal actions |")
    lines.append("|---|---|---:|---|---|---|")
    for item in scenarios["items"]:
        lines.append(
            "| "
            + item["situation"]
            + " | "
            + item["source"]
            + " | "
            + str(item["seq"])
            + " | "
            + str(item["baseline_action"])
            + " | "
            + (str(item["baseline_target"]) if item["baseline_target"] is not None else "-")
            + " | "
            + ",".join(item["legal_actions"])
            + " |"
        )
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark Gemini Decision Models input formats on FIFA Street pitch scenarios."
    )
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    parser.add_argument("--trace", default=DEFAULT_TRACE)
    parser.add_argument("--model", choices=dm.MODELS, default=dm.DEFAULT_MODEL)
    parser.add_argument("--transport", choices=("auto", "sdk", "rest"), default="auto")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--per-situation", type=int, default=2)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--home-attack", choices=("left", "right"), default="left")
    parser.add_argument("--flip-z", action="store_true")
    parser.add_argument("--json-out", default=str(DEFAULT_JSON_OUT))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.per_situation < 1:
        raise SystemExit("--per-situation must be >= 1")
    if args.repeats < 1:
        raise SystemExit("--repeats must be >= 1")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise SystemExit("--timeout must be positive")
    results = run_benchmark(
        trace_path=args.trace,
        mode=args.mode,
        model=args.model,
        per_situation=args.per_situation,
        home_attack=args.home_attack,
        transport=args.transport,
        timeout_s=args.timeout,
        repeats=args.repeats,
        flip_z=args.flip_z,
    )
    markdown = render_markdown(results)
    if args.json_out:
        output_path = Path(args.json_out)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(results, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    sys.stdout.write(markdown)
    if args.json_out:
        sys.stdout.write("\nJSON written to " + str(args.json_out) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
