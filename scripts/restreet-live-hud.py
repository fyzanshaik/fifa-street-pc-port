#!/usr/bin/env python3
"""Read-only live match HUD and AI controller visualizer for ReStreet sessions.

Serves a self-contained dark-mode dashboard plus JSON/SSE endpoints on
127.0.0.1 only. It auto-follows the newest session under
build/macos/logs/agent-play (or a pinned --session), reads session metadata,
live pitch telemetry (ring first, JSONL fallback), controller effects and task
events, and never writes to the session directory. Standard library only.

Endpoints:
  GET /            single-page HTML/CSS/JS dashboard
  GET /api/state   current JSON snapshot
  GET /api/stream  Server-Sent Events at about 12 Hz
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import math
import os
import re
import signal
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import pitch as P  # noqa: E402

ROOT = HERE.parent
DEFAULT_SESSIONS_ROOT = ROOT / "build/macos/logs/agent-play"
DEFAULT_PORT = 8765
LOOPBACK_HOST = "127.0.0.1"
STREAM_INTERVAL_S = 0.08
MAX_RECENT_ACTIONS = 30
MAX_RECENT_EVENTS = 25
SESSION_JSON = "session.json"
PITCH_JSONL = "pitch-positions.jsonl"
EFFECTS_JSONL = "action-effects.jsonl"
EVENTS_JSONL = "task-events.jsonl"
TASK_RUN_JSON = "task-run.json"
RING_FILES = ("pitch.bin", "pitch.ring")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SESSION_NAME_RE = re.compile(r"^(\d{8})-(\d{6})")

MODE_LABELS = {
    "ai-vs-ai": "AI vs AI",
    "human-vs-ai": "Human vs AI",
    "ai-vs-cpu": "AI vs CPU",
}

_SESSION_ARTIFACTS = (
    SESSION_JSON,
    PITCH_JSONL,
    EFFECTS_JSONL,
    EVENTS_JSONL,
    TASK_RUN_JSON,
) + RING_FILES


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else default
    return default


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        number = int(value)
        return number
    return default


def _pair_ints(value: Any) -> Optional[List[int]]:
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        return None
    result = []
    for item in value[:2]:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        if not math.isfinite(float(item)):
            return None
        result.append(int(item))
    return result


def _read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _read_jsonl_file(path: Path) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    record = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except OSError:
        return []
    return records


def _valid_pitch_record(record: Any) -> bool:
    if not isinstance(record, dict):
        return False
    if record.get("ok") is False:
        return False
    return isinstance(record.get("players"), list) and isinstance(record.get("ball"), (list, tuple))


def classify_intent_source(source: Any, intent_active: bool = False) -> str:
    text = str(source or "").strip().lower()
    if text.startswith("tier2") or text.startswith("tier_2") or text == "if_closed":
        return "tier2"
    if text.startswith("reflex"):
        return "reflex"
    if text.startswith("showcase"):
        return "showcase"
    if text.startswith("human"):
        return "human"
    return "other"


def normalize_mode(raw: Any) -> Optional[str]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    key = raw.strip().lower().replace(" ", "-")
    compact = re.sub(r"[^a-z0-9]+", "", key)
    if compact in ("aivsai", "aivai"):
        return "ai-vs-ai"
    if compact in ("humanvsai", "humanai", "humanvscpu"):
        return "human-vs-ai"
    if compact in ("aivscpu", "aicpu"):
        return "ai-vs-cpu"
    return key


def mode_label(mode: Optional[str]) -> str:
    if mode in MODE_LABELS:
        return MODE_LABELS[mode]
    if mode:
        return str(mode).replace("-", " ").replace("_", " ").title()
    return "Unknown"


def infer_mode(
    meta: Optional[Dict[str, Any]],
    start_event: Optional[Dict[str, Any]],
    task_run: Optional[Dict[str, Any]],
) -> Optional[str]:
    meta = meta if isinstance(meta, dict) else {}
    for key in ("mode", "task_mode"):
        mode = normalize_mode(meta.get(key))
        if mode:
            return mode
    if isinstance(task_run, dict):
        mode = normalize_mode(task_run.get("mode"))
        if mode:
            return mode
    if isinstance(start_event, dict):
        mode = normalize_mode(start_event.get("mode"))
        if mode:
            return mode
    if not meta:
        return None
    for key in ("human_ai", "human", "human_vs_ai"):
        if meta.get(key) is True:
            return "human-vs-ai"
    if meta.get("dual") is True:
        return "ai-vs-ai"
    if (meta.get("dual") is False or meta.get("telemetry") is True
            or meta.get("session_id") is not None or meta.get("state") is not None):
        return "ai-vs-cpu"
    return None


def _has_session_artifacts(directory: Path) -> bool:
    for name in _SESSION_ARTIFACTS:
        try:
            if (directory / name).is_file():
                return True
        except OSError:
            continue
    return False


def _session_timestamp(directory: Path, meta: Optional[Dict[str, Any]] = None) -> float:
    if meta is None:
        meta = _read_json_file(directory / SESSION_JSON)
    if isinstance(meta, dict):
        started = meta.get("started_unix")
        if (isinstance(started, (int, float)) and not isinstance(started, bool)
                and math.isfinite(float(started))):
            return float(started)
    match = SESSION_NAME_RE.match(directory.name)
    if match:
        try:
            parsed = datetime.datetime.strptime(
                match.group(1) + match.group(2), "%Y%m%d%H%M%S"
            ).replace(tzinfo=datetime.timezone.utc)
            return parsed.timestamp()
        except ValueError:
            pass
    try:
        return directory.stat().st_mtime
    except OSError:
        return 0.0


def list_session_dirs(sessions_root: Any) -> List[Path]:
    root = Path(sessions_root)
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    result = []
    for entry in entries:
        try:
            if not entry.is_dir() or entry.is_symlink():
                continue
            if _has_session_artifacts(entry) or SESSION_NAME_RE.match(entry.name):
                result.append(entry)
        except OSError:
            continue
    return result


def discover_latest_session(sessions_root: Any) -> Optional[Path]:
    candidates = list_session_dirs(sessions_root)
    if not candidates:
        return None
    candidates.sort(key=lambda entry: (_session_timestamp(entry), entry.name))
    return candidates[-1]


def resolve_session_directory(sessions_root: Any, session: Optional[str]) -> Optional[Path]:
    if session is None:
        return None
    text = str(session)
    if not text or text in (".", ".."):
        raise ValueError("invalid session id: " + text)
    candidate = Path(text)
    try:
        if candidate.is_dir():
            return candidate.resolve()
    except OSError:
        pass
    if not SESSION_ID_RE.fullmatch(text):
        raise ValueError("invalid session id: " + text)
    return Path(sessions_root) / text


class JsonlFollower:
    """Tail one local JSONL file, tolerating truncation and replacement."""

    def __init__(self, path: Path, max_records: int, initial_bytes: int = 0):
        self.path = Path(path)
        self.max_records = max(1, int(max_records))
        self.initial_bytes = max(0, int(initial_bytes or 0))
        self.records: Deque[Dict[str, Any]] = collections.deque(maxlen=self.max_records)
        self.offset = 0
        self.ident: Optional[Tuple[int, int]] = None
        self.partial = b""
        self.generation = 0

    def refresh(self) -> List[Dict[str, Any]]:
        try:
            info = os.stat(self.path)
        except OSError:
            return []
        if not stat.S_ISREG(info.st_mode):
            return []
        ident = (info.st_dev, info.st_ino)
        if self.ident is not None and (self.ident != ident or info.st_size < self.offset):
            self.generation += 1
            self.records.clear()
            self.offset = 0
            self.partial = b""
        self.ident = ident
        if info.st_size <= self.offset:
            return []
        skip_first_line = False
        if self.offset == 0 and self.initial_bytes and info.st_size > self.initial_bytes:
            start = info.st_size - self.initial_bytes
            skip_first_line = True
        else:
            start = self.offset
        try:
            with open(self.path, "rb") as handle:
                handle.seek(start)
                chunk = handle.read()
        except OSError:
            return []
        self.offset = start + len(chunk)
        if skip_first_line:
            newline = chunk.find(b"\n")
            if newline < 0:
                return []
            chunk = chunk[newline + 1:]
        data = self.partial + chunk
        lines = data.split(b"\n")
        self.partial = lines.pop()
        records: List[Dict[str, Any]] = []
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                record = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            self.records.append(record)
            records.append(record)
        return records


def _empty_pad(side: str, team: int) -> Dict[str, Any]:
    return {
        "side": side,
        "team": team,
        "has_data": False,
        "action": None,
        "intent_source": None,
        "intent_active": False,
        "source_class": "other",
        "buttons": "",
        "lx": 0.0,
        "ly": 0.0,
        "rx": 0.0,
        "ry": 0.0,
        "lt": 0.0,
        "rt": 0.0,
        "active_slot": None,
        "situation": None,
        "seq": None,
        "clock": None,
        "command_index": None,
        "ticks_since_tier1": None,
        "plan_step": None,
    }


def _record_side(record: Dict[str, Any]) -> Optional[str]:
    side = record.get("side")
    if side in ("home", "away"):
        return side
    team = record.get("team")
    if team == 0 or team is False:
        return "home"
    if team == 1 or team is True:
        return "away"
    return None


def _new_side_counts() -> Dict[str, int]:
    return {
        "total": 0,
        "tier2": 0,
        "reflex": 0,
        "showcase": 0,
        "human": 0,
        "other": 0,
        "intent_active": 0,
    }


class SessionTailer:
    """Read-only follower with derived controller, telemetry and replay state."""

    def __init__(
        self,
        sessions_root: Any = DEFAULT_SESSIONS_ROOT,
        session: Optional[str] = None,
        replay_hz: Optional[float] = None,
    ):
        self.sessions_root = Path(sessions_root)
        self.pin = None if session is None else str(session)
        self.pinned_dir = resolve_session_directory(self.sessions_root, session)
        self.replay_hz: Optional[float] = None
        if replay_hz is not None:
            value = float(replay_hz)
            if not math.isfinite(value) or value <= 0:
                raise ValueError("replay_hz must be a positive number")
            self.replay_hz = value
        self._lock = threading.RLock()
        target = self.pinned_dir
        if target is None and self.replay_hz is None:
            target = discover_latest_session(self.sessions_root)
        if target is None and self.replay_hz is not None and self.pin is None:
            target = discover_latest_session(self.sessions_root)
        self._attach_session_locked(target)
        if self.replay_hz is not None:
            self._load_replay_locked()

    # -- session binding and derived state ---------------------------------

    def _attach_session_locked(self, directory: Optional[Path]) -> None:
        self._session_dir = Path(directory) if directory is not None else None
        self._meta_cache: Dict[str, Any] = {"sig": None, "value": None}
        self._task_cache: Dict[str, Any] = {"sig": None, "value": None}
        self._follower_generations = (0, 0, 0)
        self._pitch_follower: Optional[JsonlFollower] = None
        self._effects_follower: Optional[JsonlFollower] = None
        self._events_follower: Optional[JsonlFollower] = None
        if self._session_dir is not None:
            self._pitch_follower = JsonlFollower(
                self._session_dir / PITCH_JSONL, max_records=4, initial_bytes=65536
            )
            self._effects_follower = JsonlFollower(
                self._session_dir / EFFECTS_JSONL, max_records=MAX_RECENT_ACTIONS
            )
            self._events_follower = JsonlFollower(
                self._session_dir / EVENTS_JSONL, max_records=MAX_RECENT_EVENTS
            )
        self._clear_derived_locked()

    def _clear_derived_locked(self) -> None:
        self._pitch: Optional[Dict[str, Any]] = None
        self._latest_effect: Dict[str, Optional[Dict[str, Any]]] = {"home": None, "away": None}
        self._recent_actions: Deque[Dict[str, Any]] = collections.deque(maxlen=MAX_RECENT_ACTIONS)
        self._recent_events: Deque[Dict[str, Any]] = collections.deque(maxlen=MAX_RECENT_EVENTS)
        self._side_counts: Dict[str, Dict[str, int]] = {
            "home": _new_side_counts(),
            "away": _new_side_counts(),
        }
        self._seq_clock: "collections.OrderedDict[Any, int]" = collections.OrderedDict()
        self._possession: Deque[int] = collections.deque(maxlen=240)
        self._last_ownership_seq: Any = None
        self._start_event: Optional[Dict[str, Any]] = None
        self._last_event_clock: Any = None
        self._last_event_score: Optional[List[int]] = None
        self._last_effect_score: Optional[List[int]] = None
        self._last_effect_attempted: Optional[List[int]] = None
        self._last_effect_completed: Optional[List[int]] = None
        self._replay_samples: List[Dict[str, Any]] = []
        self._replay_effects: List[Dict[str, Any]] = []
        self._replay_events: List[Dict[str, Any]] = []
        self._replay_sample_idx = -1
        self._replay_effect_idx = 0
        self._replay_event_idx = 0
        self._replay_started: Optional[float] = None
        self._replay_ready = False
        self._replay_done = False

    def _cached_json(self, path: Path, cache: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            info = os.stat(path)
            sig = (info.st_mtime_ns, info.st_size, info.st_ino)
        except OSError:
            cache["sig"] = None
            cache["value"] = None
            return None
        if cache["sig"] != sig:
            cache["value"] = _read_json_file(path)
            cache["sig"] = sig
        return cache["value"]

    def _remember_clock(self, seq: Any, clock: Any) -> None:
        if not isinstance(seq, int) or isinstance(seq, bool):
            return
        if not isinstance(clock, (int, float)) or isinstance(clock, bool):
            return
        self._seq_clock[seq] = int(clock)
        while len(self._seq_clock) > 4096:
            self._seq_clock.popitem(last=False)

    @staticmethod
    def _ownership_team(sample: Dict[str, Any]) -> Optional[int]:
        handler = sample.get("handler")
        players = sample.get("players")
        if isinstance(players, list) and isinstance(handler, int) and not isinstance(handler, bool):
            for player in players:
                if (isinstance(player, (list, tuple)) and len(player) >= 2
                        and player[0] == handler and player[1] in (0, 1)):
                    return int(player[1])
        candidate = sample.get("candidate_team")
        if candidate in (0, 1):
            return int(candidate)
        return None

    def _apply_pitch_sample_locked(self, sample: Dict[str, Any], source: str) -> None:
        record = dict(sample)
        record["source"] = source
        seq = record.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            self._remember_clock(seq, record.get("clock"))
            if self._last_ownership_seq != seq:
                self._last_ownership_seq = seq
                team = self._ownership_team(record)
                if team is not None:
                    self._possession.append(team)
        self._pitch = record

    def _apply_effect_locked(self, record: Dict[str, Any]) -> None:
        if not isinstance(record, dict):
            return
        self._recent_actions.append(record)
        side = _record_side(record)
        if side is not None:
            self._latest_effect[side] = record
            counts = self._side_counts[side]
            counts["total"] += 1
            cls = classify_intent_source(
                record.get("intent_source"), bool(record.get("intent_active"))
            )
            counts[cls] = counts.get(cls, 0) + 1
            if record.get("intent_active"):
                counts["intent_active"] += 1
        score = _pair_ints(record.get("score"))
        if score is not None:
            self._last_effect_score = score
        attempted = _pair_ints(record.get("attempted"))
        if attempted is not None:
            self._last_effect_attempted = attempted
        completed = _pair_ints(record.get("completed"))
        if completed is not None:
            self._last_effect_completed = completed

    def _apply_event_locked(self, event: Dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        self._recent_events.append(event)
        if event.get("event") == "start":
            self._start_event = dict(event)
        clock = event.get("clock")
        if isinstance(clock, (int, float)) and not isinstance(clock, bool):
            self._last_event_clock = int(clock)
        score = _pair_ints(event.get("score"))
        if score is not None:
            self._last_event_score = score

    # -- live refresh -------------------------------------------------------

    def _read_ring_locked(self) -> Optional[Dict[str, Any]]:
        if self._session_dir is None:
            return None
        for name in RING_FILES:
            path = self._session_dir / name
            try:
                if not path.is_file():
                    continue
            except OSError:
                continue
            try:
                result = P.read(path, after=0)
            except Exception:
                continue
            if isinstance(result, dict) and result.get("ok") is True:
                return result
        return None

    def _refresh_meta_locked(self) -> None:
        if self._session_dir is None:
            self._meta_cache["sig"] = None
            self._meta_cache["value"] = None
            self._task_cache["sig"] = None
            self._task_cache["value"] = None
            return
        self._cached_json(self._session_dir / SESSION_JSON, self._meta_cache)
        self._cached_json(self._session_dir / TASK_RUN_JSON, self._task_cache)

    def _refresh_live_locked(self) -> None:
        if self.pin is None:
            latest = discover_latest_session(self.sessions_root)
            if latest is not None:
                same = False
                if self._session_dir is not None:
                    try:
                        same = (latest.name == self._session_dir.name
                                and latest.resolve() == self._session_dir.resolve())
                    except OSError:
                        same = False
                if not same:
                    self._attach_session_locked(latest)
        self._refresh_meta_locked()
        if self._session_dir is None:
            return
        pitch_follower = self._pitch_follower
        effects_follower = self._effects_follower
        events_follower = self._events_follower
        if pitch_follower is None or effects_follower is None or events_follower is None:
            return
        pitch_new = pitch_follower.refresh()
        effects_new = effects_follower.refresh()
        events_new = events_follower.refresh()
        generations = (
            pitch_follower.generation,
            effects_follower.generation,
            events_follower.generation,
        )
        if generations != self._follower_generations:
            self._clear_derived_locked()
            for record in list(pitch_follower.records):
                if _valid_pitch_record(record):
                    self._apply_pitch_sample_locked(record, "jsonl")
            for record in list(effects_follower.records):
                self._apply_effect_locked(record)
            for event in list(events_follower.records):
                self._apply_event_locked(event)
            self._follower_generations = generations
            pitch_new = []
            effects_new = []
            events_new = []
        ring = self._read_ring_locked()
        if ring is not None:
            self._apply_pitch_sample_locked(ring, "ring")
        else:
            for record in pitch_new:
                if _valid_pitch_record(record):
                    self._apply_pitch_sample_locked(record, "jsonl")
            if pitch_follower.records:
                last = pitch_follower.records[-1]
                if _valid_pitch_record(last):
                    current = self._pitch
                    if (current is None or current.get("source") != "jsonl"
                            or current.get("seq") != last.get("seq")):
                        self._apply_pitch_sample_locked(last, "jsonl")
        for record in effects_new:
            self._apply_effect_locked(record)
        for event in events_new:
            self._apply_event_locked(event)

    # -- replay mode --------------------------------------------------------

    def _load_replay_locked(self) -> None:
        directory = self._session_dir
        if directory is None:
            self._replay_ready = False
            self._replay_done = False
            return
        self._replay_samples = [
            record for record in _read_jsonl_file(directory / PITCH_JSONL)
            if _valid_pitch_record(record)
        ]
        self._replay_effects = _read_jsonl_file(directory / EFFECTS_JSONL)
        self._replay_events = _read_jsonl_file(directory / EVENTS_JSONL)
        self._replay_sample_idx = -1
        self._replay_effect_idx = 0
        self._replay_event_idx = 0
        self._replay_started = None
        self._replay_done = False
        self._replay_ready = True

    def _replay_effect_due(self, record: Dict[str, Any], target_seq: Optional[int], at_end: bool) -> bool:
        if at_end:
            return True
        seq = record.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            return target_seq is not None and seq <= target_seq
        return True

    def _replay_event_due(self, event: Dict[str, Any], target_seq: Optional[int], at_end: bool) -> bool:
        if at_end:
            return True
        name = event.get("event")
        if name == "loop_end":
            return False
        seq = event.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            return target_seq is not None and seq <= target_seq
        return True

    def _refresh_replay_locked(self) -> None:
        if not self._replay_ready and self.pin is None and self._session_dir is None:
            latest = discover_latest_session(self.sessions_root)
            if latest is not None:
                self._attach_session_locked(latest)
                self._load_replay_locked()
        self._refresh_meta_locked()
        if not self._replay_ready:
            return
        if not self._replay_samples:
            while self._replay_effect_idx < len(self._replay_effects):
                self._apply_effect_locked(self._replay_effects[self._replay_effect_idx])
                self._replay_effect_idx += 1
            while self._replay_event_idx < len(self._replay_events):
                self._apply_event_locked(self._replay_events[self._replay_event_idx])
                self._replay_event_idx += 1
            self._replay_done = True
            return
        now = time.monotonic()
        if self._replay_started is None:
            self._replay_started = now
        elapsed = max(0.0, now - self._replay_started)
        target_idx = min(len(self._replay_samples) - 1, int(elapsed * self.replay_hz))
        while self._replay_sample_idx < target_idx:
            self._replay_sample_idx += 1
            self._apply_pitch_sample_locked(self._replay_samples[self._replay_sample_idx], "replay")
        current = self._replay_samples[self._replay_sample_idx]
        raw_seq = current.get("seq")
        target_seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
        at_end = self._replay_sample_idx >= len(self._replay_samples) - 1
        while self._replay_effect_idx < len(self._replay_effects):
            record = self._replay_effects[self._replay_effect_idx]
            if not self._replay_effect_due(record, target_seq, at_end):
                break
            self._apply_effect_locked(record)
            self._replay_effect_idx += 1
        while self._replay_event_idx < len(self._replay_events):
            event = self._replay_events[self._replay_event_idx]
            if not self._replay_event_due(event, target_seq, at_end):
                break
            self._apply_event_locked(event)
            self._replay_event_idx += 1
        self._replay_done = (
            at_end
            and self._replay_effect_idx >= len(self._replay_effects)
            and self._replay_event_idx >= len(self._replay_events)
        )

    def _refresh_locked(self) -> None:
        if self.replay_hz is not None:
            self._refresh_replay_locked()
        else:
            self._refresh_live_locked()

    # -- derived views ------------------------------------------------------

    def _enrich_effect_locked(self, record: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(record)
        side = _record_side(record)
        if side is not None:
            out["side"] = side
        team = record.get("team")
        if team not in (0, 1) and side is not None:
            out["team"] = 0 if side == "home" else 1
        action = record.get("action")
        out["action"] = str(action) if action is not None else None
        source = record.get("intent_source", "unknown")
        source_text = str(source) if source is not None else "unknown"
        intent_active = bool(record.get("intent_active"))
        out["intent_source"] = source_text
        out["intent_active"] = intent_active
        out["source_class"] = classify_intent_source(source_text, intent_active)
        buttons = record.get("buttons", "")
        out["buttons"] = "" if buttons is None else str(buttons)
        for key in ("lx", "ly", "rx", "ry", "lt", "rt"):
            out[key] = _safe_float(record.get(key, 0.0))
        situation = record.get("situation")
        out["situation"] = str(situation) if situation is not None else None
        out["active_slot"] = record.get("active_slot")
        seq = record.get("seq")
        out["seq"] = seq
        clock = None
        if isinstance(seq, int) and not isinstance(seq, bool):
            clock = self._seq_clock.get(seq)
        if clock is None and isinstance(self._pitch, dict):
            raw_clock = self._pitch.get("clock")
            if isinstance(raw_clock, (int, float)) and not isinstance(raw_clock, bool):
                clock = int(raw_clock)
        out["clock"] = clock
        out["command_index"] = record.get("command_index")
        out["ticks_since_tier1"] = record.get("ticks_since_tier1")
        out.setdefault("plan_step", None)
        return out

    def _pad_state_locked(self, side: str, team: int) -> Dict[str, Any]:
        record = self._latest_effect.get(side)
        if record is None:
            return _empty_pad(side, team)
        out = self._enrich_effect_locked(record)
        out["side"] = side
        out["team"] = team
        out["has_data"] = True
        return out

    def _possession_stats_locked(self) -> Dict[str, Any]:
        total = len(self._possession)
        if total:
            home_count = sum(1 for team in self._possession if team == 0)
            home_pct = round(100.0 * home_count / total, 1)
            away_pct = round(100.0 - home_pct, 1)
        else:
            home_pct = 50.0
            away_pct = 50.0
        return {"home": home_pct, "away": away_pct, "samples": total, "estimated": True}

    def _side_tier2_stats_locked(self, side: str) -> Dict[str, Any]:
        counts = self._side_counts[side]
        tier2 = counts.get("tier2", 0)
        reflex = counts.get("reflex", 0)
        denominator = tier2 + reflex
        pct = round(100.0 * tier2 / denominator, 1) if denominator else 0.0
        # Effects are change records, not a per-tick trace. Use actual tick
        # coverage when the final runner summary becomes available.
        summary = self._task_cache.get("value") or {}
        side_summary = (summary.get("agents") or {}).get(side) or {}
        tick_pct = (side_summary.get("tier1") or {}).get("model_controlled_pct")
        return {
            "tier2": tier2,
            "reflex": reflex,
            "showcase": counts.get("showcase", 0),
            "human": counts.get("human", 0),
            "other": counts.get("other", 0),
            "intent_active": counts.get("intent_active", 0),
            "total": counts.get("total", 0),
            "tier2_pct": pct,
            "model_controlled_pct": tick_pct if tick_pct is not None else pct,
            "coverage_basis": "ticks" if tick_pct is not None else "action_changes",
        }

    def _task_run_summary_locked(self) -> Optional[Dict[str, Any]]:
        task_run = self._task_cache.get("value")
        if not isinstance(task_run, dict):
            return None
        return {
            "ok": task_run.get("ok"),
            "task_id": task_run.get("task_id"),
            "mode": task_run.get("mode"),
            "exit_reason": task_run.get("exit_reason"),
            "commands": task_run.get("commands"),
            "active_seconds": task_run.get("active_seconds"),
            "elapsed_s": task_run.get("elapsed_s"),
            "score_final": _pair_ints(task_run.get("score_final")),
            "clock_final": task_run.get("clock_final"),
        }

    def _snapshot_locked(self) -> Dict[str, Any]:
        meta = self._meta_cache.get("value")
        meta = meta if isinstance(meta, dict) else {}
        task_run = self._task_cache.get("value")
        task_run = task_run if isinstance(task_run, dict) else {}
        raw_mode = infer_mode(meta, self._start_event, task_run)
        active_mode = mode_label(raw_mode)
        session_dir = self._session_dir
        meta_session_id = meta.get("session_id")
        if isinstance(meta_session_id, str) and meta_session_id:
            session_id = meta_session_id
        elif session_dir is not None:
            session_id = session_dir.name
        else:
            session_id = None
        pitch = dict(self._pitch) if isinstance(self._pitch, dict) else None

        score = _pair_ints(pitch.get("score")) if pitch else None
        if score is None:
            score = self._last_effect_score or self._last_event_score or [0, 0]
        attempted = _pair_ints(pitch.get("attempted")) if pitch else None
        if attempted is None:
            attempted = self._last_effect_attempted or [0, 0]
        completed = _pair_ints(pitch.get("completed")) if pitch else None
        if completed is None:
            completed = self._last_effect_completed or [0, 0]
        clock = None
        if pitch is not None:
            raw_clock = pitch.get("clock")
            if isinstance(raw_clock, (int, float)) and not isinstance(raw_clock, bool):
                clock = int(raw_clock)
        if clock is None:
            clock = self._last_event_clock
        phase = None
        paused = True
        active = False
        if pitch is not None:
            raw_phase = pitch.get("phase")
            if isinstance(raw_phase, (int, float)) and not isinstance(raw_phase, bool):
                phase = int(raw_phase)
            paused_raw = pitch.get("paused", 1)
            paused = bool(paused_raw) if isinstance(paused_raw, (int, float, bool)) else True
            active = (phase == 12 and not paused)
        passes = {
            "home": {"completed": completed[0], "attempted": attempted[0]},
            "away": {"completed": completed[1], "attempted": attempted[1]},
        }
        tier2_vs_reflex = {
            "home": self._side_tier2_stats_locked("home"),
            "away": self._side_tier2_stats_locked("away"),
        }
        stats = {
            "score": score,
            "clock": clock,
            "passes": passes,
            "possession": self._possession_stats_locked(),
            "tier2_vs_reflex": tier2_vs_reflex,
            "mode": raw_mode,
            "active_mode": active_mode,
            "phase": phase,
            "paused": paused,
            "active": active,
            "status": "active" if active else "paused",
            "attempted": attempted,
            "completed": completed,
            "total_actions": sum(
                self._side_counts[side]["total"] for side in ("home", "away")
            ),
            "model_controlled_pct": {
                "home": tier2_vs_reflex["home"]["model_controlled_pct"],
                "away": tier2_vs_reflex["away"]["model_controlled_pct"],
            },
        }
        recent_actions = [
            self._enrich_effect_locked(record) for record in self._recent_actions
        ]
        recent_events = [dict(event) for event in self._recent_events]
        session_info = {
            "state": meta.get("state"),
            "mode": raw_mode,
            "active_mode": active_mode,
            "dual": meta.get("dual"),
            "human_ai": meta.get("human_ai"),
            "telemetry": meta.get("telemetry"),
            "seconds": meta.get("seconds"),
            "replay": self.replay_hz is not None,
        }
        return {
            "session_id": session_id,
            "auto_follow": self.pin is None,
            "replay": self.replay_hz is not None,
            "replay_hz": self.replay_hz,
            "replay_done": bool(self._replay_done) if self.replay_hz is not None else False,
            "server_time": round(time.time(), 3),
            "session": session_info,
            "pitch": pitch,
            "home_pad": self._pad_state_locked("home", 0),
            "away_pad": self._pad_state_locked("away", 1),
            "recent_actions": recent_actions,
            "recent_events": recent_events,
            "stats": stats,
            "task_run": self._task_run_summary_locked(),
        }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._refresh_locked()
            return self._snapshot_locked()


# ---------------------------------------------------------------------------
# HTTP / SSE server
# ---------------------------------------------------------------------------

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ReStreet Live HUD</title>
<style>
:root {
  --bg: #0a0e14;
  --panel: #111823;
  --panel-2: #0d141e;
  --border: #1f2b3b;
  --border-bright: #2e4058;
  --text: #e6edf5;
  --muted: #7d8da3;
  --home: #ff5c6c;
  --away: #4da3ff;
  --green: #42e68a;
  --amber: #ffd166;
  --purple: #c9a6ff;
  --blue: #58a6ff;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body {
  min-height: 100vh;
  background: radial-gradient(1200px 620px at 50% -260px, #152438 0%, #0a0e14 55%) fixed, var(--bg);
  color: var(--text);
  font-family: var(--sans);
  font-size: 14px;
  line-height: 1.4;
  -webkit-font-smoothing: antialiased;
}
.mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
.label { font-size: 10px; letter-spacing: 0.12em; text-transform: uppercase; color: var(--muted); font-weight: 700; }
.topbar {
  display: grid;
  grid-template-columns: minmax(280px, 1.15fr) auto minmax(340px, 1.25fr);
  gap: 18px;
  align-items: center;
  padding: 14px 22px;
  border-bottom: 1px solid var(--border);
  background: rgba(10, 14, 20, 0.88);
  backdrop-filter: blur(10px);
  position: sticky;
  top: 0;
  z-index: 10;
}
.brand { font-size: 17px; font-weight: 800; letter-spacing: 0.14em; display: flex; align-items: baseline; gap: 8px; }
.brand span { color: var(--green); font-weight: 700; font-size: 11px; letter-spacing: 0.22em; }
.brand small { color: var(--muted); font-weight: 500; font-size: 10px; letter-spacing: 0.08em; margin-left: 6px; }
.session-block { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; margin-top: 7px; }
#session-id { font-size: 12px; color: #cdd9e8; letter-spacing: 0.02em; }
.badge {
  font-size: 9px; font-weight: 800; letter-spacing: 0.12em; padding: 3px 7px;
  border-radius: 999px; border: 1px solid var(--border-bright); color: var(--muted);
  background: rgba(125, 141, 163, 0.08); white-space: nowrap;
}
.badge.follow { color: var(--green); border-color: rgba(66, 230, 138, 0.45); background: rgba(66, 230, 138, 0.09); }
.badge.pinned { color: var(--blue); border-color: rgba(88, 166, 255, 0.45); background: rgba(88, 166, 255, 0.09); }
.badge.replay { color: var(--purple); border-color: rgba(201, 166, 255, 0.45); background: rgba(179, 136, 255, 0.1); }
.badge.replay.done { color: var(--amber); border-color: rgba(255, 209, 102, 0.4); }
.scoreboard { display: flex; align-items: center; justify-content: center; gap: 20px; }
.team { display: flex; flex-direction: column; align-items: center; min-width: 58px; }
.team-name { font-size: 12px; font-weight: 800; letter-spacing: 0.14em; }
.team.home .team-name { color: var(--home); }
.team.away .team-name { color: var(--away); }
.team-sub { font-size: 9px; color: var(--muted); letter-spacing: 0.1em; margin-top: 1px; }
.score-line { display: flex; align-items: baseline; gap: 10px; font-family: var(--mono); font-size: 34px; font-weight: 800; letter-spacing: -0.02em; line-height: 1; }
.score-dash { color: var(--muted); font-size: 22px; font-weight: 500; }
.meta-grid { display: grid; grid-template-columns: repeat(4, minmax(64px, auto)); gap: 14px; justify-content: end; align-items: center; }
.meta-cell { display: flex; flex-direction: column; gap: 2px; }
.meta-cell .value { font-size: 13px; font-weight: 700; color: #d7e2ef; white-space: nowrap; }
.pill {
  display: inline-flex; align-items: center; gap: 6px; font-size: 10px; font-weight: 800;
  letter-spacing: 0.1em; padding: 5px 9px; border-radius: 999px; border: 1px solid var(--border-bright);
  color: var(--muted); background: rgba(125, 141, 163, 0.08); width: fit-content;
}
.pill::before { content: ""; width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block; }
.pill.active { color: var(--green); border-color: rgba(66, 230, 138, 0.5); background: rgba(66, 230, 138, 0.1); box-shadow: 0 0 14px rgba(66, 230, 138, 0.18); }
.pill.active::before { animation: pulse 1.2s ease-in-out infinite; }
.pill.paused { color: var(--amber); border-color: rgba(255, 209, 102, 0.4); background: rgba(255, 209, 102, 0.08); }
.pill.waiting { color: var(--muted); }
@keyframes pulse { 0%, 100% { opacity: 1; transform: scale(1); } 50% { opacity: 0.35; transform: scale(0.78); } }
.subbar {
  display: flex; align-items: center; flex-wrap: wrap; gap: 22px;
  padding: 9px 22px; border-bottom: 1px solid var(--border);
  background: rgba(13, 20, 30, 0.72);
}
.subbar-group { display: flex; align-items: center; gap: 9px; }
#passes-home { color: var(--home); font-weight: 700; }
#passes-away { color: var(--away); font-weight: 700; }
.sep { color: var(--border-bright); }
.possession-wrap { display: flex; align-items: center; gap: 10px; min-width: 280px; flex: 1; max-width: 520px; }
.possession-bar { flex: 1; height: 10px; border-radius: 999px; overflow: hidden; display: flex; background: #0b1119; border: 1px solid var(--border); }
.poss-home { background: linear-gradient(90deg, #ff5c6c, #ff8a78); width: 50%; transition: width 0.18s linear; }
.poss-away { background: linear-gradient(90deg, #4da3ff, #7cc0ff); width: 50%; transition: width 0.18s linear; }
#telemetry-source { margin-left: auto; font-size: 10px; color: var(--muted); letter-spacing: 0.08em; white-space: nowrap; }
main { max-width: 1560px; margin: 0 auto; padding: 16px 22px 42px; display: flex; flex-direction: column; gap: 16px; }
.panel {
  background: linear-gradient(180deg, rgba(19, 27, 40, 0.96), rgba(15, 22, 32, 0.96));
  border: 1px solid var(--border); border-radius: 14px; padding: 14px 16px;
  box-shadow: 0 10px 30px rgba(0, 0, 0, 0.22);
}
.panel-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }
.panel h2, .panel h3 { margin: 0; font-size: 11px; letter-spacing: 0.15em; text-transform: uppercase; color: var(--muted); font-weight: 800; }
.legend { display: flex; align-items: center; gap: 12px; font-size: 10px; color: var(--muted); }
.legend-item { display: inline-flex; align-items: center; gap: 5px; }
.legend-dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
.legend-dot.home { background: var(--home); }
.legend-dot.away { background: var(--away); }
.legend-dot.active { background: transparent; border: 2px solid var(--amber); box-shadow: 0 0 6px rgba(255, 209, 102, 0.7); }
.legend-dot.ball { background: #ffe066; }
.canvas-wrap { position: relative; width: 100%; aspect-ratio: 16 / 9; min-height: 300px; max-height: 540px; border-radius: 10px; overflow: hidden; border: 1px solid var(--border); background: #081019; }
#pitch-canvas { display: block; width: 100%; height: 100%; }
.pads-row { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
.pad-card { --team-color: var(--border-bright); border-top: 2px solid var(--team-color); transition: box-shadow 0.15s ease; }
.pad-card.home-pad { --team-color: var(--home); }
.pad-card.away-pad { --team-color: var(--away); }
.pad-card.intent-active { box-shadow: 0 0 0 1px rgba(66, 230, 138, 0.22), 0 10px 30px rgba(0, 0, 0, 0.25); }
.pad-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }
.pad-team { font-size: 12px; font-weight: 800; letter-spacing: 0.1em; color: var(--team-color); }
.pad-team small { color: var(--muted); font-weight: 600; font-size: 9px; letter-spacing: 0.1em; margin-left: 4px; }
.action-badge {
  font-family: var(--mono); font-size: 12px; font-weight: 800; letter-spacing: 0.03em;
  padding: 4px 9px; border-radius: 7px; background: rgba(10, 14, 20, 0.75);
  border: 1px solid var(--border-bright); color: #f1f6fc;
}
.src-pill {
  display: inline-flex; align-items: center; font-family: var(--mono); font-size: 10px; font-weight: 800;
  letter-spacing: 0.06em; padding: 3px 8px; border-radius: 999px; border: 1px solid var(--border-bright);
  color: var(--muted); background: rgba(125, 141, 163, 0.08); white-space: nowrap;
}
.src-pill.tier2 {
  color: #5df2a1; background: rgba(66, 230, 138, 0.14); border-color: rgba(66, 230, 138, 0.65);
  box-shadow: 0 0 13px rgba(66, 230, 138, 0.3); text-shadow: 0 0 7px rgba(66, 230, 138, 0.5);
}
.src-pill.reflex { color: #93a3b8; background: rgba(125, 141, 163, 0.11); border-color: rgba(125, 141, 163, 0.34); }
.src-pill.showcase { color: #d0b4ff; background: rgba(179, 136, 255, 0.15); border-color: rgba(179, 136, 255, 0.55); box-shadow: 0 0 12px rgba(179, 136, 255, 0.2); }
.src-pill.human { color: #6db6ff; background: rgba(88, 166, 255, 0.15); border-color: rgba(88, 166, 255, 0.58); box-shadow: 0 0 12px rgba(88, 166, 255, 0.2); }
.src-pill.other, .src-pill.idle { color: #7d8da3; border-color: rgba(125, 141, 163, 0.25); }
.source-raw { font-family: var(--mono); font-size: 10px; color: var(--muted); margin-left: auto; }
.pad-meta { font-family: var(--mono); font-size: 10px; color: var(--muted); margin-top: 10px; min-height: 14px; overflow-wrap: anywhere; }
.controller { display: grid; grid-template-columns: minmax(190px, 1.3fr) minmax(116px, 0.75fr) minmax(180px, 1fr); gap: 14px; align-items: center; }
.stick-group { display: flex; gap: 14px; justify-content: center; }
.stick-box { display: flex; flex-direction: column; align-items: center; gap: 6px; }
.stick-ring {
  position: relative; width: 96px; height: 96px; border-radius: 50%;
  background: radial-gradient(circle at 50% 50%, #172334 0%, #0b1119 72%);
  border: 1px solid var(--border-bright); box-shadow: inset 0 0 20px rgba(0, 0, 0, 0.65);
}
.stick-axis-h, .stick-axis-v { position: absolute; background: rgba(125, 141, 163, 0.14); pointer-events: none; }
.stick-axis-h { left: 10px; right: 10px; top: 50%; height: 1px; }
.stick-axis-v { top: 10px; bottom: 10px; left: 50%; width: 1px; }
.stick-dot {
  position: absolute; left: 50%; top: 50%; width: 18px; height: 18px; border-radius: 50%;
  background: var(--team-color); box-shadow: 0 0 12px var(--team-color), 0 0 3px rgba(255, 255, 255, 0.7) inset;
  transform: translate(-50%, -50%); transition: transform 0.06s linear; pointer-events: none;
  border: 1px solid rgba(255, 255, 255, 0.55);
}
.stick-label { font-size: 9px; letter-spacing: 0.1em; color: var(--muted); font-weight: 700; }
.readout { font-size: 10px; color: #c3d0e0; white-space: nowrap; }
.trigger-group { display: flex; gap: 14px; justify-content: center; align-items: flex-end; }
.trigger { display: flex; flex-direction: column; align-items: center; gap: 5px; }
.trigger-head { display: flex; align-items: baseline; justify-content: center; gap: 5px; font-family: var(--mono); font-size: 10px; color: #d7e2ef; font-weight: 700; }
.trigger-sub { font-size: 8px; color: var(--muted); text-align: center; line-height: 1.25; width: 62px; min-height: 20px; }
.trigger-bar {
  position: relative; width: 18px; height: 106px; border-radius: 9px; overflow: hidden;
  background: #0b1119; border: 1px solid var(--border-bright); box-shadow: inset 0 0 10px rgba(0, 0, 0, 0.6);
}
.trigger-fill { position: absolute; left: 0; right: 0; bottom: 0; height: 0; transition: height 0.06s linear; }
.trigger-fill.lt { background: linear-gradient(180deg, #ffd166, #ff8c42); }
.trigger-fill.rt { background: linear-gradient(180deg, #7cf5b1, #27c273); }
.buttons-area { display: flex; flex-direction: column; align-items: center; gap: 8px; }
.shoulders { display: flex; justify-content: space-between; gap: 10px; width: 100%; max-width: 190px; }
.shoulder {
  flex: 1; text-align: center; padding: 5px 0; border-radius: 8px; border: 1px solid var(--border-bright);
  background: #0b1119; color: #7d8da3; font-weight: 800; font-size: 10px; letter-spacing: 0.1em;
  transition: background 0.06s, color 0.06s, box-shadow 0.06s;
}
.shoulder.lit { color: #0a0e14; background: var(--amber); border-color: #ffe9a8; box-shadow: 0 0 14px rgba(255, 209, 102, 0.55); }
.play-area { display: flex; align-items: center; justify-content: space-around; gap: 18px; width: 100%; max-width: 200px; }
.dpad {
  width: 76px; height: 76px; display: grid; grid-template-columns: repeat(3, 1fr); grid-template-rows: repeat(3, 1fr);
  gap: 2px; border-radius: 12px; padding: 2px; background: #0b1119; border: 1px solid var(--border);
  transition: border-color 0.06s, box-shadow 0.06s;
}
.dpad.lit { border-color: rgba(255, 209, 102, 0.6); box-shadow: 0 0 12px rgba(255, 209, 102, 0.2); }
.dpad-arm { background: #182334; border: 1px solid #2e4058; border-radius: 4px; transition: background 0.06s, box-shadow 0.06s; }
.dpad-arm.up { grid-area: 1 / 2; }
.dpad-arm.left { grid-area: 2 / 1; }
.dpad-arm.right { grid-area: 2 / 3; }
.dpad-arm.down { grid-area: 3 / 2; }
.dpad-hub { grid-area: 2 / 2; background: #131c29; border: 1px solid #2e4058; border-radius: 4px; }
.dpad-arm.lit { background: var(--amber); border-color: #ffe9a8; box-shadow: 0 0 9px rgba(255, 209, 102, 0.6); }
.face-cluster { position: relative; width: 108px; height: 108px; flex: none; }
.face-btn {
  position: absolute; width: 34px; height: 34px; border-radius: 50%; display: flex; align-items: center; justify-content: center;
  font-weight: 800; font-size: 12px; color: rgba(10, 14, 20, 0.82); opacity: 0.32;
  transition: opacity 0.06s, box-shadow 0.06s, filter 0.06s; user-select: none;
}
.face-btn.y { top: 0; left: 50%; transform: translateX(-50%); background: #ffd24a; }
.face-btn.x { left: 0; top: 50%; transform: translateY(-50%); background: #3b8cff; }
.face-btn.b { right: 0; top: 50%; transform: translateY(-50%); background: #ff5c6c; }
.face-btn.a { bottom: 0; left: 50%; transform: translateX(-50%); background: #38d36b; }
.face-btn.lit { opacity: 1; filter: brightness(1.08); }
.face-btn.a.lit { box-shadow: 0 0 16px rgba(56, 211, 107, 0.85); }
.face-btn.b.lit { box-shadow: 0 0 16px rgba(255, 92, 108, 0.85); }
.face-btn.x.lit { box-shadow: 0 0 16px rgba(59, 140, 255, 0.85); }
.face-btn.y.lit { box-shadow: 0 0 16px rgba(255, 210, 74, 0.85); }
.btn-readout { font-size: 10px; color: var(--muted); text-align: center; }
.filters { display: flex; gap: 6px; flex-wrap: wrap; }
.filter-btn {
  background: #0b1119; color: var(--muted); border: 1px solid var(--border); padding: 5px 10px;
  border-radius: 8px; font-size: 11px; font-weight: 700; cursor: pointer; font-family: var(--sans);
}
.filter-btn:hover { color: var(--text); border-color: #31455f; }
.filter-btn.active { color: #0a0e14; background: #7ee787; border-color: #7ee787; }
.feed { max-height: 340px; overflow-y: auto; display: flex; flex-direction: column; gap: 4px; font-family: var(--mono); font-size: 11px; }
.feed-row { padding: 6px 8px; border-radius: 7px; background: rgba(10, 14, 20, 0.55); border-left: 2px solid var(--border-bright); line-height: 1.55; overflow-wrap: anywhere; }
.feed-row.side-home { border-left-color: var(--home); }
.feed-row.side-away { border-left-color: var(--away); }
.f-clock { color: var(--muted); }
.f-side.home { color: var(--home); font-weight: 800; }
.f-side.away { color: var(--away); font-weight: 800; }
.f-source { padding: 1px 5px; font-size: 9px; border-radius: 5px; }
.f-action { color: #fff; font-weight: 800; margin-left: 4px; }
.f-controls { color: #a9bdd4; margin-left: 4px; }
.f-sep { color: #3a4d63; margin: 0 3px; }
.f-situation { color: #8fd3ff; }
.f-detail { color: #b9a7ff; }
.empty-row { color: var(--muted); font-size: 11px; padding: 8px; }
.telemetry-grid { display: grid; grid-template-columns: minmax(220px, 1fr) minmax(220px, 1fr) minmax(300px, 1.5fr); gap: 16px; }
.tele-side.home { border-top: 2px solid var(--home); }
.tele-side.away { border-top: 2px solid var(--away); }
.mc-label { display: flex; align-items: baseline; justify-content: space-between; font-size: 11px; color: #c8d5e4; margin: 10px 0 6px; }
.mc-label b { font-family: var(--mono); font-size: 13px; color: var(--green); }
.mc-bar { height: 12px; border-radius: 999px; background: #0b1119; border: 1px solid var(--border); overflow: hidden; }
.mc-fill { height: 100%; width: 0; background: linear-gradient(90deg, #2ebf6e, #7cf5b1); transition: width 0.15s linear; }
.tele-row { font-size: 10px; color: var(--muted); margin-top: 8px; font-family: var(--mono); }
.tele-row b { color: #d7e2ef; }
.events { max-height: 230px; overflow-y: auto; display: flex; flex-direction: column; gap: 4px; font-size: 11px; margin-top: 10px; }
.event-row { padding: 4px 6px; border-radius: 6px; background: rgba(10, 14, 20, 0.5); overflow-wrap: anywhere; }
.ev-clock { color: var(--muted); font-family: var(--mono); }
.ev-name { color: #cbd8e8; font-weight: 800; text-transform: uppercase; font-size: 9px; letter-spacing: 0.07em; }
.ev-detail { color: #9fb2c8; }
.ev-score_change .ev-name { color: var(--amber); }
.ev-warmup .ev-name { color: var(--green); }
.ev-kickoff_nudge .ev-name, .ev-halftime_swap .ev-name { color: var(--purple); }
.ev-tier2_decision .ev-name { color: #5df2a1; }
.ev-loop_end .ev-name, .ev-segment_end .ev-name { color: var(--muted); }
@media (max-width: 1280px) {
  .topbar { grid-template-columns: 1fr; gap: 10px; }
  .meta-grid { justify-content: start; }
  .pads-row { grid-template-columns: 1fr; }
  .telemetry-grid { grid-template-columns: 1fr 1fr; }
  .events-panel { grid-column: 1 / -1; }
}
@media (max-width: 820px) {
  .controller { grid-template-columns: 1fr; }
  .telemetry-grid { grid-template-columns: 1fr; }
  .scoreboard { justify-content: flex-start; }
}
</style>
</head>
<body>
<header class="topbar">
  <div>
    <div class="brand">RESTREET <span>LIVE HUD</span> <small>AI CONTROLLER VISUALIZER</small></div>
    <div class="session-block">
      <span class="label">SESSION</span>
      <span id="session-id" class="mono">waiting for session</span>
      <span id="follow-badge" class="badge follow">AUTO-FOLLOW</span>
    </div>
  </div>
  <div class="scoreboard">
    <div class="team home">
      <span class="team-name">HOME</span>
      <span class="team-sub">PAD 0</span>
    </div>
    <div class="score-line">
      <span id="score-home">0</span>
      <span class="score-dash">-</span>
      <span id="score-away">0</span>
    </div>
    <div class="team away">
      <span class="team-name">AWAY</span>
      <span class="team-sub">PAD 1</span>
    </div>
  </div>
  <div class="meta-grid">
    <div class="meta-cell"><span class="label">Mode</span><span id="mode" class="value">-</span></div>
    <div class="meta-cell"><span class="label">Clock</span><span id="clock" class="value mono">-</span></div>
    <div class="meta-cell"><span class="label">Phase</span><span id="phase" class="value mono">-</span></div>
    <div class="meta-cell"><span class="label">State</span><span id="status-pill" class="pill waiting">WAITING</span></div>
  </div>
</header>
<div class="subbar">
  <div class="subbar-group">
    <span class="label">Passes</span>
    <span class="mono"><span id="passes-home">0/0</span> <span class="sep">HOME</span> <span class="sep">|</span> <span id="passes-away">0/0</span> <span class="sep">AWAY</span></span>
  </div>
  <div class="possession-wrap">
    <span class="label">Possession</span>
    <div class="possession-bar"><div id="poss-home" class="poss-home"></div><div id="poss-away" class="poss-away"></div></div>
    <span id="poss-label" class="mono" style="font-size:11px;color:#c3d0e0;min-width:76px;text-align:right;">50% / 50%</span>
  </div>
  <div id="telemetry-source" class="mono">-</div>
</div>
<main>
  <section class="panel pitch-panel">
    <div class="panel-head">
      <h2>Live 2D Tactical Pitch Radar</h2>
      <div class="legend">
        <span class="legend-item"><span class="legend-dot home"></span>Home</span>
        <span class="legend-item"><span class="legend-dot away"></span>Away</span>
        <span class="legend-item"><span class="legend-dot active"></span>Active pad</span>
        <span class="legend-item"><span class="legend-dot ball"></span>Ball</span>
      </div>
    </div>
    <div class="canvas-wrap"><canvas id="pitch-canvas"></canvas></div>
  </section>

  <section class="pads-row">
    <div class="panel pad-card home-pad" id="pad-home">
      <div class="pad-head">
        <span class="pad-team">HOME <small>PAD 0</small></span>
        <span id="action-home" class="action-badge">-</span>
        <span id="source-home" class="src-pill other idle">NO DATA</span>
        <span id="source-raw-home" class="source-raw"></span>
      </div>
      <div class="controller">
        <div class="stick-group">
          <div class="stick-box">
            <div class="stick-ring">
              <div class="stick-axis-h"></div>
              <div class="stick-axis-v"></div>
              <div id="stick-l-home" class="stick-dot"></div>
            </div>
            <span class="stick-label">LEFT STICK</span>
            <span id="val-l-home" class="readout mono">LX +0.00 · LY +0.00</span>
          </div>
          <div class="stick-box">
            <div class="stick-ring">
              <div class="stick-axis-h"></div>
              <div class="stick-axis-v"></div>
              <div id="stick-r-home" class="stick-dot"></div>
            </div>
            <span class="stick-label">RIGHT STICK</span>
            <span id="val-r-home" class="readout mono">RX +0.00 · RY +0.00</span>
          </div>
        </div>
        <div class="trigger-group">
          <div class="trigger">
            <div class="trigger-head"><span>LT</span><span id="val-lt-home" class="mono">0%</span></div>
            <div class="trigger-sub">Street Control / Jockey</div>
            <div class="trigger-bar"><div id="fill-lt-home" class="trigger-fill lt"></div></div>
          </div>
          <div class="trigger">
            <div class="trigger-head"><span>RT</span><span id="val-rt-home" class="mono">0%</span></div>
            <div class="trigger-sub">Sprint</div>
            <div class="trigger-bar"><div id="fill-rt-home" class="trigger-fill rt"></div></div>
          </div>
        </div>
        <div class="buttons-area">
          <div class="shoulders">
            <div id="btn-lb-home" class="shoulder">LB</div>
            <div id="btn-rb-home" class="shoulder">RB</div>
          </div>
          <div class="play-area">
            <div id="dpad-home" class="dpad" aria-label="DPad">
              <div id="dpad-up-home" class="dpad-arm up"></div>
              <div id="dpad-left-home" class="dpad-arm left"></div>
              <div class="dpad-hub"></div>
              <div id="dpad-right-home" class="dpad-arm right"></div>
              <div id="dpad-down-home" class="dpad-arm down"></div>
            </div>
            <div class="face-cluster">
              <div id="btn-y-home" class="face-btn y">Y</div>
              <div id="btn-x-home" class="face-btn x">X</div>
              <div id="btn-b-home" class="face-btn b">B</div>
              <div id="btn-a-home" class="face-btn a">A</div>
            </div>
          </div>
          <div id="btn-readout-home" class="btn-readout mono">buttons: -</div>
        </div>
      </div>
      <div id="pad-meta-home" class="pad-meta">no controller data yet</div>
    </div>

    <div class="panel pad-card away-pad" id="pad-away">
      <div class="pad-head">
        <span class="pad-team">AWAY <small>PAD 1</small></span>
        <span id="action-away" class="action-badge">-</span>
        <span id="source-away" class="src-pill other idle">NO DATA</span>
        <span id="source-raw-away" class="source-raw"></span>
      </div>
      <div class="controller">
        <div class="stick-group">
          <div class="stick-box">
            <div class="stick-ring">
              <div class="stick-axis-h"></div>
              <div class="stick-axis-v"></div>
              <div id="stick-l-away" class="stick-dot"></div>
            </div>
            <span class="stick-label">LEFT STICK</span>
            <span id="val-l-away" class="readout mono">LX +0.00 · LY +0.00</span>
          </div>
          <div class="stick-box">
            <div class="stick-ring">
              <div class="stick-axis-h"></div>
              <div class="stick-axis-v"></div>
              <div id="stick-r-away" class="stick-dot"></div>
            </div>
            <span class="stick-label">RIGHT STICK</span>
            <span id="val-r-away" class="readout mono">RX +0.00 · RY +0.00</span>
          </div>
        </div>
        <div class="trigger-group">
          <div class="trigger">
            <div class="trigger-head"><span>LT</span><span id="val-lt-away" class="mono">0%</span></div>
            <div class="trigger-sub">Street Control / Jockey</div>
            <div class="trigger-bar"><div id="fill-lt-away" class="trigger-fill lt"></div></div>
          </div>
          <div class="trigger">
            <div class="trigger-head"><span>RT</span><span id="val-rt-away" class="mono">0%</span></div>
            <div class="trigger-sub">Sprint</div>
            <div class="trigger-bar"><div id="fill-rt-away" class="trigger-fill rt"></div></div>
          </div>
        </div>
        <div class="buttons-area">
          <div class="shoulders">
            <div id="btn-lb-away" class="shoulder">LB</div>
            <div id="btn-rb-away" class="shoulder">RB</div>
          </div>
          <div class="play-area">
            <div id="dpad-away" class="dpad" aria-label="DPad">
              <div id="dpad-up-away" class="dpad-arm up"></div>
              <div id="dpad-left-away" class="dpad-arm left"></div>
              <div class="dpad-hub"></div>
              <div id="dpad-right-away" class="dpad-arm right"></div>
              <div id="dpad-down-away" class="dpad-arm down"></div>
            </div>
            <div class="face-cluster">
              <div id="btn-y-away" class="face-btn y">Y</div>
              <div id="btn-x-away" class="face-btn x">X</div>
              <div id="btn-b-away" class="face-btn b">B</div>
              <div id="btn-a-away" class="face-btn a">A</div>
            </div>
          </div>
          <div id="btn-readout-away" class="btn-readout mono">buttons: -</div>
        </div>
      </div>
      <div id="pad-meta-away" class="pad-meta">no controller data yet</div>
    </div>
  </section>

  <section class="panel feed-panel">
    <div class="panel-head">
      <h2>Live AI Decision / Tool-Call Feed</h2>
      <div class="filters">
        <button class="filter-btn active" data-filter="all" type="button">All</button>
        <button class="filter-btn" data-filter="home" type="button">Home</button>
        <button class="filter-btn" data-filter="away" type="button">Away</button>
        <button class="filter-btn" data-filter="tier2" type="button">Tier-2 AI Only</button>
      </div>
    </div>
    <div id="feed" class="feed"><div class="empty-row">Waiting for controller actions...</div></div>
  </section>

  <section class="telemetry-grid">
    <div class="panel tele-side home">
      <h3>Home Telemetry</h3>
      <div class="mc-label"><span id="mc-basis-home">Model share of action changes</span><b id="mc-pct-home">0.0%</b></div>
      <div class="mc-bar"><div id="mc-fill-home" class="mc-fill"></div></div>
      <div class="tele-row">Actions <b id="actions-total-home">0</b> · Tier-2 <b id="actions-tier2-home">0</b> · Reflex <b id="actions-reflex-home">0</b></div>
    </div>
    <div class="panel tele-side away">
      <h3>Away Telemetry</h3>
      <div class="mc-label"><span id="mc-basis-away">Model share of action changes</span><b id="mc-pct-away">0.0%</b></div>
      <div class="mc-bar"><div id="mc-fill-away" class="mc-fill"></div></div>
      <div class="tele-row">Actions <b id="actions-total-away">0</b> · Tier-2 <b id="actions-tier2-away">0</b> · Reflex <b id="actions-reflex-away">0</b></div>
    </div>
    <div class="panel events-panel">
      <h3>Recent Task Events</h3>
      <div id="events" class="events"><div class="empty-row">Waiting for task events...</div></div>
    </div>
  </section>
</main>
<script>
(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };
  var MAX_TRAIL = 24;
  var TAU = Math.PI * 2;
  var HOME_COLOR = '#ff5c6c';
  var AWAY_COLOR = '#4da3ff';
  var view = {
    latest: null,
    filter: 'all',
    feedSig: '',
    eventsSig: '',
    trail: [],
    trailSession: null,
    canvasSize: { w: 0, h: 0, dpr: 0 }
  };

  function num(value, fallback) {
    var n = Number(value);
    return Number.isFinite(n) ? n : (fallback || 0);
  }
  function clamp(value, low, high) {
    return Math.max(low, Math.min(high, value));
  }
  function escapeHtml(value) {
    return String(value === null || value === undefined ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }
  function f2(value) {
    return num(value, 0).toFixed(2);
  }
  function signed2(value) {
    var v = num(value, 0);
    return (v >= 0 ? '+' : '') + v.toFixed(2);
  }
  function formatMaybeJson(value) {
    if (value === null || value === undefined) return '';
    if (typeof value === 'object') {
      try { return JSON.stringify(value); } catch (err) { return String(value); }
    }
    return String(value);
  }
  function classifySource(source) {
    var s = String(source || '').toLowerCase();
    if (s.indexOf('tier2') === 0 || s.indexOf('tier_2') === 0 || s === 'if_closed') return 'tier2';
    if (s.indexOf('reflex') === 0) return 'reflex';
    if (s.indexOf('showcase') === 0) return 'showcase';
    if (s.indexOf('human') === 0) return 'human';
    return 'other';
  }
  function sourceLabel(source, cls) {
    var c = cls || classifySource(source);
    if (c === 'tier2') return 'TIER-2 AI';
    if (c === 'reflex') return 'REFLEX';
    if (c === 'showcase') return 'SHOWCASE';
    if (c === 'human') return 'HUMAN';
    var text = String(source || '').trim();
    return text ? text.toUpperCase() : 'UNKNOWN';
  }
  function parseButtons(buttons) {
    var out = {
      a: false, b: false, x: false, y: false, lb: false, rb: false,
      up: false, down: false, left: false, right: false
    };
    var tokens = String(buttons || '').toLowerCase().split(/[,\s+]+/).filter(Boolean);
    for (var i = 0; i < tokens.length; i++) {
      var token = tokens[i];
      if (token === 'a') out.a = true;
      else if (token === 'b') out.b = true;
      else if (token === 'x') out.x = true;
      else if (token === 'y') out.y = true;
      else if (token === 'lb' || token === 'lshoulder') out.lb = true;
      else if (token === 'rb' || token === 'rshoulder') out.rb = true;
      else if (token === 'dpadup' || token === 'dpad_up' || token === 'up') out.up = true;
      else if (token === 'dpaddown' || token === 'dpad_down' || token === 'down') out.down = true;
      else if (token === 'dpadleft' || token === 'dpad_left' || token === 'left') out.left = true;
      else if (token === 'dpadright' || token === 'dpad_right' || token === 'right') out.right = true;
    }
    return out;
  }
  function setText(id, text) {
    var el = $(id);
    if (el) el.textContent = text;
  }
  function setLit(id, lit) {
    var el = $(id);
    if (el) el.classList.toggle('lit', !!lit);
  }

  function updatePad(prefix, pad) {
    var p = pad || {};
    var has = p.has_data === true || (p.action !== null && p.action !== undefined);
    var lx = clamp(num(p.lx), -1, 1);
    var ly = clamp(num(p.ly), -1, 1);
    var rx = clamp(num(p.rx), -1, 1);
    var ry = clamp(num(p.ry), -1, 1);
    var lt = clamp(num(p.lt), 0, 1);
    var rt = clamp(num(p.rt), 0, 1);
    var dotL = $('stick-l-' + prefix);
    if (dotL) dotL.style.transform = 'translate(-50%, -50%) translate(' + (lx * 33).toFixed(1) + 'px, ' + (-ly * 33).toFixed(1) + 'px)';
    var dotR = $('stick-r-' + prefix);
    if (dotR) dotR.style.transform = 'translate(-50%, -50%) translate(' + (rx * 33).toFixed(1) + 'px, ' + (-ry * 33).toFixed(1) + 'px)';
    setText('val-l-' + prefix, 'LX ' + signed2(lx) + ' · LY ' + signed2(ly));
    setText('val-r-' + prefix, 'RX ' + signed2(rx) + ' · RY ' + signed2(ry));
    var ltFill = $('fill-lt-' + prefix);
    if (ltFill) ltFill.style.height = (lt * 100).toFixed(0) + '%';
    var rtFill = $('fill-rt-' + prefix);
    if (rtFill) rtFill.style.height = (rt * 100).toFixed(0) + '%';
    setText('val-lt-' + prefix, Math.round(lt * 100) + '%');
    setText('val-rt-' + prefix, Math.round(rt * 100) + '%');
    var btns = parseButtons(p.buttons);
    setLit('btn-a-' + prefix, btns.a);
    setLit('btn-b-' + prefix, btns.b);
    setLit('btn-x-' + prefix, btns.x);
    setLit('btn-y-' + prefix, btns.y);
    setLit('btn-lb-' + prefix, btns.lb);
    setLit('btn-rb-' + prefix, btns.rb);
    setLit('dpad-up-' + prefix, btns.up);
    setLit('dpad-down-' + prefix, btns.down);
    setLit('dpad-left-' + prefix, btns.left);
    setLit('dpad-right-' + prefix, btns.right);
    var dpad = $('dpad-' + prefix);
    if (dpad) dpad.classList.toggle('lit', btns.up || btns.down || btns.left || btns.right);
    setText('btn-readout-' + prefix, 'buttons: ' + (p.buttons || '-'));
    var actionEl = $('action-' + prefix);
    if (actionEl) actionEl.textContent = has && p.action ? String(p.action) : '-';
    var cls = p.source_class || classifySource(p.intent_source);
    var pill = $('source-' + prefix);
    if (pill) {
      pill.className = 'src-pill ' + cls + (has ? '' : ' idle');
      pill.textContent = has ? sourceLabel(p.intent_source, cls) : 'NO DATA';
    }
    setText('source-raw-' + prefix, has && p.intent_source ? String(p.intent_source) : '');
    var card = $('pad-' + prefix);
    if (card) card.classList.toggle('intent-active', !!p.intent_active);
    var bits = [];
    if (p.active_slot !== null && p.active_slot !== undefined) bits.push('slot ' + p.active_slot);
    if (p.situation) bits.push(String(p.situation));
    if (p.command_index !== null && p.command_index !== undefined) bits.push('cmd #' + p.command_index);
    if (p.seq !== null && p.seq !== undefined) bits.push('seq ' + p.seq);
    if (p.plan_step !== null && p.plan_step !== undefined) bits.push('plan ' + formatMaybeJson(p.plan_step));
    setText('pad-meta-' + prefix, bits.join(' · ') || 'no controller data yet');
  }

  function updateStats(d) {
    var stats = d.stats || {};
    var pitch = d.pitch || null;
    setText('session-id', d.session_id || 'waiting for session');
    var follow = $('follow-badge');
    if (follow) {
      if (d.replay) {
        follow.textContent = 'REPLAY' + (d.replay_hz ? ' ' + d.replay_hz + ' Hz' : '');
        follow.className = 'badge replay' + (d.replay_done ? ' done' : '');
      } else if (d.auto_follow) {
        follow.textContent = 'AUTO-FOLLOW';
        follow.className = 'badge follow';
      } else {
        follow.textContent = 'PINNED';
        follow.className = 'badge pinned';
      }
    }
    setText('mode', stats.active_mode || (d.session && d.session.active_mode) || '-');
    var score = Array.isArray(stats.score) ? stats.score : [0, 0];
    setText('score-home', String(score[0] !== undefined ? score[0] : 0));
    setText('score-away', String(score[1] !== undefined ? score[1] : 0));
    setText('clock', stats.clock === null || stats.clock === undefined ? '-' : String(stats.clock));
    setText('phase', stats.phase === null || stats.phase === undefined ? '-' : String(stats.phase));
    var pill = $('status-pill');
    if (pill) {
      var text = 'WAITING';
      var cls = 'pill waiting';
      if (d.session_id && pitch) {
        text = stats.active ? 'ACTIVE' : 'PAUSED';
        cls = 'pill ' + (stats.active ? 'active' : 'paused');
      } else if (d.session_id) {
        text = 'NO SIGNAL';
        cls = 'pill paused';
      }
      pill.textContent = text;
      pill.className = cls;
    }
    var passes = stats.passes || {};
    var ph = passes.home || { completed: 0, attempted: 0 };
    var pa = passes.away || { completed: 0, attempted: 0 };
    setText('passes-home', num(ph.completed) + '/' + num(ph.attempted));
    setText('passes-away', num(pa.completed) + '/' + num(pa.attempted));
    var poss = stats.possession || { home: 50, away: 50 };
    var phPct = clamp(num(poss.home, 50), 0, 100);
    var paPct = clamp(num(poss.away, 50), 0, 100);
    var possHome = $('poss-home');
    if (possHome) possHome.style.width = phPct.toFixed(1) + '%';
    var possAway = $('poss-away');
    if (possAway) possAway.style.width = paPct.toFixed(1) + '%';
    setText('poss-label', phPct.toFixed(0) + '% / ' + paPct.toFixed(0) + '%');
    var sourceText = '-';
    if (pitch && pitch.source) sourceText = String(pitch.source).toUpperCase();
    if (pitch && pitch.seq !== undefined && pitch.seq !== null) sourceText += ' · SEQ ' + pitch.seq;
    if (d.replay) sourceText += ' · REPLAY';
    setText('telemetry-source', sourceText);
  }

  function actionDetail(a) {
    var parts = [];
    if (a.plan_step !== null && a.plan_step !== undefined) parts.push('plan ' + formatMaybeJson(a.plan_step));
    if (a.event !== null && a.event !== undefined) parts.push('event ' + formatMaybeJson(a.event));
    if (a.active_slot !== null && a.active_slot !== undefined) parts.push('slot ' + a.active_slot);
    if (a.command_index !== null && a.command_index !== undefined) parts.push('cmd #' + a.command_index);
    if (a.ticks_since_tier1 !== null && a.ticks_since_tier1 !== undefined) parts.push('+tier1 ' + a.ticks_since_tier1 + 'ms');
    return parts.join(' · ') || '-';
  }

  function renderFeed(d) {
    var feed = $('feed');
    if (!feed) return;
    var actions = Array.isArray(d && d.recent_actions) ? d.recent_actions : [];
    var sig = view.filter + '|' + JSON.stringify(actions);
    if (sig === view.feedSig) return;
    view.feedSig = sig;
    var filtered = actions.slice().reverse().filter(function (a) {
      if (view.filter === 'home') return a.side === 'home';
      if (view.filter === 'away') return a.side === 'away';
      if (view.filter === 'tier2') return (a.source_class || classifySource(a.intent_source)) === 'tier2';
      return true;
    }).slice(0, 30);
    if (!filtered.length) {
      feed.innerHTML = '<div class="empty-row">No matching controller actions yet.</div>';
      return;
    }
    var rows = filtered.map(function (a) {
      var side = a.side === 'away' ? 'away' : 'home';
      var cls = a.source_class || classifySource(a.intent_source);
      var sourceName = sourceLabel(a.intent_source, cls);
      var clock = a.clock === null || a.clock === undefined ? '--' : String(a.clock);
      var action = a.action ? String(a.action) : 'unknown';
      var btnText = a.buttons ? String(a.buttons) : '-';
      var controls = 'btn ' + btnText +
        ' · L(' + signed2(a.lx) + ',' + signed2(a.ly) + ')' +
        ' R(' + signed2(a.rx) + ',' + signed2(a.ry) + ')' +
        ' LT ' + f2(a.lt) + ' RT ' + f2(a.rt);
      var situation = a.situation ? String(a.situation) : '-';
      var detail = actionDetail(a);
      return '<div class="feed-row side-' + side + '">' +
        '<span class="f-clock">[' + escapeHtml(clock) + ']</span> ' +
        '<span class="f-side ' + side + '">[' + side.toUpperCase() + ']</span> ' +
        '<span class="f-source src-pill ' + cls + '">[' + escapeHtml(sourceName) + ']</span> ' +
        '<span class="f-action">' + escapeHtml(action) + '</span> ' +
        '<span class="f-controls">(' + escapeHtml(controls) + ')</span> ' +
        '<span class="f-sep">|</span> <span class="f-situation">' + escapeHtml(situation) + '</span> ' +
        '<span class="f-sep">|</span> <span class="f-detail">' + escapeHtml(detail) + '</span>' +
        '</div>';
    });
    feed.innerHTML = rows.join('');
  }

  function renderTelemetry(d) {
    var stats = d.stats || {};
    var tv = stats.tier2_vs_reflex || {};
    ['home', 'away'].forEach(function (side) {
      var s = tv[side] || {};
      var pct = clamp(num(s.model_controlled_pct !== undefined ? s.model_controlled_pct : s.tier2_pct, 0), 0, 100);
      var fill = $('mc-fill-' + side);
      if (fill) fill.style.width = pct.toFixed(1) + '%';
      setText('mc-basis-' + side, s.coverage_basis === 'ticks' ? 'Model-controlled ticks' : 'Model share of action changes');
      setText('mc-pct-' + side, pct.toFixed(1) + '%');
      setText('actions-total-' + side, String(num(s.total)));
      setText('actions-tier2-' + side, String(num(s.tier2)));
      setText('actions-reflex-' + side, String(num(s.reflex)));
    });
  }

  function eventDetail(ev) {
    var name = String(ev.event || '');
    if (name === 'score_change') {
      var s = Array.isArray(ev.score) ? ev.score : [0, 0];
      return 'HOME ' + num(s[0]) + ' - ' + num(s[1]) + ' AWAY';
    }
    if (name === 'segment_start' || name === 'segment_end') {
      var segBits = [];
      if (ev.segment !== undefined) segBits.push('segment ' + ev.segment);
      if (ev.home_attack) segBits.push('home attack ' + ev.home_attack);
      return segBits.join(' · ');
    }
    if (name === 'warmup') {
      return [ev.side, ev.kind, ev.cached ? 'cached' : '', ev.build_ms !== undefined ? 'build ' + ev.build_ms + 'ms' : '']
        .filter(Boolean).join(' · ');
    }
    if (name === 'kickoff_nudge') return 'pad ' + ev.pad + (ev.ok === false ? ' failed' : ' ok');
    if (name === 'halftime_swap') return 'home attack ' + (ev.home_attack || '?');
    if (name === 'model_request' || name === 'model_result') {
      return [ev.side + ' #' + ev.request_id, ev.trigger || ev.status, ev.intent || ev.reason,
              ev.rtt_ms !== undefined ? ev.rtt_ms + ' ms' : ''].filter(Boolean).join(' · ');
    }
    if (name === 'tier2_decision') {
      var bits = [];
      if (ev.side) bits.push(String(ev.side));
      if (ev.source) bits.push(String(ev.source));
      if (ev.intent) bits.push(String(ev.intent));
      if (ev.accepted !== undefined) bits.push(ev.accepted ? 'accepted' : 'rejected');
      if (ev.rtt_ms !== undefined) bits.push('rtt ' + ev.rtt_ms + 'ms');
      if (ev.reason) bits.push(String(ev.reason));
      return bits.join(' · ');
    }
    if (name === 'progress') {
      return 'commands ' + (ev.commands !== undefined ? ev.commands : '?') + ' · home attack ' + (ev.home_attack || '?');
    }
    if (name === 'loop_end') {
      return (ev.reason || 'ended') + ' · commands ' + (ev.commands !== undefined ? ev.commands : '?') +
        (ev.elapsed_s !== undefined ? ' · ' + ev.elapsed_s + 's' : '');
    }
    var skip = { event: 1, clock: 1, seq: 1, t_mono_ms: 1, wall_unix: 1 };
    var parts = [];
    Object.keys(ev || {}).forEach(function (key) {
      if (skip[key]) return;
      var value = ev[key];
      if (value === null || value === undefined) return;
      parts.push(key + '=' + (typeof value === 'object' ? formatMaybeJson(value) : String(value)));
    });
    return parts.slice(0, 5).join(' · ');
  }

  function renderEvents(d) {
    var box = $('events');
    if (!box) return;
    var raw = Array.isArray(d && d.recent_events) ? d.recent_events : [];
    var sig = JSON.stringify(raw);
    if (sig === view.eventsSig) return;
    view.eventsSig = sig;
    var events = raw.slice().reverse();
    var highlights = events.filter(function (ev) { return ev && ev.event !== 'progress'; });
    if (highlights.length) events = highlights;
    events = events.slice(0, 25);
    if (!events.length) {
      box.innerHTML = '<div class="empty-row">No task events yet.</div>';
      return;
    }
    box.innerHTML = events.map(function (ev) {
      var name = ev && ev.event ? String(ev.event) : 'event';
      var clock = ev && ev.clock !== null && ev.clock !== undefined
        ? String(ev.clock)
        : (ev && ev.seq !== null && ev.seq !== undefined ? '#' + ev.seq : '--');
      var detail = eventDetail(ev || {});
      return '<div class="event-row ev-' + escapeHtml(name) + '">' +
        '<span class="ev-clock">[' + escapeHtml(clock) + ']</span> ' +
        '<span class="ev-name">' + escapeHtml(name.replace(/_/g, ' ')) + '</span>' +
        (detail ? ' <span class="ev-detail">' + escapeHtml(detail) + '</span>' : '') +
        '</div>';
    }).join('');
  }

  function updateTrail(d) {
    var pitch = d && d.pitch;
    var ball = pitch && Array.isArray(pitch.ball) ? pitch.ball : null;
    if (!pitch) { view.trail = []; return; }
    if (!ball || ball.length < 3) return;
    if (view.trailSession !== d.session_id) {
      view.trailSession = d.session_id;
      view.trail = [];
    }
    var x = num(ball[0]);
    var z = num(ball[2]);
    var height = num(ball[1]);
    var last = view.trail[view.trail.length - 1];
    if (!last || Math.hypot(x - last.x, z - last.z) > 0.05) {
      view.trail.push({ x: x, z: z, h: height });
      if (view.trail.length > MAX_TRAIL) view.trail.shift();
    }
  }

  function render(d) {
    if (!d || typeof d !== 'object') return;
    view.latest = d;
    updateStats(d);
    updatePad('home', d.home_pad);
    updatePad('away', d.away_pad);
    renderFeed(d);
    renderTelemetry(d);
    renderEvents(d);
    updateTrail(d);
  }

  function ensureCanvas() {
    var canvas = $('pitch-canvas');
    if (!canvas) return null;
    var wrap = canvas.parentElement || canvas;
    var rect = wrap.getBoundingClientRect();
    var width = Math.max(320, Math.round(rect.width || 960));
    var height = Math.max(240, Math.round(rect.height || (width * 0.5625)));
    var dpr = window.devicePixelRatio || 1;
    var size = view.canvasSize;
    if (!size.w || Math.abs(size.w - width) > 1 || Math.abs(size.h - height) > 1 || size.dpr !== dpr || !canvas.width) {
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      canvas.style.width = width + 'px';
      canvas.style.height = height + 'px';
      view.canvasSize = { w: width, h: height, dpr: dpr };
    }
    var ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx: ctx, w: width, h: height };
  }

  function drawFrame(nowMs) {
    requestAnimationFrame(drawFrame);
    var c = ensureCanvas();
    if (!c) return;
    var ctx = c.ctx;
    var w = c.w;
    var h = c.h;
    ctx.clearRect(0, 0, w, h);
    var bg = ctx.createLinearGradient(0, 0, w, h);
    bg.addColorStop(0, '#0b1420');
    bg.addColorStop(1, '#081019');
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, w, h);
    var padX = Math.max(22, w * 0.035);
    var padY = Math.max(20, h * 0.05);
    var scale = Math.min((w - padX * 2) / 126, (h - padY * 2) / 80);
    var fw = 126 * scale;
    var fh = 80 * scale;
    var ox = (w - fw) / 2;
    var oy = (h - fh) / 2;
    var mx = function (x) { return ox + (63 - clamp(num(x), -70, 70)) * scale; };
    var mz = function (z) { return oy + (40 - clamp(num(z), -45, 45)) * scale; };
    var stripeCount = 10;
    for (var i = 0; i < stripeCount; i++) {
      ctx.fillStyle = i % 2 === 0 ? 'rgba(28, 78, 62, 0.55)' : 'rgba(22, 63, 51, 0.55)';
      ctx.fillRect(ox + (fw / stripeCount) * i, oy, fw / stripeCount + 0.5, fh);
    }
    ctx.save();
    ctx.strokeStyle = 'rgba(190, 226, 214, 0.55)';
    ctx.fillStyle = 'rgba(190, 226, 214, 0.55)';
    ctx.lineWidth = Math.max(1.2, scale * 0.32);
    ctx.strokeRect(ox, oy, fw, fh);
    ctx.beginPath();
    ctx.moveTo(mx(0), oy);
    ctx.lineTo(mx(0), oy + fh);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(mx(0), mz(0), 10 * scale, 0, TAU);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(mx(0), mz(0), Math.max(2, 1.2 * scale), 0, TAU);
    ctx.fill();
    ctx.strokeRect(mx(-63), mz(-22), 16 * scale, 44 * scale);
    ctx.strokeRect(mx(47), mz(-22), 16 * scale, 44 * scale);
    ctx.strokeRect(mx(-63), mz(-12), 8 * scale, 24 * scale);
    ctx.strokeRect(mx(55), mz(-12), 8 * scale, 24 * scale);
    ctx.beginPath();
    ctx.arc(mx(-50), mz(0), Math.max(1.5, 0.8 * scale), 0, TAU);
    ctx.fill();
    ctx.beginPath();
    ctx.arc(mx(50), mz(0), Math.max(1.5, 0.8 * scale), 0, TAU);
    ctx.fill();
    ctx.strokeStyle = 'rgba(255, 227, 138, 0.85)';
    ctx.fillStyle = 'rgba(255, 227, 138, 0.10)';
    ctx.lineWidth = Math.max(1.5, scale * 0.42);
    var goalDepth = 4.5 * scale;
    var goalHalf = 10 * scale;
    var goals = [
      { x: ox - goalDepth, y: mz(0) - goalHalf, w: goalDepth, h: goalHalf * 2 },
      { x: ox + fw, y: mz(0) - goalHalf, w: goalDepth, h: goalHalf * 2 }
    ];
    goals.forEach(function (g) {
      ctx.fillRect(g.x, g.y, g.w, g.h);
      ctx.strokeRect(g.x, g.y, g.w, g.h);
    });
    ctx.restore();
    ctx.save();
    ctx.font = '600 ' + Math.max(9, Math.round(Math.min(w, h) * 0.024)) + 'px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillStyle = 'rgba(190, 210, 230, 0.38)';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'top';
    ctx.fillText('ADIDAS Z5 · X ±63 · Z ±40', ox, Math.max(3, oy - 17));
    ctx.textAlign = 'right';
    ctx.fillText('HOME 0-4 · AWAY 5-9', ox + fw, Math.max(3, oy - 17));
    ctx.restore();
    var pitch = view.latest && view.latest.pitch;
    if (!pitch) {
      ctx.save();
      ctx.fillStyle = 'rgba(230, 237, 245, 0.7)';
      ctx.font = '600 15px system-ui, -apple-system, Segoe UI, sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('Waiting for live pitch telemetry...', w / 2, h / 2);
      ctx.restore();
      return;
    }
    var activeSlots = {};
    var active = Array.isArray(pitch.active) ? pitch.active : [];
    active.forEach(function (slot) {
      if (slot !== null && slot !== undefined) activeSlots[slot] = true;
    });
    var players = Array.isArray(pitch.players) ? pitch.players : [];
    var baseRadius = clamp(scale * 2.15, 8.5, 17);
    var pulse = 0.5 + 0.5 * Math.sin(nowMs / 280);
    var ordered = players.slice().sort(function (a, b) {
      return (activeSlots[a[0]] ? 1 : 0) - (activeSlots[b[0]] ? 1 : 0);
    });
    ordered.forEach(function (player) {
      if (!Array.isArray(player) || player.length < 5) return;
      var slot = player[0];
      var team = num(player[1], 0);
      var px = mx(player[2]);
      var py = mz(player[4]);
      var color = team === 0 ? HOME_COLOR : AWAY_COLOR;
      var isActive = !!activeSlots[slot];
      if (isActive) {
        ctx.save();
        ctx.beginPath();
        ctx.arc(px, py, baseRadius + 5 + pulse * 2.5, 0, TAU);
        ctx.strokeStyle = 'rgba(255, 229, 138, ' + (0.65 + pulse * 0.35).toFixed(2) + ')';
        ctx.lineWidth = 2.4;
        ctx.shadowColor = '#ffe58a';
        ctx.shadowBlur = 14 + pulse * 8;
        ctx.stroke();
        ctx.restore();
      }
      ctx.save();
      ctx.beginPath();
      ctx.arc(px, py, baseRadius, 0, TAU);
      ctx.fillStyle = color;
      ctx.fill();
      ctx.lineWidth = isActive ? 2 : 1.2;
      ctx.strokeStyle = isActive ? '#fff6d5' : 'rgba(255, 255, 255, 0.35)';
      ctx.stroke();
      ctx.fillStyle = '#0a0e14';
      ctx.font = '700 ' + Math.max(9, Math.round(baseRadius * 0.95)) + 'px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(String(slot), px, py + 0.5);
      ctx.restore();
    });
    var trail = view.trail;
    if (trail.length > 1) {
      for (var t = 0; t < trail.length; t++) {
        var pt = trail[t];
        var alpha = (t / trail.length) * 0.45;
        ctx.beginPath();
        ctx.arc(mx(pt.x), mz(pt.z), 2 + (t / trail.length) * 2.4, 0, TAU);
        ctx.fillStyle = 'rgba(255, 230, 130, ' + alpha.toFixed(3) + ')';
        ctx.fill();
      }
    }
    var ball = Array.isArray(pitch.ball) ? pitch.ball : null;
    if (ball && ball.length >= 3) {
      var bx = mx(ball[0]);
      var bz = mz(ball[2]);
      var height = Math.max(0, num(ball[1], 0));
      var lift = Math.min(height * 5, 20);
      ctx.save();
      ctx.beginPath();
      ctx.ellipse(bx, bz + 1, Math.max(3, 7 - height * 0.9), Math.max(2, 4.2 - height * 0.5), 0, 0, TAU);
      ctx.fillStyle = 'rgba(0, 0, 0, 0.5)';
      ctx.fill();
      ctx.restore();
      var ballY = bz - lift;
      ctx.save();
      ctx.beginPath();
      ctx.arc(bx, ballY, 5.2, 0, TAU);
      var grad = ctx.createRadialGradient(bx - 1.8, ballY - 2, 0.5, bx, ballY, 6.5);
      grad.addColorStop(0, '#fffbe6');
      grad.addColorStop(0.65, '#ffe066');
      grad.addColorStop(1, '#d9a514');
      ctx.fillStyle = grad;
      ctx.shadowColor = 'rgba(255, 224, 102, 0.85)';
      ctx.shadowBlur = 10;
      ctx.fill();
      ctx.lineWidth = 1;
      ctx.strokeStyle = 'rgba(40, 30, 0, 0.65)';
      ctx.stroke();
      ctx.restore();
      if (height > 0.3) {
        ctx.save();
        ctx.fillStyle = 'rgba(255, 230, 150, 0.8)';
        ctx.font = '600 10px ui-monospace, SFMono-Regular, Menlo, monospace';
        ctx.textAlign = 'left';
        ctx.fillText(height.toFixed(1) + 'ft', bx + 8, ballY - 6);
        ctx.restore();
      }
    }
  }
  requestAnimationFrame(drawFrame);

  var filterButtons = document.querySelectorAll('.filter-btn');
  filterButtons.forEach(function (btn) {
    btn.addEventListener('click', function () {
      view.filter = btn.getAttribute('data-filter') || 'all';
      filterButtons.forEach(function (other) {
        other.classList.toggle('active', other === btn);
      });
      if (view.latest) renderFeed(view.latest);
    });
  });

  function connectStream() {
    fetch('/api/state', { cache: 'no-store' })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (payload) {
        if (payload && !view.latest) render(payload);
      })
      .catch(function () {});
    var source = new EventSource('/api/stream');
    source.onmessage = function (event) {
      try {
        render(JSON.parse(event.data));
      } catch (err) {
        // Ignore malformed frames; the next fresh frame replaces it.
      }
    };
    source.onerror = function () {
      var pill = $('status-pill');
      if (pill && !view.latest) {
        pill.textContent = 'RECONNECTING';
        pill.className = 'pill waiting';
      }
    };
  }
  connectStream();
})();
</script>
</body>
</html>
"""

_INDEX_BYTES = INDEX_HTML.encode("utf-8")


class LiveHudServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], handler_class: Any, tailer: SessionTailer):
        self.tailer = tailer
        self.stop_event = threading.Event()
        super().__init__(server_address, handler_class, bind_and_activate=True)


class HudRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ReStreetLiveHud/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass

    def _handle_stream(self) -> None:
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
        tailer = self.server.tailer
        stop_event = self.server.stop_event
        while not stop_event.is_set():
            try:
                payload = json.dumps(
                    tailer.snapshot(), separators=(",", ":"), allow_nan=False
                )
                frame = ("data: " + payload + "\n\n").encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                break
            except (ValueError, TypeError):
                pass
            if stop_event.wait(STREAM_INTERVAL_S):
                break

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            self._send_bytes(200, "text/html; charset=utf-8", _INDEX_BYTES)
        elif path == "/api/state":
            try:
                body = json.dumps(
                    self.server.tailer.snapshot(), separators=(",", ":"), allow_nan=False
                ).encode("utf-8")
            except (ValueError, TypeError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)[:200]}).encode("utf-8")
                self._send_bytes(500, "application/json", body)
                return
            self._send_bytes(200, "application/json", body)
        elif path == "/api/stream":
            self._handle_stream()
        else:
            body = json.dumps({"ok": False, "error": "not_found"}).encode("utf-8")
            self._send_bytes(404, "application/json", body)

    def do_HEAD(self) -> None:
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            self._send_bytes(200, "text/html; charset=utf-8", _INDEX_BYTES)
        elif path == "/api/state":
            self.do_GET()
        else:
            body = json.dumps({"ok": False, "error": "not_found"}).encode("utf-8")
            self._send_bytes(404, "application/json", body)


def make_server(tailer: SessionTailer, port: int = DEFAULT_PORT, host: str = LOOPBACK_HOST) -> LiveHudServer:
    if host != LOOPBACK_HOST:
        raise ValueError("HUD server binds 127.0.0.1 only")
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError("port must be between 0 and 65535")
    return LiveHudServer((host, port), HudRequestHandler, tailer)


def serve(tailer: SessionTailer, port: int = DEFAULT_PORT) -> int:
    server = make_server(tailer, port=port)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.2},
        daemon=True,
        name="restreet-live-hud",
    )
    thread.start()
    address = server.server_address
    if tailer.replay_hz is not None:
        mode = "replay %.2f Hz" % tailer.replay_hz
    elif tailer.pin is None:
        mode = "auto-follow"
    else:
        mode = "pinned " + tailer.pin
    print(
        "ReStreet Live HUD: http://%s:%d (%s, sessions: %s; Ctrl+C stops only the HUD)" % (
            address[0], address[1], mode, tailer.sessions_root
        ),
        flush=True,
    )
    previous_term = None
    try:
        previous_term = signal.getsignal(signal.SIGTERM)

        def _stop(_signum: int, _frame: Any) -> None:
            server.stop_event.set()

        signal.signal(signal.SIGTERM, _stop)
    except (ValueError, AttributeError, OSError):
        previous_term = None
    try:
        while not server.stop_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        server.stop_event.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
        if previous_term is not None:
            try:
                signal.signal(signal.SIGTERM, previous_term)
            except (ValueError, OSError):
                pass
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only live match HUD and AI controller visualizer for ReStreet sessions."
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT,
        help="loopback port to listen on (default: 8765; always bound to 127.0.0.1)",
    )
    parser.add_argument(
        "--session", default=None,
        help="pin one session ID under --sessions-root (default: auto-follow newest)",
    )
    parser.add_argument(
        "--sessions-root", type=Path, default=DEFAULT_SESSIONS_ROOT,
        help="session directory root (default: build/macos/logs/agent-play)",
    )
    parser.add_argument(
        "--replay-hz", type=float, default=None,
        help="replay a completed session at N recorded pitch samples per second",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not (0 <= args.port <= 65535):
        print("restreet-live-hud: port must be between 0 and 65535", file=sys.stderr)
        return 2
    if args.replay_hz is not None and (not math.isfinite(args.replay_hz) or args.replay_hz <= 0):
        print("restreet-live-hud: --replay-hz must be a positive number", file=sys.stderr)
        return 2
    try:
        tailer = SessionTailer(
            sessions_root=args.sessions_root,
            session=args.session,
            replay_hz=args.replay_hz,
        )
    except ValueError as exc:
        print("restreet-live-hud: " + str(exc), file=sys.stderr)
        return 2
    return serve(tailer, port=args.port)


if __name__ == "__main__":
    sys.exit(main())
