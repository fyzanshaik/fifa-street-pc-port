"""Harbor-style match task specification, warm-up policies and two-tier agent engine.

Pure Python 3.9+ standard library only. Describes a reproducible FIFA Street
benchmark episode and runs pluggable policies behind a non-blocking two-tier
controller:

  Tier 1 (20 Hz local reflex): deterministic predictive/rule/showcase fallback
    that always emits a stream-valid action without waiting on network I/O.
  Tier 2 (async worker thread): one in-flight request plus a size-1 pending
    request slot, coalescing stale work. Supports Google Decisions API calls
    (`decision2`), OpenAI-compatible Chat Completions calls (`llm`), an
    RTT EWMA+p95 circuit breaker and optional artificial latency injection.

The module never launches the game. Context formatting reuses
``restreet_env.decision_model`` and ``restreet_env.predictive_control``.
Football actions and match provisioning are loaded lazily.
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field, replace
import http.client
import importlib
import importlib.util
import inspect
import json
import math
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import decision_model as dm  # noqa: E402
from restreet_env import predictive_control as pc  # noqa: E402
from restreet_env import session as S  # noqa: E402

RULES_VERSION = "restreet-match-task-v1"
SCHEMA_VERSION = 1

TRACE_REASONS = frozenset({
    "actor_changed", "expired", "turnover", "illegal_intent", "no_control",
    "unknown_request", "score_changed", "timeout", "timed_out", "stale_telemetry",
    "invalid_response", "invalid_intent", "invalid_condition", "invalid_if_closed",
    "invalid_context", "missing_api_key", "request_failed", "worker_exception",
    "http_400", "http_401", "http_403", "http_404", "http_429", "http_500", "http_503",
})

ONLY_PHASE = 12
TEAM_SIZE = 5
STREAM_TTL_MS = 350
MAX_AGE_MS = 300.0
NEAR_BALL = 6.0
SHOT_RANGE = 30.0
SHOT_LEGAL_RANGE = 34.0
PASS_RANGE = 32.0
PASS_AHEAD_MIN = 1.0
PASS_SUPPORT_MIN = -10.0
DEFENDER_PRESSURE = 4.0
MODERATE_PRESSURE = 9.0
OPEN_RADIUS = 3.0
TACKLE_RANGE = 3.0
GOAL_X = 60.0
GOAL_Z = 0.0
KEEPER_OWN_GOAL_DEPTH = 20.0
KEEPER_BALL_MIN_HEIGHT = 1.5
KEEPER_BALL_MAX_HEIGHT = 6.0
KEEPER_CLOSE_XZ = 3.0
KEEPER_PASS_RANGE = 80.0
SPRINT_RT = 0.85
MIN_INTENT_TTL_MS = 100
MAX_INTENT_TTL_MS = 3000
CONTROL_GATE = 0.35

VALID_MODES = ("ai-vs-ai", "ai-vs-cpu", "human-vs-ai")
VALID_MATCH_TYPES = ("five-a-side", "custom-2min")
VALID_AGENT_KINDS = (
    "predictive", "rule", "decision2", "llm", "control_showcase", "cpu", "human",
)
POLICY_KINDS = ("predictive", "rule", "decision2", "llm", "control_showcase")
VALID_TRIGGER_MODES = ("periodic", "event", "hybrid")
VALID_FALLBACK_MODES = ("predictive", "minimal")
VALID_PLAN_UNTIL = ("done", "ball_released", "received", "ticks")
VALID_PLAN_CONDITIONS = (
    "shot_open", "lane_open", "under_pressure", "carrying", "defending", "always",
)
PLAN_CONDITION_ALIASES = {
    "shot_ready": "shot_open",
    "open_shot": "shot_open",
    "in_shot_range": "shot_open",
    "shooting_zone": "shot_open",
    "can_shoot": "shot_open",
    "pass_open": "lane_open",
    "teammate_open": "lane_open",
    "open_lane": "lane_open",
    "open_target": "lane_open",
    "pressured": "under_pressure",
    "defender_close": "under_pressure",
    "pressure": "under_pressure",
    "pressured_carry": "under_pressure",
    "has_ball": "carrying",
    "on_ball": "carrying",
    "in_possession": "carrying",
    "open_attack": "carrying",
    "off_ball": "defending",
    "no_ball": "defending",
    "opponent_ball": "defending",
    "chasing": "defending",
    "defending_tackle": "defending",
    "true": "always",
}
# Charge ticks (at 20 Hz = 50 ms/tick) before an explicit button-release tick.
# FIFA Street fires shots/passes on button release; holding B/A indefinitely
# causes the player to dribble into the keeper instead of kicking the ball.
CHARGE_RELEASE_TICKS = {
    "shoot": 3,
    "flair_shot": 3,
    "short_pass": 2,
    "flair_pass": 2,
    "give_and_go": 2,
    "clear": 2,
    "through_pass": 3,
    "lob_pass": 3,
    "standing_tackle": 2,
    "flick_up": 2,
    "switch_defender": 2,
}
CHARGE_RELEASE_COOLDOWN_TICKS = 2
SKILL_BALL_ROLL_ARC = (
    (0.0, 1.0),
    (0.0, 1.0),
    (0.0, 1.0),
    (0.0, 0.0),
)
SKILL_ROULETTE_ARC = (
    (-1.0, 0.0),
    (-0.7071, 0.7071),
    (0.0, 1.0),
    (0.7071, 0.7071),
    (1.0, 0.0),
)
VALID_PLAN_CANCEL = ("turnover", "stoppage", "score_changed")
MAX_PLAN_STEPS = 4
DEFAULT_PLAN_MAX_TICKS = 6
MAX_PLAN_STEP_TICKS = 40
DEFAULT_PLAN_CANCEL = VALID_PLAN_CANCEL
LLM_MAX_TOKENS = 220
MEMORY_MAX_EVENTS = 5
MEMORY_MAX_CHARS = 320
PLAN_RELEASE_INTENTS = frozenset({
    "short_pass", "through_pass", "lob_pass", "flair_pass", "give_and_go",
    "clear", "shoot", "flair_shot",
})

DEFAULT_DECISION2_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
DEFAULT_LLM_BASE = "https://api.deepseek.com/v1"
DEFAULT_DECISION2_MODEL = "gemini-decision-2"
DEFAULT_LLM_MODEL = "deepseek-chat"
DEFAULT_PRICING_USD_PER_MILLION = {
    "decision2": (0.10, 0.00),
    "llm": (0.27, 1.10),
}

SAFE_BUTTON_TOKENS = (
    "A", "B", "X", "Y", "LB", "RB",
    "DPadUp", "DPadDown", "DPadLeft", "DPadRight",
)
SAFE_BUTTON_KEYS = {token.lower(): token for token in SAFE_BUTTON_TOKENS}
BUTTON_ALIASES = {"a": "A", "b": "B", "x": "X", "y": "Y", "lb": "LB", "rb": "RB",
                  "dpadup": "DPadUp", "dpaddown": "DPadDown",
                  "dpadleft": "DPadLeft", "dpadright": "DPadRight"}

REQUIRED_PRIMITIVES = (
    "short_pass", "through_pass", "lob_pass", "shoot", "street_control",
    "sprint", "skill_ball_roll", "skill_roulette", "flick_up", "jockey",
    "standing_tackle", "switch_defender", "rush_keeper", "tactics",
)

ROLE_DESCRIPTIONS = {
    "GK": (
        "Goalkeeper. Anchors near own goal, catches or parries shots and "
        "distributes with A (short) or X (lob) or holds to draw pressure; "
        "Y held rushes the goalkeeper."
    ),
    "FIXO": (
        "Deep pivot/playmaker in front of the keeper. Recycles possession, "
        "shields under pressure and launches passes to rotating wingers."
    ),
    "LW": (
        "Left wing. Works the left wall (+Z), beats defenders with right-stick "
        "skill moves and cuts inside or delivers flair passes."
    ),
    "RW": (
        "Right wing. Works the right wall (-Z), stretches the defence and "
        "runs onto through/lob passes."
    ),
    "PIVOT": (
        "Central striker/target player. Occupies the highest central lane, "
        "holds and shields the ball, shoots or flair-shoots and gives-and-goes."
    ),
}


# ---------------------------------------------------------------------------
# Validation helpers and task specification
# ---------------------------------------------------------------------------

def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _round_axis(value: float) -> float:
    number = round(_clamp(float(value), -1.0, 1.0), 4)
    return 0.0 if number == 0.0 else number


def _validate_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(name + " must be a boolean")
    return value


@dataclass
class AgentSpec:
    kind: str = "predictive"
    model: Optional[str] = None
    api_key_file: Optional[str] = None
    api_base: Optional[str] = None
    temperature: float = 0.0
    ttl_ms: int = 450
    trigger_mode: str = "periodic"
    artificial_latency_ms: float = 0.0
    min_call_interval_s: float = 0.0
    input_usd_per_million: Optional[float] = None
    output_usd_per_million: Optional[float] = None
    fallback_mode: str = "predictive"

    def validate(self) -> "AgentSpec":
        if not isinstance(self.kind, str) or self.kind not in VALID_AGENT_KINDS:
            raise ValueError("invalid agent kind: " + str(self.kind))
        if self.model is not None:
            if not isinstance(self.model, str) or not self.model.strip():
                raise ValueError("model must be a non-empty string or null")
        if self.api_key_file is not None:
            if not isinstance(self.api_key_file, str) or not self.api_key_file.strip():
                raise ValueError("api_key_file must be a non-empty string or null")
        if self.api_base is not None:
            if not isinstance(self.api_base, str) or not self.api_base.strip():
                raise ValueError("api_base must be a non-empty string or null")
        if not _is_num(self.temperature) or not 0.0 <= float(self.temperature) <= 2.0:
            raise ValueError("temperature must be within 0..2")
        if not _is_int(self.ttl_ms) or not MIN_INTENT_TTL_MS <= self.ttl_ms <= MAX_INTENT_TTL_MS:
            raise ValueError("ttl_ms must be an integer within 100..3000")
        if self.trigger_mode not in VALID_TRIGGER_MODES:
            raise ValueError("trigger_mode must be one of " + ", ".join(VALID_TRIGGER_MODES))
        if self.fallback_mode not in VALID_FALLBACK_MODES:
            raise ValueError("fallback_mode must be one of " + ", ".join(VALID_FALLBACK_MODES))
        if not _is_num(self.artificial_latency_ms) or self.artificial_latency_ms < 0.0:
            raise ValueError("artificial_latency_ms must be non-negative and finite")
        if not _is_num(self.min_call_interval_s) or self.min_call_interval_s < 0.0:
            raise ValueError("min_call_interval_s must be non-negative and finite")
        for name in ("input_usd_per_million", "output_usd_per_million"):
            value = getattr(self, name)
            if value is not None and (not _is_num(value) or value < 0.0):
                raise ValueError(name + " must be non-negative and finite or null")
        return self

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "model": self.model,
            "api_key_file": self.api_key_file,
            "api_base": self.api_base,
            "temperature": float(self.temperature),
            "ttl_ms": int(self.ttl_ms),
            "trigger_mode": self.trigger_mode,
            "artificial_latency_ms": float(self.artificial_latency_ms),
            "min_call_interval_s": float(self.min_call_interval_s),
            "input_usd_per_million": (
                None if self.input_usd_per_million is None else float(self.input_usd_per_million)
            ),
            "output_usd_per_million": (
                None if self.output_usd_per_million is None else float(self.output_usd_per_million)
            ),
            "fallback_mode": self.fallback_mode,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "AgentSpec":
        if not isinstance(data, dict):
            raise ValueError("agent spec must be an object")
        known = {
            "kind", "model", "api_key_file", "api_base", "temperature",
            "ttl_ms", "trigger_mode", "artificial_latency_ms",
            "min_call_interval_s",
            "input_usd_per_million", "output_usd_per_million", "fallback_mode",
        }
        unknown = set(data) - known
        if unknown:
            raise ValueError("unexpected agent spec field(s): " + ", ".join(sorted(unknown)))
        spec = cls(
            kind=data.get("kind", "predictive"),
            model=data.get("model"),
            api_key_file=data.get("api_key_file"),
            api_base=data.get("api_base"),
            temperature=data.get("temperature", 0.0),
            ttl_ms=data.get("ttl_ms", 450),
            trigger_mode=data.get("trigger_mode", "periodic"),
            artificial_latency_ms=data.get("artificial_latency_ms", 0.0),
            min_call_interval_s=data.get("min_call_interval_s", 0.0),
            input_usd_per_million=data.get("input_usd_per_million"),
            output_usd_per_million=data.get("output_usd_per_million"),
            fallback_mode=data.get("fallback_mode", "predictive"),
        )
        return spec.validate()


@dataclass
class VerificationSpec:
    require_clean_exit: bool = True
    require_both_pads_active: bool = True
    min_active_seconds: float = 5.0
    min_commands: int = 20
    max_decision_gap_ms: float = 1000.0
    min_verified_primitives: int = 1

    def validate(self) -> "VerificationSpec":
        for name in ("require_clean_exit", "require_both_pads_active"):
            _validate_bool(getattr(self, name), name)
        if not _is_num(self.min_active_seconds) or self.min_active_seconds < 0.0:
            raise ValueError("min_active_seconds must be non-negative and finite")
        if not _is_int(self.min_commands) or self.min_commands < 0:
            raise ValueError("min_commands must be a non-negative integer")
        if not _is_num(self.max_decision_gap_ms) or self.max_decision_gap_ms <= 0.0:
            raise ValueError("max_decision_gap_ms must be positive and finite")
        if not _is_int(self.min_verified_primitives) or self.min_verified_primitives < 0:
            raise ValueError("min_verified_primitives must be a non-negative integer")
        return self

    def to_dict(self) -> Dict[str, Any]:
        return {
            "require_clean_exit": bool(self.require_clean_exit),
            "require_both_pads_active": bool(self.require_both_pads_active),
            "min_active_seconds": float(self.min_active_seconds),
            "min_commands": int(self.min_commands),
            "max_decision_gap_ms": float(self.max_decision_gap_ms),
            "min_verified_primitives": int(self.min_verified_primitives),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "VerificationSpec":
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("verification must be an object")
        known = {
            "require_clean_exit", "require_both_pads_active", "min_active_seconds",
            "min_commands", "max_decision_gap_ms", "min_verified_primitives",
        }
        unknown = set(data) - known
        if unknown:
            raise ValueError("unexpected verification field(s): " + ", ".join(sorted(unknown)))
        spec = cls(
            require_clean_exit=data.get("require_clean_exit", True),
            require_both_pads_active=data.get("require_both_pads_active", True),
            min_active_seconds=data.get("min_active_seconds", 5.0),
            min_commands=data.get("min_commands", 20),
            max_decision_gap_ms=data.get("max_decision_gap_ms", 1000.0),
            min_verified_primitives=data.get("min_verified_primitives", 1),
        )
        return spec.validate()


@dataclass
class MatchTaskSpec:
    task_id: str = "restreet-match"
    mode: str = "ai-vs-ai"
    match_type: str = "five-a-side"
    identical_teams: bool = True
    max_match_seconds: float = 240.0
    hz: float = 20.0
    home_agent: AgentSpec = field(default_factory=lambda: AgentSpec(kind="predictive"))
    away_agent: AgentSpec = field(default_factory=lambda: AgentSpec(kind="predictive"))
    verification: VerificationSpec = field(default_factory=VerificationSpec)
    full_match: bool = False

    def validate(self) -> "MatchTaskSpec":
        if not isinstance(self.task_id, str) or not self.task_id.strip() or len(self.task_id) > 128:
            raise ValueError("task_id must be a non-empty string up to 128 chars")
        if self.mode not in VALID_MODES:
            raise ValueError("mode must be one of " + ", ".join(VALID_MODES))
        if self.match_type not in VALID_MATCH_TYPES:
            raise ValueError("match_type must be one of " + ", ".join(VALID_MATCH_TYPES))
        _validate_bool(self.identical_teams, "identical_teams")
        _validate_bool(self.full_match, "full_match")
        if not _is_num(self.max_match_seconds) or not 5.0 <= float(self.max_match_seconds) <= 900.0:
            raise ValueError("max_match_seconds must be within 5..900")
        if not _is_num(self.hz) or not 5.0 <= float(self.hz) <= 60.0:
            raise ValueError("hz must be within 5..60")
        self.home_agent.validate()
        self.away_agent.validate()
        self.verification.validate()
        if self.home_agent.kind == "cpu":
            raise ValueError("home_agent cannot be cpu")
        if self.mode == "human-vs-ai":
            if self.home_agent.kind != "human":
                raise ValueError("human-vs-ai requires home_agent.kind == 'human'")
            if self.away_agent.kind not in POLICY_KINDS:
                raise ValueError("human-vs-ai requires a supported non-human away_agent")
        else:
            if self.home_agent.kind == "human" or self.away_agent.kind == "human":
                raise ValueError("human agent is only allowed in human-vs-ai mode")
            if self.mode == "ai-vs-cpu":
                if self.away_agent.kind != "cpu":
                    raise ValueError("ai-vs-cpu requires away_agent.kind == 'cpu'")
            else:
                if self.away_agent.kind == "cpu":
                    raise ValueError("ai-vs-ai requires a non-cpu away_agent")
        return self

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "mode": self.mode,
            "match_type": self.match_type,
            "identical_teams": bool(self.identical_teams),
            "max_match_seconds": float(self.max_match_seconds),
            "hz": float(self.hz),
            "home_agent": self.home_agent.to_dict(),
            "away_agent": self.away_agent.to_dict(),
            "verification": self.verification.to_dict(),
            "full_match": bool(self.full_match),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "MatchTaskSpec":
        if not isinstance(data, dict):
            raise ValueError("task spec must be an object")
        known = {
            "task_id", "mode", "match_type", "identical_teams",
            "max_match_seconds", "hz", "home_agent", "away_agent", "verification",
            "full_match",
        }
        unknown = set(data) - known
        if unknown:
            raise ValueError("unexpected task spec field(s): " + ", ".join(sorted(unknown)))
        mode = str(data.get("mode", "ai-vs-ai"))
        default_home = "human" if mode == "human-vs-ai" else "predictive"
        default_away = "cpu" if mode == "ai-vs-cpu" else "predictive"
        spec = cls(
            task_id=data.get("task_id", "restreet-match"),
            mode=mode,
            match_type=data.get("match_type", "five-a-side"),
            identical_teams=data.get("identical_teams", True),
            max_match_seconds=data.get("max_match_seconds", 240.0),
            hz=data.get("hz", 20.0),
            home_agent=AgentSpec.from_dict(data.get("home_agent", {"kind": default_home})),
            away_agent=AgentSpec.from_dict(
                data.get("away_agent", {"kind": default_away})
            ),
            verification=VerificationSpec.from_dict(data.get("verification")),
            full_match=data.get("full_match", False),
        )
        return spec.validate()

    @classmethod
    def from_json(cls, text: str) -> "MatchTaskSpec":
        return cls.from_dict(json.loads(text))

    def to_json(self, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent, allow_nan=False)


def load_task_spec(path: Any) -> MatchTaskSpec:
    path = Path(path)
    if path.is_dir():
        for name in ("task.toml", "instruction.md", "tests/test.sh"):
            if not (path / name).is_file():
                raise ValueError(f"incomplete task directory, missing {path / name}")
        spec = load_task_spec(path / "environment/match.json")
        if spec.task_id != path.name:
            raise ValueError(f"task_id must match directory name {path.name}")
        if sys.version_info >= (3, 11):
            import tomllib
            manifest = tomllib.loads((path / "task.toml").read_text(encoding="utf-8"))
            if (manifest.get("task", {}).get("name") != "fifa-street-eval/" + spec.task_id
                    or manifest.get("agent", {}).get("timeout_sec") != spec.max_match_seconds
                    or manifest.get("metadata", {}).get("mode") != spec.mode):
                raise ValueError(f"task.toml and match.json disagree in {path}")
        return spec
    return MatchTaskSpec.from_json(path.read_text(encoding="utf-8"))


def save_task_spec(spec: MatchTaskSpec, path: Any) -> None:
    spec.validate()
    Path(path).write_text(spec.to_json() + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Football action catalog (merges W1's module lazily when present)
# ---------------------------------------------------------------------------

def _builtin_action_catalog() -> List[Dict[str, Any]]:
    return [
        {
            "name": "movement", "family": "movement", "buttons": "",
            "description": "Left stick directional movement / dribbling toward space.",
        },
        {
            "name": "sprint", "family": "movement", "buttons": "", "rt": 1.0,
            "description": "Hold RT to sprint while moving with the left stick.",
        },
        {
            "name": "street_control", "family": "technical", "buttons": "", "lt": 1.0,
            "description": "Hold LT for Street Ball Control / close touch.",
        },
        {
            "name": "short_pass", "family": "pass", "buttons": "A", "rt": 0.85,
            "description": "A: grounded short pass to a teammate.",
        },
        {
            "name": "through_pass", "family": "pass", "buttons": "Y",
            "description": "Y: through pass into space ahead of a teammate.",
        },
        {
            "name": "lob_pass", "family": "pass", "buttons": "X",
            "description": "X while carrying: lofted/lob pass over defenders.",
        },
        {
            "name": "flair_pass", "family": "pass", "buttons": "LB,A",
            "description": "LB + A: flair pass with style.",
        },
        {
            "name": "give_and_go", "family": "pass", "buttons": "LB,A",
            "description": "LB + A: give-and-go / one-two combination.",
        },
        {
            "name": "shoot", "family": "shot", "buttons": "B", "rt": 0.85,
            "description": "B: shoot at goal from a viable range and angle.",
        },
        {
            "name": "flair_shot", "family": "shot", "buttons": "LB,B",
            "description": "LB + B: flair shot with extra style.",
        },
        {
            "name": "flick_up", "family": "skill", "buttons": "RB",
            "description": "RB: flick the ball up / begin juggling.",
        },
        {
            "name": "skill_ball_roll", "family": "skill", "buttons": "", "rx": 1.0,
            "description": "Right stick lateral roll skill move.",
        },
        {
            "name": "skill_roulette", "family": "skill", "buttons": "", "rx": 1.0, "ry": 1.0,
            "description": "Right stick quarter-turn roulette skill move.",
        },
        {
            "name": "jockey", "family": "defend", "buttons": "", "lt": 1.0,
            "description": "LT defensive jockey while staying goal-side.",
        },
        {
            "name": "contain", "family": "defend", "buttons": "", "rt": 0.6,
            "description": "Close down and contain the ball carrier without diving in.",
        },
        {
            "name": "standing_tackle", "family": "defend", "buttons": "X",
            "description": "X: standing/manual tackle to win the ball.",
        },
        {
            "name": "switch_defender", "family": "defend", "buttons": "LB",
            "description": "LB: switch the selected defender.",
        },
        {
            "name": "rush_keeper", "family": "keeper", "buttons": "Y",
            "description": "Hold Y to rush the goalkeeper out.",
        },
        {
            "name": "tactics", "family": "tactic", "buttons": "DPadUp",
            "description": "D-pad: call a team tactic (up/left/down/right).",
        },
        {
            "name": "carry", "family": "movement", "buttons": "", "rt": 0.85,
            "description": "Carry the ball toward goal using a safe lane.",
        },
        {
            "name": "shield", "family": "technical", "buttons": "", "lt": 0.85,
            "description": "Turn away from the nearest defender and protect the ball.",
        },
        {
            "name": "clear", "family": "pass", "buttons": "A",
            "description": "Safe clearance upfield away from danger.",
        },
        {
            "name": "hold", "family": "movement", "buttons": "",
            "description": "Keep neutral shape and wait for support.",
        },
        {
            "name": "chase", "family": "movement", "buttons": "", "rt": 0.85,
            "description": "Chase the loose ball or ball carrier at speed.",
        },
    ]


_ACTION_CATALOG_CACHE: Optional[List[Dict[str, Any]]] = None
_W1_SOURCE: Optional[str] = None


def _maybe_load_w1_actions() -> Optional[Dict[str, Any]]:
    """Lazily look for Worker W1's football_actions module without assuming a schema."""
    global _W1_SOURCE
    try:
        module = importlib.import_module("restreet_env.football_actions")
    except Exception:
        return None
    candidates = (
        "ACTION_CATALOG", "ACTIONS", "FOOTBALL_ACTIONS", "CATALOG",
        "PRIMITIVES", "ACTION_SPECS",
    )
    data = None
    for name in candidates:
        value = getattr(module, name, None)
        if value is not None:
            data = value
            break
    if data is None:
        for name in ("get_action_catalog", "action_catalog", "list_actions", "all_actions"):
            fn = getattr(module, name, None)
            if callable(fn):
                try:
                    data = fn()
                except Exception:
                    data = None
                if data is not None:
                    break
    if data is None:
        return None
    entries: Dict[str, Dict[str, Any]] = {}
    if isinstance(data, dict):
        iterable = []
        for key, value in data.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("name", str(key))
                iterable.append(item)
            elif isinstance(value, str):
                iterable.append({"name": str(key), "description": value})
    elif isinstance(data, (list, tuple)):
        iterable = []
        for value in data:
            if isinstance(value, dict) and isinstance(value.get("name"), str):
                iterable.append(dict(value))
            elif isinstance(value, str):
                iterable.append({"name": value})
            elif hasattr(value, "name") and isinstance(getattr(value, "name"), str):
                entry = {"name": getattr(value, "name")}
                for attr in ("description", "buttons", "family"):
                    if hasattr(value, attr):
                        entry[attr] = getattr(value, attr)
                iterable.append(entry)
    else:
        return None
    for item in iterable:
        name = str(item.get("name", "")).strip().lower()
        if not name:
            continue
        entries[name] = {
            "name": name,
            "family": str(item.get("family", "football")),
            "buttons": str(item.get("buttons", "")),
            "description": str(item.get("description", "Verified football action.")),
        }
    _W1_SOURCE = "restreet_env.football_actions"
    return entries


def get_action_catalog() -> List[Dict[str, Any]]:
    """Return the merged action catalog (builtin schema with W1 entries merged in)."""
    global _ACTION_CATALOG_CACHE
    if _ACTION_CATALOG_CACHE is not None:
        return [dict(item) for item in _ACTION_CATALOG_CACHE]
    builtin = _builtin_action_catalog()
    by_name = {item["name"]: dict(item) for item in builtin}
    w1 = _maybe_load_w1_actions()
    if isinstance(w1, dict):
        for name, item in w1.items():
            if name in by_name:
                merged = dict(by_name[name])
                # Preserve builtin control mappings, refresh descriptions only.
                if item.get("description"):
                    merged["description"] = item["description"]
                by_name[name] = merged
            else:
                by_name[name] = dict(item)
    catalog = list(by_name.values())
    catalog.sort(key=lambda item: (0 if item["name"] in REQUIRED_PRIMITIVES else 1, item["name"]))
    _ACTION_CATALOG_CACHE = catalog
    return [dict(item) for item in catalog]


def action_catalog_source() -> str:
    get_action_catalog()
    return "restreet_env.football_actions+builtin" if _W1_SOURCE else "builtin"


def reset_action_catalog_cache() -> None:
    global _ACTION_CATALOG_CACHE, _W1_SOURCE
    _ACTION_CATALOG_CACHE = None
    _W1_SOURCE = None


ACTION_NAMES = tuple(
    item["name"] for item in _builtin_action_catalog() if item["name"] not in ("hold",)
)
ACTION_NAME_SET = set(ACTION_NAMES)

INTENT_ALIASES = {
    "pass": "short_pass",
    "ground_pass": "short_pass",
    "keeper_pass": "short_pass",
    "through": "through_pass",
    "lob": "lob_pass",
    "lofted_pass": "lob_pass",
    "flairpass": "flair_pass",
    "give_and_go": "give_and_go",
    "give_n_go": "give_and_go",
    "one_two": "give_and_go",
    "shot": "shoot",
    "flair_shot": "flair_shot",
    "tackle": "standing_tackle",
    "standing_tackle": "standing_tackle",
    "jockey": "jockey",
    "contain": "contain",
    "switch": "switch_defender",
    "switch_defender": "switch_defender",
    "rush": "rush_keeper",
    "rush_keeper": "rush_keeper",
    "keeper_rush": "rush_keeper",
    "street": "street_control",
    "street_control": "street_control",
    "skill": "skill_ball_roll",
    "skill_roll": "skill_ball_roll",
    "skill_ball_roll": "skill_ball_roll",
    "ball_roll": "skill_ball_roll",
    "ball_roll_right": "skill_ball_roll",
    "ball_roll_left": "skill_ball_roll",
    "roulette": "skill_roulette",
    "skill_roulette": "skill_roulette",
    "flick": "flick_up",
    "flick_up": "flick_up",
    "tactic": "tactics",
    "tactics": "tactics",
    "tactic_shift": "tactics",
    "dribble": "carry",
    "carry": "carry",
    "sprint": "sprint",
    "run": "sprint",
    "shield": "shield",
    "protect": "shield",
    "clear": "clear",
    "clearance": "clear",
    "hold": "hold",
    "chase": "chase",
    "movement": "movement",
    "move": "movement",
}


def normalize_intent_name(name: Any) -> Optional[str]:
    if not isinstance(name, str):
        return None
    key = name.strip().lower().replace("-", "_").replace(" ", "_")
    if not key:
        return None
    mapped = INTENT_ALIASES.get(key, key)
    return mapped if mapped in ACTION_NAME_SET else None


# ---------------------------------------------------------------------------
# Warm-up system prompt (cached once per task side/settings)
# ---------------------------------------------------------------------------

_WARMUP_CACHE: Dict[Tuple[Any, ...], str] = {}
_WARMUP_CACHE_LOCK = threading.Lock()
_WARMUP_BUILDS = 0


def clear_warmup_cache() -> None:
    global _WARMUP_BUILDS
    with _WARMUP_CACHE_LOCK:
        _WARMUP_CACHE.clear()
        _WARMUP_BUILDS = 0


def warmup_build_count() -> int:
    with _WARMUP_CACHE_LOCK:
        return _WARMUP_BUILDS


def _warmup_cache_key(
    task: MatchTaskSpec, side: str, home_attack: str, extra_note: Optional[str]
) -> Tuple[Any, ...]:
    return (
        RULES_VERSION,
        action_catalog_source(),
        task.task_id,
        task.mode,
        task.match_type,
        bool(task.identical_teams),
        round(float(task.hz), 3),
        side,
        home_attack,
        extra_note or "",
    )


def _render_warmup_prompt(task: MatchTaskSpec, side: str, home_attack: str,
                          extra_note: Optional[str]) -> str:
    catalog = get_action_catalog()
    lines: List[str] = []
    lines.append(
        "RESTREET FOOTBALL MATCH WARM-UP SYSTEM PROMPT (" + RULES_VERSION + ")"
    )
    lines.append(
        "You are the Tier-2 tactical advisor for FIFA Street (2012, Xbox 360) "
        "on the Adidas Z5 street pitch, 5-a-side, " + task.match_type + " match."
    )
    lines.append(
        "Match mode: " + task.mode + " | side: " + side + " | home attacks: "
        + home_attack + " (left means team 0 attacks +X)."
    )
    lines.append(
        "Tier 1 executes your chosen high-level intent locally at up to "
        + str(round(float(task.hz), 1)) + " Hz with zero stall. You ALWAYS "
        "answer with one compact JSON object containing a 2-to-3 step "
        "conditional micro-plan. Never narrate or wrap JSON in markdown fences."
    )
    lines.append("")
    lines.append("PITCH GEOMETRY (feet)")
    lines.append(
        "Adidas Z5: world X and Z span the pitch; goals at X=+60 (right) and "
        "X=-60 (left), Z=0; side walls at |Z|=40; end walls near |X|=63; "
        "Y is height above pitch. Attack-normalized coordinates use +forward "
        "toward the opponent goal and lateral Z centered on 0."
    )
    lines.append(
        "Kickoff ball is near (0, 0); halftime swaps attacking directions; "
        "re-infer direction from the kickoff formation and current game state."
    )
    lines.append("")
    lines.append("VERIFIED FIFA STREET PLAYER ROLES")
    for role in ("GK", "FIXO", "LW", "RW", "PIVOT"):
        lines.append("- " + role + ": " + ROLE_DESCRIPTIONS[role])
    lines.append("")
    lines.append("VERIFIED FIFA STREET ACTIONS (controller mapping)")
    for item in catalog:
        mapping = []
        buttons = item.get("buttons", "")
        if buttons:
            mapping.append("buttons=" + buttons)
        for key in ("lt", "rt"):
            if item.get(key):
                mapping.append(key + "=" + str(item[key]))
        for key in ("rx", "ry"):
            if item.get(key):
                mapping.append(key + "=" + str(item[key]))
        if not mapping:
            mapping.append("left stick direction")
        lines.append("- " + item["name"] + " [" + item["family"] + "]: "
                     + "; ".join(mapping) + " - " + item["description"])
    lines.append("")
    lines.append("DECISION CONTRACT")
    lines.append(
        "MANDATORY OUTPUT SCHEMA: reply with exactly one compact JSON object and "
        "no prose or markdown fences. Always output a 2-to-3 step conditional "
        "micro-plan with ttl_ms (" + str(MIN_INTENT_TTL_MS) + ".."
        + str(MAX_INTENT_TTL_MS) + "), steps (2 to 3 step objects), and cancel_on:"
    )
    lines.append(
        '{"ttl_ms":2200,"steps":['
        '{"intent":"...","target_slot":3,"until":"ball_released","max_ticks":6},'
        '{"intent":"...","if":"shot_open","corner":"top",'
        '"else":{"intent":"short_pass","target_slot":4},'
        '"until":"done","max_ticks":8}],'
        '"cancel_on":["turnover","stoppage","score_changed"]}'
    )
    lines.append(
        "Micro-plan step fields: legal intent, optional target_slot, corner, skill, "
        "until (" + ", ".join(VALID_PLAN_UNTIL) + "), max_ticks (1.."
        + str(MAX_PLAN_STEP_TICKS) + "), optional if condition ("
        + ", ".join(VALID_PLAN_CONDITIONS) + "), and optional else single-step "
        "fallback. cancel_on entries come from " + ", ".join(VALID_PLAN_CANCEL) + "."
    )
    lines.append(
        "Offensive 2-step example: {\"ttl_ms\":2200,\"steps\":["
        "{\"intent\":\"give_and_go\",\"target_slot\":3,"
        "\"until\":\"ball_released\",\"max_ticks\":6},"
        "{\"intent\":\"shoot\",\"corner\":\"top\",\"if\":\"shot_open\","
        "\"else\":{\"intent\":\"short_pass\",\"target_slot\":4},"
        "\"until\":\"done\",\"max_ticks\":8}],"
        "\"cancel_on\":[\"turnover\",\"stoppage\",\"score_changed\"]}"
    )
    lines.append(
        "Defensive 2-step example: {\"ttl_ms\":1800,\"steps\":["
        "{\"intent\":\"switch_defender\",\"until\":\"done\",\"max_ticks\":3},"
        "{\"intent\":\"jockey\",\"if\":\"under_pressure\",\"until\":\"done\","
        "\"max_ticks\":5,\"else\":{\"intent\":\"standing_tackle\","
        "\"until\":\"done\",\"max_ticks\":4}}],"
        "\"cancel_on\":[\"turnover\",\"stoppage\",\"score_changed\"]}"
    )
    lines.append(
        "Backward-compatible single-intent fallback (only if a micro-plan cannot "
        "be emitted): {\"intent\":<legal_intent>,\"target_slot\":<int|null>,"
        "\"corner\":<\"left\"|\"center\"|\"right\"|null>,"
        "\"skill\":<skill|null>,\"if_closed\":<legal_intent>,"
        "\"ttl_ms\":<" + str(MIN_INTENT_TTL_MS) + ".." + str(MAX_INTENT_TTL_MS) + ">}."
    )
    lines.append(
        "Choose only from LEGAL_INTENTS for the current state. Prefer safe "
        "forward passes, shooting in range, and shielding or containing under "
        "pressure. If the primary target becomes marked after you reply, Tier 1 "
        "uses plan conditions/else branches, if_closed, or the local reflex fallback."
    )
    if extra_note:
        lines.append("Extra note: " + extra_note)
    return "\n".join(lines)


def build_warmup_prompt(
    task: MatchTaskSpec,
    side: str = "home",
    home_attack: str = "left",
    extra_note: Optional[str] = None,
) -> str:
    task.validate()
    if side not in ("home", "away"):
        raise ValueError("side must be 'home' or 'away'")
    if home_attack not in ("left", "right"):
        raise ValueError("home_attack must be 'left' or 'right'")
    return _render_warmup_prompt(task, side, home_attack, extra_note)


def get_warmup_prompt(
    task: MatchTaskSpec,
    side: str = "home",
    home_attack: str = "left",
    extra_note: Optional[str] = None,
) -> Tuple[str, bool]:
    """Return ``(prompt, cached_hit)``; the prompt text is cached per task config."""
    global _WARMUP_BUILDS
    task.validate()
    if side not in ("home", "away"):
        raise ValueError("side must be 'home' or 'away'")
    if home_attack not in ("left", "right"):
        raise ValueError("home_attack must be 'left' or 'right'")
    key = _warmup_cache_key(task, side, home_attack, extra_note)
    with _WARMUP_CACHE_LOCK:
        cached = key in _WARMUP_CACHE
        if not cached:
            _WARMUP_CACHE[key] = _render_warmup_prompt(task, side, home_attack, extra_note)
            _WARMUP_BUILDS += 1
        return _WARMUP_CACHE[key], cached


def warmup_prompt_for_spec(
    spec: AgentSpec,
    task: Optional[MatchTaskSpec] = None,
    side: str = "home",
    home_attack: str = "left",
) -> str:
    if task is None:
        task = MatchTaskSpec(home_agent=spec, away_agent=AgentSpec(kind="predictive"))
    prompt, _cached = get_warmup_prompt(task, side=side, home_attack=home_attack)
    return prompt


# ---------------------------------------------------------------------------
# Stream action validation / input utilities
# ---------------------------------------------------------------------------

def normalize_buttons(buttons: Any) -> str:
    if buttons is None:
        return ""
    if not isinstance(buttons, str):
        raise ValueError("buttons must be a string")
    if not buttons.strip():
        return ""
    tokens: List[str] = []
    for raw in buttons.split(","):
        token = raw.strip()
        if not token:
            continue
        key = token.lower()
        canonical = BUTTON_ALIASES.get(key)
        if canonical is None:
            raise ValueError("unsupported or unsafe button: " + token)
        if canonical not in tokens:
            tokens.append(canonical)
    return ",".join(tokens)


def normalize_action(action: Any) -> Dict[str, Any]:
    """Validate and normalize one continuous stream action (no hold_ms)."""
    if not isinstance(action, dict):
        raise ValueError("action must be a dict")
    allowed = {"lx", "ly", "rx", "ry", "lt", "rt", "buttons"}
    unknown = set(action) - allowed
    if unknown:
        raise ValueError("unexpected action field(s): " + ", ".join(sorted(unknown)))
    result: Dict[str, Any] = {}
    for key in ("lx", "ly", "rx", "ry"):
        value = action.get(key, 0.0)
        if not _is_num(value) or not -1.0 <= float(value) <= 1.0:
            raise ValueError(key + " must be within -1..1")
        result[key] = _round_axis(float(value))
    for key in ("lt", "rt"):
        value = action.get(key, 0.0)
        if not _is_num(value) or not 0.0 <= float(value) <= 1.0:
            raise ValueError(key + " must be within 0..1")
        rounded = round(float(value), 4)
        result[key] = 0.0 if rounded == 0.0 else rounded
    result["buttons"] = normalize_buttons(action.get("buttons", ""))
    return result


def neutral_action() -> Dict[str, Any]:
    return {"lx": 0.0, "ly": 0.0, "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0, "buttons": ""}


def make_stream_payload_action(action: Any, ttl_ms: int = STREAM_TTL_MS) -> Dict[str, Any]:
    if not _is_int(ttl_ms) or not S.MIN_TTL_MS <= ttl_ms <= S.MAX_TTL_MS:
        raise ValueError("invalid stream ttl_ms")
    clean = normalize_action(action)
    payload = dict(clean)
    payload["hold_ms"] = int(ttl_ms)
    return payload


def check_stream_response(response: Any, ttl_ms: int = STREAM_TTL_MS) -> bool:
    if not isinstance(response, dict) or response.get("ok") is not True:
        return False
    if response.get("error") is not None:
        return False
    for key in ("first", "second"):
        side = response.get(key)
        if not isinstance(side, dict):
            return False
        for field in ("ack_packet", "packet"):
            value = side.get(field)
            if not _is_int(value) or value < 0:
                return False
        if side.get("ttl_ms") != ttl_ms or not _is_int(side.get("ttl_ms")):
            return False
    return True


def _stick_to(px: float, pz: float, tx: float, tz: float, flip_z: bool) -> Tuple[float, float]:
    dx = tx - px
    dz = tz - pz
    norm = math.hypot(dx, dz)
    if norm <= 1e-9:
        return 0.0, 0.0
    lx = -dx / norm
    ly = -dz / norm if flip_z else dz / norm
    return _round_axis(lx), _round_axis(ly)


def attack_direction_x(team: int, home_attack: str) -> float:
    return 1.0 if (home_attack == "left") == (team == 0) else -1.0


def _triple(value: Any) -> Optional[Tuple[float, float, float]]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    if not all(_is_num(v) for v in value):
        return None
    return (float(value[0]), float(value[1]), float(value[2]))


def load_restreet_daemon() -> Any:
    """Lazily load restreet-daemon.py for persistent IPC and kickoff helpers."""
    path = SCRIPTS / "restreet-daemon.py"
    spec = importlib.util.spec_from_file_location("restreet_daemon_task", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("restreet-daemon.py unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def infer_home_attack_from_kickoff(sample: Dict[str, Any]) -> Optional[str]:
    xs = {0: [], 1: []}
    for row in sample.get("players", ()):
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        try:
            slot_team = int(row[1])
            x = float(row[2])
        except (TypeError, ValueError):
            continue
        if slot_team in (0, 1):
            xs[slot_team].append(x)
    if not xs[0] or not xs[1]:
        return None
    m0 = sum(xs[0]) / len(xs[0])
    m1 = sum(xs[1]) / len(xs[1])
    if abs(m0 - m1) < 10.0:
        return None
    return "left" if m0 < m1 else "right"


def is_kickoff_formation(sample: Dict[str, Any]) -> bool:
    ball = _triple(sample.get("ball"))
    if ball is None:
        return False
    bx, _by, bz = ball
    if math.hypot(bx, bz) > 6.0:
        return False
    return infer_home_attack_from_kickoff(sample) is not None


# ---------------------------------------------------------------------------
# Lightweight tactical state (Tier 1 hot path)
# ---------------------------------------------------------------------------

def _opponent_lane_clearance(px: float, pz: float, tx: float, tz: float,
                             opponents: Iterable[Tuple[float, float, float]]) -> float:
    min_clear = 999.0
    for ox, _oy, oz in opponents:
        d, _s = pc.point_to_segment_distance(ox, oz, px, pz, tx, tz)
        if d < min_clear:
            min_clear = d
    return min_clear


def quick_state(sample: Any, team: int, home_attack: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Extract the bounded state needed by Tier 1 and validation in <0.1 ms."""
    if not isinstance(sample, dict) or sample.get("ok") is not True:
        return None, "stale"
    if sample.get("phase") != ONLY_PHASE:
        return None, "phase_blocked"
    if sample.get("paused", 0) not in (0, None):
        return None, "paused"
    age = sample.get("age_ms", 0.0)
    if not _is_num(age) or float(age) > MAX_AGE_MS:
        return None, "stale_telemetry"
    active = sample.get("active")
    if not isinstance(active, (list, tuple)) or len(active) != 2:
        return None, "malformed"
    try:
        active_slot = int(active[team])
    except (TypeError, ValueError):
        return None, "malformed"
    if active_slot < 0:
        return None, "inactive_slot"
    ball = _triple(sample.get("ball"))
    if ball is None:
        return None, "malformed"
    players = sample.get("players")
    if not isinstance(players, (list, tuple)) or not players:
        return None, "malformed"
    teammates: Dict[int, Tuple[float, float, float]] = {}
    opponents: Dict[int, Tuple[float, float, float]] = {}
    for row in players:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        try:
            slot = int(row[0])
            row_team = int(row[1])
            pos = (float(row[2]), float(row[3]), float(row[4]))
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in pos):
            continue
        if row_team == team:
            teammates[slot] = pos
        elif row_team == 1 - team:
            opponents[slot] = pos
    if active_slot not in teammates or not opponents:
        return None, "inactive_slot"
    ax = attack_direction_x(team, home_attack)
    px, py, pz = teammates[active_slot]
    bx, by, bz = ball
    active_dist = math.dist((px, py, pz), ball)
    nearest_team_slot = min(teammates, key=lambda s: (math.dist(teammates[s], ball), s))
    team_ball_dist = math.dist(teammates[nearest_team_slot], ball)
    opp_ball_dist = min(math.dist(pos, ball) for pos in opponents.values())
    nearest_def_dist = min(math.hypot(pos[0] - px, pos[2] - pz) for pos in opponents.values())
    candidate_team = sample.get("candidate_team", -1)
    candidate_slot = sample.get("candidate_slot", -1)
    handler = sample.get("handler", -1)
    carrying = nearest_team_slot == active_slot and active_dist <= NEAR_BALL
    defending_close = active_dist <= TACKLE_RANGE and (
        candidate_team == 1 - team or opp_ball_dist < team_ball_dist
    )
    keeper_pose = (
        handler == active_slot
        and candidate_team == team
        and candidate_slot == active_slot
        and abs(px + ax * GOAL_X) <= KEEPER_OWN_GOAL_DEPTH
        and KEEPER_BALL_MIN_HEIGHT <= by <= KEEPER_BALL_MAX_HEIGHT
        and math.hypot(px - bx, pz - bz) <= KEEPER_CLOSE_XZ
        and active_dist <= NEAR_BALL
    )
    goal_x, goal_z = ax * GOAL_X, GOAL_Z
    goal_dist = math.hypot(goal_x - px, goal_z - pz)
    shot_ready = (
        active_dist <= NEAR_BALL
        and goal_dist <= SHOT_RANGE
        and candidate_team == team
        and candidate_slot == active_slot
    )
    max_range = KEEPER_PASS_RANGE if keeper_pose else PASS_RANGE
    pass_slots: List[int] = []
    open_targets: List[int] = []
    for slot, pos in teammates.items():
        if slot == active_slot:
            continue
        dist = math.dist((px, py, pz), pos)
        forward = ax * (pos[0] - px)
        min_fwd = PASS_AHEAD_MIN if keeper_pose else PASS_SUPPORT_MIN
        if dist > max_range or forward <= min_fwd:
            continue
        clearance = min(
            math.hypot(pos[0] - opp[0], pos[2] - opp[2])
            for opp in opponents.values()
        )
        if clearance < OPEN_RADIUS:
            continue
        pass_slots.append(slot)
        if keeper_pose or _opponent_lane_clearance(px, pz, pos[0], pos[2], opponents.values()) >= 1.5:
            open_targets.append(slot)
    pass_slots.sort(
        key=lambda s: (
            0 if ax * (teammates[s][0] - px) > PASS_AHEAD_MIN else 1,
            math.dist((px, py, pz), teammates[s]),
            s,
        )
    )
    open_targets.sort(
        key=lambda s: (
            0 if ax * (teammates[s][0] - px) > PASS_AHEAD_MIN else 1,
            math.dist((px, py, pz), teammates[s]),
            s,
        )
    )
    if keeper_pose or (carrying and (candidate_team == team or team_ball_dist <= opp_ball_dist)):
        possession_bucket = "offense"
    elif defending_close or candidate_team == 1 - team or (
        candidate_team == -1 and opp_ball_dist < team_ball_dist
    ):
        possession_bucket = "defense"
    else:
        possession_bucket = "loose"
    score_raw = sample.get("score", [0, 0])
    try:
        score = (int(score_raw[0]), int(score_raw[1]))
    except (TypeError, ValueError, IndexError):
        score = (0, 0)
    if keeper_pose:
        situation = "keeper_hold"
    elif defending_close:
        situation = "defending_tackle"
    elif carrying and shot_ready:
        situation = "shooting_zone"
    elif carrying and nearest_def_dist <= DEFENDER_PRESSURE:
        situation = "pressured_carry"
    elif carrying:
        situation = "open_attack"
    else:
        situation = "chasing"
    return {
        "team": team,
        "attack_x": ax,
        "seq": sample.get("seq"),
        "monotonic_ns": sample.get("monotonic_ns"),
        "phase": sample.get("phase"),
        "score": score,
        "clock": sample.get("clock"),
        "active_slot": active_slot,
        "active_pos": teammates[active_slot],
        "teammates": teammates,
        "opponents": opponents,
        "opponent_values": list(opponents.values()),
        "ball": ball,
        "ball_dist": active_dist,
        "nearest_def_dist": nearest_def_dist,
        "team_ball_dist": team_ball_dist,
        "opp_ball_dist": opp_ball_dist,
        "candidate_team": candidate_team,
        "candidate_slot": candidate_slot,
        "handler": handler,
        "carrying": carrying,
        "defending_close": defending_close,
        "keeper_pose": keeper_pose,
        "shot_ready": shot_ready,
        "goal_x": goal_x,
        "goal_z": goal_z,
        "goal_dist": goal_dist,
        "pass_slots": pass_slots,
        "open_targets": open_targets,
        "possession_bucket": possession_bucket,
        "situation": situation,
        "age_ms": float(age),
    }, None


def legal_intents_fast(state: Optional[Dict[str, Any]]) -> List[str]:
    if state is None:
        return ["hold"]
    if state["keeper_pose"]:
        out = ["short_pass", "lob_pass", "clear", "hold", "rush_keeper"]
    elif state["defending_close"]:
        out = ["standing_tackle", "contain", "jockey", "switch_defender", "chase"]
    elif state["carrying"]:
        out = [
            "carry", "sprint", "shield", "street_control", "flick_up",
            "skill_ball_roll", "skill_roulette", "give_and_go", "tactics",
        ]
        if state["pass_slots"]:
            out.extend(["short_pass", "through_pass", "flair_pass"])
        if state["shot_ready"] or state["goal_dist"] <= SHOT_LEGAL_RANGE:
            out.extend(["shoot", "flair_shot"])
    else:
        out = ["chase", "contain", "jockey", "standing_tackle", "switch_defender", "rush_keeper"]
    if len(out) < 2:
        out.extend(["carry", "shield"])
    return out


def _pressure_bucket(state: Dict[str, Any]) -> str:
    if state["nearest_def_dist"] <= DEFENDER_PRESSURE:
        return "close"
    if state["nearest_def_dist"] <= MODERATE_PRESSURE:
        return "medium"
    return "none"


def _classify_quick_state_legal(intent: str, state: Dict[str, Any]) -> bool:
    if intent in ("switch_defender", "tactics", "rush_keeper", "hold"):
        return True
    if intent == "clear":
        return bool(state["carrying"] or state["keeper_pose"])
    if intent in ("standing_tackle", "jockey", "contain", "chase"):
        return (not state["carrying"]) or state["ball_dist"] <= TACKLE_RANGE + 1.0
    if intent in ("shoot", "flair_shot"):
        return bool((state["carrying"] or state["keeper_pose"]) and state["goal_dist"] <= SHOT_LEGAL_RANGE)
    if intent in (
        "short_pass", "through_pass", "lob_pass", "flair_pass", "give_and_go",
        "carry", "sprint", "shield", "street_control", "flick_up",
        "skill_ball_roll", "skill_roulette", "movement",
    ):
        return bool(state["carrying"] or state["keeper_pose"])
    return False


def _resolve_pass_target(state: Dict[str, Any], target_slot: Optional[int],
                         keeper: bool) -> Tuple[Optional[int], Optional[Tuple[float, float, float]]]:
    teammates = state["teammates"]
    active_slot = state["active_slot"]
    px, _py, pz = state["active_pos"]
    ax = state["attack_x"]
    max_range = KEEPER_PASS_RANGE if keeper else PASS_RANGE

    def is_open(slot: int) -> bool:
        pos = teammates.get(slot)
        if pos is None or slot == active_slot:
            return False
        dist = math.dist(state["active_pos"], pos)
        if dist > max_range:
            return False
        min_fwd = PASS_AHEAD_MIN if keeper else PASS_SUPPORT_MIN
        if ax * (pos[0] - px) <= min_fwd:
            return False
        clearance = min(math.hypot(pos[0] - ox, pos[2] - oz) for ox, _oy, oz in state["opponent_values"])
        if clearance < OPEN_RADIUS:
            return False
        if not keeper and _opponent_lane_clearance(
            px, pz, pos[0], pos[2], state["opponent_values"]
        ) < 1.25:
            return False
        return True

    if target_slot is not None:
        if is_open(int(target_slot)):
            return int(target_slot), teammates[int(target_slot)]
        return None, None
    for slot in state["open_targets"] or state["pass_slots"]:
        if slot in teammates and slot != active_slot:
            return int(slot), teammates[slot]
    return None, None


def action_to_control(
    intent: str,
    state: Optional[Dict[str, Any]],
    home_attack: str,
    flip_z: bool = False,
    *,
    target_slot: Optional[int] = None,
    corner: Optional[str] = None,
    skill: Optional[str] = None,
    step_index: int = 0,
) -> Dict[str, Any]:
    """Translate one high-level intent into a bounded stream action."""
    action = neutral_action()
    if state is None:
        return action
    px, _py, pz = state["active_pos"]
    bx, _by, bz = state["ball"]
    ax = state["attack_x"]
    gx, gz = state["goal_x"], state["goal_z"]
    buttons_map = {
        "short_pass": "A", "through_pass": "Y", "lob_pass": "X",
        "flair_pass": "LB,A", "give_and_go": "LB,A", "clear": "A",
        "shoot": "B", "flair_shot": "LB,B",
        "street_control": "", "flick_up": "RB",
        "skill_ball_roll": "", "skill_roulette": "",
        "jockey": "", "contain": "", "standing_tackle": "X",
        "switch_defender": "LB", "rush_keeper": "Y",
        "carry": "", "sprint": "", "shield": "", "chase": "", "hold": "",
        "movement": "", "tactics": "",
    }
    if intent == "tactics":
        dpad = ("DPadUp", "DPadRight", "DPadDown", "DPadLeft")
        action["buttons"] = dpad[int(step_index) % len(dpad)]
        return normalize_action(action)
    if intent in ("switch_defender", "rush_keeper", "flick_up", "hold"):
        action["buttons"] = buttons_map.get(intent, "")
        return normalize_action(action)

    if intent in ("short_pass", "through_pass", "lob_pass", "flair_pass", "give_and_go", "clear"):
        keeper = bool(state["keeper_pose"])
        resolved_slot = None
        target_pos = None
        if intent != "clear":
            resolved_slot, target_pos = _resolve_pass_target(state, target_slot, keeper)
            if target_pos is None:
                # Aim at the best forward teammate or the goal as a safe direction.
                best_pos = None
                for slot in state["pass_slots"]:
                    best_pos = state["teammates"][slot]
                    break
                if best_pos is None:
                    best_pos = (gx, 0.0, gz)
                target_pos = best_pos
        else:
            target_pos = (gx, 0.0, gz * 0.2)
        lx, ly = _stick_to(px, pz, target_pos[0], target_pos[2], flip_z)
        action["lx"], action["ly"] = lx, ly
        action["buttons"] = buttons_map[intent]
        action["rt"] = 0.0 if keeper else (0.85 if intent == "short_pass" else 0.0)
        return normalize_action(action)

    if intent in ("shoot", "flair_shot"):
        post_z = float(gz)
        if corner == "left":
            post_z = 3.0
        elif corner == "right":
            post_z = -3.0
        elif corner == "center":
            post_z = 0.0
        else:
            # Aim away from the opponent goalkeeper (closest opponent to target goal).
            if state["opponent_values"]:
                gk = min(
                    state["opponent_values"],
                    key=lambda o: math.hypot(o[0] - gx, o[2] - gz),
                )
                post_z = -3.0 if gk[2] >= 0.0 else 3.0
        lx, ly = _stick_to(px, pz, gx, post_z, flip_z)
        action["lx"], action["ly"] = lx, ly
        action["buttons"] = buttons_map[intent]
        action["rt"] = 0.0
        return normalize_action(action)

    if intent in ("skill_ball_roll", "skill_roulette"):
        opp_pv = [(o[0], o[2], 0.0, 0.0) for o in state["opponent_values"]]
        cx, cz = pc.choose_carry_target(px, pz, ax, opp_pv)
        lx, ly = _stick_to(px, pz, cx, cz, flip_z)
        action["lx"], action["ly"] = lx, ly
        action["lt"] = 1.0
        action["rt"] = 0.0
        # Heading-relative right-stick arc (aligned with attacking axis).
        arc = SKILL_ROULETTE_ARC if (intent == "skill_roulette" or skill == "skill_roulette") else SKILL_BALL_ROLL_ARC
        local_f, local_r = arc[int(step_index) % len(arc)]
        # Camera frame: +X is left (-lx), +Z is up (+ly unless flip_z).
        world_dx = local_f * ax
        world_dz = local_r * ax
        if abs(world_dx) <= 1e-9 and abs(world_dz) <= 1e-9:
            rx, ry = 0.0, 0.0
        else:
            rx, ry = _stick_to(0.0, 0.0, world_dx, world_dz, flip_z)
        action["rx"] = rx
        action["ry"] = ry
        return normalize_action(action)

    if intent in ("jockey", "contain", "standing_tackle"):
        lx, ly = _stick_to(px, pz, bx, bz, flip_z)
        action["lx"], action["ly"] = lx, ly
        action["buttons"] = buttons_map[intent]
        action["rt"] = 0.0
        if intent == "jockey":
            action["lt"] = 1.0
        elif intent == "contain":
            action["rt"] = 0.6
        return normalize_action(action)

    if intent == "chase":
        lx, ly = _stick_to(px, pz, bx, bz, flip_z)
        action["lx"], action["ly"] = lx, ly
        action["rt"] = SPRINT_RT
        return normalize_action(action)

    if intent == "street_control":
        opp_pv = [(o[0], o[2], 0.0, 0.0) for o in state["opponent_values"]]
        cx, cz = pc.choose_carry_target(px, pz, ax, opp_pv)
        lx, ly = _stick_to(px, pz, cx, cz, flip_z)
        action["lx"], action["ly"] = lx, ly
        action["lt"] = 1.0
        action["rt"] = 0.0
        return normalize_action(action)

    if intent == "shield":
        if state["opponent_values"]:
            ox, _oy, oz = min(
                state["opponent_values"],
                key=lambda o: math.hypot(o[0] - px, o[2] - pz),
            )
            tx, tz = px + (px - ox), pz + (pz - oz)
        else:
            tx, tz = gx, gz
        lx, ly = _stick_to(px, pz, tx, tz, flip_z)
        action["lx"], action["ly"] = lx, ly
        action["lt"] = 0.85
        action["rt"] = 0.0
        return normalize_action(action)

    if intent in ("movement", "carry", "sprint"):
        opp_pv = [(o[0], o[2], 0.0, 0.0) for o in state["opponent_values"]]
        cx, cz = pc.choose_carry_target(px, pz, ax, opp_pv)
        lx, ly = _stick_to(px, pz, cx, cz, flip_z)
        action["lx"], action["ly"] = lx, ly
        action["rt"] = 1.0 if intent == "sprint" else (0.0 if intent == "movement" else 0.85)
        return normalize_action(action)

    return normalize_action(action)


# ---------------------------------------------------------------------------
# Model decision parsing / HTTP clients
# ---------------------------------------------------------------------------

@dataclass
class PlanStep:
    intent: str
    target_slot: Optional[int] = None
    corner: Optional[str] = None
    skill: Optional[str] = None
    until: str = "done"
    max_ticks: int = DEFAULT_PLAN_MAX_TICKS
    if_cond: Optional[str] = None
    else_step: Optional["PlanStep"] = None

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "intent": self.intent,
            "target_slot": self.target_slot,
            "corner": self.corner,
            "skill": self.skill,
            "until": self.until,
            "max_ticks": int(self.max_ticks),
        }
        if self.if_cond is not None:
            payload["if"] = self.if_cond
        if self.else_step is not None:
            payload["else"] = self.else_step.to_dict()
        return payload


def _normalize_target_slot(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, str):
        key = value.strip().lower()
        if key.startswith("slot_"):
            key = key[len("slot_"):]
        if key in ("", "none", "null", "best"):
            return None
        try:
            value = int(key)
        except ValueError as exc:
            raise ValueError("invalid_target") from exc
    if not _is_int(value) or value < 0 or value > 63:
        raise ValueError("invalid_target")
    return int(value)


def _normalize_corner(value: Any) -> Optional[str]:
    if value is None:
        return None
    if value not in ("left", "center", "right", "top"):
        raise ValueError("invalid_corner")
    return "center" if value == "top" else value


def _parse_plan_step(data: Any, *, allow_else: bool = True) -> PlanStep:
    if not isinstance(data, dict):
        raise ValueError("invalid_step")
    allowed = {"intent", "target_slot", "corner", "skill", "until",
               "max_ticks", "if", "else"}
    if set(data) - allowed:
        raise ValueError("unexpected_fields")
    if "intent" not in data:
        raise ValueError("invalid_intent")
    intent = normalize_intent_name(data.get("intent"))
    if intent is None:
        raise ValueError("invalid_intent")
    target = _normalize_target_slot(data.get("target_slot"))
    corner = _normalize_corner(data.get("corner"))
    skill = data.get("skill")
    if skill is not None:
        skill = normalize_intent_name(skill)
        if skill is None:
            raise ValueError("invalid_skill")
    until = data.get("until", "done")
    if until not in VALID_PLAN_UNTIL:
        raise ValueError("invalid_until")
    max_ticks = data.get("max_ticks", DEFAULT_PLAN_MAX_TICKS)
    if not _is_int(max_ticks):
        raise ValueError("invalid_max_ticks")
    max_ticks = int(_clamp(int(max_ticks), 1, MAX_PLAN_STEP_TICKS))
    if_cond = data.get("if")
    if if_cond is not None:
        if isinstance(if_cond, str):
            norm_cond = if_cond.strip().lower().replace("-", "_").replace(" ", "_")
            if_cond = PLAN_CONDITION_ALIASES.get(norm_cond, norm_cond)
        if if_cond not in VALID_PLAN_CONDITIONS:
            raise ValueError("invalid_condition")
    else_step = None
    if data.get("else") is not None:
        if not allow_else:
            raise ValueError("nested_else")
        else_step = _parse_plan_step(data.get("else"), allow_else=False)
    return PlanStep(
        intent=intent,
        target_slot=target,
        corner=corner,
        skill=skill,
        until=until,
        max_ticks=max_ticks,
        if_cond=if_cond,
        else_step=else_step,
    )


def _parse_plan_steps(data: Any) -> List[PlanStep]:
    if not isinstance(data, list) or not 1 <= len(data) <= MAX_PLAN_STEPS:
        raise ValueError("invalid_shape")
    return [_parse_plan_step(item) for item in data]


def _parse_cancel_on(data: Any) -> List[str]:
    if data is None:
        return list(DEFAULT_PLAN_CANCEL)
    if not isinstance(data, list):
        raise ValueError("invalid_cancel_on")
    result: List[str] = []
    for item in data:
        if item not in VALID_PLAN_CANCEL:
            raise ValueError("invalid_cancel_on")
        if item not in result:
            result.append(str(item))
    return result


@dataclass
class ModelDecision:
    intent: str
    target_slot: Optional[int] = None
    corner: Optional[str] = None
    skill: Optional[str] = None
    if_closed: str = "shield"
    ttl_ms: int = 450
    confidence: float = 0.0
    risk_score: float = 0.0
    has_control: Optional[float] = None
    source: str = "llm"
    meta: Dict[str, Any] = field(default_factory=dict)
    steps: List[PlanStep] = field(default_factory=list)
    cancel_on: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        payload = {
            "intent": self.intent,
            "target_slot": self.target_slot,
            "corner": self.corner,
            "skill": self.skill,
            "if_closed": self.if_closed,
            "ttl_ms": int(self.ttl_ms),
            "confidence": round(float(self.confidence), 4),
            "risk_score": round(float(self.risk_score), 4),
            "has_control": None if self.has_control is None else round(float(self.has_control), 4),
            "source": self.source,
        }
        if self.steps:
            payload["steps"] = [step.to_dict() for step in self.steps]
            payload["cancel_on"] = list(self.cancel_on)
        return payload

    @classmethod
    def from_dict(cls, data: Any) -> "ModelDecision":
        if not isinstance(data, dict):
            raise ValueError("decision must be an object")
        intent = normalize_intent_name(data.get("intent"))
        if intent is None:
            raise ValueError("invalid_intent")
        if_closed = normalize_intent_name(data.get("if_closed", "shield"))
        if if_closed is None:
            raise ValueError("invalid_if_closed")
        target = data.get("target_slot")
        if target is not None and not _is_int(target):
            raise ValueError("invalid_target")
        corner = _normalize_corner(data.get("corner"))
        skill = data.get("skill")
        if skill is not None:
            skill = normalize_intent_name(skill)
            if skill is None:
                raise ValueError("invalid_skill")
        ttl = data.get("ttl_ms", 450)
        if not _is_int(ttl) or not MIN_INTENT_TTL_MS <= ttl <= MAX_INTENT_TTL_MS:
            raise ValueError("invalid_ttl")
        steps: List[PlanStep] = []
        cancel_on: List[str] = []
        if "steps" in data and data.get("steps") is not None:
            steps = _parse_plan_steps(data.get("steps"))
            cancel_on = _parse_cancel_on(data.get("cancel_on"))
        return cls(
            intent=intent,
            target_slot=target,
            corner=corner,
            skill=skill,
            if_closed=if_closed,
            ttl_ms=int(ttl),
            confidence=float(data.get("confidence", 0.0) or 0.0),
            risk_score=float(data.get("risk_score", 0.0) or 0.0),
            has_control=data.get("has_control"),
            source=str(data.get("source", "llm")),
            steps=steps,
            cancel_on=cancel_on,
        )


def _answer_choice(answer: Any) -> Tuple[Optional[str], float]:
    if not isinstance(answer, dict):
        return None, 0.0
    choice = answer.get("choice")
    if not isinstance(choice, str):
        return None, 0.0
    confidence = answer.get("confidence")
    if not _is_num(confidence):
        probabilities = answer.get("probabilities")
        if isinstance(probabilities, dict) and _is_num(probabilities.get(choice)):
            confidence = probabilities.get(choice)
        else:
            confidence = 0.0
    return choice, _clamp(float(confidence), 0.0, 1.0)


def _answer_noul(answer: Any) -> Optional[float]:
    if not isinstance(answer, dict):
        return None
    for key in ("noul", "probability", "prob"):
        value = answer.get(key)
        if _is_num(value) and 0.0 <= float(value) <= 1.0:
            return float(value)
    return None


def _answer_score(answer: Any) -> Optional[float]:
    if not isinstance(answer, dict):
        return None
    value = answer.get("score")
    if _is_num(value):
        return float(value)
    return None


def parse_decision2_body(body: Any, spec: AgentSpec) -> ModelDecision:
    """Parse a Google Decisions API response body into a ModelDecision."""
    if not isinstance(body, dict):
        raise ValueError("invalid_response")
    answers = body.get("answers")
    if not isinstance(answers, dict):
        raise ValueError("invalid_response")
    primary, confidence = _answer_choice(answers.get("primary_intent"))
    intent = normalize_intent_name(primary)
    if intent is None:
        raise ValueError("invalid_intent")
    fallback, fallback_conf = _answer_choice(answers.get("if_closed"))
    if_closed = normalize_intent_name(fallback)
    if if_closed is None:
        if_closed = "shield" if "shield" in ACTION_NAME_SET else "carry"
    target_choice, _target_conf = _answer_choice(answers.get("pass_target"))
    target_slot: Optional[int] = None
    if target_choice is not None:
        key = target_choice.strip().lower()
        if key.startswith("slot_"):
            key = key[len("slot_"):]
        if key in ("best", "best_available", "none", ""):
            target_slot = None
        else:
            try:
                target_slot = int(key)
            except ValueError:
                raise ValueError("invalid_target")
            if target_slot < 0 or target_slot > 63:
                raise ValueError("invalid_target")
    has_control = _answer_noul(answers.get("has_control"))
    score_value = _answer_score(answers.get("risk_score"))
    risk = _clamp(score_value / 3.0, 0.0, 1.0) if score_value is not None else 0.0
    return ModelDecision(
        intent=intent,
        target_slot=target_slot,
        corner=None,
        skill=None,
        if_closed=if_closed,
        ttl_ms=int(spec.ttl_ms),
        confidence=confidence if primary is not None else 0.0,
        risk_score=risk,
        has_control=has_control,
        source="decision2",
        meta={
            "primary_confidence": round(confidence, 4),
            "fallback_confidence": round(fallback_conf, 4),
            "risk_score": round(risk, 4),
            "has_control": None if has_control is None else round(has_control, 4),
        },
    )


def _extract_json_object(text: str) -> Any:
    if not isinstance(text, str):
        raise ValueError("invalid_json")
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    try:
        return json.loads(cleaned)
    except ValueError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("invalid_json")
    try:
        return json.loads(cleaned[start:end + 1])
    except ValueError as exc:
        raise ValueError("invalid_json") from exc


def parse_llm_content(content: Any, spec: AgentSpec) -> ModelDecision:
    """Strictly parse an OpenAI-compatible chat completion's JSON content."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError("invalid_json")
    data = _extract_json_object(content)
    if not isinstance(data, dict):
        raise ValueError("invalid_shape")
    if "steps" in data:
        allowed_plan = {"steps", "ttl_ms", "cancel_on"}
        if set(data) - allowed_plan:
            raise ValueError("unexpected_fields")
        steps = _parse_plan_steps(data.get("steps"))
        ttl = data.get("ttl_ms", spec.ttl_ms)
        if not _is_int(ttl) or not MIN_INTENT_TTL_MS <= ttl <= MAX_INTENT_TTL_MS:
            raise ValueError("invalid_ttl")
        cancel_on = _parse_cancel_on(data.get("cancel_on"))
        first = steps[0]
        return ModelDecision(
            intent=first.intent,
            target_slot=first.target_slot,
            corner=first.corner,
            skill=first.skill,
            if_closed="shield",
            ttl_ms=int(ttl),
            confidence=1.0,
            source="llm",
            steps=steps,
            cancel_on=cancel_on,
        )
    allowed = {"intent", "target_slot", "corner", "skill", "if_closed", "ttl_ms"}
    unknown = set(data) - allowed
    if unknown:
        raise ValueError("unexpected_fields")
    for required in ("intent", "if_closed"):
        if required not in data:
            raise ValueError("invalid_shape")
    intent = normalize_intent_name(data.get("intent"))
    if intent is None:
        raise ValueError("invalid_intent")
    if_closed = normalize_intent_name(data.get("if_closed"))
    if if_closed is None:
        raise ValueError("invalid_if_closed")
    target = _normalize_target_slot(data.get("target_slot"))
    corner = _normalize_corner(data.get("corner"))
    skill = data.get("skill")
    if skill is not None:
        skill = normalize_intent_name(skill)
        if skill is None:
            raise ValueError("invalid_skill")
    ttl = data.get("ttl_ms", spec.ttl_ms)
    if not _is_int(ttl) or not MIN_INTENT_TTL_MS <= ttl <= MAX_INTENT_TTL_MS:
        raise ValueError("invalid_ttl")
    return ModelDecision(
        intent=intent,
        target_slot=target,
        corner=corner,
        skill=skill,
        if_closed=if_closed,
        ttl_ms=int(ttl),
        confidence=1.0,
        source="llm",
    )


def _resolve_decision2_endpoint(spec: AgentSpec) -> str:
    if not spec.api_base:
        return DEFAULT_DECISION2_ENDPOINT
    base = spec.api_base.rstrip("/")
    if base.endswith("/decisions"):
        return base
    return base + "/v1beta/decisions"


def _resolve_llm_endpoint(spec: AgentSpec) -> str:
    base = (spec.api_base or os.environ.get("DEEPSEEK_API_BASE") or DEFAULT_LLM_BASE).rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _read_key_file(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def _resolve_api_key(spec: AgentSpec, endpoint: PersistentHTTPClient) -> Optional[str]:
    # Never silently send another provider's key to the configured endpoint.
    if spec.api_key_file:
        return _read_key_file(spec.api_key_file)
    if endpoint.scheme != "https" or endpoint.port not in (None, 443):
        return None
    names = {
        "generativelanguage.googleapis.com": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "opencode.ai": ("OPENCODE_API_KEY",),
        "api.deepseek.com": ("DEEPSEEK_API_KEY",),
        "api.openai.com": ("OPENAI_API_KEY",),
    }
    for name in names.get(endpoint.host, ()):
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return None


def has_credentials(spec: AgentSpec, key_file: Optional[str] = None) -> bool:
    """Check the selected provider locally, without opening a connection."""
    if spec.kind not in ("decision2", "llm"):
        return True
    if key_file:
        spec = replace(spec, api_key_file=key_file)
    url = _resolve_decision2_endpoint(spec) if spec.kind == "decision2" else _resolve_llm_endpoint(spec)
    try:
        return bool(_resolve_api_key(spec, PersistentHTTPClient(url)))
    except ValueError:
        return False


def _sanitize_error(message: Any, api_key: Optional[str]) -> str:
    text = str(message)
    if api_key:
        text = text.replace(api_key, "<redacted>")
    text = " ".join(text.split())
    return text[:280]


class PersistentHTTPClient:
    """Minimal keepalive JSON-over-HTTP(S) client (stdlib only)."""

    def __init__(self, url: str, timeout_s: float = 5.0) -> None:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("invalid HTTP endpoint: " + str(url))
        self.scheme = parsed.scheme
        self.host = parsed.hostname
        self.port = parsed.port
        self.path = parsed.path or "/"
        if parsed.query:
            self.path += "?" + parsed.query
        self.timeout_s = float(timeout_s)
        self._conn: Optional[http.client.HTTPConnection] = None
        self.connections = 0
        self.requests = 0
        self._lock = threading.Lock()

    def _connect(self) -> http.client.HTTPConnection:
        if self.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                self.host, self.port, timeout=self.timeout_s
            )
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout_s)
        self.connections += 1
        return conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def post_json(
        self, headers: Dict[str, str], body: Dict[str, Any]
    ) -> Tuple[Optional[int], bytes, Optional[str], float, bool]:
        encoded = json.dumps(
            body, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        request_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connection": "keep-alive",
            "Content-Length": str(len(encoded)),
        }
        request_headers.update(headers)
        started = time.perf_counter()
        last_error = "request_failed"
        last_timeout = False
        for attempt in range(2):
            try:
                with self._lock:
                    if self._conn is None:
                        self._conn = self._connect()
                    conn = self._conn
                    conn.request("POST", self.path, body=encoded, headers=request_headers)
                    response = conn.getresponse()
                    data = response.read()
                    status = response.status
                    connection_header = (response.getheader("Connection") or "").lower()
                    if connection_header == "close":
                        try:
                            conn.close()
                        except Exception:
                            pass
                        self._conn = None
                    self.requests += 1
                rtt_ms = (time.perf_counter() - started) * 1000.0
                return int(status), data, None, rtt_ms, False
            except Exception as exc:
                last_error = type(exc).__name__ + ": " + str(exc)
                last_timeout = isinstance(exc, (TimeoutError,)) or "timed out" in last_error.lower()
                self.close()
                if attempt == 0:
                    continue
        rtt_ms = (time.perf_counter() - started) * 1000.0
        return None, b"", last_error, rtt_ms, last_timeout


class Decision2Client:
    """Google Decisions API over a persistent keepalive HTTPS/HTTP connection."""

    def __init__(self, spec: AgentSpec, timeout_s: float = 5.0) -> None:
        self.spec = spec
        self.http = PersistentHTTPClient(_resolve_decision2_endpoint(spec), timeout_s=timeout_s)

    @property
    def connections(self) -> int:
        return self.http.connections

    @property
    def requests(self) -> int:
        return self.http.requests

    def close(self) -> None:
        self.http.close()

    def create(self, input_text: str, questions: Dict[str, Any]) -> Dict[str, Any]:
        api_key = _resolve_api_key(self.spec, self.http)
        if not api_key:
            return {"ok": False, "timed_out": False, "error_code": "missing_api_key",
                    "error": "missing_api_key", "rtt_ms": 0.0}
        body = {
            "model": self.spec.model or DEFAULT_DECISION2_MODEL,
            "input": input_text,
            "questions": questions,
        }
        status, data, error, rtt_ms, timed_out = self.http.post_json(
            {"x-goog-api-key": api_key}, body
        )
        if error is not None:
            return {
                "ok": False, "timed_out": timed_out,
                "error_code": "timeout" if timed_out else "request_failed",
                "error": _sanitize_error(error, api_key),
                "rtt_ms": rtt_ms,
            }
        if status != 200:
            detail = _sanitize_error(data.decode("utf-8", errors="replace"), api_key)
            return {
                "ok": False, "timed_out": False, "error_code": "http_" + str(status),
                "error": "HTTP " + str(status) + ": " + detail, "rtt_ms": rtt_ms,
            }
        try:
            parsed = json.loads(data.decode("utf-8", errors="replace"))
        except ValueError:
            return {"ok": False, "timed_out": False, "error_code": "invalid_json",
                    "error": "invalid_json", "rtt_ms": rtt_ms}
        usage = parsed.get("usage") if isinstance(parsed, dict) else None
        return {"ok": True, "body": parsed, "usage": usage, "rtt_ms": rtt_ms,
                "timed_out": False}


def _build_llm_messages(system_prompt: str, user_prompt: str) -> Dict[str, Any]:
    return {
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": user_prompt
                + "\nReply with one compact JSON object: ALWAYS a 2-3 step conditional "
                "micro-plan with \"ttl_ms\", \"steps\" and \"cancel_on\"; no markdown "
                "fences or prose.",
            },
        ],
        "max_tokens": LLM_MAX_TOKENS,
    }


class OpenAIChatClient:
    """OpenAI-compatible Chat Completions client over persistent keepalive HTTP(S)."""

    def __init__(self, spec: AgentSpec, timeout_s: float = 5.0) -> None:
        self.spec = spec
        self.http = PersistentHTTPClient(_resolve_llm_endpoint(spec), timeout_s=timeout_s)

    @property
    def connections(self) -> int:
        return self.http.connections

    @property
    def requests(self) -> int:
        return self.http.requests

    def close(self) -> None:
        self.http.close()

    def chat(self, system_prompt: str, user_prompt: str) -> Dict[str, Any]:
        api_key = _resolve_api_key(self.spec, self.http)
        if not api_key:
            return {"ok": False, "timed_out": False, "error_code": "missing_api_key",
                    "error": "missing_api_key", "rtt_ms": 0.0}
        model_name = self.spec.model or DEFAULT_LLM_MODEL
        body = {
            "model": model_name,
            "temperature": float(self.spec.temperature),
            "stream": False,
        }
        body.update(_build_llm_messages(system_prompt, user_prompt))
        endpoint_str = str(self.spec.api_base or "")
        if "opencode.ai" in endpoint_str or "deepseek-v4" in model_name:
            body["reasoning_effort"] = "none"
        status, data, error, rtt_ms, timed_out = self.http.post_json(
            {"Authorization": "Bearer " + api_key}, body
        )
        if error is not None:
            return {
                "ok": False, "timed_out": timed_out,
                "error_code": "timeout" if timed_out else "request_failed",
                "error": _sanitize_error(error, api_key),
                "rtt_ms": rtt_ms,
            }
        if status != 200:
            detail = _sanitize_error(data.decode("utf-8", errors="replace"), api_key)
            return {
                "ok": False, "timed_out": False, "error_code": "http_" + str(status),
                "error": "HTTP " + str(status) + ": " + detail, "rtt_ms": rtt_ms,
            }
        try:
            parsed = json.loads(data.decode("utf-8", errors="replace"))
        except ValueError:
            return {"ok": False, "timed_out": False, "error_code": "invalid_json",
                    "error": "invalid_json", "rtt_ms": rtt_ms}
        try:
            choices = parsed["choices"]
            message = choices[0]["message"]
            content = message["content"]
        except (KeyError, IndexError, TypeError):
            return {"ok": False, "timed_out": False, "error_code": "invalid_response",
                    "error": "invalid_response", "rtt_ms": rtt_ms}
        usage = parsed.get("usage") if isinstance(parsed, dict) else None
        return {"ok": True, "content": content, "usage": usage, "rtt_ms": rtt_ms,
                "timed_out": False, "model": parsed.get("model")}


def _usage_tokens(usage: Any, fallback_input_chars: int, fallback_output_chars: int) -> Tuple[int, int]:
    input_tokens = output_tokens = None
    if isinstance(usage, dict):
        for key in ("total_input_tokens", "input_tokens", "prompt_tokens"):
            if _is_int(usage.get(key)):
                input_tokens = int(usage[key])
                break
        for key in ("total_output_tokens", "output_tokens", "completion_tokens"):
            if _is_int(usage.get(key)):
                output_tokens = int(usage[key])
                break
    if input_tokens is None:
        input_tokens = max(1, int(math.ceil(max(0, fallback_input_chars) / 4.0)))
    if output_tokens is None:
        output_tokens = max(0, int(math.ceil(max(0, fallback_output_chars) / 4.0)))
    return input_tokens, output_tokens


def _pricing_for(spec: AgentSpec) -> Tuple[float, float]:
    default_in, default_out = DEFAULT_PRICING_USD_PER_MILLION.get(
        spec.kind, (0.10, 0.0)
    )
    in_rate = default_in if spec.input_usd_per_million is None else float(spec.input_usd_per_million)
    out_rate = default_out if spec.output_usd_per_million is None else float(spec.output_usd_per_million)
    return in_rate, out_rate


# ---------------------------------------------------------------------------
# Fixed-size rolling tactical memory
# ---------------------------------------------------------------------------

class TacticalMemory:
    """Bounded ring buffer of concise match events for model prompts."""

    def __init__(self, maxlen: int = MEMORY_MAX_EVENTS,
                 max_chars: int = MEMORY_MAX_CHARS) -> None:
        self.maxlen = int(maxlen)
        self.max_chars = int(max_chars)
        self.events: Deque[str] = deque(maxlen=self.maxlen)

    def record(self, event: Any) -> None:
        text = " ".join(str(event).split())
        if not text:
            return
        if len(text) > 120:
            text = text[:117] + "..."
        self.events.append(text)

    def clear(self) -> None:
        self.events.clear()

    def __len__(self) -> int:
        return len(self.events)

    def snapshot(self) -> List[str]:
        return list(self.events)

    def format(self) -> str:
        lines = ["MEMORY:"]
        if not self.events:
            lines.append("- none yet")
        else:
            for event in self.events:
                lines.append("- " + event)
        text = "\n".join(lines)
        if len(text) > self.max_chars:
            text = text[: self.max_chars - 3].rstrip() + "..."
        return text


# ---------------------------------------------------------------------------
# Decision payload builders
# ---------------------------------------------------------------------------

def _history_snapshot(sample: Dict[str, Any], history: Optional[Sequence[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
    if not history:
        return None
    return list(history)


def build_context_for_request(
    sample: Dict[str, Any], team: int, home_attack: str,
    history: Optional[Sequence[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    try:
        return dm.build_context(sample, team, home_attack, history=history)
    except Exception:
        return None


def legal_intents_for_context(context: Dict[str, Any]) -> List[str]:
    if not isinstance(context, dict):
        return ["hold"]
    if context.get("keeper_pose"):
        out = ["short_pass", "lob_pass", "clear", "hold", "rush_keeper"]
    elif context.get("defending_close"):
        out = ["standing_tackle", "contain", "jockey", "switch_defender", "chase"]
    elif context.get("carrying"):
        out = [
            "carry", "sprint", "shield", "street_control", "flick_up",
            "skill_ball_roll", "skill_roulette", "give_and_go", "tactics",
        ]
        if context.get("pass_candidates"):
            out.extend(["short_pass", "through_pass", "flair_pass"])
        if context.get("shot_ready"):
            out.extend(["shoot", "flair_shot"])
    else:
        out = ["chase", "contain", "jockey", "standing_tackle", "switch_defender", "rush_keeper"]
    if len(out) < 2:
        out.extend(["carry", "shield"])
    return out


def _catalog_description(name: str) -> str:
    for item in get_action_catalog():
        if item["name"] == name:
            return item["description"]
    return name + " football action."


def _decision2_focused_intents(context: Dict[str, Any], legal: List[str]) -> Tuple[List[str], str]:
    """Select a sharp, situation-specific choice set to prevent carry-only bias."""
    situation = str(context.get("situation") or "")
    has_pass = bool(context.get("pass_candidates"))
    shot_ready = bool(context.get("shot_ready"))
    if situation == "shooting_zone" or shot_ready:
        preferred = ["shoot", "flair_shot", "short_pass", "skill_ball_roll", "carry"]
        instructions = (
            "Inside shooting range (shot_ready=true). Strongly prefer shoot or "
            "flair_shot to finish when the lane is playable; pass to an open "
            "teammate or use skill_ball_roll only if a defender blocks the shot."
        )
    elif situation == "pressured_carry":
        preferred = [
            "short_pass", "give_and_go", "through_pass", "skill_ball_roll",
            "street_control", "shield", "carry",
        ]
        instructions = (
            "Under close defensive pressure. Prefer quick passing (short_pass, "
            "give_and_go, through_pass) or beating/shielding the defender "
            "(skill_ball_roll, street_control, shield) rather than running into them."
        )
    elif situation == "open_attack" and has_pass:
        preferred = [
            "short_pass", "through_pass", "give_and_go", "carry",
            "sprint", "skill_ball_roll", "street_control",
        ]
        instructions = (
            "Open attack with teammates available. Prefer sharp short_pass, "
            "through_pass or give_and_go to advance the ball quickly; use carry, "
            "sprint or skill_ball_roll when space ahead is clear."
        )
    elif situation == "open_attack":
        preferred = ["carry", "sprint", "skill_ball_roll", "street_control", "shield"]
        instructions = (
            "Open attack with no immediate forward pass. Advance into space with "
            "carry/sprint or create separation with skill_ball_roll/street_control."
        )
    elif situation == "keeper_hold":
        preferred = ["short_pass", "lob_pass", "clear", "hold"]
        instructions = (
            "Goalkeeper holds the ball. Distribute cleanly with short_pass or "
            "lob_pass to an open teammate; clear only under immediate danger."
        )
    elif situation == "defending_tackle":
        preferred = ["standing_tackle", "jockey", "contain", "switch_defender", "chase"]
        instructions = (
            "Close to opposing ball carrier. Prefer standing_tackle when within "
            "reach, or jockey/contain to block the shooting lane."
        )
    else:
        preferred = ["chase", "jockey", "contain", "switch_defender", "standing_tackle"]
        instructions = (
            "Choose the best immediate high-level football intent for the "
            "active player in this state."
        )
    focused = [name for name in preferred if name in legal]
    if len(focused) < 2:
        focused = list(legal)
    return focused, instructions


def build_decision2_questions(context: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    legal = legal_intents_for_context(context)
    focused, primary_instructions = _decision2_focused_intents(context, legal)
    primary_criteria = {name: _catalog_description(name) for name in focused}
    if len(primary_criteria) < 2:
        primary_criteria["carry"] = _catalog_description("carry")
    fallback_options = [name for name in focused if name not in ("hold",)]
    if len(fallback_options) < 2:
        fallback_options = list(primary_criteria.keys())
    fallback_criteria = {name: _catalog_description(name) for name in fallback_options[:8]}
    if len(fallback_criteria) < 2:
        fallback_criteria["shield"] = _catalog_description("shield")
    target_criteria: Dict[str, str] = {
        "best": "Best open teammate according to the current tactical state.",
    }
    candidates = list(context.get("pass_candidates") or [])
    teammates = list(context.get("teammates") or [])
    active_slot = (context.get("active") or {}).get("slot")
    slots: List[int] = []
    for slot in candidates:
        if slot not in slots:
            slots.append(int(slot))
    for mate in teammates:
        slot = mate.get("slot")
        if slot is not None and slot != active_slot and slot not in slots:
            slots.append(int(slot))
    if not slots:
        target_criteria["none"] = "No forward pass target is currently open."
    for slot in slots[:6]:
        target_criteria["slot_" + str(slot)] = (
            "Teammate slot " + str(slot) + " in the current attacking shape."
        )
    if len(target_criteria) < 2:
        target_criteria["none"] = "No forward pass target is currently open."
    questions: Dict[str, Dict[str, Any]] = {
        "has_control": {
            "type": "noul",
            "instructions": (
                "Does our team clearly control the ball now, so a controlled "
                "possession action is available?"
            ),
        },
        "primary_intent": {
            "type": "choice",
            "instructions": primary_instructions,
            "criteria": primary_criteria,
        },
        "pass_target": {
            "type": "choice",
            "instructions": (
                "If the primary intent passes, which teammate slot is the best "
                "target? Choose best when unsure."
            ),
            "criteria": target_criteria,
        },
        "if_closed": {
            "type": "choice",
            "instructions": (
                "If the primary intent or pass target closes before execution, "
                "which fallback intent is safest?"
            ),
            "criteria": fallback_criteria,
        },
        "risk_score": {
            "type": "score",
            "instructions": "Rate the turnover risk of acting immediately.",
            "criteria": [
                "Safe: low pressure and clean lane.",
                "Moderate: contested but playable.",
                "High: defender close or lane closing.",
                "Severe: likely turnover if forced.",
            ],
        },
    }
    dm.validate_questions(questions)
    return questions


def build_decision2_input(
    sample: Dict[str, Any], team: int, home_attack: str,
    history: Optional[Sequence[Dict[str, Any]]] = None,
    memory: Optional[str] = None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    context = build_context_for_request(sample, team, home_attack, history=history)
    if context is None:
        return None, None, "invalid_context"
    try:
        ascii_pitch = dm.format_ascii_pitch(context)
    except Exception:
        return None, None, "format_failed"
    ball = context["ball"]
    active = context["active"]
    legal = legal_intents_for_context(context)
    pass_slots = list(context.get("pass_candidates") or [])
    footer = [
        "LEGAL_INTENTS: " + ",".join(legal) + " | PASS_TARGETS: "
        + (",".join("slot_" + str(s) for s in pass_slots) if pass_slots else "none")
        + " | OPEN_TARGET: " + (
            "slot " + str(context.get("open_target"))
            if context.get("open_target") is not None else "none"
        ),
        "BALL: fwd=" + str(ball.get("fwd")) + " lat=" + str(ball.get("lat"))
        + " h=" + str(ball.get("h")) + " vel=(" + str(ball.get("vel_fwd")) + ","
        + str(ball.get("vel_lat")) + "," + str(ball.get("vel_h")) + ") speed="
        + str(ball.get("speed")),
        "ACTIVE: slot=" + str(active.get("slot")) + " fwd=" + str(active.get("fwd"))
        + " lat=" + str(active.get("lat")) + " to_ball=" + str(active.get("to_ball"))
        + " nearest_def=" + str(active.get("nearest_def")) + " goal_dist="
        + str(context.get("goal_distance")),
        "STATE: situation=" + str(context.get("situation")) + " carrying="
        + str(context.get("carrying")) + " keeper=" + str(context.get("keeper_pose"))
        + " defending=" + str(context.get("defending_close")) + " shot_ready="
        + str(context.get("shot_ready")) + " score=" + str(context["score"].get("us"))
        + "-" + str(context["score"].get("opp")) + " clock=" + str(context.get("clock")),
    ]
    memory_block = memory if memory is not None else TacticalMemory().format()
    input_text = ascii_pitch + "\n" + "\n".join(
        "F" + str(index + 1) + " " + line for index, line in enumerate(footer)
    ) + "\n" + memory_block
    return input_text, context, None


def build_llm_user_prompt(
    sample: Dict[str, Any], team: int, home_attack: str,
    history: Optional[Sequence[Dict[str, Any]]] = None,
    memory: Optional[str] = None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    context = build_context_for_request(sample, team, home_attack, history=history)
    if context is None:
        return None, None, "invalid_context"
    try:
        body = dm.format_tactical_text(context)
    except Exception:
        return None, None, "format_failed"
    legal = legal_intents_for_context(context)
    pass_slots = [int(s) for s in (context.get("pass_candidates") or [])]
    memory_block = memory if memory is not None else TacticalMemory().format()
    prompt = (
        body + "\n"
        + "LEGAL_INTENTS: " + ",".join(legal) + " | PASS_TARGETS: "
        + (",".join(str(s) for s in pass_slots) if pass_slots else "none") + "\n"
        + memory_block + "\n"
        + "Reply with one compact JSON object and no markdown fences. ALWAYS output "
        + "a 2-to-3 step conditional micro-plan: "
        + '{"ttl_ms":2200,"steps":['
        + '{"intent":<legal_intent>,"target_slot":<int|null>,'
        + '"until":"ball_released","max_ticks":6},'
        + '{"intent":<legal_intent>,"if":"shot_open","corner":"top",'
        + '"else":{"intent":<legal_intent>,"target_slot":<int|null>},'
        + '"until":"done","max_ticks":8}],'
        + '"cancel_on":["turnover","stoppage","score_changed"]} '
        + "using only LEGAL_INTENTS and PASS_TARGETS from this state. "
        + "Valid 'if' conditions ONLY: shot_open, lane_open, under_pressure, carrying, defending, always. "
        + "Tactics: when shot_ready=True (goal_dist<=34), include shoot or flair_shot right away — do NOT dribble into the goalkeeper; "
        + "when teammates are open, combine short_pass/give_and_go/through_pass instead of solo carrying. "
        + "Single-intent fallback only if a plan is impossible: "
        + '{"intent":<legal_intent>,"if_closed":<legal_intent>,'
        + '"ttl_ms":<' + str(MIN_INTENT_TTL_MS) + ".." + str(MAX_INTENT_TTL_MS) + ">}."
    )
    return prompt, context, None


# ---------------------------------------------------------------------------
# RTT EWMA + p95 circuit breaker (A5-style)
# ---------------------------------------------------------------------------

class RTTCircuitBreaker:
    STATE_NOMINAL = "NOMINAL"
    STATE_ELEVATED = "ELEVATED"
    STATE_DEGRADED = "DEGRADED"
    STATE_OPEN = "OPEN_BREAKER"

    def __init__(
        self,
        window_size: int = 32,
        alpha: float = 0.20,
        initial_ewma_ms: float = 120.0,
        elevated_ewma_ms: float = 250.0,
        elevated_p95_ms: float = 450.0,
        degraded_ewma_ms: float = 350.0,
        degraded_p95_ms: float = 550.0,
        breaker_ewma_ms: float = 700.0,
        consecutive_timeout_limit: int = 3,
        breaker_cooldown_s: float = 1.5,
        healthy_probe_target: int = 2,
        healthy_rtt_ms: float = 300.0,
    ) -> None:
        self.window: Deque[float] = deque(maxlen=window_size)
        self.alpha = float(alpha)
        self.ewma_ms = float(initial_ewma_ms)
        self.elevated_ewma_ms = float(elevated_ewma_ms)
        self.elevated_p95_ms = float(elevated_p95_ms)
        self.degraded_ewma_ms = float(degraded_ewma_ms)
        self.degraded_p95_ms = float(degraded_p95_ms)
        self.breaker_ewma_ms = float(breaker_ewma_ms)
        self.consecutive_timeout_limit = int(consecutive_timeout_limit)
        self.breaker_cooldown_s = float(breaker_cooldown_s)
        self.healthy_probe_target = int(healthy_probe_target)
        self.healthy_rtt_ms = float(healthy_rtt_ms)
        self.state = self.STATE_NOMINAL
        self.consecutive_timeouts = 0
        self.consecutive_healthy = 0
        self.breaker_opened_s: Optional[float] = None
        self.probe_in_flight = False
        self.transitions: List[Dict[str, Any]] = []

    def p95_ms(self) -> float:
        if not self.window:
            return self.ewma_ms
        ordered = sorted(self.window)
        index = max(0, min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1))
        return float(ordered[index])

    def _set_state(self, state: str, now_s: float) -> None:
        if state != self.state:
            self.transitions.append({"t_s": round(now_s, 3), "from": self.state, "to": state})
            self.state = state
            if state == self.STATE_OPEN:
                self.breaker_opened_s = now_s
                self.consecutive_healthy = 0
                self.probe_in_flight = False

    def record(self, rtt_ms: float, now_s: float, timed_out: bool = False) -> None:
        rtt = max(0.0, float(rtt_ms))
        self.window.append(rtt)
        self.ewma_ms = self.alpha * rtt + (1.0 - self.alpha) * self.ewma_ms
        p95 = self.p95_ms()
        if timed_out:
            self.consecutive_timeouts += 1
            self.consecutive_healthy = 0
        else:
            self.consecutive_timeouts = 0
            if rtt <= self.healthy_rtt_ms:
                self.consecutive_healthy += 1
            else:
                self.consecutive_healthy = 0
        if self.state == self.STATE_OPEN:
            self.probe_in_flight = False
            if (not timed_out and rtt <= self.healthy_rtt_ms
                    and self.consecutive_healthy >= self.healthy_probe_target):
                next_state = (self.STATE_ELEVATED if p95 > self.elevated_p95_ms
                              else self.STATE_NOMINAL)
                self._set_state(next_state, now_s)
            else:
                self.breaker_opened_s = now_s
            return
        if (self.consecutive_timeouts >= self.consecutive_timeout_limit
                or self.ewma_ms > self.breaker_ewma_ms):
            self._set_state(self.STATE_OPEN, now_s)
        elif self.ewma_ms > self.degraded_ewma_ms or p95 > self.degraded_p95_ms:
            self._set_state(self.STATE_DEGRADED, now_s)
        elif self.ewma_ms > self.elevated_ewma_ms or p95 > self.elevated_p95_ms:
            self._set_state(self.STATE_ELEVATED, now_s)
        else:
            self._set_state(self.STATE_NOMINAL, now_s)

    def allow(self, now_s: float, high_leverage: bool = False) -> Tuple[bool, str]:
        if self.state == self.STATE_OPEN:
            opened = self.breaker_opened_s if self.breaker_opened_s is not None else now_s
            if now_s - opened >= self.breaker_cooldown_s and not self.probe_in_flight:
                self.probe_in_flight = True
                return True, "half_open_probe"
            return False, "breaker_open"
        if self.state == self.STATE_DEGRADED and not high_leverage:
            return False, "degraded_shed"
        if self.state == self.STATE_ELEVATED and not high_leverage:
            return False, "elevated_shed"
        return True, "ok"


# ---------------------------------------------------------------------------
# Async worker: 1 in-flight + size-1 pending coalescing
# ---------------------------------------------------------------------------

class _Tier2Worker:
    def __init__(self, executor: Callable[["Tier2Request"], Dict[str, Any]]) -> None:
        self._executor = executor
        self._cond = threading.Condition()
        self._running = True
        self._in_flight: Optional["Tier2Request"] = None
        self._pending: Optional["Tier2Request"] = None
        self._completed: Optional[Dict[str, Any]] = None
        self.submitted = 0
        self.executed = 0
        self.coalesced = 0
        self.pending_created = 0
        self.completion_dropped = 0
        self._retired: List[Tuple[int, str]] = []
        self._thread = threading.Thread(
            target=self._run, name="restreet-tier2-worker", daemon=True
        )
        self._thread.start()

    def submit(self, request: "Tier2Request") -> Tuple[bool, str]:
        with self._cond:
            if not self._running:
                return False, "closed"
            if self._in_flight is None and self._pending is None:
                self._pending = request
                self.submitted += 1
                self._cond.notify()
                return True, "accepted"
            if self._pending is not None:
                self._retired.append((self._pending.request_id, "coalesced"))
                self.coalesced += 1
            else:
                self.pending_created += 1
            self._pending = request
            self.submitted += 1
            self._cond.notify()
            return True, "pending"

    def _run(self) -> None:
        while True:
            with self._cond:
                while (self._running and self._in_flight is None
                       and self._pending is None):
                    self._cond.wait()
                if not self._running:
                    return
                if self._in_flight is not None:
                    continue
                request = self._pending
                self._pending = None
                self._in_flight = request
                self.executed += 1
            assert request is not None
            try:
                result = self._executor(request)
            except Exception as exc:  # never kill the worker thread
                result = {
                    "ok": False,
                    "request_id": request.request_id,
                    "timed_out": False,
                    "error_code": "worker_exception",
                    "error": type(exc).__name__ + ": " + str(exc),
                    "rtt_ms": 0.0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                }
            with self._cond:
                self._in_flight = None
                if self._completed is None:
                    self._completed = result
                else:
                    self._retired.append((self._completed["request_id"], "completion_dropped"))
                    self.completion_dropped += 1
                    self._completed = result
                self._cond.notify_all()

    def drain_retired(self) -> List[Tuple[int, str]]:
        with self._cond:
            retired, self._retired = self._retired, []
            return retired

    def poll(self) -> Optional[Dict[str, Any]]:
        with self._cond:
            result = self._completed
            self._completed = None
            return result

    def close(self, wait: bool = True) -> None:
        with self._cond:
            self._running = False
            self._pending = None
            self._cond.notify_all()
        if wait and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)


@dataclass
class Tier2Request:
    request_id: int
    seq: Any
    team: int
    side: str
    actor: int
    score: Tuple[int, int]
    phase: int
    situation: str
    pressure: str
    possession_bucket: str
    trigger: str
    sent_mono: float
    deadline_mono: float
    ttl_ms: int
    sample: Dict[str, Any]
    history: List[Dict[str, Any]]
    home_attack: str
    legal_intents: Tuple[str, ...]
    memory: str = ""


@dataclass
class ActiveIntent:
    request_id: int
    seq: Any
    actor: int
    score: Tuple[int, int]
    possession_bucket: str
    intent: str
    target_slot: Optional[int]
    corner: Optional[str]
    skill: Optional[str]
    if_closed: str
    ttl_ms: int
    accepted_mono: float
    expires_mono: float
    source: str
    if_closed_used: bool = False
    fallback_reason: Optional[str] = None


@dataclass
class ActivePlan:
    request_id: int
    seq: Any
    actor: int
    score: Tuple[int, int]
    possession_bucket: str
    steps: List[PlanStep]
    cancel_on: Tuple[str, ...]
    ttl_ms: int
    accepted_mono: float
    expires_mono: float
    source: str
    step_idx: int = 0
    step_ticks: int = 0
    step_released: bool = False
    step_branch_taken: bool = False
    step_saw_carrying: bool = False


# ---------------------------------------------------------------------------
# Local baseline policies
# ---------------------------------------------------------------------------

class RulePolicy:
    """Deterministic local rule policy built on decision_model's baseline."""

    ACTION_TO_PRIMITIVE = {
        "pass": "short_pass",
        "keeper_pass": "short_pass",
        "shoot": "shoot",
        "carry": "carry",
        "shield": "shield",
        "tackle": "standing_tackle",
        "contain": "contain",
        "clear": "clear",
        "hold": "hold",
        "chase": "chase",
    }

    def choose_action(
        self, sample: Dict[str, Any], team: int, home_attack: str,
        flip_z: bool, step: int,
    ) -> Tuple[Dict[str, Any], str]:
        context = dm.build_context(sample, team, home_attack)
        base = dm.baseline_decision(context)
        answers: Dict[str, Any] = {
            "action": {"type": "choice", "choice": base["action"], "confidence": 1.0}
        }
        if base.get("target_slot") is not None:
            answers["pass_target"] = {
                "type": "choice",
                "choice": "slot_" + str(base["target_slot"]),
                "confidence": 1.0,
            }
        controller = dm.assemble_controller_action(
            answers, context, home_attack, flip_z
        )
        action = normalize_action({
            "lx": controller.get("lx", 0.0),
            "ly": controller.get("ly", 0.0),
            "lt": controller.get("lt", 0.0),
            "rt": controller.get("rt", 0.0),
            "buttons": controller.get("buttons", ""),
        })
        primitive = self.ACTION_TO_PRIMITIVE.get(base["action"], "hold")
        return action, primitive


PREDICTIVE_MODE_TO_PRIMITIVE = {
    "tackle": "standing_tackle",
    "keeper_pass": "short_pass",
    "keeper_hold": "hold",
    "pass": "short_pass",
    "shot": "shoot",
    "carry": "carry",
    "chase": "chase",
    "pre_aim": "carry",
}


# ---------------------------------------------------------------------------
# Control-showcase deterministic diagnostic sequence
# ---------------------------------------------------------------------------

SHOWCASE_STEPS: Tuple[Tuple[str, int], ...] = (
    ("movement", 3),
    ("sprint", 4),
    ("short_pass", 2),
    ("through_pass", 2),
    ("lob_pass", 2),
    ("flair_pass", 2),
    ("give_and_go", 2),
    ("street_control", 4),
    ("shoot", 2),
    ("flair_shot", 2),
    ("flick_up", 2),
    ("skill_ball_roll", 4),
    ("skill_roulette", 4),
    ("jockey", 4),
    ("contain", 3),
    ("standing_tackle", 2),
    ("switch_defender", 2),
    ("rush_keeper", 6),
    ("tactics", 4),
)
SHOWCASE_CYCLE_TICKS = sum(ticks for _name, ticks in SHOWCASE_STEPS)


# ---------------------------------------------------------------------------
# Two-tier agent
# ---------------------------------------------------------------------------

STALE_DROP_REASONS = {
    "timeout", "expired", "stale_telemetry", "actor_changed", "score_changed",
    "turnover", "phase_blocked", "paused", "stale", "no_control",
}


class TwoTierAgent:
    """One match team's policy: non-blocking local Tier 1 + async Tier 2."""

    def __init__(
        self,
        team: int,
        spec: AgentSpec,
        task: Optional[MatchTaskSpec] = None,
        side: Optional[str] = None,
        home_attack: str = "left",
        flip_z: bool = False,
        tier2_executor: Optional[Callable[[Tier2Request], Dict[str, Any]]] = None,
    ) -> None:
        if team not in (0, 1):
            raise ValueError("team must be 0 or 1")
        self.team = int(team)
        self.spec = spec.validate()
        self.kind = self.spec.kind
        self.side = side or ("home" if team == 0 else "away")
        self.home_attack = home_attack
        self.flip_z = bool(flip_z)
        if task is None:
            if self.kind == "cpu":
                task = MatchTaskSpec(
                    mode="ai-vs-cpu",
                    home_agent=AgentSpec(kind="predictive"),
                    away_agent=self.spec,
                )
            elif self.kind == "human":
                task = MatchTaskSpec(
                    mode="human-vs-ai",
                    home_agent=self.spec if team == 0 else AgentSpec(kind="human"),
                    away_agent=self.spec if team == 1 else AgentSpec(kind="predictive"),
                )
            else:
                task = MatchTaskSpec(
                    mode="ai-vs-ai",
                    home_agent=self.spec if team == 0 else AgentSpec(kind="predictive"),
                    away_agent=self.spec if team == 1 else AgentSpec(kind="predictive"),
                )
            task.validate()
        self.task = task
        self._predictive = pc.PredictiveController()
        self._rule = RulePolicy() if self.kind == "rule" else None
        self._tier2_executor_override = tier2_executor
        self._decision2_client: Optional[Decision2Client] = None
        self._llm_client: Optional[OpenAIChatClient] = None
        self._worker: Optional[_Tier2Worker] = None
        if self.kind == "decision2":
            self._decision2_client = Decision2Client(self.spec)
            self._worker = _Tier2Worker(self._execute_tier2)
        elif self.kind == "llm":
            self._llm_client = OpenAIChatClient(self.spec)
            self._worker = _Tier2Worker(self._execute_tier2)
        self._breaker = self._build_breaker_for_kind(self.kind)
        self._charge_key: Optional[Tuple[str, str]] = None
        self._charge_ticks: int = 0
        self._charge_cooldown: int = 0
        self._skill_step: int = 0
        self._last_skill_name: Optional[str] = None
        self._last_release_completed: bool = False
        self._history: Deque[Dict[str, Any]] = deque(maxlen=3)
        self._warmup_prompt = ""
        self.warmup_info: Dict[str, Any] = {"built": False, "cached": False, "build_ms": 0.0,
                                            "prompt_chars": 0, "rules_version": RULES_VERSION}
        self.tick_index = 0
        self._next_request_id = 1
        self._request_meta: Dict[int, Tier2Request] = {}
        self.trace: Optional[Callable[[Dict[str, Any]], None]] = None
        self._active_intent: Optional[ActiveIntent] = None
        self._active_plan: Optional[ActivePlan] = None
        self.memory = TacticalMemory(maxlen=MEMORY_MAX_EVENTS, max_chars=MEMORY_MAX_CHARS)
        self._mem_attempted: Optional[int] = None
        self._mem_completed: Optional[int] = None
        self._mem_score: Optional[Tuple[int, int]] = None
        self._mem_bucket: Optional[str] = None
        self._mem_last_primitive: Optional[str] = None
        self._last_tier2_send: Optional[float] = None
        self._last_tier2_attempt: Optional[float] = None
        self._last_trigger_key: Any = None
        self._rate_limit_until_mono: float = 0.0
        self._consecutive_429: int = 0
        self._showcase_idx = -1
        self._showcase_remaining = 0
        self._showcase_name = "movement"
        self._showcase_step_index = 0
        self._last_primitive: Optional[str] = None
        self.primitives_fired: Counter = Counter()
        self.tier1_ms: List[float] = []
        self.reflex_ms: List[float] = []
        self.rtts_ms: List[float] = []
        self.rtt_total = 0.0
        self.rtt_p50_ms = 0.0
        self.rtt_p95_ms = 0.0
        self.rtt_max_ms = 0.0
        self.tier2_calls = 0
        self.tier2_responses = 0
        self.tier2_accepted = 0
        self.tier2_rejected = 0
        self.tier2_stale_dropped = 0
        self.tier2_if_closed = 0
        self.tier2_drop_reasons: Counter = Counter()
        self.tier2_shed = 0
        self.tier2_shed_reasons: Counter = Counter()
        self.tier2_input_tokens = 0
        self.tier2_output_tokens = 0
        self.tier2_cost_usd = 0.0
        self.tier1_fallback_ticks = 0
        self.tier1_model_ticks = 0
        self.tier2_plans_accepted = 0
        self.tier2_plan_steps_executed = 0
        self.tier2_plan_branches_taken = 0
        self.tier2_active_invalidations = 0
        self.tier2_invalidation_reasons: Counter = Counter()
        self._last_worker_metrics: Dict[str, int] = {
            "executed": 0, "submitted": 0, "coalesced": 0,
            "pending_created": 0, "completion_dropped": 0,
        }

    # ---- lifecycle -------------------------------------------------------
    @staticmethod
    def _build_breaker_for_kind(kind: str) -> RTTCircuitBreaker:
        """Calibrate RTT breaker thresholds per backend latency class."""
        if kind == "llm":
            return RTTCircuitBreaker(
                initial_ewma_ms=650.0,
                elevated_ewma_ms=1400.0,
                elevated_p95_ms=2200.0,
                degraded_ewma_ms=2200.0,
                degraded_p95_ms=3500.0,
                breaker_ewma_ms=4000.0,
                breaker_cooldown_s=2.0,
                healthy_probe_target=2,
                healthy_rtt_ms=1500.0,
            )
        if kind == "decision2":
            return RTTCircuitBreaker(
                initial_ewma_ms=250.0,
                elevated_ewma_ms=500.0,
                elevated_p95_ms=800.0,
                degraded_ewma_ms=850.0,
                degraded_p95_ms=1400.0,
                breaker_ewma_ms=2000.0,
                breaker_cooldown_s=1.5,
                healthy_probe_target=2,
                healthy_rtt_ms=600.0,
            )
        return RTTCircuitBreaker()

    def _reset_charge_state(self) -> None:
        self._charge_key = None
        self._charge_ticks = 0
        self._charge_cooldown = 0
        self._skill_step = 0
        self._last_skill_name = None
        self._last_release_completed = False

    def _apply_charge_release_edge(
        self, action: Dict[str, Any], primitive: str
    ) -> Dict[str, Any]:
        """Enforce crisp charge -> release button edges at 20 Hz.

        In FIFA Street, shooting (B) and passing (A/Y/X) charge while held and
        fire on button release. Holding a button across consecutive ticks without
        a release edge causes the ball carrier to walk straight into the keeper.
        """
        self._last_release_completed = False
        btns = str(action.get("buttons") or "")
        # Track heading-relative skill arc step counter cleanly.
        if primitive in ("skill_ball_roll", "skill_roulette"):
            if self._last_skill_name != primitive:
                self._last_skill_name = primitive
                self._skill_step = 0
            else:
                self._skill_step += 1
        else:
            self._last_skill_name = None
            self._skill_step = 0

        target_ticks = CHARGE_RELEASE_TICKS.get(primitive)
        if target_ticks is None or not btns:
            self._charge_key = None
            self._charge_ticks = 0
            if self._charge_cooldown > 0:
                self._charge_cooldown -= 1
            return action

        key = (primitive, btns)
        if self._charge_key != key:
            self._charge_key = key
            self._charge_ticks = 0
            self._charge_cooldown = 0

        if self._charge_cooldown > 0:
            self._charge_cooldown -= 1
            released = dict(action)
            released["buttons"] = ""
            if primitive in ("shoot", "flair_shot"):
                released["rt"] = 0.0
            return released

        self._charge_ticks += 1
        if self._charge_ticks <= target_ticks:
            out = dict(action)
            if primitive in ("shoot", "flair_shot"):
                out["rt"] = 0.0
            return out

        # Charge target reached: emit explicit release tick so the game fires!
        self._charge_ticks = 0
        self._charge_cooldown = CHARGE_RELEASE_COOLDOWN_TICKS
        self._last_release_completed = True
        released = dict(action)
        released["buttons"] = ""
        if primitive in ("shoot", "flair_shot"):
            released["rt"] = 0.0
        return released

    @property
    def warmup_built(self) -> bool:
        return bool(self.warmup_info.get("built"))

    def warm_up(self, home_attack: Optional[str] = None) -> Dict[str, Any]:
        if home_attack in ("left", "right"):
            self.home_attack = home_attack
        if self.warmup_info.get("built"):
            return dict(self.warmup_info)
        started = time.perf_counter()
        prompt, cached = get_warmup_prompt(
            self.task, side=self.side, home_attack=self.home_attack
        )
        self._warmup_prompt = prompt
        self.warmup_info = {
            "built": True,
            "cached": bool(cached),
            "build_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "prompt_chars": len(prompt),
            "rules_version": RULES_VERSION,
            "catalog_source": action_catalog_source(),
        }
        self._predictive.reset()
        return dict(self.warmup_info)

    def _worker_metrics(self) -> Dict[str, int]:
        if self._worker is not None:
            return {
                "executed": self._worker.executed,
                "submitted": self._worker.submitted,
                "coalesced": self._worker.coalesced,
                "pending_created": self._worker.pending_created,
                "completion_dropped": self._worker.completion_dropped,
            }
        return dict(self._last_worker_metrics)

    def _retire_requests(self, closing: bool = False) -> None:
        # Keep disk IO on the controller thread, outside the worker lock.
        for request_id, reason in self._worker.drain_retired():
            self._request_meta.pop(request_id, None)
            if self.trace:
                self.trace({"event": "model_result", "side": self.side,
                            "request_id": request_id, "status": reason})
        if closing:
            if self.trace:
                for request_id in self._request_meta:
                    self.trace({"event": "model_result", "side": self.side,
                                "request_id": request_id, "status": "unconsumed"})
            self._request_meta.clear()

    def close(self) -> None:
        if self._worker is not None:
            self._worker.close()
            self._retire_requests(closing=True)
            self._last_worker_metrics = {
                "executed": self._worker.executed,
                "submitted": self._worker.submitted,
                "coalesced": self._worker.coalesced,
                "pending_created": self._worker.pending_created,
                "completion_dropped": self._worker.completion_dropped,
            }
            self._worker = None
        if self._decision2_client is not None:
            self._decision2_client.close()
        if self._llm_client is not None:
            self._llm_client.close()

    def __enter__(self) -> "TwoTierAgent":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    # ---- tier 2 worker execution ----------------------------------------
    def _execute_tier2(self, request: Tier2Request) -> Dict[str, Any]:
        started = time.perf_counter()
        if self._tier2_executor_override is not None:
            try:
                raw = self._tier2_executor_override(request)
            except Exception as exc:
                return {
                    "ok": False, "request_id": request.request_id,
                    "timed_out": False, "error_code": "exception",
                    "error": _sanitize_error(type(exc).__name__ + ": " + str(exc), None),
                    "rtt_ms": 0.0, "input_tokens": 0, "output_tokens": 0,
                    "cost_usd": 0.0,
                }
            result = dict(raw) if isinstance(raw, dict) else {
                "ok": False, "error_code": "invalid_worker_result",
                "error": "invalid_worker_result", "rtt_ms": 0.0,
            }
            if self.spec.artificial_latency_ms > 0:
                time.sleep(self.spec.artificial_latency_ms / 1000.0)
                result["rtt_ms"] = float(result.get("rtt_ms", 0.0)) + self.spec.artificial_latency_ms
            if result.get("decision") is not None and isinstance(result["decision"], ModelDecision):
                result["decision"] = result["decision"].to_dict()
            result.setdefault("request_id", request.request_id)
            result.setdefault("timed_out", False)
            result.setdefault("input_tokens", 0)
            result.setdefault("output_tokens", 0)
            result.setdefault("cost_usd", 0.0)
            result.setdefault("rtt_ms", (time.perf_counter() - started) * 1000.0)
            return result
        if self.kind == "decision2":
            return self._execute_decision2(request)
        if self.kind == "llm":
            return self._execute_llm(request)
        return {
            "ok": False, "request_id": request.request_id, "timed_out": False,
            "error_code": "unsupported_kind", "error": "unsupported_kind",
            "rtt_ms": 0.0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
        }

    def _finalize_usage(self, spec: AgentSpec, usage: Any, input_chars: int,
                        output_chars: int) -> Tuple[int, int, float]:
        input_tokens, output_tokens = _usage_tokens(usage, input_chars, output_chars)
        in_rate, out_rate = _pricing_for(spec)
        cost = (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0
        return input_tokens, output_tokens, cost

    def _execute_decision2(self, request: Tier2Request) -> Dict[str, Any]:
        assert self._decision2_client is not None
        input_text, context, error = build_decision2_input(
            request.sample, request.team, request.home_attack,
            history=request.history,
            memory=request.memory or self.memory.format(),
        )
        if error is not None or input_text is None or context is None:
            return {
                "ok": False, "request_id": request.request_id, "timed_out": False,
                "error_code": error or "invalid_context", "error": error or "invalid_context",
                "rtt_ms": 0.0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
            }
        questions = build_decision2_questions(context)
        response = self._decision2_client.create(input_text, questions)
        rtt_ms = float(response.get("rtt_ms", 0.0))
        if self.spec.artificial_latency_ms > 0:
            time.sleep(self.spec.artificial_latency_ms / 1000.0)
            rtt_ms += self.spec.artificial_latency_ms
            response["rtt_ms"] = rtt_ms
        if not response.get("ok"):
            return {
                "ok": False, "request_id": request.request_id,
                "timed_out": bool(response.get("timed_out")),
                "error_code": response.get("error_code", "request_failed"),
                "error": response.get("error", "request_failed"),
                "rtt_ms": rtt_ms,
                "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
            }
        try:
            decision = parse_decision2_body(response.get("body"), self.spec)
        except ValueError as exc:
            code = str(exc) or "invalid_response"
            input_tokens, output_tokens, cost = self._finalize_usage(
                self.spec, response.get("usage"), len(input_text),
                len(json.dumps(response.get("body", {}), separators=(",", ":"))),
            )
            return {
                "ok": False, "request_id": request.request_id, "timed_out": False,
                "error_code": code, "error": code, "rtt_ms": rtt_ms,
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "cost_usd": cost,
            }
        input_tokens, output_tokens, cost = self._finalize_usage(
            self.spec, response.get("usage"), len(input_text), 0
        )
        return {
            "ok": True, "request_id": request.request_id, "timed_out": False,
            "decision": decision.to_dict(), "rtt_ms": rtt_ms,
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "cost_usd": cost,
        }

    def _execute_llm(self, request: Tier2Request) -> Dict[str, Any]:
        assert self._llm_client is not None
        user_prompt, _context, error = build_llm_user_prompt(
            request.sample, request.team, request.home_attack,
            history=request.history,
            memory=request.memory or self.memory.format(),
        )
        if error is not None or user_prompt is None:
            return {
                "ok": False, "request_id": request.request_id, "timed_out": False,
                "error_code": error or "invalid_context", "error": error or "invalid_context",
                "rtt_ms": 0.0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
            }
        if not self._warmup_prompt:
            self.warm_up(request.home_attack)
        response = self._llm_client.chat(self._warmup_prompt, user_prompt)
        rtt_ms = float(response.get("rtt_ms", 0.0))
        if self.spec.artificial_latency_ms > 0:
            time.sleep(self.spec.artificial_latency_ms / 1000.0)
            rtt_ms += self.spec.artificial_latency_ms
            response["rtt_ms"] = rtt_ms
        if not response.get("ok"):
            return {
                "ok": False, "request_id": request.request_id,
                "timed_out": bool(response.get("timed_out")),
                "error_code": response.get("error_code", "request_failed"),
                "error": response.get("error", "request_failed"),
                "rtt_ms": rtt_ms,
                "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
            }
        content = response.get("content")
        input_chars = len(self._warmup_prompt) + len(user_prompt)
        output_chars = len(content) if isinstance(content, str) else 0
        try:
            decision = parse_llm_content(content, self.spec)
        except ValueError as exc:
            code = str(exc) or "invalid_response"
            input_tokens, output_tokens, cost = self._finalize_usage(
                self.spec, response.get("usage"), input_chars, output_chars
            )
            return {
                "ok": False, "request_id": request.request_id, "timed_out": False,
                "error_code": code, "error": code, "rtt_ms": rtt_ms,
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "cost_usd": cost,
            }
        input_tokens, output_tokens, cost = self._finalize_usage(
            self.spec, response.get("usage"), input_chars, output_chars
        )
        return {
            "ok": True, "request_id": request.request_id, "timed_out": False,
            "decision": decision.to_dict(), "rtt_ms": rtt_ms,
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "cost_usd": cost,
        }

    # ---- tier 1 reflex and intent execution ------------------------------
    def _neutral_result(self, state: Optional[Dict[str, Any]], source: str = "inactive") -> Dict[str, Any]:
        return {
            "action": neutral_action(),
            "primitive": "hold",
            "intent_source": source,
            "intent_active": False,
            "state": {
                "situation": state["situation"] if state else "inactive",
                "active_slot": state["active_slot"] if state else None,
                "possession_bucket": state["possession_bucket"] if state else None,
            },
        }

    def _minimal_fallback_action(self, state: Dict[str, Any]) -> Dict[str, Any]:
        px, _py, pz = state["active_pos"]
        bx, _by, bz = state["ball"]
        lx, ly = _stick_to(px, pz, bx, bz, self.flip_z)
        return normalize_action({
            "lx": lx, "ly": ly, "rx": 0.0, "ry": 0.0,
            "lt": 0.0, "rt": 0.45, "buttons": "",
        })

    def _reflex_action(self, sample: Dict[str, Any], state: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], str]:
        if state is None or self.kind in ("cpu", "human", "control_showcase"):
            return neutral_action(), "hold"
        if self.spec.fallback_mode == "minimal":
            return self._minimal_fallback_action(state), "movement"
        step = self.tick_index
        if self.kind == "rule":
            try:
                return self._rule.choose_action(
                    sample, self.team, self.home_attack, self.flip_z, step
                )  # type: ignore[union-attr]
            except Exception:
                pass
        try:
            action = self._predictive.choose_action(
                self.team, sample, self.home_attack, self.flip_z, step
            )
            debug = self._predictive.last_debug.get(self.team)
            mode = getattr(debug, "mode", "chase") if debug is not None else "chase"
            primitive = PREDICTIVE_MODE_TO_PRIMITIVE.get(mode, "carry")
            return normalize_action({
                "lx": action.get("lx", 0.0),
                "ly": action.get("ly", 0.0),
                "lt": action.get("lt", 0.0),
                "rt": action.get("rt", 0.0),
                "buttons": action.get("buttons", ""),
            }), primitive
        except Exception:
            return neutral_action(), "hold"

    def _showcase_action(self, state: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
        if self._showcase_remaining <= 0:
            self._showcase_idx = (self._showcase_idx + 1) % len(SHOWCASE_STEPS)
            self._showcase_name, self._showcase_remaining = SHOWCASE_STEPS[self._showcase_idx]
        self._showcase_remaining -= 1
        name = self._showcase_name
        self._showcase_step_index += 1
        action = action_to_control(
            name, state, self.home_attack, self.flip_z,
            target_slot=None,
            corner=("left", "center", "right")[self._showcase_step_index % 3],
            step_index=self._showcase_step_index,
        )
        return action, name

    def _invalidate_active(self, reason: str) -> None:
        if self._active_intent is not None:
            self._active_intent = None
            self.tier2_active_invalidations += 1
            self.tier2_invalidation_reasons[reason] += 1

    def _invalidate_active_plan(self, reason: str) -> None:
        if self._active_plan is not None:
            plan = self._active_plan
            self._active_plan = None
            self.tier2_active_invalidations += 1
            self.tier2_invalidation_reasons[reason] += 1
            self.memory.record(
                "plan cancel " + str(reason) + " @" + str(plan.step_idx + 1)
                + "/" + str(len(plan.steps))
            )

    def _validate_active_plan(
        self, plan: ActivePlan, state: Optional[Dict[str, Any]], now: float
    ) -> Optional[str]:
        if now > plan.expires_mono:
            return "expired"
        if state is None:
            return "stoppage" if "stoppage" in plan.cancel_on else "stale_telemetry"
        if state["score"] != plan.score:
            return "score_changed"
        if state["possession_bucket"] != plan.possession_bucket and "turnover" in plan.cancel_on:
            return "turnover"
        return None

    def _plan_condition_met(
        self, condition: Optional[str], step: PlanStep, state: Dict[str, Any]
    ) -> bool:
        if condition is None or condition == "always":
            return True
        if condition == "shot_open":
            return bool(state["shot_ready"] and state["goal_dist"] <= SHOT_RANGE)
        if condition == "lane_open":
            if step.target_slot is not None:
                resolved, _pos = _resolve_pass_target(
                    state, int(step.target_slot), bool(state["keeper_pose"])
                )
                return resolved is not None
            return bool(state["open_targets"] or state["pass_slots"])
        if condition == "under_pressure":
            return bool(state["nearest_def_dist"] <= DEFENDER_PRESSURE)
        if condition == "carrying":
            return bool(state["carrying"] or state["keeper_pose"])
        if condition == "defending":
            return bool(state["defending_close"] or state["possession_bucket"] == "defense")
        return False

    def _try_execute_plan_step(
        self, step: PlanStep, state: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        if not _classify_quick_state_legal(step.intent, state):
            return None
        if step.intent in ("short_pass", "through_pass", "lob_pass", "flair_pass", "give_and_go"):
            if step.target_slot is not None:
                resolved, _pos = _resolve_pass_target(
                    state, int(step.target_slot), bool(state["keeper_pose"])
                )
                if resolved is None:
                    return None
        action = action_to_control(
            step.intent, state, self.home_attack, self.flip_z,
            target_slot=step.target_slot, corner=step.corner,
            skill=step.skill, step_index=self.tick_index,
        )
        try:
            return normalize_action(action)
        except ValueError:
            return None

    def _advance_plan_step(self, plan: ActivePlan) -> None:
        self.tier2_plan_steps_executed += 1
        plan.step_idx += 1
        plan.step_ticks = 0
        plan.step_released = False
        plan.step_branch_taken = False
        plan.step_saw_carrying = False
        if plan.step_idx >= len(plan.steps):
            if self._active_plan is plan:
                self._active_plan = None
            self.memory.record("plan done " + str(len(plan.steps)) + " steps")

    def _execute_active_plan(
        self, state: Dict[str, Any], now: float
    ) -> Optional[Tuple[Dict[str, Any], str, str, bool]]:
        plan = self._active_plan
        if plan is None:
            return None
        reason = self._validate_active_plan(plan, state, now)
        if reason is not None:
            self._invalidate_active_plan(reason)
            return None
        guard = 0
        while plan is not None and self._active_plan is plan and guard < MAX_PLAN_STEPS + 2:
            guard += 1
            if plan.step_idx >= len(plan.steps):
                self._advance_plan_step(plan)
                return None
            step = plan.steps[plan.step_idx]
            if step.until == "received" and plan.step_released:
                if state["carrying"] or state["team_ball_dist"] <= NEAR_BALL:
                    self._advance_plan_step(plan)
                    continue
                return None
            effective = step
            branch_taken = False
            if step.if_cond is not None and not self._plan_condition_met(
                step.if_cond, step, state
            ):
                if step.else_step is None:
                    return None
                effective = step.else_step
                branch_taken = True
            action = self._try_execute_plan_step(effective, state)
            if action is None:
                return None
            if state["carrying"]:
                plan.step_saw_carrying = True
            was_carrying = plan.step_saw_carrying
            plan.step_ticks += 1
            if branch_taken and not plan.step_branch_taken:
                plan.step_branch_taken = True
                self.tier2_plan_branches_taken += 1
            fired = effective.intent in PLAN_RELEASE_INTENTS
            left_carrier = bool(was_carrying and not state["carrying"])
            released = fired or left_carrier
            advance = False
            if step.until == "ball_released":
                advance = released
            elif step.until == "received":
                if released:
                    plan.step_released = True
                if plan.step_ticks >= step.max_ticks:
                    advance = True
            else:
                if plan.step_ticks >= step.max_ticks:
                    advance = True
            if advance:
                self._advance_plan_step(plan)
            return action, effective.intent, "tier2_" + plan.source, True
        return None

    def _update_memory(
        self, sample: Dict[str, Any], state: Optional[Dict[str, Any]],
        result: Dict[str, Any],
    ) -> None:
        if not isinstance(sample, dict):
            return

        def _pair(value: Any) -> Optional[Tuple[int, int]]:
            if isinstance(value, (list, tuple)) and len(value) >= 2:
                try:
                    return int(value[0]), int(value[1])
                except (TypeError, ValueError):
                    return None
            return None

        attempted = _pair(sample.get("attempted"))
        if attempted is not None:
            value = attempted[self.team]
            if self._mem_attempted is not None and value > self._mem_attempted:
                delta = value - self._mem_attempted
                self.memory.record("pass tried +" + str(delta))
            self._mem_attempted = value
        completed = _pair(sample.get("completed"))
        if completed is not None:
            value = completed[self.team]
            if self._mem_completed is not None and value > self._mem_completed:
                delta = value - self._mem_completed
                self.memory.record("pass complete +" + str(delta))
            self._mem_completed = value
        score = _pair(sample.get("score"))
        if score is not None:
            if self._mem_score is not None and score != self._mem_score:
                if score[self.team] > self._mem_score[self.team]:
                    self.memory.record(
                        "goal scored " + str(score[0]) + "-" + str(score[1])
                    )
                if score[1 - self.team] > self._mem_score[1 - self.team]:
                    self.memory.record(
                        "goal conceded " + str(score[0]) + "-" + str(score[1])
                    )
            self._mem_score = score
        if state is not None:
            bucket = state["possession_bucket"]
            if self._mem_bucket is not None and bucket != self._mem_bucket:
                if self._mem_bucket == "offense":
                    self.memory.record("turnover lost")
                elif bucket == "offense":
                    self.memory.record("turnover won")
            self._mem_bucket = bucket
        primitive = str(result.get("primitive") or "")
        if primitive in ("shoot", "flair_shot") and self._mem_last_primitive not in (
            "shoot", "flair_shot"
        ):
            self.memory.record("shot fired " + primitive)
        self._mem_last_primitive = primitive

    def _validate_active_intent(
        self, intent: ActiveIntent, state: Optional[Dict[str, Any]], now: float
    ) -> Optional[str]:
        if state is None:
            return "stale_telemetry"
        if now > intent.expires_mono:
            return "expired"
        if state["active_slot"] != intent.actor:
            return "actor_changed"
        if state["score"] != intent.score:
            return "score_changed"
        if state["possession_bucket"] != intent.possession_bucket:
            return "turnover"
        if not _classify_quick_state_legal(intent.intent, state):
            return "illegal_intent"
        if intent.intent in (
            "short_pass", "through_pass", "lob_pass", "flair_pass", "give_and_go"
        ):
            slot = intent.target_slot
            if slot is not None:
                resolved, _pos = _resolve_pass_target(
                    state, int(slot), bool(state["keeper_pose"])
                )
                if resolved is None and intent.if_closed != intent.intent:
                    return "target_closed"
        return None

    def _try_execute_intent(
        self, intent: ActiveIntent, state: Dict[str, Any]
    ) -> Optional[Tuple[Dict[str, Any], str]]:
        if not _classify_quick_state_legal(intent.intent, state):
            return None
        if intent.intent in ("short_pass", "through_pass", "lob_pass", "flair_pass", "give_and_go"):
            slot = intent.target_slot
            if slot is not None:
                resolved, _pos = _resolve_pass_target(
                    state, int(slot), bool(state["keeper_pose"])
                )
                if resolved is None:
                    return None
        action = action_to_control(
            intent.intent, state, self.home_attack, self.flip_z,
            target_slot=intent.target_slot, corner=intent.corner,
            skill=intent.skill, step_index=self.tick_index,
        )
        try:
            return normalize_action(action), intent.intent
        except ValueError:
            return None

    def _execute_active_or_reflex(
        self,
        reflex_action: Dict[str, Any],
        reflex_primitive: str,
        state: Dict[str, Any],
        now: float,
    ) -> Tuple[Dict[str, Any], str, str, bool]:
        active = self._active_intent
        if active is not None:
            reason = self._validate_active_intent(active, state, now)
            if reason == "target_closed":
                fallback = ActiveIntent(
                    request_id=active.request_id,
                    seq=active.seq,
                    actor=active.actor,
                    score=active.score,
                    possession_bucket=active.possession_bucket,
                    intent=active.if_closed,
                    target_slot=None,
                    corner=active.corner,
                    skill=active.skill,
                    if_closed=active.if_closed,
                    ttl_ms=active.ttl_ms,
                    accepted_mono=active.accepted_mono,
                    expires_mono=active.expires_mono,
                    source=active.source,
                    if_closed_used=True,
                    fallback_reason="target_closed",
                )
                executed = self._try_execute_intent(fallback, state)
                if executed is not None:
                    self._active_intent = fallback
                    if not active.if_closed_used:
                        self.tier2_if_closed += 1
                    return executed[0], executed[1], "if_closed", True
                self._invalidate_active("target_closed")
            elif reason is not None:
                self._invalidate_active(reason)
            else:
                executed = self._try_execute_intent(active, state)
                if executed is not None:
                    return executed[0], executed[1], "tier2_" + active.source, True
                fallback = ActiveIntent(
                    request_id=active.request_id,
                    seq=active.seq,
                    actor=active.actor,
                    score=active.score,
                    possession_bucket=active.possession_bucket,
                    intent=active.if_closed,
                    target_slot=None,
                    corner=active.corner,
                    skill=active.skill,
                    if_closed=active.if_closed,
                    ttl_ms=active.ttl_ms,
                    accepted_mono=active.accepted_mono,
                    expires_mono=active.expires_mono,
                    source=active.source,
                    if_closed_used=True,
                    fallback_reason="execution_failed",
                )
                executed = self._try_execute_intent(fallback, state)
                if executed is not None:
                    self._active_intent = fallback
                    if not active.if_closed_used:
                        self.tier2_if_closed += 1
                    return executed[0], executed[1], "if_closed", True
                self._invalidate_active("execution_failed")
        self.tier1_fallback_ticks += 1
        return reflex_action, reflex_primitive, "reflex_" + self.kind if self.kind in ("predictive", "rule") else "reflex", False

    # ---- tier 2 result ingestion and request trigger ---------------------
    def _consume_tier2_result(
        self, result: Dict[str, Any], state: Optional[Dict[str, Any]], now: float
    ) -> None:
        request_id = result.get("request_id")
        request = self._request_meta.pop(request_id, None)
        self.tier2_responses += 1
        rtt_ms = float(result.get("rtt_ms", 0.0) or 0.0)
        error_code = str(result.get("error_code") or "")
        timed_out = bool(result.get("timed_out")) or (
            error_code in ("timeout", "timed_out")
        )
        is_rate_limited = (error_code == "http_429")
        if is_rate_limited:
            self._consecutive_429 += 1
            backoff_s = min(8.0, 2.0 * (2 ** min(2, self._consecutive_429 - 1)))
            self._rate_limit_until_mono = max(self._rate_limit_until_mono, now + backoff_s)
        else:
            if result.get("ok"):
                self._consecutive_429 = 0
            self.rtts_ms.append(rtt_ms)
            self.rtt_total += rtt_ms
            ordered = sorted(self.rtts_ms)
            self.rtt_p50_ms = ordered[len(ordered) // 2] if ordered else 0.0
            if ordered:
                index = max(0, min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1))
                self.rtt_p95_ms = ordered[index]
                self.rtt_max_ms = ordered[-1]
            self._breaker.record(rtt_ms, now, timed_out=timed_out)
        self.tier2_input_tokens += int(result.get("input_tokens", 0) or 0)
        self.tier2_output_tokens += int(result.get("output_tokens", 0) or 0)
        self.tier2_cost_usd += float(result.get("cost_usd", 0.0) or 0.0)
        if self._worker is not None:
            self.tier2_calls = self._worker.executed

        def trace_result(reason: Optional[str] = None) -> None:
            if not self.trace:
                return
            # Never copy provider text, exceptions, prompts or request payloads.
            event = {"event": "model_result", "side": self.side, "request_id": request_id,
                     "status": "rejected" if reason else "accepted",
                     "seq": state["seq"] if state else None, "rtt_ms": round(rtt_ms, 3),
                     "input_tokens": result.get("input_tokens", 0),
                     "output_tokens": result.get("output_tokens", 0)}
            if reason:
                event["reason"] = reason if reason in TRACE_REASONS else "other"
            else:
                event["intent"] = decision.intent
                event["plan_steps"] = len(decision.steps or [])
            self.trace(event)

        if not result.get("ok"):
            reason = str(result.get("error_code") or "error")
            trace_result(reason)
            self.tier2_rejected += 1
            self.tier2_drop_reasons[reason] += 1
            if reason in STALE_DROP_REASONS or timed_out:
                self.tier2_stale_dropped += 1
            return
        if request is None:
            trace_result("unknown_request")
            self.tier2_rejected += 1
            self.tier2_drop_reasons["unknown_request"] += 1
            return
        reject_reason: Optional[str] = None
        if timed_out:
            reject_reason = "timeout"
        elif now > request.deadline_mono:
            reject_reason = "expired"
        elif state is None:
            reject_reason = "stale_telemetry"
        elif state["active_slot"] != request.actor:
            reject_reason = "actor_changed"
        elif state["score"] != request.score:
            reject_reason = "score_changed"
        elif state["possession_bucket"] != request.possession_bucket:
            reject_reason = "turnover"
        try:
            decision = ModelDecision.from_dict(result.get("decision"))
        except ValueError as exc:
            reject_reason = str(exc) or "invalid_response"
            decision = None
        if reject_reason is None and decision is not None:
            effective_intent = decision.intent
            if decision.steps and decision.steps[0].if_cond is not None:
                first_step = decision.steps[0]
                if not self._plan_condition_met(first_step.if_cond, first_step, state):
                    if first_step.else_step is not None:
                        effective_intent = first_step.else_step.intent
            if effective_intent not in legal_intents_fast(state):
                reject_reason = "illegal_intent"
            elif (effective_intent in (
                "short_pass", "through_pass", "lob_pass", "flair_pass", "give_and_go",
                "carry", "sprint", "shield", "street_control", "flick_up",
                "skill_ball_roll", "skill_roulette", "movement",
            ) and not (state["carrying"] or state["keeper_pose"])):  # type: ignore[index]
                reject_reason = "turnover"
            elif (decision.has_control is not None and decision.has_control < CONTROL_GATE
                  and effective_intent in (
                      "short_pass", "through_pass", "lob_pass", "flair_pass",
                      "give_and_go", "shoot", "flair_shot", "carry", "sprint",
                      "shield", "street_control",
                  )):
                reject_reason = "no_control"
        if reject_reason is not None or decision is None:
            reason = reject_reason or "invalid_response"
            trace_result(reason)
            self.tier2_rejected += 1
            self.tier2_drop_reasons[reason] += 1
            if reason in STALE_DROP_REASONS:
                self.tier2_stale_dropped += 1
            return
        decision.source = self.kind
        ttl_ms = max(MIN_INTENT_TTL_MS, min(MAX_INTENT_TTL_MS, decision.ttl_ms))
        if decision.steps:
            expires_mono = now + ttl_ms / 1000.0
            self._active_plan = ActivePlan(
                request_id=request.request_id,
                seq=request.seq,
                actor=request.actor,
                score=request.score,
                possession_bucket=request.possession_bucket,
                steps=list(decision.steps),
                cancel_on=tuple(decision.cancel_on or DEFAULT_PLAN_CANCEL),
                ttl_ms=ttl_ms,
                accepted_mono=now,
                expires_mono=expires_mono,
                source=self.kind,
            )
            self._active_intent = None
            self.tier2_plans_accepted += 1
        else:
            expires_mono = min(request.deadline_mono, now + ttl_ms / 1000.0)
            self._active_intent = ActiveIntent(
                request_id=request.request_id,
                seq=request.seq,
                actor=request.actor,
                score=request.score,
                possession_bucket=request.possession_bucket,
                intent=decision.intent,
                target_slot=decision.target_slot,
                corner=decision.corner,
                skill=decision.skill,
                if_closed=decision.if_closed,
                ttl_ms=ttl_ms,
                accepted_mono=now,
                expires_mono=expires_mono,
                source=self.kind,
            )
            self._active_plan = None
        self.tier2_accepted += 1
        trace_result()

    def _has_active_tier2(self, now: float) -> bool:
        if self._active_plan is not None and now <= self._active_plan.expires_mono:
            return True
        if self._active_intent is not None and now <= self._active_intent.expires_mono:
            return True
        return False

    def _maybe_request_tier2(
        self, sample: Dict[str, Any], state: Dict[str, Any], now: float
    ) -> None:
        if self._worker is None:
            return
        trigger_key = (
            state["active_slot"],
            state["possession_bucket"],
            _pressure_bucket(state),
            bool(state["keeper_pose"]),
            bool(state["shot_ready"]),
            state["score"],
            state["candidate_team"],
        )
        mode = self.spec.trigger_mode
        period_s = max(0.15, self.spec.ttl_ms / 1000.0)
        due = False
        trigger = ""
        if self._last_tier2_send is None:
            due, trigger = True, "initial"
        elif mode == "periodic":
            due = (now - self._last_tier2_send) >= period_s * 0.8
            trigger = "periodic"
        elif mode == "event":
            if trigger_key != self._last_trigger_key:
                due, trigger = True, "event_change"
            elif not self._has_active_tier2(now):
                if self._last_tier2_attempt is None or now - self._last_tier2_attempt >= 0.15:
                    due, trigger = True, "no_active_intent"
        else:  # hybrid
            if trigger_key != self._last_trigger_key:
                due, trigger = True, "event_change"
            elif not self._has_active_tier2(now):
                due, trigger = True, "no_active_intent"
            elif (now - self._last_tier2_send) >= period_s * 1.5:
                due, trigger = True, "periodic_refresh"
        if not due:
            return
        if now < self._rate_limit_until_mono:
            self.tier2_shed += 1
            self.tier2_shed_reasons["rate_limit_backoff"] += 1
            return
        min_gap = max(0.04, float(self.spec.min_call_interval_s))
        if self._last_tier2_send is not None and now - self._last_tier2_send < min_gap:
            return
        if self._last_tier2_attempt is not None and now - self._last_tier2_attempt < 0.04:
            return
        high_leverage = bool(
            mode != "periodic"
            or state["keeper_pose"]
            or state["shot_ready"]
            or state["defending_close"]
            or trigger != "periodic"
        )
        allowed, breaker_reason = self._breaker.allow(now, high_leverage=high_leverage)
        self._last_tier2_attempt = now
        if not allowed:
            self.tier2_shed += 1
            self.tier2_shed_reasons[breaker_reason] += 1
            return
        request = Tier2Request(
            request_id=self._next_request_id,
            seq=state["seq"],
            team=self.team,
            side=self.side,
            actor=state["active_slot"],
            score=state["score"],
            phase=state["phase"],
            situation=state["situation"],
            pressure=_pressure_bucket(state),
            possession_bucket=state["possession_bucket"],
            trigger=trigger,
            sent_mono=now,
            deadline_mono=now + self.spec.ttl_ms / 1000.0,
            ttl_ms=self.spec.ttl_ms,
            sample=sample,
            history=list(self._history),
            home_attack=self.home_attack,
            legal_intents=tuple(legal_intents_fast(state)),
            memory=self.memory.format(),
        )
        self._next_request_id += 1
        self._request_meta[request.request_id] = request
        self._worker.submit(request)
        if self.trace:
            self.trace({"event": "model_request", "side": self.side,
                        "request_id": request.request_id, "seq": request.seq,
                        "actor": request.actor, "trigger": trigger,
                        "ttl_ms": request.ttl_ms, "kind": self.kind})
        self._last_tier2_send = now
        self._last_trigger_key = trigger_key
        self.tier2_calls = self._worker.executed

    # ---- main 20 Hz entry point -----------------------------------------
    def step(
        self,
        sample: Dict[str, Any],
        home_attack: Optional[str] = None,
        flip_z: Optional[bool] = None,
        now_mono: Optional[float] = None,
    ) -> Dict[str, Any]:
        step_started = time.perf_counter()
        if home_attack in ("left", "right"):
            self.home_attack = home_attack
        if flip_z is not None:
            self.flip_z = bool(flip_z)
        if not self.warmup_info.get("built"):
            self.warm_up(self.home_attack)
        now = time.monotonic() if now_mono is None else float(now_mono)
        state, reason = quick_state(sample, self.team, self.home_attack)
        self.tick_index += 1
        if state is not None and isinstance(sample, dict):
            mono_ns = state.get("monotonic_ns")
            if mono_ns is not None and all(
                isinstance(h.get("monotonic_ns"), int) and h.get("monotonic_ns") != mono_ns
                for h in self._history
            ):
                self._history.append(dict(sample))
        reflex_started = time.perf_counter()
        reflex_action, reflex_primitive = self._reflex_action(sample, state)
        reflex_elapsed_ms = (time.perf_counter() - reflex_started) * 1000.0
        self.reflex_ms.append(reflex_elapsed_ms)

        if self._worker is not None:
            self._retire_requests()
            polled = self._worker.poll()
            if polled is not None:
                self._consume_tier2_result(polled, state, now)

        if state is None:
            self._reset_charge_state()
            if self._active_plan is not None:
                if now > self._active_plan.expires_mono:
                    self._invalidate_active_plan("expired")
                elif "stoppage" in self._active_plan.cancel_on:
                    self._invalidate_active_plan("stoppage")
            result = self._neutral_result(None)
        elif self.kind == "control_showcase":
            self._reset_charge_state()
            action, primitive = self._showcase_action(state)
            result = {
                "action": action,
                "primitive": primitive,
                "intent_source": "showcase",
                "intent_active": False,
            }
        elif self.kind == "cpu":
            self._reset_charge_state()
            result = self._neutral_result(state, source="cpu")
        elif self.kind == "human":
            self._reset_charge_state()
            result = self._neutral_result(state, source="human")
        else:
            # The last step may clear the active plan during execution.
            origin = self._active_plan or self._active_intent
            plan_result = self._execute_active_plan(state, now)
            if plan_result is not None:
                action, primitive, source, intent_active = plan_result
            else:
                action, primitive, source, intent_active = self._execute_active_or_reflex(
                    reflex_action, reflex_primitive, state, now
                )
            action = self._apply_charge_release_edge(action, primitive)
            if intent_active:
                self.tier1_model_ticks += 1
            result = {
                "action": action,
                "primitive": primitive,
                "intent_source": source,
                "intent_active": intent_active,
                "request_id": origin.request_id if intent_active and origin else None,
            }
        if state is not None:
            result.setdefault("state", {})
            result["state"].update({
                "situation": state["situation"],
                "active_slot": state["active_slot"],
                "possession_bucket": state["possession_bucket"],
                "carrying": state["carrying"],
                "defender_dist": 0.0 if state["nearest_def_dist"] == 0.0 else round(float(state["nearest_def_dist"]), 2),
            })
            if self._worker is not None and self.kind in ("decision2", "llm"):
                self._maybe_request_tier2(sample, state, now)
        result["action"] = normalize_action(result.get("action", neutral_action()))
        primitive = str(result.get("primitive") or "hold")
        if primitive != self._last_primitive:
            self.primitives_fired[primitive] += 1
            self._last_primitive = primitive
        self._update_memory(sample, state, result)
        step_ms = (time.perf_counter() - step_started) * 1000.0
        self.tier1_ms.append(step_ms)
        result["tier1_reflex_ms"] = round(reflex_elapsed_ms, 4)
        result["step_ms"] = round(step_ms, 4)
        return result

    # ---- reporting -------------------------------------------------------
    @staticmethod
    def _percentiles(values: Sequence[float]) -> Tuple[float, float, float]:
        if not values:
            return 0.0, 0.0, 0.0
        ordered = sorted(float(v) for v in values)
        p50 = ordered[len(ordered) // 2]
        index = max(0, min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1))
        return round(p50, 4), round(ordered[index], 4), round(ordered[-1], 4)

    def summary(self) -> Dict[str, Any]:
        step_p50, step_p95, step_max = self._percentiles(self.tier1_ms)
        reflex_p50, reflex_p95, reflex_max = self._percentiles(self.reflex_ms)
        responses = self.tier2_responses
        metrics = self._worker_metrics()
        calls = metrics["executed"]
        submitted = metrics["submitted"]
        coalesced = metrics["coalesced"]
        pending_created = metrics["pending_created"]
        completion_dropped = metrics["completion_dropped"]
        accept_rate = (self.tier2_accepted / responses) if responses > 0 else 0.0
        stale_rate = (self.tier2_stale_dropped / responses) if responses > 0 else 0.0
        total_ticks = len(self.tier1_ms)
        model_pct = (
            round(100.0 * self.tier1_model_ticks / total_ticks, 2)
            if total_ticks > 0 else 0.0
        )
        return {
            "team": self.team,
            "side": self.side,
            "kind": self.kind,
            "fallback_mode": self.spec.fallback_mode,
            "warmup": dict(self.warmup_info),
            "tier1": {
                "ticks": total_ticks,
                "fallback_ticks": self.tier1_fallback_ticks,
                "model_controlled_ticks": self.tier1_model_ticks,
                "model_controlled_pct": model_pct,
                "step_p50_ms": step_p50,
                "step_p95_ms": step_p95,
                "step_max_ms": step_max,
                "reflex_p50_ms": reflex_p50,
                "reflex_p95_ms": reflex_p95,
                "reflex_max_ms": reflex_max,
                "primitives_fired": dict(sorted(self.primitives_fired.items())),
            },
            "tier2": {
                "enabled": self.kind in ("decision2", "llm"),
                "model": self.spec.model,
                "trigger_mode": self.spec.trigger_mode,
                "calls": int(calls),
                "submitted": int(submitted),
                "responses": int(responses),
                "accepted": int(self.tier2_accepted),
                "rejected": int(self.tier2_rejected),
                "accept_rate": round(accept_rate, 4),
                "stale_dropped": int(self.tier2_stale_dropped),
                "stale_drop_rate": round(stale_rate, 4),
                "if_closed_used": int(self.tier2_if_closed),
                "plans_accepted": int(self.tier2_plans_accepted),
                "plan_steps_executed": int(self.tier2_plan_steps_executed),
                "plan_branches_taken": int(self.tier2_plan_branches_taken),
                "drop_reasons": dict(sorted(self.tier2_drop_reasons.items())),
                "rtt_p50_ms": round(self.rtt_p50_ms, 3),
                "rtt_p95_ms": round(self.rtt_p95_ms, 3),
                "rtt_max_ms": round(self.rtt_max_ms, 3),
                "rtt_count": len(self.rtts_ms),
                "input_tokens": int(self.tier2_input_tokens),
                "output_tokens": int(self.tier2_output_tokens),
                "estimated_cost_usd": round(self.tier2_cost_usd, 8),
                "artificial_latency_ms": float(self.spec.artificial_latency_ms),
                "pending_coalesced": int(coalesced),
                "pending_created": int(pending_created),
                "completion_dropped": int(completion_dropped),
                "active_invalidated": int(self.tier2_active_invalidations),
                "invalidation_reasons": dict(sorted(self.tier2_invalidation_reasons.items())),
                "breaker": {
                    "state": self._breaker.state,
                    "ewma_ms": round(self._breaker.ewma_ms, 3),
                    "p95_ms": round(self._breaker.p95_ms(), 3),
                    "transitions": list(self._breaker.transitions),
                    "shed": int(self.tier2_shed),
                    "shed_reasons": dict(sorted(self.tier2_shed_reasons.items())),
                },
            },
        }


# ---------------------------------------------------------------------------
# Provisioning adapter (lazy W2 integration)
# ---------------------------------------------------------------------------

class ProvisioningUnavailable(RuntimeError):
    pass


def _call_adaptively(fn: Callable[..., Any], session_id: str,
                     spec: MatchTaskSpec, meta: Optional[Dict[str, Any]]) -> Any:
    try:
        signature = inspect.signature(fn)
        params = signature.parameters
    except (TypeError, ValueError):
        params = {}
    kwargs: Dict[str, Any] = {}
    mapping = {
        "session_id": session_id,
        "session": session_id,
        "task": spec,
        "spec": spec,
        "task_spec": spec,
        "mode": spec.mode,
        "match_type": spec.match_type,
        "identical_teams": spec.identical_teams,
        "meta": meta,
        "session_meta": meta,
        "seconds": spec.max_match_seconds,
    }
    if params:
        for name, parameter in params.items():
            if name == "args":
                continue
            if name in mapping and parameter.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY
            ):
                kwargs[name] = mapping[name]
        if kwargs:
            return fn(**kwargs)
    try:
        return fn(session_id, spec)
    except TypeError:
        try:
            return fn(session_id)
        except TypeError:
            return fn()


def _invoke_w2_interface(
    module: Any, session_id: str, spec: MatchTaskSpec
) -> Optional[Dict[str, Any]]:
    """Use Worker W2's LiveSessionDriver + ProvisionConfig contract when present."""
    driver_cls = getattr(module, "LiveSessionDriver", None)
    config_cls = getattr(module, "ProvisionConfig", None)
    provision = getattr(module, "provision_match", None)
    if not (callable(provision) and callable(driver_cls) and callable(config_cls)):
        return None
    driver = driver_cls(session_id)
    try:
        config = config_cls(
            mode=spec.mode,
            match_type=spec.match_type,
            identical_teams=bool(spec.identical_teams),
            require_dual=(spec.mode == "ai-vs-ai"),
            kickoff=True,
            timeout_s=110.0,
        )
        validate = getattr(config, "validate", None)
        if callable(validate):
            validate()
        result = provision(driver, config)
    finally:
        close = getattr(driver, "close", None)
        if callable(close):
            close()
    if isinstance(result, dict):
        return result
    return {"ok": True, "result": result}


def provision_match_task(
    session_id: str,
    spec: MatchTaskSpec,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Lazily invoke Worker W2's match_provisioner for deterministic setup."""
    try:
        module = importlib.import_module("restreet_env.match_provisioner")
    except Exception as exc:
        raise ProvisioningUnavailable(
            "restreet_env.match_provisioner is not available: " + str(exc)
        ) from exc
    w2_result = _invoke_w2_interface(module, session_id, spec)
    if w2_result is not None:
        return w2_result
    function = None
    for name in (
        "provision_match_task", "provision_task", "provision_match",
        "provision_session", "provision", "run_provision",
    ):
        candidate = getattr(module, name, None)
        if callable(candidate):
            function = candidate
            break
    if function is None:
        raise ProvisioningUnavailable(
            "match_provisioner exposes no provisioning entry point"
        )
    result = _call_adaptively(function, session_id, spec, meta)
    if isinstance(result, dict):
        return result
    return {"ok": True, "result": result}


__all__ = [
    "AgentSpec", "VerificationSpec", "MatchTaskSpec",
    "load_task_spec", "save_task_spec",
    "TwoTierAgent", "ModelDecision", "RTTCircuitBreaker",
    "get_action_catalog", "get_warmup_prompt", "clear_warmup_cache",
    "warmup_build_count", "build_decision2_questions", "build_decision2_input",
    "build_llm_user_prompt", "parse_decision2_body", "parse_llm_content",
    "quick_state", "legal_intents_fast", "action_to_control",
    "normalize_action", "normalize_buttons", "neutral_action",
    "make_stream_payload_action", "check_stream_response",
    "infer_home_attack_from_kickoff", "is_kickoff_formation",
    "load_restreet_daemon", "provision_match_task", "ProvisioningUnavailable",
    "SHOWCASE_STEPS", "REQUIRED_PRIMITIVES", "STREAM_TTL_MS",
    "TacticalMemory", "PlanStep", "build_warmup_prompt", "_build_llm_messages",
]
