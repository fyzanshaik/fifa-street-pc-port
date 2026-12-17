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

    observe = subparsers.add_parser("observe", help="read the latest frame or a newer one")
    observe.add_argument("--session", required=True)
    observe.add_argument("--after", type=int, default=-1)
    observe.add_argument("--timeout", type=float, default=3.0)

    act = subparsers.add_parser("act", help="send one bounded virtual-pad action")
    act.add_argument("--session", required=True)
    act.add_argument("--buttons", default="")
    act.add_argument("--hold-ms", type=int, default=220)
    act.add_argument("--lx", type=float, default=0.0)
    act.add_argument("--ly", type=float, default=0.0)
    act.add_argument("--rx", type=float, default=0.0)
    act.add_argument("--ry", type=float, default=0.0)
    act.add_argument("--lt", type=float, default=0.0)
    act.add_argument("--rt", type=float, default=0.0)

    stop = subparsers.add_parser("stop", help="ask the supervisor to stop gracefully")
    stop.add_argument("--session", required=True)

    status = subparsers.add_parser("status", help="report session state and deadline")
    status.add_argument("--session", required=True)
    return parser


def command_start(args):
    return S.start_session(args.seconds, app=args.app, preset=args.preset)


def command_observe(args):
    session_id = S.validate_session_id(args.session)
    directory, meta = S.read_session_metadata(session_id)
    frames = directory / "frames"
    if not frames.is_dir():
        raise S.SessionError("session frames unavailable")
    if meta.get("state") != "running":
        raise S.SessionError("session is not running")
    remaining = S.require_live_metadata(meta)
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


def command_act(args):
    session_id = S.validate_session_id(args.session)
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
    S.require_live_metadata(meta, hold_ms=fields["hold_ms"])
    timeout = max(5.0, fields["hold_ms"] / 1000.0 + 10.0)
    response = S.send_control_request(
        socket_path, {"cmd": "act", **fields}, timeout=timeout)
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
        "observe": command_observe,
        "act": command_act,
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
