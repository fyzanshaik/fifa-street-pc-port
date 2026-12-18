#!/usr/bin/env python3
"""Match-long uninterrupted dual-pad controller daemon (Design A1 + A4).

Eliminates the 15-second burst boundary and 5.05s inter-burst stationary gaps by
running a persistent supervised phase state machine across an entire match:
  - PAUSED_OR_STOPPAGE -> releases both pads immediately, waits cleanly for
    live unpaused phase-12 resumption without exiting.
  - HALFTIME_SWAP -> automatically detects end-change from kickoff formations.
  - ACTIVE_PLAY -> streams lease-refreshed paired controls at ~15-30 Hz over a
    persistent keepalive Unix socket (with automatic per-request fallback).
  - Supports both `--policy predictive` (Design A4: velocity filter, intercept
    solver, ray-occluded passing lanes, lead passing, speculative pre-aim) and
    `--policy baseline` (`choose_continuous_action` from restreet-duel.py) for
    controlled A/B comparisons.
"""
import argparse
import importlib.util
import json
import math
import signal
import socket
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import pitch as P
from restreet_env import predictive_control as PC
from restreet_env import session as S

# Load shared helpers from restreet-duel.py cleanly without duplicating validation.
_DUEL_SPEC = importlib.util.spec_from_file_location("restreet_duel", HERE / "restreet-duel.py")
_DUEL = importlib.util.module_from_spec(_DUEL_SPEC)
_DUEL_SPEC.loader.exec_module(_DUEL)

ONLY_PHASE = 12
STREAM_TTL_MS = 350
DEFAULT_LOOP_HZ = 20.0
IDLE_POLL_SECONDS = 0.05
STOP_SAFETY_RESERVE = 0.45
MAX_CONSECUTIVE_STALE = 6


class PersistentControlClient:
    """Keepalive Unix-socket NDJSON client with automatic per-request fallback."""

    def __init__(self, socket_path, timeout=3.0):
        self.socket_path = str(socket_path)
        self.timeout = float(timeout)
        self._sock = None
        self._buf = bytearray()
        self.persistent_ok = True
        self.connects = 0
        self.fallbacks = 0

    def close(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._buf.clear()

    def _connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self._sock = sock
        self._buf.clear()
        self.connects += 1

    def _read_line(self):
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                line = bytes(self._buf[:nl])
                del self._buf[:nl + 1]
                return line
            chunk = self._sock.recv(4096)
            if not chunk:
                return b""
            self._buf.extend(chunk)
            if len(self._buf) > S.MAX_CONTROL_RESPONSE_BYTES:
                raise S.SessionError("control response too large")

    def request(self, payload, timeout=None):
        t = self.timeout if timeout is None else float(timeout)
        if not self.persistent_ok:
            return S.send_control_request(self.socket_path, payload, timeout=t)
        raw = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
        for attempt in range(2):
            try:
                if self._sock is None:
                    self._connect()
                self._sock.settimeout(t)
                self._sock.sendall(raw)
                line = self._read_line()
                if not line:
                    self.close()
                    if attempt == 0:
                        continue
                    self.persistent_ok = False
                    self.fallbacks += 1
                    return S.send_control_request(self.socket_path, payload, timeout=t)
                resp = json.loads(line.decode("utf-8"))
                if not isinstance(resp, dict):
                    raise S.SessionError("invalid control response")
                return resp
            except (OSError, socket.timeout, ValueError):
                self.close()
                if attempt == 0:
                    continue
                self.persistent_ok = False
                self.fallbacks += 1
                return S.send_control_request(self.socket_path, payload, timeout=t)


def infer_home_attack_from_kickoff(sample):
    """Infer team 0 attack direction from kickoff/start positions (home mean x vs away mean x)."""
    xs = {0: [], 1: []}
    for _slot, team, x, _y, _z in sample.get("players", ()):
        if team in (0, 1):
            xs[team].append(float(x))
    if not xs[0] or not xs[1]:
        return None
    m0 = sum(xs[0]) / len(xs[0])
    m1 = sum(xs[1]) / len(xs[1])
    if abs(m0 - m1) < 10.0:
        return None
    # Team 0 on negative X means it attacks +X ("left" in Adidas Z5 camera);
    # Team 0 on positive X means it attacks -X ("right").
    return "left" if m0 < m1 else "right"


def is_kickoff_formation(sample):
    """True when ball is near center spot and teams occupy opposite halves."""
    bx, _by, bz = (float(v) for v in sample["ball"])
    if math.hypot(bx, bz) > 6.0:
        return False
    return infer_home_attack_from_kickoff(sample) is not None


def run_daemon(args):
    stop_flag = {"stop": False}

    def _on_signal(_signum, _frame):
        stop_flag["stop"] = True

    prev_sigint = signal.signal(signal.SIGINT, _on_signal)
    prev_sigterm = signal.signal(signal.SIGTERM, _on_signal)

    session_id = S.validate_session_id(args.session)
    directory, meta, socket_path = S.control_socket_path(session_id)
    if meta.get("dual") is not True or meta.get("telemetry") is not True:
        raise RuntimeError("Session requires both --dual and --telemetry")

    pitch_path = directory / S.PITCH_FILE_NAME
    client = PersistentControlClient(socket_path, timeout=3.0)
    pred_ctrl = PC.PredictiveController()

    loop_period = 1.0 / max(5.0, min(30.0, float(args.hz)))
    home_attack = args.home_attack
    flip_z = bool(args.flip_z)
    policy_name = args.policy

    started_mono = time.monotonic()
    budget_end = started_mono + float(args.seconds)
    last_seq = 0
    state = "PAUSED_OR_STOPPAGE"
    active_segments = 0
    commands_sent = 0
    releases_sent = 0
    halftime_swaps = 0
    stale_retries = 0
    consecutive_stale = 0
    ipc_latencies_ms = []
    decision_gaps_ms = []
    last_active_cmd_mono = None
    last_score = None
    last_clock = None
    exit_reason = "time_budget"

    def _safe_release():
        nonlocal releases_sent, last_active_cmd_mono
        last_active_cmd_mono = None
        try:
            resp = client.request({"cmd": "release_all"}, timeout=3.0)
            releases_sent += 1
            return isinstance(resp, dict) and resp.get("ok") is True
        except Exception:
            try:
                resp = S.send_control_request(socket_path, {"cmd": "release_all"}, timeout=3.0)
                releases_sent += 1
                return isinstance(resp, dict) and resp.get("ok") is True
            except Exception:
                return False

    try:
        status = client.request({"cmd": "status"}, timeout=3.0)
        if not isinstance(status, dict) or status.get("running") is not True:
            return {"ok": False, "reason": "session_not_running"}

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
                    stale_retries += 1
                    if consecutive_stale >= MAX_CONSECUTIVE_STALE:
                        _safe_release()
                        state = "PAUSED_OR_STOPPAGE"
                next_tick = time.monotonic() + (0.015 if state == "ACTIVE_PLAY" else IDLE_POLL_SECONDS)
                continue

            consecutive_stale = 0
            seq = int(raw["seq"])
            if seq > last_seq:
                last_seq = seq
            phase = int(raw["phase"])
            paused = int(raw["paused"])
            age_ms = float(raw.get("age_ms", 0.0))
            score = list(raw["score"])
            clock = int(raw["clock"])

            active_pair = raw.get("active", (-1, -1))
            has_p0 = int(active_pair[0]) >= 0
            has_p1 = int(active_pair[1]) >= 0
            is_live_play = (phase == ONLY_PHASE and paused == 0 and age_ms <= _DUEL.MAX_AGE_MS
                            and (has_p0 or has_p1))

            if not is_live_play:
                if state == "ACTIVE_PLAY":
                    _safe_release()
                    state = "PAUSED_OR_STOPPAGE"
                next_tick = time.monotonic() + IDLE_POLL_SECONDS
                continue

            # Entering ACTIVE_PLAY from stoppage: check kickoff side swap automatically!
            if state != "ACTIVE_PLAY":
                active_segments += 1
                if args.auto_swap_sides and is_kickoff_formation(raw):
                    inferred = infer_home_attack_from_kickoff(raw)
                    if inferred is not None:
                        if home_attack is None:
                            home_attack = inferred
                        elif inferred != home_attack:
                            home_attack = inferred
                            halftime_swaps += 1
                elif home_attack is None:
                    inferred = infer_home_attack_from_kickoff(raw)
                    home_attack = inferred or "right"
                state = "ACTIVE_PLAY"
                last_active_cmd_mono = None
                if args.events_jsonl:
                    with open(args.events_jsonl, "a", encoding="utf-8") as ef:
                        ef.write(json.dumps({
                            "event": "segment_start", "segment": active_segments,
                            "seq": seq, "clock": clock, "score": score,
                            "home_attack": home_attack, "elapsed_s": round(time.monotonic() - started_mono, 3),
                        }) + "\n")

            if last_score is not None and score != last_score and args.events_jsonl:
                with open(args.events_jsonl, "a", encoding="utf-8") as ef:
                    ef.write(json.dumps({
                        "event": "score_change", "seq": seq, "clock": clock,
                        "score": score, "elapsed_s": round(time.monotonic() - started_mono, 3),
                    }) + "\n")
            last_score = score
            last_clock = clock

            neutral_act = {"lx": 0.0, "ly": 0.0, "buttons": "", "rt": 0.0}
            if policy_name == "predictive":
                a0 = pred_ctrl.choose_action(0, raw, home_attack, flip_z, commands_sent) if has_p0 else neutral_act
                a1 = pred_ctrl.choose_action(1, raw, home_attack, flip_z, commands_sent) if has_p1 else neutral_act
            else:
                a0 = _DUEL.choose_continuous_action(0, raw, home_attack, flip_z, commands_sent) if has_p0 else neutral_act
                a1 = _DUEL.choose_continuous_action(1, raw, home_attack, flip_z, commands_sent) if has_p1 else neutral_act

            first = _DUEL._make_stream_action(a0, STREAM_TTL_MS)
            second = _DUEL._make_stream_action(a1, STREAM_TTL_MS)
            payload = {
                "cmd": "stream_pair", "first": first, "second": second,
                "ttl_ms": STREAM_TTL_MS,
            }
            t_req = time.monotonic()
            resp = client.request(payload, timeout=min(remaining, 3.0))
            ipc_ms = (time.monotonic() - t_req) * 1000.0
            if not _DUEL._check_stream_response(resp, STREAM_TTL_MS):
                _safe_release()
                state = "PAUSED_OR_STOPPAGE"
                next_tick = time.monotonic() + IDLE_POLL_SECONDS
                continue

            ipc_latencies_ms.append(ipc_ms)
            if last_active_cmd_mono is not None:
                decision_gaps_ms.append((t_req - last_active_cmd_mono) * 1000.0)
            last_active_cmd_mono = t_req
            commands_sent += 1

            next_tick = t_req + loop_period
            if next_tick < time.monotonic():
                next_tick = time.monotonic()

    finally:
        release_ok = _safe_release()
        client.close()
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)

    ipc_sorted = sorted(ipc_latencies_ms)
    gap_sorted = sorted(decision_gaps_ms)
    elapsed_s = time.monotonic() - started_mono
    return {
        "ok": bool(release_ok),
        "session": session_id,
        "policy": policy_name,
        "reason": exit_reason,
        "elapsed_s": round(elapsed_s, 3),
        "commands": commands_sent,
        "active_segments": active_segments,
        "halftime_swaps": halftime_swaps,
        "home_attack_final": home_attack,
        "score_final": last_score,
        "clock_final": last_clock,
        "seq_final": last_seq,
        "releases_sent": releases_sent,
        "release_all_ok": bool(release_ok),
        "stale_retries": stale_retries,
        "ipc_mode": "persistent" if client.persistent_ok else "per_request_fallback",
        "ipc_connects": client.connects,
        "ipc_fallbacks": client.fallbacks,
        "ipc_p50_ms": round(ipc_sorted[len(ipc_sorted) // 2], 4) if ipc_sorted else 0.0,
        "ipc_p95_ms": round(ipc_sorted[int(len(ipc_sorted) * 0.95)], 4) if ipc_sorted else 0.0,
        "ipc_max_ms": round(ipc_sorted[-1], 4) if ipc_sorted else 0.0,
        "decision_gap_p50_ms": round(gap_sorted[len(gap_sorted) // 2], 2) if gap_sorted else 0.0,
        "decision_gap_p95_ms": round(gap_sorted[int(len(gap_sorted) * 0.95)], 2) if gap_sorted else 0.0,
        "decision_gap_max_ms": round(gap_sorted[-1], 2) if gap_sorted else 0.0,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True)
    parser.add_argument("--seconds", type=float, default=300.0)
    parser.add_argument("--hz", type=float, default=DEFAULT_LOOP_HZ)
    parser.add_argument("--policy", choices=("predictive", "baseline"), default="predictive")
    parser.add_argument("--home-attack", choices=("left", "right"), default=None)
    parser.add_argument("--auto-swap-sides", action="store_true", default=True)
    parser.add_argument("--flip-z", action="store_true")
    parser.add_argument("--events-jsonl", default=None)
    args = parser.parse_args(argv)
    summary = run_daemon(args)
    print(json.dumps(summary, sort_keys=True), flush=True)
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
