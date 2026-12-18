#!/usr/bin/env python3
"""Local CLI for isolated ReStreet sessions, virtual-pad actions and frame observation."""

import argparse
import json
import math
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import pitch
from restreet_env import session as S


def emit(payload):
    print(json.dumps(payload, sort_keys=True), flush=True)


def parse_seconds(text):
    try:
        return S.validate_seconds(float(text))
    except (ValueError, S.SessionError) as exc:
        raise argparse.ArgumentTypeError("seconds must be between 30 and 900") from exc


def call_observe(frames, *, after, timeout):
    from restreet_env.observation import observe
    return observe(Path(frames), after=after, timeout=timeout)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    start = subparsers.add_parser("start", help="run a foreground bounded game session")
    start.add_argument("--seconds", type=parse_seconds, required=True)
    start.add_argument("--app", type=Path, default=None)
    start.add_argument("--preset", choices=S.PRESETS, default="normal")
    start.add_argument("--perf-diag", action="store_true", help="collect runtime and presentation timing")
    start.add_argument("--sync-timing", action="store_true", default=False,
                       help="enable Vulkan resolve/GPU sync timing logs; requires --perf-diag")
    start.add_argument("--spin-sleep", action="store_true", default=False,
                       help="opt-in guest spin-sleep hooks (RESTREET_SPIN_SLEEP=1)")
    start.add_argument("--readback-resolve", choices=("full", "some", "fast"), default=None,
                       help="opt-in per-run --readback_resolve override for controlled A/B tests")
    start.add_argument("--telemetry", action="store_true", default=False,
                       help="enable guest pitch telemetry in the session directory")
    start.add_argument("--dual", action="store_true", default=False,
                       help="enable both virtual pads (ai-ai) instead of agent-cpu")
    start.add_argument("--human-ai", action="store_true", default=False,
                       help="bridge only virtual pad 1 (human-ai); player 0 stays on local input")

    pitch_read = subparsers.add_parser("pitch", help="read one fresh pitch telemetry sample")
    pitch_read.add_argument("--session", required=True)
    pitch_read.add_argument("--after", type=int, default=0)
    pitch_read.add_argument("--full-precision", action="store_true",
                            help="preserve raw coordinates instead of rounding to two decimals")

    observe = subparsers.add_parser("observe", help="read the latest frame or a newer one")
    observe.add_argument("--session", required=True)
    observe.add_argument("--after", type=int, default=-1)
    observe.add_argument("--timeout", type=float, default=3.0)

    capture = subparsers.add_parser(
        "capture", help="pause or resume continuous frame capture with a bounded wait")
    capture.add_argument("--session", required=True)
    capture.add_argument("mode", choices=("pause", "resume"))
    capture.add_argument("--timeout", type=float, default=5.0)

    act = subparsers.add_parser("act", help="send one bounded virtual-pad action")
    act.add_argument("--session", required=True)
    act.add_argument("--player", type=int, choices=(0, 1), default=0)
    act.add_argument("--buttons", default="")
    act.add_argument("--hold-ms", type=int, default=220)
    act.add_argument("--lx", type=float, default=0.0)
    act.add_argument("--ly", type=float, default=0.0)
    act.add_argument("--rx", type=float, default=0.0)
    act.add_argument("--ry", type=float, default=0.0)
    act.add_argument("--lt", type=float, default=0.0)
    act.add_argument("--rt", type=float, default=0.0)

    pair = subparsers.add_parser(
        "pair", help="send two bounded virtual-pad actions in a dual session")
    pair.add_argument("--session", required=True)
    pair.add_argument("--first", required=True,
                      help='JSON action object for player 0, e.g. {"buttons":"A","hold_ms":180}')
    pair.add_argument("--second", required=True,
                      help='JSON action object for player 1, e.g. {"lx":0.9,"hold_ms":180}')

    stream_pair = subparsers.add_parser(
        "stream-pair",
        help="send lease-refreshed virtual-pad states in a dual session")
    stream_pair.add_argument("--session", required=True)
    stream_pair.add_argument("--first", required=True,
                             help='JSON action object for player 0')
    stream_pair.add_argument("--second", required=True,
                             help='JSON action object for player 1')
    stream_pair.add_argument("--ttl-ms", type=int, default=S.DEFAULT_TTL_MS)

    stream_one = subparsers.add_parser(
        "stream-one",
        help="send a lease-refreshed state for one bridged virtual pad")
    stream_one.add_argument("--session", required=True)
    stream_one.add_argument("--player", type=int, choices=(0, 1), default=1)
    stream_one.add_argument("--buttons", default="")
    stream_one.add_argument("--lx", type=float, default=0.0)
    stream_one.add_argument("--ly", type=float, default=0.0)
    stream_one.add_argument("--rx", type=float, default=0.0)
    stream_one.add_argument("--ry", type=float, default=0.0)
    stream_one.add_argument("--lt", type=float, default=0.0)
    stream_one.add_argument("--rt", type=float, default=0.0)
    stream_one.add_argument("--ttl-ms", type=int, default=S.DEFAULT_TTL_MS)

    release = subparsers.add_parser(
        "release", help="release virtual pads to neutral")
    release.add_argument("--session", required=True)

    stop = subparsers.add_parser("stop", help="ask the supervisor to stop gracefully")
    stop.add_argument("--session", required=True)

    status = subparsers.add_parser("status", help="report session state and deadline")
    status.add_argument("--session", required=True)
    return parser


def command_start(args):
    return S.start_session(args.seconds, app=args.app, preset=args.preset,
                           telemetry=args.telemetry, perf_diag=args.perf_diag,
                           dual=args.dual, human_ai=args.human_ai,
                           sync_timing=args.sync_timing,
                           spin_sleep=args.spin_sleep,
                           readback_resolve=args.readback_resolve)


def command_pitch(args):
    session_id = S.validate_session_id(args.session)
    directory, meta = S.read_session_metadata(session_id)
    if meta.get("state") != "running":
        raise S.SessionError("session is not running")
    S.require_live_metadata(meta)
    if meta.get("telemetry") is not True:
        raise S.SessionError("pitch requires a session started with --telemetry")
    if isinstance(args.after, bool) or not isinstance(args.after, int) or args.after < 0:
        raise S.SessionError("after must be an integer >= 0")
    result = pitch.read(directory / S.PITCH_FILE_NAME, after=args.after)
    if not isinstance(result, dict):
        raise S.SessionError("invalid pitch response")
    if result.get("ok") and not args.full_precision:
        for key in ("ball", "vector32"):
            result[key] = [round(v, 2) for v in result[key]]
        result["players"] = [[slot, team, *(round(v, 2) for v in xyz)]
                             for slot, team, *xyz in result["players"]]
    print(json.dumps(result, separators=(",", ":"), allow_nan=False), flush=True)
    return 0 if result.get("ok") is True else 1


def command_observe(args):
    session_id = S.validate_session_id(args.session)
    directory, meta = S.read_session_metadata(session_id)
    frames = directory / "frames"
    if not frames.is_dir():
        raise S.SessionError("session frames unavailable")
    if meta.get("state") != "running":
        raise S.SessionError("session is not running")
    remaining = S.require_live_metadata(meta)
    if S.capture_pause_active(directory, frames):
        raise S.SessionError("capture is paused")
    if isinstance(args.after, bool) or not isinstance(args.after, int) or args.after < -1:
        raise S.SessionError("after must be an integer >= -1")
    timeout = args.timeout
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise S.SessionError("timeout must be positive")
    effective_timeout = min(float(timeout), remaining)
    result = call_observe(frames, after=args.after, timeout=effective_timeout)
    if not isinstance(result, dict):
        raise S.SessionError("invalid observation response")
    emit(result)
    return 0 if result.get("ok") is True else 1


def command_capture(args):
    session_id = S.validate_session_id(args.session)
    if args.mode == "pause":
        result = S.capture_pause(session_id, args.timeout)
    else:
        result = S.capture_resume(session_id, args.timeout)
    emit(result)
    return 0 if result.get("ok") is True else 1


def command_act(args):
    session_id = S.validate_session_id(args.session)
    player = S.validate_player(args.player)
    fields = S.normalize_action_fields({
        "buttons": args.buttons,
        "hold_ms": args.hold_ms,
        "lx": args.lx,
        "ly": args.ly,
        "rx": args.rx,
        "ry": args.ry,
        "lt": args.lt,
        "rt": args.rt,
    })
    _, meta, socket_path = S.control_socket_path(session_id)
    if meta.get("human_ai") is True:
        if player != 1:
            raise S.SessionError("human-ai sessions only allow player 1")
    elif player != 0 and meta.get("dual") is not True:
        raise S.SessionError("player 1 requires a dual session")
    S.require_live_metadata(meta, hold_ms=fields["hold_ms"])
    timeout = max(5.0, fields["hold_ms"] / 1000.0 + 10.0)
    response = S.send_control_request(
        socket_path, {"cmd": "act", "player": player, **fields}, timeout=timeout)
    emit(response)
    return 0 if response.get("ok") is True else 1


def _parse_pair_action(text, name):
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise S.SessionError(f"{name} must be a JSON object") from exc
    if not isinstance(payload, dict):
        raise S.SessionError(f"{name} must be a JSON object")
    return payload


def command_pair(args):
    session_id = S.validate_session_id(args.session)
    first_raw = _parse_pair_action(args.first, "first")
    second_raw = _parse_pair_action(args.second, "second")
    first, second = S.normalize_pair_fields(first_raw, second_raw)
    _, meta, socket_path = S.control_socket_path(session_id)
    if meta.get("dual") is not True:
        raise S.SessionError("pair requires a dual session")
    S.require_live_metadata(meta, hold_ms=first["hold_ms"])
    timeout = max(5.0, first["hold_ms"] / 1000.0 + 10.0)
    response = S.send_control_request(
        socket_path, {"cmd": "pair", "first": first, "second": second},
        timeout=timeout)
    emit(response)
    return 0 if response.get("ok") is True else 1


def command_stream_pair(args):
    session_id = S.validate_session_id(args.session)
    first_raw = _parse_pair_action(args.first, "first")
    second_raw = _parse_pair_action(args.second, "second")
    ttl_ms = S.validate_ttl_ms(args.ttl_ms)
    first, second = S.normalize_stream_pair_fields(first_raw, second_raw)
    _, meta, socket_path = S.control_socket_path(session_id)
    if meta.get("dual") is not True:
        raise S.SessionError("stream_pair requires a dual session")
    S.require_live_metadata(meta, hold_ms=ttl_ms)
    timeout = max(5.0, ttl_ms / 1000.0 + 10.0)
    response = S.send_control_request(
        socket_path,
        {"cmd": "stream_pair", "first": first, "second": second,
         "ttl_ms": ttl_ms},
        timeout=timeout)
    emit(response)
    return 0 if response.get("ok") is True else 1


def command_stream_one(args):
    session_id = S.validate_session_id(args.session)
    player = S.validate_player(args.player)
    ttl_ms = S.validate_ttl_ms(args.ttl_ms)
    fields = S.normalize_action_fields({
        "buttons": args.buttons,
        "lx": args.lx,
        "ly": args.ly,
        "rx": args.rx,
        "ry": args.ry,
        "lt": args.lt,
        "rt": args.rt,
    })
    _, meta, socket_path = S.control_socket_path(session_id)
    if meta.get("human_ai") is True:
        if player != 1:
            raise S.SessionError("human-ai sessions only allow player 1")
    elif player != 0 and meta.get("dual") is not True:
        raise S.SessionError("player 1 requires a dual session")
    S.require_live_metadata(meta, hold_ms=ttl_ms)
    timeout = max(5.0, ttl_ms / 1000.0 + 10.0)
    response = S.send_control_request(
        socket_path,
        {"cmd": "stream_one", "player": player, "ttl_ms": ttl_ms, **fields},
        timeout=timeout)
    emit(response)
    return 0 if response.get("ok") is True else 1


def command_release(args):
    session_id = S.validate_session_id(args.session)
    _, meta, socket_path = S.control_socket_path(session_id)
    if meta.get("state") != "running":
        raise S.SessionError("session is not running")
    response = S.send_control_request(
        socket_path, {"cmd": "release_all"}, timeout=5.0)
    emit(response)
    return 0 if response.get("ok") is True else 1


def command_stop(args):
    session_id = S.validate_session_id(args.session)
    _, meta, socket_path = S.control_socket_path(session_id)
    if meta.get("state") != "running":
        raise S.SessionError("session is not running")
    response = S.send_control_request(socket_path, {"cmd": "stop"}, timeout=5.0)
    emit(response)
    return 0 if response.get("ok") is True else 1


def _ended_status(session_id, meta, result):
    ok = True
    if isinstance(result, dict) and "ok" in result:
        ok = result.get("ok") is True
    payload = {
        "ok": ok,
        "session_id": session_id,
        "running": False,
        "state": "exited",
        "preset": meta.get("preset"),
        "seconds": meta.get("seconds"),
        "dual": meta.get("dual") is True,
        "human_ai": meta.get("human_ai") is True,
        "exit_code": result.get("exit_code") if isinstance(result, dict) else None,
        "forced_stop": result.get("forced_stop") if isinstance(result, dict) else None,
        "stop_reason": result.get("stop_reason") if isinstance(result, dict) else None,
        "elapsed_seconds": (
            result.get("elapsed_seconds") if isinstance(result, dict) else None),
    }
    if isinstance(result, dict) and result.get("error") is not None:
        payload["error"] = result.get("error")
    return payload


def command_status(args):
    session_id = S.validate_session_id(args.session)
    directory, meta = S.read_session_metadata(session_id)
    try:
        result = S._read_json(directory / "result.json")
    except S.SessionError:
        result = None
    if meta.get("state") != "running":
        emit(_ended_status(session_id, meta, result))
        return 0
    socket_path = meta.get("control_socket")
    if not isinstance(socket_path, str) or not socket_path:
        if result is not None:
            emit(_ended_status(session_id, meta, result))
            return 0
        raise S.SessionError("session control endpoint unavailable")
    try:
        response = S.send_control_request(socket_path, {"cmd": "status"}, timeout=3.0)
    except S.SessionError:
        if result is not None:
            emit(_ended_status(session_id, meta, result))
            return 0
        raise
    emit(response)
    return 0 if response.get("ok") is True else 1


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "start": command_start,
        "pitch": command_pitch,
        "observe": command_observe,
        "capture": command_capture,
        "act": command_act,
        "pair": command_pair,
        "stream-pair": command_stream_pair,
        "stream-one": command_stream_one,
        "release": command_release,
        "stop": command_stop,
        "status": command_status,
    }
    try:
        return handlers[args.command](args)
    except KeyboardInterrupt:
        emit({"ok": False, "error": "interrupted"})
        return 130
    except (S.SessionError, OSError, ValueError, RuntimeError,
            subprocess.SubprocessError) as exc:
        emit({"ok": False, "error": str(exc) or type(exc).__name__})
        return 1


if __name__ == "__main__":
    sys.exit(main())
