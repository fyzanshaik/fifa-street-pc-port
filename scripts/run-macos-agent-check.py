#!/usr/bin/env python3
"""Check the local Mac app, then optionally exercise one isolated virtual pad."""
import argparse
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BUILD = ROOT / "build/macos"
PAD = SimpleNamespace(**runpy.run_path(str(HERE / "gamepad-macos.py")))
VERIFY = runpy.run_path(str(HERE / "verify-macos-capture.py"))
LIVE_SECONDS = 90.0
STOP_GRACE_SECONDS = 8.0
BRIDGE_WINDOW_SECONDS = 12.0


def check_pad(connection, timeout=12, deadline=None):
    """A reply echoes the sample. Only a driver read advances its packet number."""
    def check_deadline():
        if deadline is not None and time.monotonic() >= deadline:
            raise RuntimeError("bridge check timed out")

    def send(command, player=0, expected=0, **kwargs):
        check_deadline()
        request = PAD.build_request(command, player, **kwargs)
        status, slot, mask, packet = connection.command(request)
        check_deadline()
        if (status, slot) != (expected, player):
            raise RuntimeError("unexpected bridge routing or status")
        return mask, packet

    def observe(expected, previous, seconds):
        end = time.monotonic() + seconds
        if deadline is not None:
            end = min(end, deadline)
        while True:
            mask, packet = send(PAD.COMMAND_PING)
            if mask != expected:
                raise RuntimeError("unexpected or expired button state")
            if packet != previous:
                return packet
            now = time.monotonic()
            if now >= end:
                if deadline is not None and now >= deadline:
                    raise RuntimeError("bridge check timed out")
                raise RuntimeError("no driver poll for requested state")
            time.sleep(min(0.025, max(0.0, end - now)))

    send(PAD.COMMAND_PING, player=1, expected=6)
    initial = observe(0, 0, timeout)
    down = PAD.BUTTONS["dpaddown"]
    try:
        send(PAD.COMMAND_PRESS, buttons=down, hold_ms=800)
        pressed = observe(down, initial, min(0.7, timeout))
    finally:
        send(PAD.COMMAND_RELEASE)
    released = observe(0, pressed, min(2.0, timeout))
    return {"slot_1_rejected": True, "driver_packets": [initial, pressed, released]}


def check_bridge(socket_path, deadline):
    """Keep an unresponsive bridge client from holding the live check past its budget."""
    outcome = {}
    holder = {}

    def worker():
        connection = None
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("bridge check timed out")
            connection = PAD.BridgeConnection(str(socket_path))
            holder["connection"] = connection
            outcome["result"] = check_pad(
                connection, timeout=min(BRIDGE_WINDOW_SECONDS, remaining), deadline=deadline)
        except BaseException as exc:
            outcome["error"] = exc
        finally:
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass

    thread = threading.Thread(target=worker, name="agent-bridge-check", daemon=True)
    thread.start()
    thread.join(max(0.0, deadline - time.monotonic()))
    if thread.is_alive():
        connection = holder.get("connection")
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass
        raise RuntimeError("bridge check timed out")
    if "error" in outcome:
        raise outcome["error"]
    if "result" not in outcome:
        raise RuntimeError("bridge check failed")
    return outcome["result"]


def preflight(app):
    folder = app / "Contents/MacOS"
    checks = [
        ["bash", HERE / "verify-macos-app.sh", app],
        [sys.executable, HERE / "verify-supported-inputs.py", "--spec",
         HERE / "supported-macos-inputs.json", "--gamedata", folder / "GameData"],
    ]
    for command in checks:
        subprocess.run(command, check=True, stdout=sys.stderr)
    if b"agent-cpu\0" not in (folder / "fifastreet").read_bytes():
        raise RuntimeError("rebuild the host with agent-cpu support")
    if subprocess.run(["pgrep", "-x", "fifastreet"], stdout=subprocess.DEVNULL).returncode != 1:
        raise RuntimeError("cannot confirm that no game is running")


def check_frames(frames, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + 40.0
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError("agent check timed out")
    verify_timeout = max(0.1, min(35.0, remaining - 0.5))
    run_timeout = max(0.2, min(verify_timeout + 5.0, remaining))
    result = subprocess.run(
        [sys.executable, HERE / "verify-macos-capture.py", "--dir", frames,
         "--timeout", format(verify_timeout, "g")],
        capture_output=True, text=True, timeout=run_timeout)
    if result.returncode:
        print(result.stdout, result.stderr, file=sys.stderr)
        raise RuntimeError("capture verification failed")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        print(result.stdout, result.stderr, file=sys.stderr)
        raise RuntimeError("capture verifier returned invalid JSON") from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        print(result.stdout, result.stderr, file=sys.stderr)
        raise RuntimeError("capture verification failed")
    return payload


def read_frame_index(frames):
    data, error = VERIFY["read_regular"](frames / "latest-frame.txt", VERIFY["MAX_METADATA_BYTES"])
    if error is not None:
        raise RuntimeError("capture metadata unavailable after release")
    frame = VERIFY["extract_initial_frame"](data)
    if frame is None:
        raise RuntimeError("capture frame index unavailable after release")
    return frame


def wait_fresh_capture(frames, baseline, deadline, poll=0.05):
    last_rejection = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = f": {last_rejection}" if last_rejection else ""
            raise RuntimeError("no fresh valid nonblack capture after release" + detail)
        data, error = VERIFY["read_regular"](
            frames / "latest-frame.txt", VERIFY["MAX_METADATA_BYTES"])
        if error is None:
            frame = VERIFY["extract_initial_frame"](data)
            if frame is not None and frame > baseline:
                try:
                    meta = VERIFY["inspect_pair"](frames, data)
                except VERIFY["Rejected"] as exc:
                    last_rejection = str(exc)
                else:
                    if meta["frame"] > baseline:
                        return meta
        time.sleep(min(poll, max(0.0, remaining)))


def exercise(session, binary, data, socket_path, report):
    frames = session / "frames"
    frames.mkdir()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("RESTREET_", "REX_", "FIFASTREET_", "MVK_CONFIG_"))}
    env.update(RESTREET_CAPTURE_DIR=str(frames), RESTREET_CAPTURE_INTERVAL_MS="1000",
               RESTREET_CONTROL_MODE="agent-cpu", RESTREET_CONTROL_SOCKET=str(socket_path),
               XDG_DATA_HOME=str(session / "xdg"))
    args = [binary, f"--game_data_root={data}", f"--user_data_root={session / 'user'}",
            f"--cache_root={session / 'cache'}", f"--log_file={session / 'game.log'}"]
    with (session / "console.log").open("wb") as log:
        print("Launching isolated game. Automatic close within 90 seconds.", file=sys.stderr, flush=True)
        start = time.monotonic()
        deadline = start + LIVE_SECONDS
        check_deadline = deadline - STOP_GRACE_SECONDS
        game = subprocess.Popen(args, cwd=binary.parent, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            report["capture"] = check_frames(frames, check_deadline)
            # Allow the startup movies to reach controller polling on a cold profile.
            pause = start + 20 - time.monotonic()
            if pause > 0:
                time.sleep(min(pause, max(0.0, check_deadline - time.monotonic())))
            if time.monotonic() >= check_deadline:
                raise RuntimeError("agent check timed out")
            if game.poll() is not None:
                raise RuntimeError("game exited before input")
            report.update(check_bridge(socket_path, check_deadline))
            baseline = read_frame_index(frames)
            meta = wait_fresh_capture(frames, baseline, check_deadline)
            report["final_frame"] = meta["frame"]
            report["width"] = meta["width"]
            report["height"] = meta["height"]
            pause = min(2.0, max(0.0, check_deadline - time.monotonic()))
            if pause > 0:
                time.sleep(pause)
            if game.poll() is not None:
                raise RuntimeError("game exited before controlled shutdown")
        finally:
            if game.poll() is None:
                game.terminate()
            wait_budget = min(STOP_GRACE_SECONDS, max(0.0, deadline - time.monotonic()))
            try:
                game.wait(timeout=wait_budget)
            except subprocess.TimeoutExpired:
                report["forced_stop"] = True
                game.kill()
                game.wait()
            report["exit_code"] = game.returncode
            report["elapsed_seconds"] = round(time.monotonic() - start, 3)
        if game.returncode != 0:
            raise RuntimeError("game did not exit cleanly")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, default=BUILD / "out/FIFA Street.app")
    parser.add_argument("--live", action="store_true", help="launch and test for up to 90 seconds")
    args = parser.parse_args()
    app = args.app.resolve()
    preflight(app)
    if not args.live:
        print(json.dumps({"preflight": True, "launched": False}))
        return 0
    logs = BUILD / "logs/agent-check"
    logs.mkdir(parents=True, exist_ok=True)
    session = Path(tempfile.mkdtemp(dir=logs, prefix=time.strftime("%Y%m%d-%H%M%S-")))
    print(f"Local session {session.name}", file=sys.stderr)
    report = {"ok": False, "mode": "agent-cpu", "button": "DPadDown"}
    try:
        # Use a disposable bundle so config writes cannot reach the source app.
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="rst-") as temp:
            copy = Path(temp) / app.name
            shutil.copytree(app, copy, symlinks=True, ignore=shutil.ignore_patterns("logs", "GameData"))
            exercise(session, copy / "Contents/MacOS/fifastreet",
                     (app / "Contents/MacOS/GameData").resolve(), Path(temp) / "pad", report)
        report["ok"] = True
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        report["error"] = type(exc).__name__
        print(exc, file=sys.stderr)
    finally:
        summary = json.dumps(report, sort_keys=True)
        (session / "result.json").write_text(summary + "\n")
        print(summary)
    return int(not report["ok"])


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    sys.exit(main())
