#!/usr/bin/env python3
"""Harbor-style match task CLI for ReStreet.

Subcommands:
  run    --session ID --spec task.json  (or inline flags)
         Optionally provisions the offline match via Worker W2's
         ``restreet_env.match_provisioner``, warms up both agents at kickoff,
         streams paired controls via persistent keepalive Unix IPC across
         halves and halftime side-swaps, logs task-events.jsonl and
         action-effects.jsonl, guarantees release_all on exit and writes
         task-run.json.
  verify --session-dir PATH [--spec task.json] [--output PATH]
         Runs the standalone Harbor post-match verifier.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import match_task as MT  # noqa: E402
from restreet_env import pitch as P  # noqa: E402
from restreet_env import session as S  # noqa: E402

ONLY_PHASE = 12
STREAM_TTL_MS = MT.STREAM_TTL_MS
IDLE_POLL_SECONDS = 0.05
STOP_SAFETY_RESERVE = 0.45
MAX_CONSECUTIVE_STALE = 6
MAX_AGE_MS = 300.0


def emit(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")), flush=True)


def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _open_jsonl_writer(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("w", encoding="utf-8")


def _write_jsonl(handle, payload: Dict[str, Any]) -> None:
    handle.write(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                            allow_nan=False) + "\n")
    handle.flush()


def _percentiles(values: Sequence[float]) -> Tuple[float, float, float]:
    if not values:
        return 0.0, 0.0, 0.0
    ordered = sorted(float(v) for v in values)
    p50 = ordered[len(ordered) // 2]
    index = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return round(p50, 3), round(ordered[index], 3), round(ordered[-1], 3)


# ---------------------------------------------------------------------------
# Spec resolution
# ---------------------------------------------------------------------------

def _agent_from_args(args: argparse.Namespace, side: str, kind: str) -> MT.AgentSpec:
    prefix = side + "_"
    return MT.AgentSpec(
        kind=kind,
        model=getattr(args, prefix + "model", None),
        api_key_file=getattr(args, prefix + "api_key_file", None),
        api_base=getattr(args, prefix + "api_base", None),
        temperature=(
            getattr(args, prefix + "temperature")
            if getattr(args, prefix + "temperature") is not None else 0.0
        ),
        ttl_ms=(
            getattr(args, prefix + "ttl_ms")
            if getattr(args, prefix + "ttl_ms") is not None else 450
        ),
        trigger_mode=(
            getattr(args, prefix + "trigger_mode")
            if getattr(args, prefix + "trigger_mode") is not None else "periodic"
        ),
        artificial_latency_ms=(
            getattr(args, prefix + "artificial_latency_ms")
            if getattr(args, prefix + "artificial_latency_ms") is not None else 0.0
        ),
        fallback_mode=(
            getattr(args, prefix + "fallback_mode")
            if getattr(args, prefix + "fallback_mode") is not None else "predictive"
        ),
    )


def build_spec_from_args(args: argparse.Namespace) -> MT.MatchTaskSpec:
    if args.spec:
        spec = MT.load_task_spec(args.spec)
        home_kind = args.home if args.home is not None else spec.home_agent.kind
        away_kind = args.away if args.away is not None else spec.away_agent.kind
        home = _agent_from_args(args, "home", home_kind)
        away = _agent_from_args(args, "away", away_kind)
        # Preserve unspecified model/key/base fields from the spec file.
        if args.home_model is None:
            home.model = spec.home_agent.model
        if args.home_api_key_file is None:
            home.api_key_file = spec.home_agent.api_key_file
        if args.home_api_base is None:
            home.api_base = spec.home_agent.api_base
        if args.home_temperature is None:
            home.temperature = spec.home_agent.temperature
        if args.home_ttl_ms is None:
            home.ttl_ms = spec.home_agent.ttl_ms
        if args.home_trigger_mode is None:
            home.trigger_mode = spec.home_agent.trigger_mode
        if args.home_artificial_latency_ms is None:
            home.artificial_latency_ms = spec.home_agent.artificial_latency_ms
        if args.home_fallback_mode is None:
            home.fallback_mode = spec.home_agent.fallback_mode
        home.min_call_interval_s = spec.home_agent.min_call_interval_s
        if args.away_model is None:
            away.model = spec.away_agent.model
        if args.away_api_key_file is None:
            away.api_key_file = spec.away_agent.api_key_file
        if args.away_api_base is None:
            away.api_base = spec.away_agent.api_base
        if args.away_temperature is None:
            away.temperature = spec.away_agent.temperature
        if args.away_ttl_ms is None:
            away.ttl_ms = spec.away_agent.ttl_ms
        if args.away_trigger_mode is None:
            away.trigger_mode = spec.away_agent.trigger_mode
        if args.away_artificial_latency_ms is None:
            away.artificial_latency_ms = spec.away_agent.artificial_latency_ms
        if args.away_fallback_mode is None:
            away.fallback_mode = spec.away_agent.fallback_mode
        away.min_call_interval_s = spec.away_agent.min_call_interval_s
        if args.artificial_latency_ms is not None:
            home.artificial_latency_ms = float(args.artificial_latency_ms)
            away.artificial_latency_ms = float(args.artificial_latency_ms)
        spec = MT.MatchTaskSpec(
            task_id=args.task_id if args.task_id is not None else spec.task_id,
            mode=args.mode if args.mode is not None else spec.mode,
            match_type=args.match_type if args.match_type is not None else spec.match_type,
            identical_teams=(
                args.identical_teams
                if args.identical_teams is not None else spec.identical_teams
            ),
            max_match_seconds=(
                args.seconds if args.seconds is not None else spec.max_match_seconds
            ),
            hz=args.hz if args.hz is not None else spec.hz,
            home_agent=home,
            away_agent=away,
            verification=spec.verification,
            full_match=(
                args.full_match if args.full_match is not None else spec.full_match
            ),
        )
        return spec.validate()
    mode = args.mode or "ai-vs-ai"
    home_kind = args.home or ("human" if mode == "human-vs-ai" else "predictive")
    away_kind = args.away or ("cpu" if mode == "ai-vs-cpu" else "predictive")
    home = _agent_from_args(args, "home", home_kind)
    away = _agent_from_args(args, "away", away_kind)
    if args.artificial_latency_ms is not None:
        home.artificial_latency_ms = float(args.artificial_latency_ms)
        away.artificial_latency_ms = float(args.artificial_latency_ms)
    spec = MT.MatchTaskSpec(
        task_id=args.task_id or "restreet-match",
        mode=mode,
        match_type=args.match_type or "five-a-side",
        identical_teams=(
            args.identical_teams if args.identical_teams is not None else True
        ),
        max_match_seconds=args.seconds if args.seconds is not None else 240.0,
        hz=args.hz if args.hz is not None else 20.0,
        home_agent=home,
        away_agent=away,
        verification=MT.VerificationSpec(),
        full_match=bool(args.full_match),
    )
    return spec.validate()


# ---------------------------------------------------------------------------
# Run command
# ---------------------------------------------------------------------------

def _clock_number(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _valid_stream_one_response(response: Any, ttl_ms: int) -> bool:
    if not isinstance(response, dict) or response.get("ok") is not True:
        return False
    if response.get("error") is not None:
        return False
    if "ttl_ms" in response and response.get("ttl_ms") != ttl_ms:
        return False
    if "player" in response and response.get("player") != 1:
        return False
    return True


def run_task(args: argparse.Namespace) -> int:
    session_id = S.validate_session_id(args.session)
    spec = build_spec_from_args(args)
    directory, meta, socket_path = S.control_socket_path(session_id)
    if meta.get("telemetry") is not True:
        raise S.SessionError("match task run requires a telemetry session")
    if spec.mode == "ai-vs-ai" and meta.get("dual") is not True:
        raise S.SessionError("ai-vs-ai match task requires a dual session")
    if spec.mode == "ai-vs-cpu" and meta.get("dual") is True:
        raise S.SessionError("ai-vs-cpu match task requires a single-pad session")
    if spec.mode == "human-vs-ai" and meta.get("human_ai") is not True:
        raise S.SessionError("human-vs-ai match task requires a human_ai session")

    # Allow Worker W2's provisioner to run menus/setup before we take the control loop.
    provisioning_result: Optional[Dict[str, Any]] = None
    if args.provision:
        provisioning_result = MT.provision_match_task(session_id, spec, meta=meta)
        if isinstance(provisioning_result, dict) and provisioning_result.get("ok") is False:
            detail = provisioning_result.get("error") or provisioning_result.get("code")
            raise S.SessionError("match provisioning failed: " + str(detail or "unknown"))
        directory, meta, socket_path = S.control_socket_path(session_id)
        if spec.mode == "human-vs-ai" and meta.get("human_ai") is not True:
            raise S.SessionError("human-vs-ai match task requires a human_ai session")

    events_path = Path(args.events_jsonl) if args.events_jsonl else directory / "task-events.jsonl"
    effects_path = Path(args.effects_jsonl) if args.effects_jsonl else directory / "action-effects.jsonl"
    pitch_out_path = Path(args.pitch_jsonl) if args.pitch_jsonl else directory / "pitch-positions.jsonl"
    summary_path = Path(args.summary_out) if args.summary_out else directory / "task-run.json"

    events_handle = _open_jsonl_writer(events_path)
    effects_handle = _open_jsonl_writer(effects_path)
    pitch_handle = _open_jsonl_writer(pitch_out_path)

    stop_flag = {"stop": False, "signal": None}

    def _on_signal(signum, _frame):
        stop_flag["stop"] = True
        stop_flag["signal"] = signum

    prev_sigint = signal.signal(signal.SIGINT, _on_signal)
    prev_sigterm = signal.signal(signal.SIGTERM, _on_signal)

    daemon = MT.load_restreet_daemon()
    client = daemon.PersistentControlClient(socket_path, timeout=3.0)
    home_agent = MT.TwoTierAgent(
        0, spec.home_agent, task=spec, side="home", flip_z=bool(args.flip_z)
    )
    away_agent = MT.TwoTierAgent(
        1, spec.away_agent, task=spec, side="away", flip_z=bool(args.flip_z)
    )

    started_mono = time.monotonic()
    started_unix = time.time()
    budget_end = started_mono + float(spec.max_match_seconds)
    loop_period = 1.0 / max(5.0, min(60.0, float(spec.hz)))
    pitch_path = directory / S.PITCH_FILE_NAME
    rel_ms = lambda: round((time.monotonic() - started_mono) * 1000.0, 3)

    def log_event(event: Dict[str, Any]) -> None:
        payload = dict(event)
        payload.setdefault("t_mono_ms", rel_ms())
        payload.setdefault("wall_unix", round(time.time(), 3))
        _write_jsonl(events_handle, payload)

    state = "PAUSED_OR_STOPPAGE"
    exit_reason = "time_budget"
    fatal_error: Optional[str] = None
    last_seq = 0
    commands = 0
    releases_sent = 0
    active_segments = 0
    halftime_swaps = 0
    consecutive_stale = 0
    ipc_latencies_ms: List[float] = []
    decision_gaps_ms: List[float] = []
    last_active_cmd_mono: Optional[float] = None
    last_score: Optional[List[int]] = None
    last_clock: Optional[int] = None
    home_attack: Optional[str] = args.home_attack
    warmup_logged = {"home": False, "away": False}
    active_started_mono: Optional[float] = None
    active_accumulated = 0.0
    last_effect_key: Dict[str, Any] = {"home": None, "away": None}
    last_progress_log = started_mono
    phase2_since: Optional[float] = None
    last_kickoff_nudge_mono: float = 0.0
    saw_first_half_active = False
    halftime_resumed = False
    saw_second_half_active = False
    halftime_reached = False
    halftime_wait_since: Optional[float] = None
    halftime_nudge_attempts = 0
    last_halftime_nudge_mono = 0.0
    full_time_wait_since: Optional[float] = None

    def safe_release() -> bool:
        nonlocal releases_sent
        payload = {"cmd": "release_all"}
        try:
            response = client.request(payload, timeout=3.0)
            releases_sent += 1
            ok = isinstance(response, dict) and response.get("ok") is True
            if not ok:
                log_event({"event": "release_error", "error": str(response)[:200]})
            return ok
        except Exception as exc:
            releases_sent += 1
            try:
                response = S.send_control_request(socket_path, payload, timeout=3.0)
                ok = isinstance(response, dict) and response.get("ok") is True
                if not ok:
                    log_event({"event": "release_error", "error": str(response)[:200]})
                return ok
            except Exception:
                log_event({"event": "release_error",
                           "error": type(exc).__name__ + ": " + str(exc)[:200]})
                return False

    release_ok = False
    try:
        status = client.request({"cmd": "status"}, timeout=3.0)
        log_event({"event": "start", "task_id": spec.task_id, "session_id": session_id,
                   "mode": spec.mode, "match_type": spec.match_type, "hz": spec.hz,
                   "max_match_seconds": spec.max_match_seconds,
                   "full_match": spec.full_match,
                   "provisioning": provisioning_result})
        if not isinstance(status, dict) or status.get("running") is not True:
            exit_reason = "session_not_running"
            fatal_error = "session_not_running"
        else:
            next_tick = time.monotonic()
            while not stop_flag["stop"]:
                now = time.monotonic()
                if now >= budget_end - STOP_SAFETY_RESERVE:
                    exit_reason = "time_budget"
                    break
                try:
                    remaining = S.require_live_metadata(meta, hold_ms=STREAM_TTL_MS)
                except S.SessionError as exc:
                    exit_reason = "session_deadline" if "deadline" in str(exc) else "session_stopped"
                    break
                if remaining < STOP_SAFETY_RESERVE:
                    exit_reason = "session_deadline"
                    break
                if now < next_tick:
                    time.sleep(min(next_tick - now, 0.05))
                    continue

                try:
                    raw = P.read(pitch_path, after=last_seq)
                except Exception:
                    raw = {"ok": False, "error": "read_error"}
                if not isinstance(raw, dict) or raw.get("ok") is not True:
                    consecutive_stale += 1
                    if state == "ACTIVE_PLAY":
                        if consecutive_stale >= MAX_CONSECUTIVE_STALE:
                            if not safe_release():
                                fatal_error = "release_failed"
                            state = "PAUSED_OR_STOPPAGE"
                            if active_started_mono is not None:
                                active_accumulated += time.monotonic() - active_started_mono
                                active_started_mono = None
                    next_tick = time.monotonic() + (0.015 if state == "ACTIVE_PLAY" else IDLE_POLL_SECONDS)
                    continue

                consecutive_stale = 0
                seq = int(raw["seq"])
                if seq > last_seq:
                    last_seq = seq
                _write_jsonl(pitch_handle, raw)

                phase = int(raw.get("phase", -1))
                paused = int(raw.get("paused", 1))
                age_ms = float(raw.get("age_ms", 999.0))
                active_pair = raw.get("active", (-1, -1))
                has_p0 = isinstance(active_pair, (list, tuple)) and len(active_pair) == 2 and int(active_pair[0]) >= 0
                has_p1 = isinstance(active_pair, (list, tuple)) and len(active_pair) == 2 and int(active_pair[1]) >= 0
                if spec.mode == "ai-vs-ai":
                    players_active = has_p0 and has_p1
                elif spec.mode == "human-vs-ai":
                    players_active = has_p1
                else:
                    players_active = has_p0
                is_live_play = (
                    phase == ONLY_PHASE and paused == 0 and age_ms <= MAX_AGE_MS
                    and players_active
                )
                if not is_live_play:
                    now_idle = time.monotonic()
                    if state == "ACTIVE_PLAY":
                        if not safe_release():
                            fatal_error = "release_failed"
                        if active_started_mono is not None:
                            active_accumulated += now_idle - active_started_mono
                            active_started_mono = None
                        state = "PAUSED_OR_STOPPAGE"
                        log_event({"event": "segment_end", "seq": seq, "clock": raw.get("clock"),
                                   "score": raw.get("score")})
                    # Full-regulation full-time stop once the second half has ended.
                    if (spec.full_match and saw_second_half_active
                            and last_clock is not None
                            and (last_clock >= 2380 or last_clock == 0)):
                        if full_time_wait_since is None:
                            full_time_wait_since = now_idle
                        if now_idle - full_time_wait_since >= 6.0:
                            exit_reason = "full_time"
                            log_event({"event": "full_time", "seq": seq,
                                       "clock": last_clock, "score": last_score})
                            break
                    else:
                        full_time_wait_since = None
                    # Automatic halftime resume nudge for agent-only modes.
                    halftime_out = (
                        saw_first_half_active and not halftime_resumed
                        and last_clock is not None and last_clock >= 1190
                        and (phase != ONLY_PHASE or paused == 1)
                    )
                    if halftime_out:
                        halftime_reached = True
                        if halftime_wait_since is None:
                            halftime_wait_since = now_idle
                        if (spec.mode in ("ai-vs-ai", "ai-vs-cpu")
                                and halftime_nudge_attempts < 3
                                and now_idle - halftime_wait_since >= 4.5
                                and (halftime_nudge_attempts == 0
                                     or now_idle - last_halftime_nudge_mono >= 5.0)):
                            try:
                                r_nudge = client.request(
                                    {"cmd": "act", "player": 0, "buttons": "A",
                                     "lx": 0.0, "ly": 0.0, "rx": 0.0, "ry": 0.0,
                                     "lt": 0.0, "rt": 0.0, "hold_ms": 180},
                                    timeout=min(remaining, 4.0),
                                )
                                last_halftime_nudge_mono = time.monotonic()
                                halftime_nudge_attempts += 1
                                log_event({
                                    "event": "halftime_resume_nudge", "pad": 0,
                                    "attempt": halftime_nudge_attempts, "seq": seq,
                                    "clock": last_clock,
                                    "ok": isinstance(r_nudge, dict) and r_nudge.get("ok") is True,
                                })
                            except Exception as exc:
                                last_halftime_nudge_mono = time.monotonic()
                                halftime_nudge_attempts += 1
                                log_event({
                                    "event": "halftime_resume_nudge", "pad": 0,
                                    "attempt": halftime_nudge_attempts, "seq": seq,
                                    "clock": last_clock, "ok": False,
                                    "error": type(exc).__name__ + ": " + str(exc)[:160],
                                })
                    elif not halftime_resumed:
                        halftime_wait_since = None
                    # Auto-nudge post-goal / opening kickoffs cleanly when waiting in phase == 2.
                    if (spec.mode != "human-vs-ai"
                            and phase == 2 and paused == 0 and players_active
                            and age_ms <= MAX_AGE_MS):
                        if phase2_since is None:
                            phase2_since = now_idle
                        elif (now_idle - phase2_since >= 1.8
                              and now_idle - last_kickoff_nudge_mono >= 3.0):
                            cand = raw.get("candidate_team")
                            pad = int(cand) if cand in (0, 1) and (spec.mode == "ai-vs-ai" or cand == 0) else 0
                            nudge_lx = -0.5 if pad == 0 else 0.5
                            try:
                                r_nudge = client.request(
                                    {"cmd": "act", "player": pad, "buttons": "A",
                                     "lx": nudge_lx, "ly": 0.0, "rx": 0.0, "ry": 0.0,
                                     "lt": 0.0, "rt": 0.0, "hold_ms": 180},
                                    timeout=min(remaining, 4.0),
                                )
                                last_kickoff_nudge_mono = time.monotonic()
                                log_event({"event": "kickoff_nudge", "pad": pad, "seq": seq,
                                           "ok": isinstance(r_nudge, dict) and r_nudge.get("ok") is True})
                            except Exception as exc:
                                last_kickoff_nudge_mono = time.monotonic()
                                log_event({"event": "kickoff_nudge_error", "pad": pad,
                                           "error": type(exc).__name__ + ": " + str(exc)[:160]})
                    else:
                        phase2_since = None
                    next_tick = time.monotonic() + IDLE_POLL_SECONDS
                    continue
                phase2_since = None
                if not halftime_resumed:
                    halftime_wait_since = None
                full_time_wait_since = None

                score = raw.get("score")
                clock = raw.get("clock")
                clock_value = _clock_number(clock)
                if last_score is not None and score != last_score:
                    log_event({"event": "score_change", "seq": seq, "clock": clock,
                               "score": score})
                last_score = score
                last_clock = clock_value

                if state != "ACTIVE_PLAY":
                    active_segments += 1
                    if args.home_attack is None and daemon.is_kickoff_formation(raw):
                        inferred = daemon.infer_home_attack_from_kickoff(raw)
                        if inferred is not None:
                            if home_attack is None:
                                home_attack = inferred
                                log_event({"event": "kickoff_inferred", "seq": seq,
                                           "home_attack": home_attack})
                            elif inferred != home_attack:
                                home_attack = inferred
                                halftime_swaps += 1
                                log_event({"event": "halftime_swap", "seq": seq,
                                           "home_attack": home_attack})
                    elif home_attack is None:
                        inferred = daemon.infer_home_attack_from_kickoff(raw)
                        home_attack = inferred or "right"
                        log_event({"event": "kickoff_inferred", "seq": seq,
                                   "home_attack": home_attack,
                                   "inferred": inferred is not None})
                    state = "ACTIVE_PLAY"
                    active_started_mono = time.monotonic()
                    last_active_cmd_mono = None
                    log_event({
                        "event": "segment_start", "segment": active_segments,
                        "seq": seq, "clock": clock, "score": score,
                        "home_attack": home_attack,
                    })
                    for side, agent in (("home", home_agent), ("away", away_agent)):
                        if agent.kind in ("cpu", "human"):
                            continue
                        if not agent.warmup_built:
                            info = agent.warm_up(home_attack)
                            log_event({
                                "event": "warmup", "side": side, "kind": agent.kind,
                                "cached": info.get("cached"),
                                "build_ms": info.get("build_ms"),
                                "prompt_chars": info.get("prompt_chars"),
                                "catalog_source": info.get("catalog_source"),
                            })
                            warmup_logged[side] = True

                if clock_value is not None and clock_value < 1200:
                    saw_first_half_active = True
                if halftime_swaps >= 1:
                    halftime_reached = True
                second_half = (
                    halftime_reached or halftime_resumed
                    or (clock_value is not None and clock_value > 1200)
                    or halftime_swaps >= 1
                )
                if second_half:
                    halftime_reached = True
                    if saw_first_half_active and not halftime_resumed:
                        halftime_resumed = True
                        log_event({"event": "halftime_resumed", "seq": seq,
                                   "clock": clock_value, "score": score})
                    saw_second_half_active = True

                current_home_attack = home_attack or "left"
                t_req = time.monotonic()
                rel_request_ms = round((t_req - started_mono) * 1000.0, 3)
                wall_request = time.time()
                log_home_result: Optional[Dict[str, Any]] = None
                log_away_result: Optional[Dict[str, Any]] = None

                if spec.mode == "ai-vs-ai":
                    home_result = home_agent.step(raw, home_attack=current_home_attack,
                                                  flip_z=bool(args.flip_z))
                    away_result = away_agent.step(raw, home_attack=current_home_attack,
                                                  flip_z=bool(args.flip_z))
                    try:
                        first = MT.make_stream_payload_action(home_result["action"], STREAM_TTL_MS)
                        second = MT.make_stream_payload_action(away_result["action"], STREAM_TTL_MS)
                    except ValueError as exc:
                        fatal_error = "invalid_action: " + str(exc)
                        exit_reason = "invalid_action"
                        break
                    payload = {
                        "cmd": "stream_pair", "first": first, "second": second,
                        "ttl_ms": STREAM_TTL_MS,
                    }
                    try:
                        resp = client.request(payload, timeout=min(remaining, 3.0))
                    except Exception as exc:
                        log_event({"event": "stream_error", "seq": seq,
                                   "error": type(exc).__name__ + ": " + str(exc)[:200]})
                        if not safe_release():
                            fatal_error = "release_failed"
                        state = "PAUSED_OR_STOPPAGE"
                        if active_started_mono is not None:
                            active_accumulated += time.monotonic() - active_started_mono
                            active_started_mono = None
                        next_tick = time.monotonic() + IDLE_POLL_SECONDS
                        continue
                    ipc_ms = (time.monotonic() - t_req) * 1000.0
                    if not MT.check_stream_response(resp, STREAM_TTL_MS):
                        log_event({"event": "stream_error", "seq": seq,
                                   "error": "invalid_stream_response"})
                        if not safe_release():
                            fatal_error = "release_failed"
                        state = "PAUSED_OR_STOPPAGE"
                        if active_started_mono is not None:
                            active_accumulated += time.monotonic() - active_started_mono
                            active_started_mono = None
                        next_tick = time.monotonic() + IDLE_POLL_SECONDS
                        continue
                    log_home_result = home_result
                    log_away_result = away_result
                elif spec.mode == "human-vs-ai":
                    away_result = away_agent.step(raw, home_attack=current_home_attack,
                                                  flip_z=bool(args.flip_z))
                    try:
                        second = MT.make_stream_payload_action(away_result["action"], STREAM_TTL_MS)
                    except ValueError as exc:
                        fatal_error = "invalid_action: " + str(exc)
                        exit_reason = "invalid_action"
                        break
                    payload = {
                        "cmd": "stream_one", "player": 1, "action": second,
                        "ttl_ms": STREAM_TTL_MS,
                    }
                    try:
                        resp = client.request(payload, timeout=min(remaining, 3.0))
                    except Exception as exc:
                        log_event({"event": "stream_error", "seq": seq,
                                   "error": type(exc).__name__ + ": " + str(exc)[:200]})
                        if not safe_release():
                            fatal_error = "release_failed"
                        state = "PAUSED_OR_STOPPAGE"
                        if active_started_mono is not None:
                            active_accumulated += time.monotonic() - active_started_mono
                            active_started_mono = None
                        next_tick = time.monotonic() + IDLE_POLL_SECONDS
                        continue
                    ipc_ms = (time.monotonic() - t_req) * 1000.0
                    if not _valid_stream_one_response(resp, STREAM_TTL_MS):
                        log_event({"event": "stream_error", "seq": seq,
                                   "error": "invalid_stream_response"})
                        if not safe_release():
                            fatal_error = "release_failed"
                        state = "PAUSED_OR_STOPPAGE"
                        if active_started_mono is not None:
                            active_accumulated += time.monotonic() - active_started_mono
                            active_started_mono = None
                        next_tick = time.monotonic() + IDLE_POLL_SECONDS
                        continue
                    log_away_result = away_result
                else:
                    home_result = home_agent.step(raw, home_attack=current_home_attack,
                                                  flip_z=bool(args.flip_z))
                    action = home_result["action"]
                    hold_ms = max(40, min(250, int(round(1000.0 / max(5.0, float(spec.hz))))))
                    payload = {
                        "cmd": "act", "player": 0,
                        "buttons": action.get("buttons", ""),
                        "lx": action.get("lx", 0.0), "ly": action.get("ly", 0.0),
                        "rx": action.get("rx", 0.0), "ry": action.get("ry", 0.0),
                        "lt": action.get("lt", 0.0), "rt": action.get("rt", 0.0),
                        "hold_ms": hold_ms,
                    }
                    try:
                        resp = client.request(payload, timeout=min(remaining, 3.0))
                    except Exception as exc:
                        log_event({"event": "act_error", "seq": seq,
                                   "error": type(exc).__name__ + ": " + str(exc)[:200]})
                        if not safe_release():
                            fatal_error = "release_failed"
                        state = "PAUSED_OR_STOPPAGE"
                        if active_started_mono is not None:
                            active_accumulated += time.monotonic() - active_started_mono
                            active_started_mono = None
                        next_tick = time.monotonic() + IDLE_POLL_SECONDS
                        continue
                    ipc_ms = (time.monotonic() - t_req) * 1000.0
                    if not isinstance(resp, dict) or resp.get("ok") is not True:
                        log_event({"event": "act_error", "seq": seq,
                                   "error": str(resp)[:200]})
                        if not safe_release():
                            fatal_error = "release_failed"
                        state = "PAUSED_OR_STOPPAGE"
                        if active_started_mono is not None:
                            active_accumulated += time.monotonic() - active_started_mono
                            active_started_mono = None
                        next_tick = time.monotonic() + IDLE_POLL_SECONDS
                        continue
                    log_home_result = home_result

                commands += 1
                ipc_latencies_ms.append(ipc_ms)
                if last_active_cmd_mono is not None:
                    decision_gaps_ms.append((t_req - last_active_cmd_mono) * 1000.0)
                last_active_cmd_mono = t_req

                def record_effect(side: str, team: int, result: Optional[Dict[str, Any]]) -> None:
                    if result is None:
                        return
                    action = result.get("action", {})
                    primitive = result.get("primitive", "hold")
                    source = result.get("intent_source", "unknown")
                    state_info = result.get("state") or {}
                    key = (
                        primitive, source, bool(result.get("intent_active")),
                        action.get("buttons", ""), action.get("lt", 0.0),
                        action.get("rt", 0.0), action.get("rx", 0.0), action.get("ry", 0.0),
                    )
                    if last_effect_key.get(side) == key:
                        return
                    last_effect_key[side] = key
                    _write_jsonl(effects_handle, {
                        "command_index": commands,
                        "team": team,
                        "side": side,
                        "action": primitive,
                        "intent_source": source,
                        "intent_active": bool(result.get("intent_active")),
                        "buttons": action.get("buttons", ""),
                        "lx": action.get("lx", 0.0),
                        "ly": action.get("ly", 0.0),
                        "rx": action.get("rx", 0.0),
                        "ry": action.get("ry", 0.0),
                        "lt": action.get("lt", 0.0),
                        "rt": action.get("rt", 0.0),
                        "seq": raw.get("seq"),
                        "sample_mono_ns": raw.get("monotonic_ns"),
                        "t_mono_ms": rel_request_ms,
                        "wall_unix": round(wall_request, 3),
                        "active_slot": state_info.get("active_slot"),
                        "situation": state_info.get("situation"),
                        "attempted": raw.get("attempted"),
                        "completed": raw.get("completed"),
                        "score": raw.get("score"),
                        "candidate_team": raw.get("candidate_team"),
                        "ticks_since_tier1": result.get("step_ms"),
                    })

                record_effect("home", 0, log_home_result)
                if log_away_result is not None:
                    record_effect("away", 1, log_away_result)

                if t_req - last_progress_log >= 5.0:
                    last_progress_log = t_req
                    log_event({
                        "event": "progress", "seq": seq, "clock": clock,
                        "score": score, "commands": commands,
                        "segments": active_segments, "home_attack": current_home_attack,
                    })

                next_tick = t_req + loop_period
                if next_tick < time.monotonic():
                    next_tick = time.monotonic()

        if stop_flag["stop"]:
            exit_reason = "stop_signal"
        log_event({"event": "loop_end", "reason": exit_reason,
                   "commands": commands, "elapsed_s": round(time.monotonic() - started_mono, 3)})
    finally:
        if active_started_mono is not None:
            active_accumulated += time.monotonic() - active_started_mono
            active_started_mono = None
        release_ok = safe_release()
        client.close()
        home_agent.close()
        away_agent.close()
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        for handle in (events_handle, effects_handle, pitch_handle):
            try:
                handle.close()
            except OSError:
                pass

    ipc_p50, ipc_p95, ipc_max = _percentiles(ipc_latencies_ms)
    gap_p50, gap_p95, gap_max = _percentiles(decision_gaps_ms)
    elapsed_s = round(time.monotonic() - started_mono, 3)
    summary = {
        "schema_version": 1,
        "ok": bool(release_ok) and fatal_error is None and commands > 0,
        "task_id": spec.task_id,
        "session_id": session_id,
        "mode": spec.mode,
        "match_type": spec.match_type,
        "task_spec": spec.to_dict(),
        "started_unix": round(started_unix, 3),
        "elapsed_s": elapsed_s,
        "exit_reason": exit_reason,
        "error": fatal_error,
        "commands": commands,
        "releases_sent": releases_sent,
        "release_all_ok": bool(release_ok),
        "active_segments": active_segments,
        "halftime_swaps": halftime_swaps,
        "full_match": bool(spec.full_match),
        "halftime_resumed": bool(halftime_resumed),
        "saw_second_half_active": bool(saw_second_half_active),
        "halftime_resume_attempts": halftime_nudge_attempts,
        "home_attack_final": home_attack,
        "active_seconds": round(active_accumulated, 3),
        "score_final": last_score,
        "clock_final": last_clock,
        "seq_final": last_seq,
        "ipc_mode": "persistent" if client.persistent_ok else "per_request_fallback",
        "ipc_connects": client.connects,
        "ipc_fallbacks": client.fallbacks,
        "ipc_p50_ms": ipc_p50,
        "ipc_p95_ms": ipc_p95,
        "ipc_max_ms": ipc_max,
        "decision_gap_p50_ms": gap_p50,
        "decision_gap_p95_ms": gap_p95,
        "decision_gap_max_ms": gap_max,
        "decision_gap_count": len(decision_gaps_ms),
        "provisioning": provisioning_result,
        "warmup": {
            "home": home_agent.warmup_info,
            "away": away_agent.warmup_info,
        },
        "warmup_events_logged": warmup_logged,
        "agents": {
            "home": home_agent.summary(),
            "away": away_agent.summary(),
        },
        "artifacts": {
            "events_jsonl": events_path.name,
            "effects_jsonl": effects_path.name,
            "pitch_jsonl": pitch_out_path.name,
            "summary_json": summary_path.name,
        },
    }
    _write_json(summary_path, summary)
    emit({
        "ok": summary["ok"],
        "session_id": session_id,
        "task_id": spec.task_id,
        "mode": spec.mode,
        "commands": commands,
        "release_all_ok": bool(release_ok),
        "exit_reason": exit_reason,
        "summary_path": str(summary_path),
    })
    return 0 if summary["ok"] else 1


# ---------------------------------------------------------------------------
# Verify command
# ---------------------------------------------------------------------------

def _load_verifier_module():
    import importlib.util
    path = HERE / "verify-match-task.py"
    spec = importlib.util.spec_from_file_location("verify_match_task_cli", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("verify-match-task.py unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_task(args: argparse.Namespace) -> int:
    verifier = _load_verifier_module()
    spec = None
    if args.spec:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    report = verifier.verify_and_write(args.session_dir, spec=spec, output=args.output)
    emit({
        "verdict": report.get("verdict"),
        "failures": report.get("failures", []),
        "session_id": report.get("session_id"),
        "task_id": report.get("task_id"),
    })
    return 0 if report.get("verdict") == "PASS" else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser("run", help="run a Harbor match task against a live session")
    run.add_argument("--session", required=True)
    run.add_argument("--spec", default=None)
    run.add_argument("--task-id", default=None)
    run.add_argument("--home", choices=MT.POLICY_KINDS + ("human",), default=None)
    run.add_argument("--away", choices=MT.POLICY_KINDS + ("cpu",), default=None)
    run.add_argument("--mode", choices=MT.VALID_MODES, default=None)
    run.add_argument("--match-type", choices=MT.VALID_MATCH_TYPES, default=None)
    run.add_argument("--seconds", type=float, default=None)
    run.add_argument("--hz", type=float, default=None)
    run.add_argument("--full-match", dest="full_match", action="store_true",
                     default=None,
                     help="auto-resume halftime and exit cleanly at full time")
    run.add_argument("--identical-teams", dest="identical_teams", action="store_true",
                     default=None)
    run.add_argument("--no-identical-teams", dest="identical_teams", action="store_false")
    run.add_argument("--provision", action="store_true",
                     help="invoke restreet_env.match_provisioner before streaming")
    run.add_argument("--flip-z", action="store_true")
    run.add_argument("--home-attack", choices=("left", "right"), default=None)
    run.add_argument("--artificial-latency-ms", type=float, default=None)
    run.add_argument("--events-jsonl", default=None)
    run.add_argument("--effects-jsonl", default=None)
    run.add_argument("--pitch-jsonl", default=None)
    run.add_argument("--summary-out", default=None)
    for side in ("home", "away"):
        run.add_argument("--" + side + "-model", default=None)
        run.add_argument("--" + side + "-api-key-file", default=None)
        run.add_argument("--" + side + "-api-base", default=None)
        run.add_argument("--" + side + "-temperature", type=float, default=None)
        run.add_argument("--" + side + "-ttl-ms", type=int, default=None)
        run.add_argument("--" + side + "-trigger-mode", choices=MT.VALID_TRIGGER_MODES,
                         default=None)
        run.add_argument("--" + side + "-artificial-latency-ms", type=float, default=None)
        run.add_argument("--" + side + "-fallback-mode",
                         choices=MT.VALID_FALLBACK_MODES, default=None)

    verify = subparsers.add_parser("verify", help="verify one match task session directory")
    verify.add_argument("--session-dir", required=True)
    verify.add_argument("--spec", default=None)
    verify.add_argument("--output", default=None)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return run_task(args)
        if args.command == "verify":
            return verify_task(args)
        parser.error("unknown command")
    except (ValueError, S.SessionError, MT.ProvisioningUnavailable) as exc:
        emit({"ok": False, "error": str(exc)})
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
