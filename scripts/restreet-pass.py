#!/usr/bin/env python3
"""Bounded one-shot pass probe: suspend capture, send one A, verify telemetry."""

import argparse
import json
import math
import os
import stat
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import session as S

DEFAULT_HOLD_MS = 200
CAPTURE_TIMEOUT_SECONDS = 5.0
STATUS_TIMEOUT_SECONDS = 3.0
POST_ACK_TELEMETRY_SECONDS = 1.5
POST_ACTION_WAIT_SECONDS = 3.0
KICKOFF_CENTER_FEET = 2.0
LAUNCHER_MAX_BALL_DISTANCE_FEET = 2.0
STATIONARY_SPEED_FEET_PER_SECOND = 0.5
MAX_TELEMETRY_AGE_MS = 300.0
TEAM_SIZE = 5
POLL_SECONDS = 0.05
REQUIRED_SAMPLE_KEYS = (
    "ok", "seq", "monotonic_ns", "age_ms", "rejected", "tick", "play_ticks",
    "phase", "paused", "clock", "tick_fraction", "score", "attempted", "completed",
    "active", "handler", "candidate_team", "candidate_slot", "ball", "vector32",
    "players",
)


class ProbeError(RuntimeError):
    pass


def monotonic():
    return time.monotonic()


def monotonic_ns():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def sleep(seconds):
    time.sleep(seconds)


def emit(payload):
    print(json.dumps(payload, sort_keys=True), flush=True)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _triple(value):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    if not all(_is_num(v) for v in value):
        return None
    return tuple(float(v) for v in value)


def _int_pair(value, minimum=None):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    if not all(_is_int(v) for v in value):
        return None
    if minimum is not None and any(v < minimum for v in value):
        return None
    return [int(value[0]), int(value[1])]


def _distance3(a, b):
    return math.sqrt(sum((a[i] - b[i]) ** 2 for i in range(3)))


def validate_kickoff(sample, team):
    if not isinstance(sample, dict):
        return "invalid telemetry response"
    for key in REQUIRED_SAMPLE_KEYS:
        if key not in sample:
            return "missing telemetry field {}".format(key)
    if sample["ok"] is not True:
        return "telemetry not ok"
    for key in ("seq", "monotonic_ns", "rejected", "tick", "play_ticks", "phase",
                "paused", "clock", "handler", "candidate_team", "candidate_slot"):
        if not _is_int(sample[key]):
            return "invalid telemetry field {}".format(key)
    if (sample["seq"] < 0 or sample["monotonic_ns"] < 0
            or sample["rejected"] < 0 or sample["tick"] < 0):
        return "invalid telemetry header"
    if (not _is_num(sample["age_ms"]) or sample["age_ms"] < 0
            or sample["age_ms"] > MAX_TELEMETRY_AGE_MS):
        return "invalid telemetry age"
    if sample["paused"] != 0:
        return "telemetry paused"
    if not _is_num(sample["tick_fraction"]) or sample["tick_fraction"] < 0:
        return "invalid telemetry tick fraction"
    for key in ("score", "attempted", "completed"):
        if _int_pair(sample[key], 0) is None:
            return "invalid telemetry field {}".format(key)
    active = _int_pair(sample["active"], -1)
    if active is None:
        return "invalid telemetry active"
    ball = _triple(sample["ball"])
    vector32 = _triple(sample["vector32"])
    if ball is None:
        return "invalid telemetry ball"
    if vector32 is None:
        return "invalid telemetry vector32"

    raw_players = sample["players"]
    if not isinstance(raw_players, (list, tuple)):
        return "invalid telemetry players"
    players = {}
    counts = {0: 0, 1: 0}
    for row in raw_players:
        if not isinstance(row, (list, tuple)) or len(row) != 5:
            return "invalid telemetry player row"
        slot, player_team, x, y, z = row
        if not _is_int(slot) or slot < 0:
            return "invalid telemetry player slot"
        if not _is_int(player_team) or player_team not in (0, 1):
            return "invalid telemetry player team"
        if not all(_is_num(v) for v in (x, y, z)):
            return "invalid telemetry player coordinates"
        key = (player_team, slot)
        if key in players:
            return "duplicate telemetry player"
        players[key] = (float(x), float(y), float(z))
        counts[player_team] += 1
    if (len(raw_players) != 2 * TEAM_SIZE
            or counts[0] != TEAM_SIZE or counts[1] != TEAM_SIZE):
        return "telemetry is not five a side"

    if math.hypot(ball[0], ball[2]) > KICKOFF_CENTER_FEET:
        return "ball is not at kickoff center"
    if sample["phase"] != 2 or not 0 <= ball[1] <= 1:
        return "not a grounded kickoff"
    slot = active[team]
    if slot < 0:
        return "no active player for team"
    position = players.get((team, slot))
    if position is None:
        return "active player not on team"
    if _distance3(position, ball) > LAUNCHER_MAX_BALL_DISTANCE_FEET:
        return "active player not near ball"

    candidate_team, candidate_slot = sample["candidate_team"], sample["candidate_slot"]
    team_unset = candidate_team == -1
    slot_unset = candidate_slot == -1
    if team_unset != slot_unset:
        return "malformed candidate control"
    if not team_unset:
        if candidate_team not in (0, 1) or candidate_slot < 0:
            return "malformed candidate control"
        if candidate_team != team:
            return "stale opponent control"
        if (candidate_team, candidate_slot) not in players:
            return "stale control slot"
    return None


def _validate_final_sample(sample):
    if not _is_int(sample.get("seq")) or sample["seq"] < 0:
        return "invalid final sequence"
    if not _is_int(sample.get("rejected")) or sample["rejected"] < 0:
        return "invalid final rejection count"
    return None


def _wait_fresh_pitch(pitch, path, not_before_ns, validate, timeout):
    deadline = monotonic() + timeout
    reason = "no telemetry"
    while True:
        try:
            sample = pitch.read(path, after=0)
        except Exception as exc:
            sample = None
            reason = "pitch read failed: {}".format(str(exc) or type(exc).__name__)
        if isinstance(sample, dict):
            if sample.get("ok") is True:
                sample_ns = sample.get("monotonic_ns")
                if not _is_int(sample_ns) or sample_ns < not_before_ns:
                    reason = "telemetry older than baseline"
                else:
                    error = validate(sample)
                    if error is None:
                        return sample
                    reason = error
            else:
                reason = "telemetry not ok: {}".format(sample.get("error"))
        elif sample is not None:
            reason = "invalid telemetry response"
        if monotonic() >= deadline:
            raise ProbeError("telemetry unavailable: {}".format(reason))
        sleep(min(POLL_SECONDS, max(0.0, deadline - monotonic())))


def _stat_identity(path):
    path = Path(path)
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise ProbeError("missing capture file {}".format(path.name)) from exc
    except OSError as exc:
        raise ProbeError("capture file unavailable {}".format(path.name)) from exc
    if not stat.S_ISREG(info.st_mode):
        raise ProbeError("invalid capture file {}".format(path.name))
    return (info.st_ino, info.st_mtime_ns, info.st_size)


def _read_regular(path, limit=4096):
    path = Path(path)
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(os.fspath(path), flags)
    except FileNotFoundError as exc:
        raise ProbeError("missing capture file {}".format(path.name)) from exc
    except OSError as exc:
        raise ProbeError("capture file unavailable {}".format(path.name)) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ProbeError("invalid capture file {}".format(path.name))
        data = os.read(fd, limit + 1)
    except OSError as exc:
        raise ProbeError("capture file unavailable {}".format(path.name)) from exc
    finally:
        os.close(fd)
    if len(data) > limit:
        raise ProbeError("invalid capture file {}".format(path.name))
    return data


def _capture_guard(directory, frames, after_frame, before_frame):
    ack_path = frames / S.CAPTURE_PAUSE_ACK
    request_path = frames / S.CAPTURE_PAUSE_REQUEST
    state_path = directory / S.CAPTURE_PAUSE_STATE
    frame_path = frames / "latest-frame.txt"
    image_path = frames / "latest.ppm"
    expected_ack = "paused next_frame={}\n".format(after_frame + 1).encode("ascii")
    if _read_regular(ack_path, 256) != expected_ack:
        raise ProbeError("capture pause ack content mismatch")
    ack_id = _stat_identity(ack_path)
    if _read_regular(request_path, 256) != b"pause\n":
        raise ProbeError("capture pause request changed")
    request_id = _stat_identity(request_path)
    state_bytes = _read_regular(state_path, 4096)
    try:
        state = json.loads(state_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProbeError("invalid capture pause state") from exc
    if (not isinstance(state, dict) or state.get("paused") is not True
            or state.get("frame") != after_frame
            or state.get("before_frame") != before_frame):
        raise ProbeError("capture pause state mismatch")
    state_id = _stat_identity(state_path)
    if S.read_last_frame_index(frames) != after_frame:
        raise ProbeError("capture frame index changed")
    frame_id = _stat_identity(frame_path)
    image_id = _stat_identity(image_path)
    return {
        "ack_expected": expected_ack, "ack_id": ack_id, "request_id": request_id,
        "state_id": state_id, "state_bytes": state_bytes,
        "after_frame": after_frame, "frame_id": frame_id, "image_id": image_id,
    }


def _verify_capture_guard(directory, frames, guard):
    ack_path = frames / S.CAPTURE_PAUSE_ACK
    request_path = frames / S.CAPTURE_PAUSE_REQUEST
    state_path = directory / S.CAPTURE_PAUSE_STATE
    frame_path = frames / "latest-frame.txt"
    image_path = frames / "latest.ppm"
    if (_stat_identity(ack_path) != guard["ack_id"]
            or _read_regular(ack_path, 256) != guard["ack_expected"]):
        raise ProbeError("capture pause ack identity changed")
    if (_stat_identity(request_path) != guard["request_id"]
            or _read_regular(request_path, 256) != b"pause\n"):
        raise ProbeError("capture pause request changed")
    if (_stat_identity(state_path) != guard["state_id"]
            or _read_regular(state_path, 4096) != guard["state_bytes"]):
        raise ProbeError("capture pause state changed")
    if S.read_last_frame_index(frames) != guard["after_frame"]:
        raise ProbeError("capture frame index changed")
    if _stat_identity(frame_path) != guard["frame_id"]:
        raise ProbeError("latest-frame.txt changed")
    if _stat_identity(image_path) != guard["image_id"]:
        raise ProbeError("latest.ppm changed")


def _peer_modules():
    from restreet_env import pass_evidence, pitch
    return pitch, pass_evidence


def _session_status(socket_path):
    response = S.send_control_request(
        socket_path, {"cmd": "status"}, timeout=STATUS_TIMEOUT_SECONDS)
    if not isinstance(response, dict) or response.get("ok") is not True:
        detail = response.get("error") if isinstance(response, dict) else None
        raise ProbeError("session status failed: {}".format(detail or "invalid response"))
    if response.get("running") is not True:
        raise ProbeError("session is not running")
    actions = response.get("actions")
    if not _is_int(actions) or actions < 0:
        raise ProbeError("session status missing action count")
    return actions


def _driver_evidence(response, outcome):
    if not isinstance(response, dict):
        raise ProbeError("invalid action response")
    outcome["press_packet"] = response.get("press_packet")
    outcome["release_packet"] = response.get("release_packet")
    if response.get("ok") is not True:
        detail = response.get("error")
        raise ProbeError("action failed: {}".format(detail or "not ok"))
    driver = response.get("driver_read")
    if (not isinstance(driver, dict) or driver.get("press") is not True
            or driver.get("release") is not True):
        raise ProbeError("driver read evidence missing")
    press_packet = response.get("press_packet")
    release_packet = response.get("release_packet")
    if (not _is_int(press_packet) or not _is_int(release_packet)
            or release_packet <= press_packet):
        raise ProbeError("driver packet evidence invalid")
    outcome["driver_read"] = {"press": True, "release": True}
    return press_packet, release_packet


def _validate_history(samples, first, last, rejected):
    if not isinstance(samples, list) or len(samples) != last - first + 1:
        raise ProbeError("pitch history incomplete")
    for offset, item in enumerate(samples):
        if not isinstance(item, dict) or item.get("seq") != first + offset:
            raise ProbeError("pitch history sequence mismatch")
        if item.get("rejected") != rejected:
            raise ProbeError("header rejection count increased")


def _resume_proved(resume, paused_frame):
    if not isinstance(resume, dict):
        return False
    if resume.get("ok") is not True or resume.get("paused") is not False:
        return False
    before = resume.get("before_frame")
    after = resume.get("after_frame")
    if not _is_int(before) or not _is_int(after):
        return False
    if not _is_int(paused_frame) or before != paused_frame:
        return False
    return after > before


def _run_probe(args, outcome):
    session_id = S.validate_session_id(args.session)
    outcome["session_id"] = session_id
    outcome["confirmed_kickoff"] = bool(args.confirmed_kickoff)
    if not args.confirmed_kickoff:
        raise ProbeError("--confirmed-kickoff is required; operator must confirm live kickoff")
    if args.team not in (0, 1):
        raise ProbeError("team must be 0 or 1")
    try:
        fields = S.normalize_action_fields({
            "buttons": "A", "hold_ms": args.hold_ms, "lx": args.lx, "ly": args.ly,
        })
    except S.SessionError as exc:
        raise ProbeError(str(exc)) from exc
    outcome.update(
        team=args.team, lx=fields["lx"], ly=fields["ly"],
        hold_ms=fields["hold_ms"])

    directory, meta = S.read_session_metadata(session_id)
    frames = directory / "frames"
    if not frames.is_dir():
        raise ProbeError("session frames unavailable")
    if meta.get("state") != "running":
        raise ProbeError("session is not running")
    S.require_live_metadata(meta, hold_ms=fields["hold_ms"])
    directory, meta, socket_path = S.control_socket_path(session_id)
    S.require_live_metadata(meta, hold_ms=fields["hold_ms"])

    if meta.get("dual") or meta.get("telemetry") is not True:
        raise ProbeError("requires single-pad telemetry")
    pause = S.capture_pause(session_id, CAPTURE_TIMEOUT_SECONDS)
    outcome["pause"] = pause
    if not isinstance(pause, dict) or pause.get("ok") is not True or pause.get("paused") is not True:
        detail = pause.get("error") if isinstance(pause, dict) else "invalid response"
        raise ProbeError("capture pause failed: {}".format(detail or "not ok"))

    lock_fd = None
    suspended = False
    resumed = False
    evaluation_ok = False
    paused_frame = None
    try:
        directory, meta = S.read_session_metadata(session_id)
        frames = directory / "frames"
        if not frames.is_dir():
            raise ProbeError("session frames unavailable")
        if meta.get("state") != "running":
            raise ProbeError("session is not running")
        S.require_live_metadata(meta, hold_ms=fields["hold_ms"])
        directory, meta, socket_path = S.control_socket_path(session_id)
        S.require_live_metadata(meta, hold_ms=fields["hold_ms"])
        lock_fd = S._acquire_capture_lock(
            directory, S.monotonic() + CAPTURE_TIMEOUT_SECONDS)

        paused_frame = pause.get("after_frame")
        before_frame = pause.get("before_frame")
        if not _is_int(paused_frame) or paused_frame < 0:
            raise ProbeError("invalid paused frame index")
        if not _is_int(before_frame) or before_frame < 0:
            raise ProbeError("invalid pause baseline frame")
        guard = _capture_guard(directory, frames, paused_frame, before_frame)
        pause_ack_ns = monotonic_ns()
        outcome["pause_ack_monotonic_ns"] = pause_ack_ns
        outcome["pause_ack_next_frame"] = paused_frame + 1
        outcome["before_frame"] = before_frame
        outcome["paused_frame"] = paused_frame

        pitch, pass_evidence = _peer_modules()
        pitch_path = directory / "pitch.bin"
        team = args.team
        sample = _wait_fresh_pitch(
            pitch, pitch_path, pause_ack_ns,
            lambda value: validate_kickoff(value, team),
            POST_ACK_TELEMETRY_SECONDS)
        # Offset 32 can mirror the ball position. Measure movement directly.
        initial = sample
        sleep(0.06)
        sample = _wait_fresh_pitch(
            pitch, pitch_path, initial["monotonic_ns"] + 30_000_000,
            lambda value: validate_kickoff(value, team), POST_ACK_TELEMETRY_SECONDS)
        dt = (sample["monotonic_ns"] - initial["monotonic_ns"]) / 1e9
        if (sample["seq"] <= initial["seq"] or dt > 0.25
                or initial["rejected"] != sample["rejected"]
                or initial["active"] != sample["active"]
                or math.dist(initial["ball"], sample["ball"]) > dt * STATIONARY_SPEED_FEET_PER_SECOND):
            raise ProbeError("kickoff is not stable")
        outcome["preaction_monotonic_ns"] = sample["monotonic_ns"]
        baseline_seq = sample["seq"]
        baseline_rejected = sample["rejected"]
        outcome["baseline_seq"] = baseline_seq
        outcome["baseline_rejected"] = baseline_rejected
        _verify_capture_guard(directory, frames, guard)

        actions_before = _session_status(socket_path)
        outcome["actions_before"] = actions_before
        timeout = max(5.0, fields["hold_ms"] / 1000.0 + 10.0)
        sent_ns = monotonic_ns()
        outcome["sent_ns"] = sent_ns
        response = S.send_control_request(
            socket_path, {"cmd": "act", **fields}, timeout=timeout)
        outcome["action_done_monotonic_ns"] = monotonic_ns()
        press_packet, release_packet = _driver_evidence(response, outcome)
        _verify_capture_guard(directory, frames, guard)

        sleep(POST_ACTION_WAIT_SECONDS)
        _verify_capture_guard(directory, frames, guard)
        actions_after = _session_status(socket_path)
        outcome["actions_after"] = actions_after
        if actions_after != actions_before + 1:
            raise ProbeError(
                "session action count changed by {} during probe".format(
                    actions_after - actions_before))

        final_sample = _wait_fresh_pitch(
            pitch, pitch_path, sent_ns, _validate_final_sample,
            POST_ACK_TELEMETRY_SECONDS)
        outcome["final_monotonic_ns"] = final_sample["monotonic_ns"]
        latest_seq = final_sample["seq"]
        outcome["latest_seq"] = latest_seq
        if latest_seq < baseline_seq:
            raise ProbeError("telemetry sequence went backwards")
        if final_sample["rejected"] != baseline_rejected:
            raise ProbeError("header rejection count increased")
        try:
            samples = pitch.history(pitch_path, baseline_seq, latest_seq)
        except ValueError as exc:
            raise ProbeError("pitch history unavailable: {}".format(exc)) from exc
        _validate_history(samples, baseline_seq, latest_seq, baseline_rejected)
        outcome["history_seq_first"] = baseline_seq
        outcome["history_seq_last"] = latest_seq
        outcome["sample_count"] = len(samples)
        evaluation = pass_evidence.evaluate(
            samples, team=team, sent_ns=sent_ns,
            press_packet=press_packet, release_packet=release_packet)
        if not isinstance(evaluation, dict):
            raise ProbeError("invalid pass evaluation response")
        outcome["evaluation"] = evaluation
        evaluation_ok = evaluation.get("ok") is True
        if not evaluation_ok and not outcome.get("error"):
            reason = evaluation.get("reason")
            outcome["error"] = "pass evaluation failed: {}".format(reason or "not ok")
        _verify_capture_guard(directory, frames, guard)
        suspended = True
    except Exception as exc:
        if not outcome.get("error"):
            outcome["error"] = str(exc) or type(exc).__name__
    finally:
        if lock_fd is not None:
            try:
                S._release_capture_lock(lock_fd)
            except Exception as exc:
                if not outcome.get("error"):
                    outcome["error"] = "capture unlock failed: {}".format(
                        str(exc) or type(exc).__name__)
        try:
            resume = S.capture_resume(session_id, CAPTURE_TIMEOUT_SECONDS)
        except Exception as exc:
            resume = {"ok": False, "error": str(exc) or type(exc).__name__}
        outcome["resume"] = resume
        if isinstance(resume, dict):
            outcome["resume_before_frame"] = resume.get("before_frame")
            outcome["resume_after_frame"] = resume.get("after_frame")
        resumed = _resume_proved(resume, paused_frame)
        outcome["capture_suspended"] = bool(suspended)
        outcome["capture_resumed"] = bool(resumed)
        outcome["evaluation_ok"] = bool(evaluation_ok)
        if not resumed and not outcome.get("error"):
            detail = resume.get("error") if isinstance(resume, dict) else None
            outcome["error"] = "capture resume failed: {}".format(detail or "not proved")
        if evaluation_ok and not suspended and not outcome.get("error"):
            outcome["error"] = "capture suspension not proved"
        outcome["ok"] = bool(evaluation_ok and suspended and resumed
                             and not outcome.get("error"))
        if not outcome["ok"] and not outcome.get("error"):
            outcome["error"] = "pass probe not proved"
        if outcome["ok"]:
            outcome.pop("error", None)
    return outcome


def run_probe(args):
    outcome = {"ok": False}
    try:
        return _run_probe(args, outcome)
    except Exception as exc:
        if not outcome.get("error"):
            outcome["error"] = str(exc) or type(exc).__name__
        outcome["ok"] = False
        return outcome


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True)
    parser.add_argument("--team", type=int, choices=(0, 1), required=True)
    parser.add_argument("--lx", type=float, required=True)
    parser.add_argument("--ly", type=float, required=True)
    parser.add_argument("--hold-ms", type=int, default=DEFAULT_HOLD_MS)
    parser.add_argument("--confirmed-kickoff", action="store_true")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        outcome = run_probe(args)
    except KeyboardInterrupt:
        emit({"ok": False, "error": "interrupted"})
        return 130
    emit(outcome)
    return 0 if outcome.get("ok") is True else 1


if __name__ == "__main__":
    sys.exit(main())
