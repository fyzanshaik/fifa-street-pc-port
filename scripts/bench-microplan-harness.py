#!/usr/bin/env python3
"""Offline trace-replay benchmark for the two-tier match-task micro-plan harness.

Pure Python 3.9+ standard library. Launches no game and makes no network calls.
Replays pitch telemetry through the real ``restreet_env.match_task.TwoTierAgent``
with a virtual-clock Tier-2 worker that simulates deterministic model latency
and deterministic synthetic model decisions.

Compares:
  * single_step_decision2       single intent, ttl=950ms, min interval=1.0s
  * batched_microplan_llm       2-3 step conditional plan, ttl=2200ms, interval=1.4s
  * minimal_fallback_microplan  micro-plan with fallback_mode="minimal"
  * minimal_fallback_single_step single intent with fallback_mode="minimal"
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import decision_model as dm  # noqa: E402
from restreet_env import match_task as MT  # noqa: E402

DEFAULT_TRACE = (
    REPO_ROOT
    / "build/macos/logs/agent-play/20261218-080500-053d9d/pitch-positions.jsonl"
)
TRACE_SAMPLES = 15679
TRACE_ACTIVE_TICKS = 10768
SMOKE_SAMPLES = 1500
MATCH_SECONDS = 180.0
TEAM = 0
REPLAY_AGE_MS = 100.0


ARMS: Tuple[Dict[str, Any], ...] = (
    {
        "name": "single_step_decision2",
        "strategy": "single_step",
        "kind": "decision2",
        "model": "gemini-decision-2",
        "api_base": None,
        "ttl_ms": 950,
        "min_call_interval_s": 1.0,
        "fallback_mode": "predictive",
        "rtts_ms": (150, 350, 600),
    },
    {
        "name": "batched_microplan_llm",
        "strategy": "microplan",
        "kind": "llm",
        "model": "deepseek-v4.1-flash",
        "api_base": "https://opencode.ai/inference/openai/v1/chat/completions",
        "ttl_ms": 2200,
        "min_call_interval_s": 1.4,
        "fallback_mode": "predictive",
        "rtts_ms": (150, 350, 600, 1000),
    },
    {
        "name": "minimal_fallback_microplan",
        "strategy": "microplan",
        "kind": "llm",
        "model": "deepseek-v4.1-flash",
        "api_base": "https://opencode.ai/inference/openai/v1/chat/completions",
        "ttl_ms": 2200,
        "min_call_interval_s": 1.4,
        "fallback_mode": "minimal",
        "rtts_ms": (150, 350, 600, 1000),
    },
    {
        "name": "minimal_fallback_single_step",
        "strategy": "single_step",
        "kind": "decision2",
        "model": "gemini-decision-2",
        "api_base": None,
        "ttl_ms": 950,
        "min_call_interval_s": 1.0,
        "fallback_mode": "minimal",
        "rtts_ms": (150, 350, 600),
    },
)


# ---------------------------------------------------------------------------
# Trace loading / synthetic fallback / preparation
# ---------------------------------------------------------------------------

def _read_trace(path: Path) -> Optional[List[Dict[str, Any]]]:
    try:
        rows: List[Dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
        return rows or None
    except OSError:
        return None


def _synthetic_phases(total: int, active_target: int) -> List[int]:
    cycle = (0, 1, 2, 10, 11)
    non_active = total - active_target
    phases: List[int] = []
    if non_active <= 0:
        return [MT.ONLY_PHASE] * total
    lead = min(non_active, int(total * 0.12))
    phases.extend(cycle[i % len(cycle)] for i in range(lead))
    remaining_non = non_active - lead
    stop_blocks = min(4, remaining_non, max(1, active_target))
    active_blocks = stop_blocks + 1
    stop_base = remaining_non // stop_blocks if stop_blocks else 0
    stop_extra = remaining_non % stop_blocks if stop_blocks else 0
    stop_sizes = [
        stop_base + (1 if idx < stop_extra else 0) for idx in range(stop_blocks)
    ]
    active_base = active_target // active_blocks
    active_extra = active_target % active_blocks
    active_sizes = [
        active_base + (1 if idx < active_extra else 0) for idx in range(active_blocks)
    ]
    for block in range(active_blocks):
        phases.extend([MT.ONLY_PHASE] * active_sizes[block])
        if block < stop_blocks:
            size = stop_sizes[block]
            offset = sum(stop_sizes[:block])
            phases.extend(cycle[(offset + j) % len(cycle)] for j in range(size))
    return phases[:total]


def _synthetic_rows(total: int = TRACE_SAMPLES) -> List[Dict[str, Any]]:
    """Deterministic fallback trace with active phase-12 play and stoppages."""
    active_target = TRACE_ACTIVE_TICKS
    if total != TRACE_SAMPLES:
        active_target = int(round(total * TRACE_ACTIVE_TICKS / TRACE_SAMPLES))
        active_target = max(1, min(total, active_target))
    phases = _synthetic_phases(total, active_target)
    rows: List[Dict[str, Any]] = []
    base_ns = 1_500_000_000_000
    gap_indices = {total // 4: 8_000_000_000, (2 * total) // 3: 6_000_000_000}
    score = [0, 0]
    for i in range(total):
        phase = phases[i]
        frac = i / max(1, total - 1)
        clock = int(min(2400, round(frac * 2400.0)))
        home_attack = "right" if clock < 1200 else "left"
        ax = -1.0 if home_attack == "right" else 1.0
        if i > int(total * 0.78):
            score = [1, 1] if i > int(total * 0.92) else [1, 0]
        elif i > int(total * 0.55):
            score = [1, 0]
        t = i * 27_000_000
        for gap_at, extra in gap_indices.items():
            if i > gap_at:
                t += extra
        bx = math.sin(i * 0.021) * 32.0
        bz = math.cos(i * 0.017) * 18.0
        variant = (i // 120) % 4
        if variant in (0, 1):
            cand_team, cand_slot, handler = 0, 4, 4
        elif variant == 2:
            cand_team, cand_slot, handler = 1, 9, 9
        else:
            cand_team, cand_slot, handler = -1, -1, -1
        players: List[List[float]] = []
        for slot in range(5):
            x = -ax * (61.0 - slot * 9.0)
            z = (-12.0 + slot * 6.0) if slot > 0 else 0.0
            players.append([float(slot), 0, x, 0.0, z])
        for idx in range(5):
            slot = 5 + idx
            x = ax * (61.0 - idx * 9.0)
            z = (-12.0 + idx * 6.0) if idx > 0 else 0.0
            players.append([float(slot), 1, x, 0.0, z])
        # Place the active player near the ball so possession states exist.
        for row in players:
            if row[0] == 4.0:
                row[2], row[4] = bx + 0.3, bz + 0.2
            if row[0] == 9.0:
                row[2], row[4] = bx - 0.3, bz - 0.2
        rows.append({
            "ok": True,
            "seq": i + 1,
            "monotonic_ns": base_ns + t,
            "age_ms": 100.0 + (i % 7) * 20.0,
            "rejected": 0,
            "tick": i * 2,
            "play_ticks": i,
            "phase": phase,
            "paused": 0,
            "clock": clock,
            "tick_fraction": 0.0,
            "score": list(score),
            "attempted": [i // 400, i // 450],
            "completed": [i // 500, i // 550],
            "active": [4, 9],
            "handler": handler,
            "candidate_team": cand_team,
            "candidate_slot": cand_slot,
            "ball": [bx, 0.4, bz],
            "vector32": [0.0, 0.0, 0.0],
            "players": players,
        })
    return rows


def _home_attack_for_sample(sample: Dict[str, Any], fallback: str) -> str:
    sums = {0: [], 1: []}
    gk_x: Optional[float] = None
    for row in sample.get("players") or ():
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        try:
            slot = int(row[0])
            team = int(row[1])
            x = float(row[2])
        except (TypeError, ValueError):
            continue
        if team not in (0, 1):
            continue
        sums[team].append(x)
        if team == 0 and slot == 0:
            gk_x = x
    if gk_x is not None and abs(gk_x) > 0.01:
        return "right" if gk_x > 0 else "left"
    if sums[0] and sums[1]:
        mean0 = sum(sums[0]) / len(sums[0])
        mean1 = sum(sums[1]) / len(sums[1])
        if abs(mean0 - mean1) >= 5.0:
            return "right" if mean0 > mean1 else "left"
    return fallback


def _best_smoke_start(rows: Sequence[Dict[str, Any]], size: int) -> int:
    if len(rows) <= size:
        return 0
    window = sum(1 for row in rows[:size] if row.get("phase") == MT.ONLY_PHASE)
    best_start = 0
    best_count = window
    for start in range(1, len(rows) - size + 1):
        if rows[start - 1].get("phase") == MT.ONLY_PHASE:
            window -= 1
        if rows[start + size - 1].get("phase") == MT.ONLY_PHASE:
            window += 1
        if window > best_count:
            best_count = window
            best_start = start
    return best_start


def _prepare_trace(
    rows: List[Dict[str, Any]], *, smoke: bool, source: str, path: Optional[Path]
) -> Tuple[List[Tuple[Dict[str, Any], float, str, bool]], Dict[str, Any]]:
    selected = rows
    if smoke and len(rows) > SMOKE_SAMPLES:
        start = _best_smoke_start(rows, SMOKE_SAMPLES)
        selected = rows[start:start + SMOKE_SAMPLES]
    entries: List[Tuple[Dict[str, Any], float, str, bool]] = []
    base_ns: Optional[int] = None
    last_now = 0.0
    last_ha = "right"
    for row in selected:
        sample = dict(row)
        age = sample.get("age_ms")
        if isinstance(age, (int, float)) and not isinstance(age, bool):
            sample["age_ms"] = min(float(age), REPLAY_AGE_MS)
        else:
            sample["age_ms"] = REPLAY_AGE_MS
        home_attack = _home_attack_for_sample(sample, last_ha)
        last_ha = home_attack
        mono = sample.get("monotonic_ns")
        if isinstance(mono, (int, float)) and not isinstance(mono, bool):
            if base_ns is None:
                base_ns = int(mono)
            now_s = (int(mono) - base_ns) / 1e9
        else:
            now_s = last_now + 0.033
        if now_s < last_now:
            now_s = last_now
        last_now = now_s
        active = False
        if sample.get("phase") == MT.ONLY_PHASE:
            state, _reason = MT.quick_state(sample, TEAM, home_attack)
            active = state is not None
        entries.append((sample, now_s, home_attack, active))
    active_times = [now_s for _s, now_s, _h, active in entries if active]
    active_ticks = len(active_times)
    span_s = entries[-1][1] - entries[0][1] if len(entries) > 1 else 0.0
    active_span_s = (active_times[-1] - active_times[0]) if len(active_times) > 1 else span_s
    note = (
        "Trace age_ms reflects capture-pipeline lag (median ~501ms); replay clamps it to "
        "100ms so every phase-12 row is evaluated as an active tick."
        if source == "file"
        else "Synthetic fallback trace; replay normalizes age_ms to 100ms so phase-12 rows are active."
    )
    info = {
        "path": str(path) if source == "file" and path is not None else None,
        "source": source,
        "smoke": bool(smoke),
        "samples": len(entries),
        "active_phase12_ticks": active_ticks,
        "span_seconds": round(span_s, 3),
        "active_span_seconds": round(active_span_s, 3),
        "team": TEAM,
        "age_ms_normalized_to": REPLAY_AGE_MS,
        "note": note,
    }
    return entries, info


# ---------------------------------------------------------------------------
# Deterministic synthetic model policy
# ---------------------------------------------------------------------------

def _choose_pass_target(state: Dict[str, Any]) -> Optional[int]:
    active = state["active_slot"]
    for slot in state.get("open_targets") or ():
        if int(slot) != active:
            return int(slot)
    for slot in state.get("pass_slots") or ():
        if int(slot) != active:
            return int(slot)
    return None


def _single_step_decision(
    state: Optional[Dict[str, Any]], ttl_ms: int, source: str
) -> Dict[str, Any]:
    if state is None:
        return {
            "intent": "chase", "target_slot": None, "corner": None, "skill": None,
            "if_closed": "contain", "ttl_ms": int(ttl_ms), "source": source,
        }
    legal = [name for name in MT.legal_intents_fast(state) if name != "hold"]
    if not legal:
        legal = ["chase"]
    legal_set = set(legal)
    target: Optional[int] = None
    corner: Optional[str] = None

    def pick(*preferences: str) -> str:
        for name in preferences:
            if name in legal_set:
                return name
        return legal[0]

    if state["keeper_pose"]:
        target = _choose_pass_target(state)
        intent = pick("short_pass" if target is not None else "lob_pass",
                      "lob_pass", "short_pass", "clear", "rush_keeper")
    elif state["defending_close"]:
        intent = pick("standing_tackle", "contain", "jockey", "chase")
    elif state["carrying"]:
        target = _choose_pass_target(state)
        if state["shot_ready"] and state["goal_dist"] <= MT.SHOT_RANGE:
            intent = pick("shoot", "flair_shot", "short_pass", "carry", "shield")
            if intent in ("shoot", "flair_shot"):
                corner = "center"
        elif state["nearest_def_dist"] <= MT.DEFENDER_PRESSURE and target is not None:
            intent = pick("short_pass", "through_pass", "shield", "carry")
        elif target is not None:
            intent = pick("short_pass", "through_pass", "carry", "sprint")
        elif state["nearest_def_dist"] <= MT.DEFENDER_PRESSURE:
            intent = pick("shield", "street_control", "carry", "sprint")
        else:
            intent = pick("carry", "sprint", "shield")
    elif state["ball_dist"] <= MT.TACKLE_RANGE or state["nearest_def_dist"] <= MT.DEFENDER_PRESSURE:
        intent = pick("standing_tackle", "contain", "chase", "jockey")
    else:
        intent = pick("chase", "contain", "jockey", "switch_defender")

    if intent not in ("short_pass", "through_pass", "lob_pass", "flair_pass", "give_and_go", "clear"):
        target = None
    if intent not in ("shoot", "flair_shot"):
        corner = None
    fallback_preferences = (
        "shield", "carry", "contain", "chase", "clear", "short_pass",
        "lob_pass", "jockey", "sprint", "standing_tackle",
    )
    if_closed = next(
        (name for name in fallback_preferences if name in legal_set and name != intent),
        next((name for name in legal if name != intent), legal[0]),
    )
    return {
        "intent": intent,
        "target_slot": target,
        "corner": corner,
        "skill": None,
        "if_closed": if_closed,
        "ttl_ms": int(ttl_ms),
        "source": source,
    }


def _microplan_decision(
    state: Optional[Dict[str, Any]], ttl_ms: int, source: str
) -> Dict[str, Any]:
    base = _single_step_decision(state, ttl_ms, source)
    if state is None:
        return base
    legal = [name for name in MT.legal_intents_fast(state) if name != "hold"]
    legal_set = set(legal)
    intent = base["intent"]
    target = base["target_slot"]
    corner = base["corner"]
    release_intents = {
        "short_pass", "through_pass", "lob_pass", "flair_pass",
        "give_and_go", "shoot", "flair_shot", "clear",
    }
    first = {
        "intent": intent,
        "target_slot": target,
        "corner": corner,
        "until": "ball_released" if intent in release_intents else "done",
        "max_ticks": 4 if intent in release_intents else 6,
    }
    steps: List[Dict[str, Any]] = [first]

    def legal_or(preferences: Sequence[str], fallback: str) -> str:
        for name in preferences:
            if name in legal_set:
                return name
        return fallback if fallback in legal_set else legal[0]

    pass_target = _choose_pass_target(state)
    long_ticks = 30
    if state["keeper_pose"]:
        steps.append({
            "intent": "short_pass" if pass_target is not None else "clear",
            "target_slot": pass_target,
            "if": "lane_open",
            "else": {"intent": "clear"},
            "until": "ball_released",
            "max_ticks": 6,
        })
    elif state["carrying"]:
        steps.append({
            "intent": "carry",
            "if": "lane_open",
            "else": {"intent": legal_or(("shield", "carry", "sprint"), "shield")},
            "until": "done",
            "max_ticks": long_ticks,
        })
        steps.append({
            "intent": "shield",
            "if": "under_pressure",
            "else": {"intent": legal_or(("carry", "sprint", "street_control"), "carry")},
            "until": "done",
            "max_ticks": long_ticks,
        })
    else:
        defend_intent = legal_or(("standing_tackle", "contain", "jockey"), "chase")
        chase_intent = legal_or(("chase", "contain"), legal[0])
        steps.append({
            "intent": defend_intent,
            "if": "defending",
            "else": {"intent": chase_intent},
            "until": "done",
            "max_ticks": long_ticks,
        })
        steps.append({"intent": chase_intent, "until": "done", "max_ticks": long_ticks})
    return {
        "intent": intent,
        "target_slot": target,
        "corner": corner,
        "skill": None,
        "if_closed": base["if_closed"],
        "ttl_ms": int(ttl_ms),
        "source": source,
        "steps": steps,
        "cancel_on": ["turnover", "stoppage", "score_changed"],
    }


def _estimate_input_tokens(
    request: Any, agent: Any, kind: str, warmup_len: Dict[str, Optional[int]]
) -> int:
    memory = getattr(request, "memory", "") or ""
    try:
        if kind == "decision2":
            try:
                text, context, error = MT.build_decision2_input(
                    request.sample, request.team, request.home_attack,
                    history=request.history, memory=memory,
                )
            except TypeError:
                text, context, error = MT.build_decision2_input(
                    request.sample, request.team, request.home_attack,
                    history=request.history,
                )
            if error is not None or context is None or text is None:
                raise ValueError(error or "invalid_context")
            questions = MT.build_decision2_questions(context)
            return int(dm.estimate_usage(text, questions)["total_input_tokens"])
        try:
            prompt, _context, error = MT.build_llm_user_prompt(
                request.sample, request.team, request.home_attack,
                history=request.history, memory=memory,
            )
        except TypeError:
            prompt, _context, error = MT.build_llm_user_prompt(
                request.sample, request.team, request.home_attack,
                history=request.history,
            )
        if error is not None or prompt is None:
            raise ValueError(error or "invalid_context")
        if warmup_len["value"] is None:
            warmup = getattr(agent, "_warmup_prompt", "") or ""
            if not warmup:
                try:
                    warmup = MT.build_warmup_prompt(
                        agent.task, side=agent.side, home_attack=request.home_attack
                    )
                except Exception:
                    warmup = ""
            warmup_len["value"] = len(warmup)
        return max(1, int(math.ceil((warmup_len["value"] + len(prompt)) / 4.0)))
    except Exception:
        return 900 if kind == "decision2" else 2000


def _estimate_output_tokens(decision: Dict[str, Any], kind: str) -> int:
    if kind == "decision2":
        target = decision.get("target_slot")
        payload = {
            "has_control": {"choice": "yes", "confidence": 0.8},
            "primary_intent": {"choice": decision["intent"], "confidence": 0.8},
            "pass_target": {
                "choice": "slot_" + str(target) if target is not None else "best",
                "confidence": 0.7,
            },
            "if_closed": {"choice": decision["if_closed"], "confidence": 0.7},
            "risk_score": {"score": 1.0},
        }
        text = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    else:
        text = json.dumps(decision, separators=(",", ":"), sort_keys=True)
    return max(1, int(math.ceil(len(text) / 4.0)))


# ---------------------------------------------------------------------------
# Virtual-clock Tier-2 worker
# ---------------------------------------------------------------------------

class VirtualTier2Worker:
    """1 in-flight + size-1 pending coalescing with deterministic simulated RTT.

    Model work is prepared in ``post_step`` outside ``TwoTierAgent.step`` so the
    measured Tier-1 latency is not charged for offline prompt generation.
    """

    def __init__(self, rtt_ms: float, executor: Any, clock: Dict[str, float]) -> None:
        self.rtt_ms = float(rtt_ms)
        self.rtt_s = float(rtt_ms) / 1000.0
        self._executor = executor
        self._clock = clock
        self._in_flight: Any = None
        self._in_flight_done = 0.0
        self._pending: Any = None
        self._pending_at = 0.0
        self._completed: Optional[Dict[str, Any]] = None
        self._results: Dict[int, Dict[str, Any]] = {}
        self._tokens: Dict[int, Tuple[int, int]] = {}
        self._to_prepare: List[Any] = []
        self._executed_ids: List[int] = []
        self._retired: List[Tuple[int, str]] = []
        self.submitted = 0
        self.executed = 0
        self.coalesced = 0
        self.pending_created = 0
        self.completion_dropped = 0

    def submit(self, request: Any) -> Tuple[bool, str]:
        now = self._clock["now"]
        self.submitted += 1
        self._to_prepare.append(request)
        if self._in_flight is None and self._pending is None:
            self._start(request, now)
            return True, "accepted"
        if self._pending is not None:
            self.coalesced += 1
            self._retired.append((int(self._pending.request_id), "coalesced"))
        else:
            self.pending_created += 1
        self._pending = request
        self._pending_at = now
        return True, "pending"

    def _start(self, request: Any, start_time: float) -> None:
        self._in_flight = request
        self._in_flight_done = start_time + self.rtt_s
        self.executed += 1
        self._executed_ids.append(int(request.request_id))

    def _promote_pending(self, completed_at: float) -> None:
        if self._in_flight is None and self._pending is not None:
            request = self._pending
            self._pending = None
            self._start(request, max(completed_at, self._pending_at))

    def post_step(self) -> None:
        if not self._to_prepare:
            return
        for request in self._to_prepare:
            try:
                result = self._executor(request, self.rtt_ms)
            except Exception as exc:
                result = {
                    "ok": False,
                    "request_id": request.request_id,
                    "timed_out": False,
                    "error_code": "exception",
                    "error": type(exc).__name__ + ": " + str(exc),
                    "rtt_ms": self.rtt_ms,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                }
            self._results[int(request.request_id)] = result
            self._tokens[int(request.request_id)] = (
                int(result.get("input_tokens", 0) or 0),
                int(result.get("output_tokens", 0) or 0),
            )
        self._to_prepare.clear()

    def poll(self) -> Optional[Dict[str, Any]]:
        now = self._clock["now"]
        while self._in_flight is not None and now + 1e-9 >= self._in_flight_done:
            request = self._in_flight
            request_id = int(request.request_id)
            result = self._results.pop(request_id, None)
            if result is None:
                result = {
                    "ok": False,
                    "request_id": request_id,
                    "timed_out": False,
                    "error_code": "exception",
                    "error": "missing_result",
                    "rtt_ms": self.rtt_ms,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                }
            completed_at = self._in_flight_done
            self._in_flight = None
            if self._completed is not None:
                self.completion_dropped += 1
                old_id = self._completed.get("request_id")
                if old_id is not None:
                    self._retired.append((int(old_id), "completion_dropped"))
            self._completed = result
            self._promote_pending(completed_at)
        if self._completed is not None:
            result = self._completed
            self._completed = None
            return result
        return None

    def drain_retired(self) -> List[Tuple[int, str]]:
        retired = list(self._retired)
        self._retired.clear()
        return retired

    def token_totals(self) -> Tuple[int, int]:
        input_total = 0
        output_total = 0
        for request_id in self._executed_ids:
            values = self._tokens.get(request_id)
            if values:
                input_total += values[0]
                output_total += values[1]
        return input_total, output_total

    def close(self, wait: bool = True) -> None:
        return None


# ---------------------------------------------------------------------------
# Replay execution
# ---------------------------------------------------------------------------

def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(math.ceil(fraction * len(ordered))) - 1))
    return float(ordered[index])


def _pricing(kind: str) -> Tuple[float, float]:
    return MT.DEFAULT_PRICING_USD_PER_MILLION.get(kind, (0.0, 0.0))


def _make_executor(config: Dict[str, Any], agent: Any) -> Any:
    kind = str(config["kind"])
    strategy = str(config["strategy"])
    ttl_ms = int(config["ttl_ms"])
    warmup_len: Dict[str, Optional[int]] = {"value": None}
    in_rate, out_rate = _pricing(kind)

    def executor(request: Any, rtt_ms: float) -> Dict[str, Any]:
        state, _reason = MT.quick_state(
            request.sample, request.team, request.home_attack
        )
        if strategy == "microplan":
            decision = _microplan_decision(state, ttl_ms, source=kind)
        else:
            decision = _single_step_decision(state, ttl_ms, source=kind)
        input_tokens = _estimate_input_tokens(request, agent, kind, warmup_len)
        output_tokens = _estimate_output_tokens(decision, kind)
        cost = (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0
        return {
            "ok": True,
            "request_id": request.request_id,
            "timed_out": False,
            "decision": decision,
            "rtt_ms": float(rtt_ms),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost,
        }

    return executor


def _run_arm(
    entries: Sequence[Tuple[Dict[str, Any], float, str, bool]],
    config: Dict[str, Any],
    rtt_ms: float,
    span_seconds: float,
) -> Dict[str, Any]:
    spec = MT.AgentSpec(
        kind=str(config["kind"]),
        model=str(config["model"]),
        api_base=config.get("api_base"),
        temperature=0.0,
        ttl_ms=int(config["ttl_ms"]),
        trigger_mode="event",
        artificial_latency_ms=0.0,
        min_call_interval_s=float(config["min_call_interval_s"]),
        fallback_mode=str(config["fallback_mode"]),
    )
    other = MT.AgentSpec(kind="predictive")
    home_spec = spec if TEAM == 0 else other
    away_spec = spec if TEAM == 1 else other
    task = MT.MatchTaskSpec(
        task_id="microplan-bench", mode="ai-vs-ai", home_agent=home_spec, away_agent=away_spec
    )
    initial_attack = entries[0][2] if entries else "right"
    agent = MT.TwoTierAgent(
        TEAM, spec, task,
        side="home" if TEAM == 0 else "away",
        home_attack=initial_attack,
    )
    agent.close()
    clock = {"now": 0.0}
    worker = VirtualTier2Worker(rtt_ms, _make_executor(config, agent), clock)
    agent._worker = worker
    active_ticks = 0
    model_ticks = 0
    active_latencies_us: List[float] = []
    try:
        for sample, now_s, home_attack, is_active in entries:
            clock["now"] = now_s
            result = agent.step(sample, home_attack=home_attack, now_mono=now_s)
            worker.post_step()
            if is_active:
                active_ticks += 1
                active_latencies_us.append(float(result.get("step_ms", 0.0)) * 1000.0)
                if result.get("intent_active"):
                    model_ticks += 1
        summary = agent.summary()
        input_total, output_total = worker.token_totals()
    finally:
        agent.close()
    tier2 = summary["tier2"]
    calls = int(tier2["calls"])
    model_pct = round(100.0 * model_ticks / active_ticks, 2) if active_ticks else 0.0
    calls_per_match = round(calls * MATCH_SECONDS / span_seconds, 2) if span_seconds > 0 else float(calls)
    branches = int(tier2["plan_branches_taken"]) + int(tier2["if_closed_used"])
    return {
        "arm": str(config["name"]),
        "strategy": str(config["strategy"]),
        "agent_kind": spec.kind,
        "model": spec.model,
        "api_base": spec.api_base,
        "fallback_mode": spec.fallback_mode,
        "ttl_ms": spec.ttl_ms,
        "min_call_interval_s": spec.min_call_interval_s,
        "trigger_mode": spec.trigger_mode,
        "rtt_ms": int(rtt_ms),
        "model_controlled_pct": model_pct,
        "model_controlled_ticks": model_ticks,
        "active_ticks": active_ticks,
        "calls_per_match": calls_per_match,
        "calls": calls,
        "submitted": int(tier2["submitted"]),
        "responses": int(tier2["responses"]),
        "accepted": int(tier2["accepted"]),
        "rejected": int(tier2["rejected"]),
        "accept_rate": float(tier2["accept_rate"]),
        "stale_drop_rate": float(tier2["stale_drop_rate"]),
        "plans_accepted": int(tier2["plans_accepted"]),
        "plan_steps_executed": int(tier2["plan_steps_executed"]),
        "plan_branches_taken": int(tier2["plan_branches_taken"]),
        "if_closed_used": int(tier2["if_closed_used"]),
        "conditional_branches_rescued": branches,
        "tier1_p50_us": round(_percentile(active_latencies_us, 0.50), 2),
        "tier1_p95_us": round(_percentile(active_latencies_us, 0.95), 2),
        "est_input_tokens_per_call": round(input_total / calls, 1) if calls else 0.0,
        "est_output_tokens_per_call": round(output_total / calls, 1) if calls else 0.0,
        "pending_coalesced": int(tier2["pending_coalesced"]),
        "pending_created": int(tier2["pending_created"]),
        "completion_dropped": int(tier2["completion_dropped"]),
        "active_invalidated": int(tier2["active_invalidated"]),
        "invalidation_reasons": dict(tier2["invalidation_reasons"]),
        "drop_reasons": dict(tier2["drop_reasons"]),
        "breaker_state": tier2["breaker"]["state"],
        "breaker_shed": int(tier2["breaker"]["shed"]),
        "estimated_cost_usd": round(float(tier2["estimated_cost_usd"]), 6),
    }


def run_benchmark(
    entries: Sequence[Tuple[Dict[str, Any], float, str, bool]],
    trace_info: Dict[str, Any],
) -> Dict[str, Any]:
    results: List[Dict[str, Any]] = []
    started = time.perf_counter()
    span_seconds = float(
        trace_info.get("active_span_seconds") or trace_info.get("span_seconds", 0.0)
    )
    for config in ARMS:
        for rtt_ms in config["rtts_ms"]:
            results.append(_run_arm(entries, config, float(rtt_ms), span_seconds))
    elapsed = time.perf_counter() - started
    return {
        "schema": "restreet-microplan-bench-v1",
        "trace": trace_info,
        "config": {
            "match_seconds": MATCH_SECONDS,
            "arms": [
                {
                    "name": arm["name"],
                    "strategy": arm["strategy"],
                    "agent_kind": arm["kind"],
                    "model": arm["model"],
                    "ttl_ms": arm["ttl_ms"],
                    "min_call_interval_s": arm["min_call_interval_s"],
                    "fallback_mode": arm["fallback_mode"],
                    "rtts_ms": list(arm["rtts_ms"]),
                }
                for arm in ARMS
            ],
        },
        "elapsed_seconds": round(elapsed, 3),
        "results": results,
    }


def _format_markdown(payload: Dict[str, Any]) -> str:
    trace = payload["trace"]
    results = payload["results"]
    lines: List[str] = []
    lines.append("## Micro-plan replay benchmark")
    lines.append("")
    source_path = trace.get("path") or "<synthetic fallback>"
    lines.append(
        "- Trace: `" + str(source_path) + "` (source=" + str(trace["source"])
        + ", smoke=" + str(trace["smoke"]).lower()
        + ", samples=" + str(trace["samples"])
        + ", active_phase12=" + str(trace["active_phase12_ticks"])
        + ", span=" + str(trace["span_seconds"])
        + "s, active_span=" + str(trace.get("active_span_seconds", trace["span_seconds"]))
        + "s)"
    )
    lines.append("- " + str(trace.get("note", "")))
    lines.append("")
    header = (
        "| arm | rtt_ms | model_controlled_pct | calls_per_match | accept_rate | "
        "stale_drop_rate | plan_steps_executed | conditional_branches_rescued | "
        "tier1_p50_us | tier1_p95_us | est_input_tokens_per_call | "
        "est_output_tokens_per_call |"
    )
    separator = (
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
    )
    lines.append(header)
    lines.append(separator)
    for row in results:
        lines.append(
            "| " + str(row["arm"])
            + " | " + str(row["rtt_ms"])
            + " | " + f"{row['model_controlled_pct']:.2f}%"
            + " | " + f"{row['calls_per_match']:.1f}"
            + " | " + f"{row['accept_rate']:.3f}"
            + " | " + f"{row['stale_drop_rate']:.3f}"
            + " | " + str(row["plan_steps_executed"])
            + " | " + str(row["conditional_branches_rescued"])
            + " | " + f"{row['tier1_p50_us']:.1f}"
            + " | " + f"{row['tier1_p95_us']:.1f}"
            + " | " + f"{row['est_input_tokens_per_call']:.0f}"
            + " | " + f"{row['est_output_tokens_per_call']:.0f}"
            + " |"
        )
    lines.append("")
    lines.append(
        "Definitions: `model_controlled_pct` = accepted model intent/plan ticks / active "
        "phase-12 ticks; `calls_per_match` scaled to a 180s match; "
        "`conditional_branches_rescued` = `if_closed_used` + `plan_branches_taken`; "
        "`tier1_p50_us`/`tier1_p95_us` measured on active phase-12 ticks; "
        "`accept_rate` and `stale_drop_rate` are fractions of Tier-2 responses; token "
        "estimates use actual prompt/decision lengths divided by 4."
    )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--trace", default=str(DEFAULT_TRACE),
        help="Path to pitch-positions.jsonl (synthetic fallback if absent)",
    )
    parser.add_argument(
        "--smoke", action="store_true",
        help="Replay a 1,500-sample active-phase-12 subset instead of the full trace",
    )
    parser.add_argument(
        "--json-out", default=None,
        help="Optional path to write the full JSON report",
    )
    args = parser.parse_args(argv)
    path = Path(args.trace)
    rows = _read_trace(path)
    source = "file"
    if not rows:
        rows = _synthetic_rows(TRACE_SAMPLES)
        source = "synthetic"
    entries, trace_info = _prepare_trace(
        rows, smoke=bool(args.smoke), source=source, path=path if source == "file" else None
    )
    payload = run_benchmark(entries, trace_info)
    print(_format_markdown(payload))
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
