#!/usr/bin/env python3
"""Offline mocked tests for restreet.py sessions, control endpoint and CLI."""

import contextlib
import io
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import restreet
from restreet_env import pitch as P
from restreet_env import session as S


class FakeGame:
    def __init__(self, pid=4242, exit_immediately=False, hung=False, exit_code=0):
        self.pid = pid
        self.returncode = exit_code if exit_immediately else None
        self.hung = hung
        self.terminated = False
        self.killed = False
        self.wait_timeouts = []

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self.hung and self.returncode is None:
            self.returncode = 0

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fifastreet", timeout or 0)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakePad:
    def __init__(self, socket_path, dual=False, human_ai=False):
        self.socket_path = socket_path
        self.dual = dual
        self.human_ai = human_ai
        self.actions = []
        self.pair_actions = []
        self.stream_actions = []
        self.closed = False
        self.response = {"ok": True, "packet": 7}
        self.pair_response = {
            "ok": True,
            "first": {"ok": True, "packet": 8},
            "second": {"ok": True, "packet": 9},
            "hold_elapsed_ms": 220.0,
        }
        self.stream_one_response = {
            "ok": True, "player": 1, "ack_packet": 11, "packet": 11,
            "ttl_ms": 350, "error": None,
        }
        self.release_calls = 0
        self.release_response = {
            "ok": True, "first": {"ok": True}, "second": None, "error": None,
        }

    def act(self, player=0, **kwargs):
        self.actions.append({"player": player, **kwargs})
        return dict(self.response)

    def act_pair(self, first, second):
        self.pair_actions.append((first, second))
        return dict(self.pair_response)

    def stream_one(self, action, ttl_ms=350, player=1, timeout=None):
        self.stream_actions.append(
            {"player": player, "ttl_ms": ttl_ms, **action})
        response = dict(self.stream_one_response)
        response["player"] = player
        response["ttl_ms"] = ttl_ms
        return response

    def release_all(self, timeout=None):
        self.release_calls += 1
        return dict(self.release_response)

    def close(self):
        self.closed = True


def make_app(root, name="FIFA Street.app", native_capable=False,
             pitch_capable=False, spin_capable=False):
    app = Path(root) / name
    macos = app / "Contents/MacOS"
    macos.mkdir(parents=True)
    (macos / "fifastreet").write_bytes(b"fake-host")
    markers = []
    if native_capable:
        markers.append(b"REX_NATIVE_LIBC_HOOKS\x00")
    if pitch_capable:
        markers.append(b"RESTREET_PITCH_FILE\x00")
    if spin_capable:
        markers.append(b"RESTREET_SPIN_SLEEP\x00")
    module = b"".join(markers) or b"normal-module"
    (macos / "libfifastreet_fifadllzf_xex.dylib").write_bytes(module)
    game_data = macos / "GameData"
    game_data.mkdir()
    (game_data / "default.xex").write_bytes(b"fake-data")
    logs = app / "logs"
    logs.mkdir()
    (logs / "old.log").write_text("old", encoding="utf-8")
    return app


def run_cli(argv):
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        status = restreet.main(argv)
    text = stdout.getvalue().strip()
    payload = json.loads(text) if text else None
    return status, payload, stderr.getvalue()


def write_frame_meta(frames, frame):
    path = Path(frames) / "latest-frame.txt"
    text = (
        f"frame={frame} elapsed=1.000s timestamp=2026-01-01T00:00:00Z "
        "interval_ms=500 result=ok width=4 height=3 stride=16 data_bytes=48 "
        "nonblack=12/12 max_channel=200 checksum=abc new_frame=yes file=latest.ppm\n"
    )
    temp = path.with_name("." + path.name + ".test.tmp")
    temp.write_text(text, encoding="ascii")
    os.replace(temp, path)


def write_pitch_file(path, seq=1, age_ms=0.0, rejected=0, tick=None):
    data = bytearray(P.FILE_SIZE)
    struct.pack_into("<8sQQ", data, 0, P.MAGIC, seq, rejected)
    if seq:
        mono = time.clock_gettime_ns(time.CLOCK_MONOTONIC) - int(
            age_ms * 1_000_000)
        raw = bytearray(P.SAMPLE_SIZE)
        P.SAMPLE_STRUCT.pack_into(
            raw, 0, seq if tick is None else tick, 1, 2, 0, 48, 12.5,
            1, 2, 3, 4, 5, 6, 7, 8, 9, 1, 2,
            1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 1)
        P.PLAYER_STRUCT.pack_into(raw, P.SAMPLE_STRUCT.size,
                                  0, 0, 0.5, 0.25390625, 0.0)
        offset = P.HEADER_SIZE + (seq % P.SLOT_COUNT) * P.SLOT_SIZE
        struct.pack_into("<QQ", data, offset, seq, mono)
        data[offset + 16:offset + 16 + P.SAMPLE_SIZE] = raw
    Path(path).write_bytes(data)


def make_running_session(logs, session_id="capture-test", deadline=30.0, dual=None,
                         human_ai=None):
    directory = Path(logs) / session_id
    frames = directory / "frames"
    frames.mkdir(parents=True)
    meta = {
        "session_id": session_id, "state": "running", "preset": "normal",
        "seconds": 30, "deadline_unix": S.wall_time() + deadline,
        "action_deadline_unix": S.wall_time() + max(0.0, deadline - S.STOP_GRACE_SECONDS),
        "control_socket": "/tmp/restreet-test-ctl.sock",
    }
    if dual is not None:
        meta["dual"] = dual
    if human_ai is not None:
        meta["human_ai"] = human_ai
    (directory / "session.json").write_text(json.dumps(meta))
    return directory, frames


class FakeCaptureWorker:
    def __init__(self, frames, ack_delay=0.0, keep_ack=False, write_frame=True,
                 ack_content=None):
        self.frames = Path(frames)
        self.ack_delay = ack_delay
        self.keep_ack = keep_ack
        self.write_frame = write_frame
        self.frame = S.read_last_frame_index(self.frames)
        index = 0 if self.frame is None else self.frame + 1
        self.ack_content = (f"paused next_frame={index}\n".encode("ascii")
                            if ack_content is None else ack_content)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2.0)

    def _run(self):
        request = self.frames / "pause.request"
        ack = self.frames / "pause.ack"
        was_acked = False
        while not self._stop.is_set():
            if request.is_file():
                if not ack.exists():
                    if self.ack_delay:
                        self._stop.wait(self.ack_delay)
                        if self._stop.is_set():
                            return
                    temp = ack.with_name(".pause.ack.tmp")
                    temp.write_bytes(self.ack_content)
                    os.replace(temp, ack)
                was_acked = True
            elif was_acked:
                if not self.keep_ack and ack.exists():
                    ack.unlink()
                if self.write_frame:
                    self.frame = 0 if self.frame is None else self.frame + 1
                    write_frame_meta(self.frames, self.frame)
                was_acked = False
            else:
                self._stop.wait(0.005)
                continue
            self._stop.wait(0.005)


class CapturePauseTests(unittest.TestCase):
    def test_wrong_pause_index_releases_request(self):
        with tempfile.TemporaryDirectory() as raw, patch.object(S, "LOGS_DIR", Path(raw)):
            directory, frames = make_running_session(raw)
            write_frame_meta(frames, 4)
            worker = FakeCaptureWorker(frames, ack_content=b"paused next_frame=4\n").start()
            try:
                with self.assertRaisesRegex(S.SessionError, "mismatches frame"):
                    S.capture_pause("capture-test", 1.0)
                self.assertFalse((frames / "pause.request").exists())
                self.assertFalse((directory / S.CAPTURE_PAUSE_STATE).exists())
            finally:
                worker.stop()

    def test_capture_pause_resume_cli_flow(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            directory, frames = make_running_session(logs)
            write_frame_meta(frames, 4)
            worker = FakeCaptureWorker(frames).start()
            try:
                with patch.object(S, "LOGS_DIR", logs):
                    code, paused, _ = run_cli([
                        "capture", "--session", "capture-test", "pause", "--timeout", "1.0"])
                    self.assertEqual(code, 0)
                    self.assertEqual(paused, {
                        "ok": True, "session_id": "capture-test", "paused": True,
                        "before_frame": 4, "after_frame": 4})
                    self.assertTrue((frames / "pause.request").is_file())
                    self.assertTrue((frames / "pause.ack").is_file())
                    with patch.object(restreet, "call_observe") as observe:
                        obs_code, obs, _ = run_cli(["observe", "--session", "capture-test"])
                    self.assertEqual(obs_code, 1)
                    self.assertFalse(obs["ok"])
                    self.assertIn("paused", obs["error"])
                    observe.assert_not_called()
                    again_code, again, _ = run_cli([
                        "capture", "--session", "capture-test", "pause"])
                    self.assertEqual(again_code, 1)
                    self.assertIn("already paused", again["error"])

                    resume_code, resumed, _ = run_cli([
                        "capture", "--session", "capture-test", "resume", "--timeout", "1.0"])
                    self.assertEqual(resume_code, 0)
                    self.assertEqual(resumed, {
                        "ok": True, "session_id": "capture-test", "paused": False,
                        "before_frame": 4, "after_frame": 5})
                    self.assertFalse((frames / "pause.request").exists())
                    self.assertFalse((frames / "pause.ack").exists())
                    self.assertFalse((directory / S.CAPTURE_PAUSE_STATE).exists())
                    with patch.object(restreet, "call_observe",
                                      return_value={"ok": True, "frame": 5}) as observe:
                        obs_code, _, _ = run_cli(["observe", "--session", "capture-test"])
                    self.assertEqual(obs_code, 0)
                    observe.assert_called_once()
            finally:
                worker.stop()

    def test_capture_pause_timeout_without_ack_cleans_request(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            directory, frames = make_running_session(logs)
            write_frame_meta(frames, 2)
            started = time.monotonic()
            with patch.object(S, "LOGS_DIR", logs):
                code, payload, _ = run_cli([
                    "capture", "--session", "capture-test", "pause", "--timeout", "0.15"])
            elapsed = time.monotonic() - started
            self.assertEqual(code, 1)
            self.assertFalse(payload["ok"])
            self.assertFalse(payload["paused"])
            self.assertIn("timeout", payload["error"])
            self.assertEqual(payload["before_frame"], 2)
            self.assertLess(elapsed, 1.5)
            self.assertFalse((frames / "pause.request").exists())
            self.assertFalse((frames / "pause.ack").exists())
            self.assertFalse((directory / S.CAPTURE_PAUSE_STATE).exists())
            with patch.object(S, "LOGS_DIR", logs):
                resume_code, resume, _ = run_cli([
                    "capture", "--session", "capture-test", "resume", "--timeout", "0.1"])
            self.assertEqual(resume_code, 1)
            self.assertIn("not paused", resume["error"])

    def test_capture_pause_honors_session_deadline(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            directory, frames = make_running_session(logs, deadline=0.2)
            started = time.monotonic()
            with patch.object(S, "LOGS_DIR", logs):
                code, payload, _ = run_cli([
                    "capture", "--session", "capture-test", "pause", "--timeout", "5.0"])
            elapsed = time.monotonic() - started
            self.assertEqual(code, 1)
            self.assertIn("timeout", payload["error"])
            self.assertLess(elapsed, 1.0)
            self.assertFalse((frames / "pause.request").exists())

    def test_capture_rejects_stale_ack_request_and_state(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            directory, frames = make_running_session(logs)
            write_frame_meta(frames, 3)
            ack = frames / "pause.ack"
            ack.write_text("stale\n")
            with patch.object(S, "LOGS_DIR", logs):
                code, payload, _ = run_cli([
                    "capture", "--session", "capture-test", "pause", "--timeout", "0.1"])
            self.assertEqual(code, 1)
            self.assertIn("stale capture pause ack", payload["error"])
            self.assertFalse((frames / "pause.request").exists())
            self.assertFalse((directory / S.CAPTURE_PAUSE_STATE).exists())
            with patch.object(restreet, "call_observe") as observe, \
                 patch.object(S, "LOGS_DIR", logs):
                obs_code, obs, _ = run_cli(["observe", "--session", "capture-test"])
            self.assertEqual(obs_code, 1)
            self.assertIn("paused", obs["error"])
            observe.assert_not_called()
            ack.unlink()
            request = frames / "pause.request"
            request.write_text("stale\n")
            with patch.object(S, "LOGS_DIR", logs):
                code, payload, _ = run_cli([
                    "capture", "--session", "capture-test", "pause", "--timeout", "0.1"])
            self.assertEqual(code, 1)
            self.assertIn("stale capture pause request", payload["error"])
            request.unlink()
            with patch.object(S, "LOGS_DIR", logs):
                code, payload, _ = run_cli([
                    "capture", "--session", "capture-test", "resume", "--timeout", "0.1"])
            self.assertEqual(code, 1)
            self.assertIn("not paused", payload["error"])
            state = directory / S.CAPTURE_PAUSE_STATE
            state.write_text(json.dumps({"paused": True, "frame": 3, "before_frame": 3}))
            with patch.object(S, "LOGS_DIR", logs):
                code, payload, _ = run_cli([
                    "capture", "--session", "capture-test", "resume", "--timeout", "0.1"])
            self.assertEqual(code, 1)
            self.assertIn("stale capture pause state", payload["error"])
            with patch.object(restreet, "call_observe") as observe, \
                 patch.object(S, "LOGS_DIR", logs):
                code, payload, _ = run_cli(["observe", "--session", "capture-test"])
            self.assertEqual(code, 1)
            self.assertIn("paused", payload["error"])
            observe.assert_not_called()

    def test_capture_resume_rejects_frame_change_and_requires_newer_frame(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            directory, frames = make_running_session(logs)
            write_frame_meta(frames, 7)
            worker = FakeCaptureWorker(frames, write_frame=False).start()
            try:
                with patch.object(S, "LOGS_DIR", logs):
                    code, paused, _ = run_cli([
                        "capture", "--session", "capture-test", "pause", "--timeout", "1.0"])
                    self.assertEqual(code, 0)
                    self.assertEqual(paused["after_frame"], 7)
                    started = time.monotonic()
                    resume_code, resume, _ = run_cli([
                        "capture", "--session", "capture-test", "resume", "--timeout", "0.15"])
                    elapsed = time.monotonic() - started
            finally:
                worker.stop()
            self.assertEqual(resume_code, 1)
            self.assertFalse(resume["ok"])
            self.assertIn("new frame timeout", resume["error"])
            self.assertEqual(resume["before_frame"], 7)
            self.assertEqual(resume["after_frame"], 7)
            self.assertLess(elapsed, 1.5)
            self.assertFalse((frames / "pause.request").exists())
            self.assertFalse((frames / "pause.ack").exists())
            self.assertFalse((directory / S.CAPTURE_PAUSE_STATE).exists())

            with tempfile.TemporaryDirectory() as raw2:
                logs = Path(raw2)
                directory, frames = make_running_session(logs)
                write_frame_meta(frames, 3)
                (frames / "pause.request").write_text("pause\n")
                (frames / "pause.ack").write_text("ack\n")
                (directory / S.CAPTURE_PAUSE_STATE).write_text(json.dumps(
                    {"paused": True, "frame": 2, "before_frame": 2}))
                with patch.object(S, "LOGS_DIR", logs):
                    code, payload, _ = run_cli([
                        "capture", "--session", "capture-test", "resume", "--timeout", "0.1"])
                self.assertEqual(code, 1)
                self.assertIn("stale capture pause state", payload["error"])

    def test_capture_resume_ack_drop_timeout_keeps_paused_state(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            directory, frames = make_running_session(logs)
            write_frame_meta(frames, 1)
            worker = FakeCaptureWorker(frames, keep_ack=True, write_frame=False).start()
            try:
                with patch.object(S, "LOGS_DIR", logs):
                    code, paused, _ = run_cli([
                        "capture", "--session", "capture-test", "pause", "--timeout", "1.0"])
                    self.assertEqual(code, 0)
                    resume_code, resume, _ = run_cli([
                        "capture", "--session", "capture-test", "resume", "--timeout", "0.15"])
            finally:
                worker.stop()
            self.assertEqual(resume_code, 1)
            self.assertTrue(resume["paused"])
            self.assertIn("ack drop timeout", resume["error"])
            self.assertEqual(resume["before_frame"], 1)
            self.assertFalse((frames / "pause.request").exists())
            self.assertTrue((frames / "pause.ack").exists())
            self.assertTrue((directory / S.CAPTURE_PAUSE_STATE).exists())
            with patch.object(restreet, "call_observe") as observe, \
                 patch.object(S, "LOGS_DIR", logs):
                obs_code, obs, _ = run_cli(["observe", "--session", "capture-test"])
            self.assertEqual(obs_code, 1)
            self.assertIn("paused", obs["error"])
            observe.assert_not_called()

    def test_capture_serializes_callers_and_rejects_non_running_session(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            directory, frames = make_running_session(logs)
            write_frame_meta(frames, 2)
            with patch.object(S, "LOGS_DIR", logs):
                fd = S._acquire_capture_lock(directory, S.monotonic() + 1.0)
                try:
                    started = time.monotonic()
                    code, payload, _ = run_cli([
                        "capture", "--session", "capture-test", "pause", "--timeout", "0.1"])
                    elapsed = time.monotonic() - started
                finally:
                    S._release_capture_lock(fd)
            self.assertEqual(code, 1)
            self.assertFalse(payload["ok"])
            self.assertIn("busy", payload["error"])
            self.assertLess(elapsed, 1.0)
            self.assertFalse((frames / "pause.request").exists())
            meta = json.loads((directory / "session.json").read_text())
            meta["state"] = "exited"
            (directory / "session.json").write_text(json.dumps(meta))
            with patch.object(S, "LOGS_DIR", logs):
                for mode in ("pause", "resume"):
                    code, payload, _ = run_cli([
                        "capture", "--session", "capture-test", mode, "--timeout", "0.1"])
                    self.assertEqual(code, 1)
                    self.assertFalse(payload["ok"])
                    self.assertIn("not running", payload["error"])
            self.assertFalse((frames / "pause.request").exists())
            self.assertFalse((directory / S.CAPTURE_PAUSE_STATE).exists())

    def test_start_cleanup_removes_pause_files_after_live_shutdown(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            app = make_app(root / "out")
            fake_game = FakeGame()
            fake_pad = FakePad("unused")
            output = io.StringIO()
            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S, "create_pad", return_value=fake_pad), \
                 patch.object(S.subprocess, "Popen", return_value=fake_game), \
                 patch.object(S, "_stdin_should_monitor", return_value=False):
                result = {}

                def run_start():
                    result["code"] = S.start_session(
                        30, app=app, preset="normal", output=output)

                thread = threading.Thread(target=run_start, daemon=True)
                thread.start()
                deadline = time.monotonic() + 5.0
                session_id = None
                while time.monotonic() < deadline:
                    if logs.exists():
                        for entry in logs.iterdir():
                            if ((entry / "session.json").exists()
                                    and output.getvalue().strip()):
                                session_id = entry.name
                                break
                    if session_id is not None:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(session_id)
                directory = logs / session_id
                frames = directory / "frames"
                (frames / S.CAPTURE_PAUSE_REQUEST).write_text("pause\n")
                (frames / S.CAPTURE_PAUSE_ACK).write_text("ack\n")
                (directory / S.CAPTURE_PAUSE_STATE).write_text(json.dumps(
                    {"paused": True, "frame": 0, "before_frame": 0}))
                self.assertTrue(S.capture_pause_active(directory, frames))
                stop_code, stopped, _ = run_cli(
                    ["stop", "--session", session_id])
                self.assertEqual(stop_code, 0)
                self.assertTrue(stopped["stopping"])
                thread.join(timeout=5.0)
                self.assertFalse(thread.is_alive())
            self.assertEqual(result["code"], 0)
            self.assertTrue(fake_game.terminated)
            self.assertFalse((frames / S.CAPTURE_PAUSE_REQUEST).exists())
            self.assertFalse((frames / S.CAPTURE_PAUSE_ACK).exists())
            self.assertFalse((directory / S.CAPTURE_PAUSE_STATE).exists())


class SessionUnitTests(unittest.TestCase):
    def test_session_id_validation_and_directory(self):
        self.assertEqual(S.validate_session_id("abc-123"), "abc-123")
        for bad in ("", ".", "..", "../x", "a/b", "a.b", "-abc", "a" * 65, None):
            with self.assertRaises(S.SessionError):
                S.validate_session_id(bad)
        with tempfile.TemporaryDirectory() as raw:
            with patch.object(S, "LOGS_DIR", Path(raw)):
                self.assertEqual(S.session_directory("abc-123"), Path(raw) / "abc-123")
                with self.assertRaises(S.SessionError):
                    S.session_directory("../outside")

    def test_seconds_bounds(self):
        self.assertEqual(S.validate_seconds(30), 30.0)
        self.assertEqual(S.validate_seconds(900), 900.0)
        for bad in (29.9, 900.1, float("nan"), float("inf"), True, "300", None):
            with self.assertRaises(S.SessionError):
                S.validate_seconds(bad)
        with self.assertRaises(SystemExit) as context:
            restreet.build_parser().parse_args(["start", "--seconds", "10"])
        self.assertEqual(context.exception.code, 2)

    def test_preset_app_resolution_and_native_opt_in(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            default_app = make_app(root / "out")
            candidate = make_app(root / "native", native_capable=True)
            with patch.object(S, "DEFAULT_APP", default_app), \
                 patch.object(S, "NATIVE_CANDIDATE_APP", candidate):
                self.assertEqual(S.resolve_app(None, "normal"), default_app.resolve())
                self.assertEqual(S.resolve_app(None, "native"), candidate.resolve())
                with self.assertRaises(S.SessionError):
                    S.resolve_app(default_app, "native")
                missing = root / "missing"
                with patch.object(S, "NATIVE_CANDIDATE_APP", missing):
                    with self.assertRaises(S.SessionError):
                        S.resolve_app(None, "native")
                renamed_default = make_app(root / "renamed")
                with self.assertRaises(S.SessionError):
                    S.resolve_app(renamed_default, "native")
                custom = make_app(root / "custom", name="Custom.app", native_capable=True)
                self.assertEqual(S.resolve_app(custom, "native"), custom.resolve())
                with self.assertRaises(S.SessionError):
                    S.resolve_app(None, "other")

    def test_environment_isolation_and_native_hook_gate(self):
        with tempfile.TemporaryDirectory() as raw:
            session = Path(raw) / "session"
            frames = session / "frames"
            socket_path = Path(raw) / "pad.sock"
            base = {
                "PATH": "/usr/bin",
                "RESTREET_CAPTURE_DIR": "/personal/frames",
                "RESTREET_CAPTURE_ALLOW_PAUSE": "0",
                "RESTREET_OTHER": "x",
                "REX_NATIVE_LIBC_HOOKS": "1",
                "REX_OTHER": "x",
                "FIFASTREET_X": "x",
                "MVK_CONFIG_FAST_MATH": "1",
                "XDG_STATE_HOME": "/personal/state",
            }
            normal = S.build_game_environment(session, frames, socket_path, "normal", base)
            self.assertEqual(normal["PATH"], "/usr/bin")
            for key in ("RESTREET_OTHER", "REX_NATIVE_LIBC_HOOKS", "REX_OTHER",
                        "FIFASTREET_X", "MVK_CONFIG_FAST_MATH", "XDG_STATE_HOME"):
                self.assertNotIn(key, normal)
            self.assertEqual(normal["RESTREET_CAPTURE_DIR"], str(frames))
            self.assertEqual(normal["RESTREET_CAPTURE_INTERVAL_MS"], "500")
            self.assertEqual(normal["RESTREET_CAPTURE_ALLOW_PAUSE"], "1")
            self.assertEqual(normal["RESTREET_CONTROL_MODE"], "agent-cpu")
            self.assertEqual(normal["RESTREET_CONTROL_SOCKET"], str(socket_path))
            self.assertEqual(normal["XDG_DATA_HOME"], str(session / "xdg"))
            self.assertEqual(normal["XDG_CONFIG_HOME"], str(session / "xdg/config"))
            self.assertEqual(normal["XDG_CACHE_HOME"], str(session / "xdg/cache"))
            self.assertEqual(normal["HOME"], str(session / "home"))
            native = S.build_game_environment(session, frames, socket_path, "native", base)
            self.assertEqual(native["REX_NATIVE_LIBC_HOOKS"], "1")
            self.assertEqual(native["RESTREET_CONTROL_MODE"], "agent-cpu")

    def test_environment_telemetry_opt_in_and_pitch_marker_guard(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            session = root / "session"
            frames = session / "frames"
            socket_path = root / "pad.sock"
            plain = make_app(root / "plain")
            capable = make_app(root / "capable", pitch_capable=True)
            base = {
                "PATH": "/usr/bin",
                "RESTREET_PITCH_FILE": "/inherited/pitch.bin",
                "RESTREET_OTHER": "x",
            }
            normal = S.build_game_environment(
                session, frames, socket_path, "normal", base)
            self.assertNotIn("RESTREET_PITCH_FILE", normal)
            enabled = S.build_game_environment(
                session, frames, socket_path, "normal", base, telemetry=True)
            expected = str(session / S.PITCH_FILE_NAME)
            self.assertEqual(enabled["RESTREET_PITCH_FILE"], expected)
            self.assertTrue(os.path.isabs(enabled["RESTREET_PITCH_FILE"]))
            self.assertNotEqual(enabled["RESTREET_PITCH_FILE"],
                                base["RESTREET_PITCH_FILE"])
            self.assertFalse(S.has_pitch_telemetry_module(plain))
            self.assertTrue(S.has_pitch_telemetry_module(capable))
            self.assertEqual(
                S.resolve_app(capable, "normal", telemetry=True), capable.resolve())
            self.assertEqual(S.resolve_app(plain, "normal"), plain.resolve())
            with self.assertRaisesRegex(S.SessionError, "telemetry"):
                S.resolve_app(plain, "normal", telemetry=True)

    def test_environment_spin_sleep_marker_guard(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            plain = make_app(root / "plain")
            capable = make_app(root / "spin", spin_capable=True)
            self.assertFalse(S.has_spin_sleep_module(plain))
            self.assertTrue(S.has_spin_sleep_module(capable))
            self.assertEqual(
                S.resolve_app(capable, "normal", spin_sleep=True), capable.resolve())
            self.assertEqual(S.resolve_app(plain, "normal"), plain.resolve())
            with self.assertRaisesRegex(S.SessionError, "spin_sleep"):
                S.resolve_app(plain, "normal", spin_sleep=True)

    def test_environment_dual_mode_opt_in_and_default_isolation(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            session = root / "session"
            frames = session / "frames"
            socket_path = root / "pad.sock"
            base = {
                "PATH": "/usr/bin",
                "RESTREET_CONTROL_MODE": "human-ai",
                "RESTREET_PERF_DIAG": "/inherited/runtime.jsonl",
            }
            single = S.build_game_environment(
                session, frames, socket_path, "normal", base)
            self.assertEqual(single["RESTREET_CONTROL_MODE"], "agent-cpu")
            self.assertNotIn("RESTREET_PERF_DIAG", single)
            dual = S.build_game_environment(
                session, frames, socket_path, "normal", base, dual=True)
            self.assertEqual(dual["RESTREET_CONTROL_MODE"], "ai-ai")
            self.assertNotIn("RESTREET_PERF_DIAG", dual)
            native_dual = S.build_game_environment(
                session, frames, socket_path, "native", base, dual=True)
            self.assertEqual(native_dual["RESTREET_CONTROL_MODE"], "ai-ai")
            self.assertEqual(native_dual["REX_NATIVE_LIBC_HOOKS"], "1")

    def test_environment_human_ai_mode_and_mutual_exclusion(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            session = root / "session"
            frames = session / "frames"
            socket_path = root / "pad.sock"
            base = {
                "PATH": "/usr/bin",
                "RESTREET_CONTROL_MODE": "ai-ai",
            }
            human = S.build_game_environment(
                session, frames, socket_path, "normal", base, human_ai=True)
            self.assertEqual(human["RESTREET_CONTROL_MODE"], "human-ai")
            native_human = S.build_game_environment(
                session, frames, socket_path, "native", base, human_ai=True)
            self.assertEqual(native_human["RESTREET_CONTROL_MODE"], "human-ai")
            with self.assertRaisesRegex(
                S.SessionError, "mutually exclusive"
            ):
                S.build_game_environment(
                    session, frames, socket_path, "normal", base,
                    dual=True, human_ai=True)
            with self.assertRaisesRegex(
                S.SessionError, "mutually exclusive"
            ):
                S.start_session(30, dual=True, human_ai=True)
            with self.assertRaisesRegex(
                S.SessionError, "mutually exclusive"
            ):
                S.SessionSupervisor(
                    "both", root, "normal", 30, FakeGame(), FakePad("pad"),
                    dual=True, human_ai=True)
            app = make_app(root / "out")
            logs = root / "logs"
            spawned = []
            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S.subprocess, "Popen",
                              side_effect=lambda *a, **k: spawned.append((a, k))):
                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(app),
                    "--dual", "--human-ai"])
            self.assertEqual(code, 1)
            self.assertFalse(payload["ok"])
            self.assertIn("mutually exclusive", payload["error"])
            self.assertEqual(spawned, [])

    def test_supervisor_human_ai_stream_one_and_player_rules(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            action_log = root / "actions.jsonl"
            action_log.write_text("", encoding="utf-8")
            game = FakeGame()
            pad = FakePad("pad", human_ai=True)
            supervisor = S.SessionSupervisor(
                "human-id", root, "normal", 30, game, pad,
                deadline_mono=S.monotonic() + 30,
                deadline_unix=S.wall_time() + 30,
                action_log=action_log, human_ai=True)
            status = supervisor.status()
            self.assertTrue(status["human_ai"])
            self.assertFalse(status["dual"])

            action = S.normalize_action_fields(
                {"buttons": "A", "hold_ms": 40})
            refused = supervisor.act(action, 0)
            self.assertFalse(refused["ok"])
            self.assertIn("human-ai", refused["error"])
            self.assertEqual(pad.actions, [])
            self.assertTrue(supervisor.act(action, 1)["ok"])
            self.assertEqual(pad.actions[0]["player"], 1)

            endpoint = S.ControlEndpoint(
                root / "ctl.sock", supervisor.handle_control)
            endpoint.start()
            try:
                status = S.send_control_request(
                    endpoint.path, {"cmd": "status"})
                self.assertTrue(status["human_ai"])
                self.assertFalse(status["dual"])
                streamed = S.send_control_request(endpoint.path, {
                    "cmd": "stream_one", "player": 1, "buttons": "B",
                    "lx": 0.5, "ttl_ms": 400})
                self.assertTrue(streamed["ok"])
                self.assertEqual(streamed["player"], 1)
                self.assertEqual(streamed["ttl_ms"], 400)
                self.assertEqual(len(pad.stream_actions), 1)
                sent = pad.stream_actions[0]
                self.assertEqual(sent["player"], 1)
                self.assertEqual(sent["ttl_ms"], 400)
                self.assertEqual(sent["buttons"], "B")
                self.assertEqual(sent["lx"], 0.5)
                self.assertEqual(sent["hold_ms"], 220)

                for request in (
                    {"cmd": "stream_one", "player": 0, "buttons": "A",
                     "ttl_ms": 350},
                    {"cmd": "stream_one", "player": 1, "buttons": "A",
                     "ttl_ms": 99},
                    {"cmd": "stream_one", "player": 1, "buttons": "A",
                     "ttl_ms": 350, "x": 1},
                    {"cmd": "stream_one", "player": 2, "buttons": "A",
                     "ttl_ms": 350},
                ):
                    response = S.send_control_request(endpoint.path, request)
                    self.assertFalse(response["ok"])
                self.assertEqual(len(pad.stream_actions), 1)
                released = S.send_control_request(
                    endpoint.path, {"cmd": "release_all"})
                self.assertTrue(released["ok"])
                self.assertEqual(pad.release_calls, 1)
            finally:
                endpoint.close()

            lines = [
                json.loads(line)
                for line in action_log.read_text().splitlines()
            ]
            self.assertEqual(len(lines), 7)
            self.assertEqual(lines[0]["player"], 0)
            self.assertFalse(lines[0]["ok"])
            self.assertTrue(lines[1]["ok"])
            self.assertEqual(lines[1]["player"], 1)
            self.assertTrue(lines[2]["ok"])
            self.assertEqual(lines[2]["player"], 1)
            self.assertEqual(lines[2]["ttl_ms"], 400)
            self.assertEqual(lines[2]["buttons"], "B")
            self.assertEqual(lines[2]["ack_packet"], 11)
            self.assertFalse(lines[3]["ok"])
            self.assertIn("human-ai", lines[3]["error"])
            self.assertIn("ttl_ms", lines[4]["error"])
            self.assertFalse(lines[5]["ok"])
            self.assertIn("player", lines[5]["error"])
            self.assertTrue(lines[6]["ok"])

    def test_human_ai_cli_refuses_player0_and_sends_player1(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            make_running_session(
                logs, session_id="human-cli", dual=False, human_ai=True)
            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "send_control_request",
                              return_value={"ok": True, "player": 1}) as send:
                code, payload, _ = run_cli([
                    "act", "--session", "human-cli", "--player", "0",
                    "--buttons", "A"])
                self.assertEqual(code, 1)
                self.assertFalse(payload["ok"])
                self.assertIn("human-ai", payload["error"])
                send.assert_not_called()

                code, payload, _ = run_cli([
                    "act", "--session", "human-cli", "--player", "1",
                    "--buttons", "A", "--hold-ms", "40"])
                self.assertEqual(code, 0)
                self.assertTrue(payload["ok"])
                self.assertEqual(send.call_args.args[1]["player"], 1)
                self.assertEqual(send.call_args.args[1]["buttons"], "A")

                send.reset_mock()
                code, payload, _ = run_cli([
                    "stream-one", "--session", "human-cli",
                    "--player", "1", "--buttons", "B", "--lx", "0.5",
                    "--ttl-ms", "400"])
                self.assertEqual(code, 0)
                sent = send.call_args.args[1]
                self.assertEqual(sent["cmd"], "stream_one")
                self.assertEqual(sent["player"], 1)
                self.assertEqual(sent["ttl_ms"], 400)
                self.assertEqual(sent["buttons"], "B")
                self.assertEqual(sent["lx"], 0.5)

                send.reset_mock()
                code, payload, _ = run_cli([
                    "stream-one", "--session", "human-cli",
                    "--player", "0", "--buttons", "B"])
                self.assertEqual(code, 1)
                self.assertFalse(payload["ok"])
                send.assert_not_called()

    def test_capture_locked_metadata_keeps_original_deadline(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            directory, _ = make_running_session(logs)

            def fake_lock(path, deadline):
                self.assertEqual(deadline, 1001.0)
                return os.open(
                    str(Path(path) / S.CAPTURE_LOCK_NAME),
                    os.O_CREAT | os.O_RDWR, 0o600)

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "monotonic", side_effect=[1000.0, 1000.9]), \
                 patch.object(S, "_acquire_capture_lock", side_effect=fake_lock):
                _, _, deadline, lock_fd = S._capture_locked_metadata(
                    "capture-test", 1.0)
            try:
                self.assertEqual(deadline, 1001.0)
            finally:
                S._release_capture_lock(lock_fd)

    def test_arguments_and_disposable_bundle_without_game_data(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            app = make_app(root / "out")
            preflight = unittest.mock.Mock()
            with patch.object(S.runpy, "run_path", return_value={"preflight": preflight}) as run:
                S.preflight_app(app)
            run.assert_called_once_with(str(SCRIPTS / "run-macos-agent-check.py"))
            preflight.assert_called_once_with(app)
            bundle = root / "socket"
            bundle.mkdir()
            binary, data_root = S.prepare_bundle(app, bundle)
            self.assertEqual(binary, bundle / app.name / "Contents/MacOS/fifastreet")
            self.assertTrue(binary.is_file())
            self.assertFalse((bundle / app.name / "Contents/MacOS/GameData").exists())
            self.assertFalse((bundle / app.name / "logs").exists())
            self.assertEqual(data_root, (app / "Contents/MacOS/GameData").resolve())
            session = root / "session"
            arguments = S.build_game_arguments(binary, data_root, session)
            self.assertEqual(arguments[0], binary)
            self.assertIn(f"--game_data_root={data_root}", arguments)
            self.assertIn(f"--user_data_root={session / 'user'}", arguments)
            self.assertIn(f"--cache_root={session / 'cache'}", arguments)
            self.assertIn(f"--log_file={session / 'game.log'}", arguments)

    def test_action_validation_allows_axis_only_and_bounds(self):
        action = S.normalize_action_fields({"buttons": " Start "})
        self.assertEqual(action, {
            "buttons": "Start", "hold_ms": 220,
            "lx": 0.0, "ly": 0.0, "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0,
        })
        axis_only = S.normalize_action_fields({"buttons": "", "hold_ms": 40, "lx": 1.0})
        self.assertEqual((axis_only["buttons"], axis_only["hold_ms"], axis_only["lx"]),
                         ("", 40, 1.0))
        self.assertEqual(
            S.normalize_action_fields({"buttons": "  "})["buttons"], "")
        combined = S.normalize_action_fields({
            "buttons": "A, Start", "hold_ms": 3000, "lx": -1.0, "rt": 1.0})
        self.assertEqual((combined["buttons"], combined["lx"], combined["rt"]),
                         ("A,Start", -1.0, 1.0))
        for bad in (
            {"buttons": "Start", "extra": 1},
            {"buttons": "Start;rm"},
            {"buttons": "Start", "hold_ms": 39},
            {"buttons": "Start", "hold_ms": 3001},
            {"buttons": "Start", "hold_ms": 1.5},
            {"buttons": "Start", "hold_ms": True},
            {"buttons": "Start", "lx": 1.1},
            {"buttons": "Start", "lt": -0.1},
            {"buttons": "Start", "rx": float("nan")},
            {"buttons": "Start", "ly": "0"},
            {"buttons": None},
            {},
        ):
            with self.assertRaises(S.SessionError):
                S.normalize_action_fields(bad)

    def test_pair_action_validation_requires_equal_holds_and_no_player(self):
        self.assertEqual(S.validate_player(0), 0)
        self.assertEqual(S.validate_player(1), 1)
        for bad in (True, False, -1, 2, 1.0, "0", None):
            with self.assertRaises(S.SessionError):
                S.validate_player(bad)
        first, second = S.normalize_pair_fields(
            {"buttons": " A ", "hold_ms": 180}, {"lx": 0.9, "hold_ms": 180})
        self.assertEqual(first, {
            "buttons": "A", "hold_ms": 180,
            "lx": 0.0, "ly": 0.0, "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0,
        })
        self.assertEqual(second, {
            "buttons": "", "hold_ms": 180,
            "lx": 0.9, "ly": 0.0, "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0,
        })
        defaults = S.normalize_pair_fields({"buttons": "Start"}, {"ly": -0.5})
        self.assertEqual(defaults[0]["hold_ms"], 220)
        self.assertEqual(defaults[1]["hold_ms"], 220)
        self.assertEqual(defaults[1]["buttons"], "")
        for bad_first, bad_second in (
            ({}, []),
            ([], {}),
            ({"buttons": "A", "player": 0}, {"buttons": "B"}),
            ({"buttons": "A"}, {"buttons": "B", "player": 1}),
            ({"buttons": "A", "hold_ms": 180}, {"buttons": "B"}),
            ({"buttons": "A", "hold_ms": 180}, {"buttons": "B", "hold_ms": 179}),
            ({"buttons": "A", "extra": 1}, {"buttons": "B", "extra": 1}),
            ({"buttons": "A;rm"}, {"buttons": "B"}),
            ({"buttons": "A", "hold_ms": 39}, {"buttons": "B", "hold_ms": 39}),
            ({"buttons": "A", "hold_ms": 3001}, {"buttons": "B", "hold_ms": 3001}),
            ({"buttons": "A", "hold_ms": 180}, {"buttons": "B", "hold_ms": True}),
            ({"buttons": "A", "lx": 1.1}, {"buttons": "B"}),
            ({"buttons": "A", "lt": -0.1}, {"buttons": "B"}),
            ({"buttons": "A", "rx": float("nan")}, {"buttons": "B"}),
        ):
            with self.assertRaises(S.SessionError):
                S.normalize_pair_fields(bad_first, bad_second)

    def test_live_deadline_uses_action_reservation(self):
        now = S.wall_time()
        meta = {
            "state": "running",
            "deadline_unix": now + 100,
            "action_deadline_unix": now + 0.5,
        }
        self.assertGreater(S.require_live_metadata(meta), 0)
        self.assertGreater(S.require_live_metadata(meta, hold_ms=40), 0)
        with self.assertRaises(S.SessionError):
            S.require_live_metadata(meta, hold_ms=1000)
        meta["action_deadline_unix"] = now - 1
        with self.assertRaises(S.SessionError):
            S.require_live_metadata(meta, hold_ms=40)

    def test_stdin_eof_only_monitored_for_tty(self):
        read_fd, write_fd = os.pipe()
        try:
            fake_stdin = types.SimpleNamespace(fileno=lambda: read_fd)
            with patch.object(S.sys, "stdin", fake_stdin), \
                 patch.object(S.os, "isatty", return_value=False):
                self.assertFalse(S._stdin_should_monitor())
            with patch.object(S.sys, "stdin", fake_stdin), \
                 patch.object(S.os, "isatty", return_value=True):
                self.assertTrue(S._stdin_should_monitor())
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_stop_child_preserves_exit_and_escalates_hung_child(self):
        exited = FakeGame(exit_immediately=True)
        self.assertEqual(S.stop_child(exited, grace=0.01), (0, False))
        self.assertFalse(exited.terminated)

        graceful = FakeGame()
        self.assertEqual(S.stop_child(graceful, grace=0.01), (0, False))
        self.assertTrue(graceful.terminated)
        self.assertFalse(graceful.killed)

        hung = FakeGame(hung=True)
        self.assertEqual(S.stop_child(hung, grace=0.01), (-9, True))
        self.assertTrue(hung.terminated)
        self.assertTrue(hung.killed)
        self.assertEqual(S.process_exit_code(hung.returncode), 137)
        self.assertEqual(S.process_exit_code(3), 3)
        self.assertEqual(S.process_exit_code(-15), 143)

    def test_supervisor_deadline_signal_and_forced_stop(self):
        with tempfile.TemporaryDirectory() as raw:
            session = Path(raw)
            log = session / "actions.jsonl"
            log.write_text("", encoding="utf-8")
            now = S.monotonic()
            game = FakeGame()
            pad = FakePad("pad")
            supervisor = S.SessionSupervisor(
                "deadline-id", session, "normal", 30, game, pad,
                deadline_mono=now - 1, deadline_unix=S.wall_time() - 1,
                action_log=log)
            with patch.object(S, "_stdin_should_monitor", return_value=False):
                result = supervisor.supervise()
            self.assertTrue(result["ok"])
            self.assertEqual(result["stop_reason"], "deadline")
            self.assertEqual(result["exit_code"], 0)
            self.assertFalse(result["forced_stop"])
            self.assertTrue(game.terminated)

            game = FakeGame()
            supervisor = S.SessionSupervisor(
                "signal-id", session, "normal", 30, game, pad,
                deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                action_log=log)
            supervisor._signal_received = signal.SIGTERM
            with patch.object(S, "_stdin_should_monitor", return_value=False):
                result = supervisor.supervise()
            self.assertEqual(result["stop_reason"], "signal")
            self.assertEqual(result["exit_code"], 0)

            game = FakeGame(hung=True)
            supervisor = S.SessionSupervisor(
                "hung-id", session, "normal", 30, game, pad,
                deadline_mono=S.monotonic() - 1, deadline_unix=S.wall_time() - 1,
                action_log=log)
            with patch.object(S, "STOP_GRACE_SECONDS", 0.0), \
                 patch.object(S, "_stdin_should_monitor", return_value=False):
                result = supervisor.supervise()
            self.assertFalse(result["ok"])
            self.assertTrue(result["forced_stop"])
            self.assertEqual(result["exit_code"], -9)
            self.assertIn("SIGKILL", result["error"])
            self.assertTrue(game.killed)

    def test_termination_grace_is_reserved_within_total_seconds(self):
        with tempfile.TemporaryDirectory() as raw:
            session = Path(raw)
            log = session / "actions.jsonl"
            log.write_text("", encoding="utf-8")
            game = FakeGame(hung=True)
            pad = FakePad("pad")
            deadline = S.monotonic() + 2.0
            supervisor = S.SessionSupervisor(
                "reserve-id", session, "normal", 30, game, pad,
                deadline_mono=deadline, deadline_unix=S.wall_time() + 2.0,
                action_log=log)
            with patch.object(S, "STOP_GRACE_SECONDS", 5.0), \
                 patch.object(S, "_stdin_should_monitor", return_value=False):
                self.assertEqual(supervisor.stop_deadline_mono, deadline - 5.0)
                result = supervisor.supervise()
            self.assertEqual(result["stop_reason"], "deadline")
            self.assertTrue(result["forced_stop"])
            grace_timeouts = [
                timeout for timeout in game.wait_timeouts
                if isinstance(timeout, (int, float))]
            self.assertEqual(len(grace_timeouts), 1)
            self.assertGreaterEqual(grace_timeouts[0], 1.5)
            self.assertLessEqual(grace_timeouts[0], 2.1)
            self.assertLess(result["elapsed_seconds"], 1.0)

    def test_wait_for_bridge_checks_exit_signal_and_timeout(self):
        with tempfile.TemporaryDirectory() as raw:
            session = Path(raw)
            log = session / "actions.jsonl"
            log.write_text("", encoding="utf-8")
            never = unittest.mock.Mock(side_effect=AssertionError("pad must not be created"))
            with patch.object(S, "_stdin_should_monitor", return_value=False):
                game = FakeGame(exit_immediately=True)
                supervisor = S.SessionSupervisor(
                    "early-exit", session, "normal", 30, game, None,
                    deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                    action_log=log)
                with patch.object(S, "create_pad", never):
                    result = supervisor.wait_for_bridge(session / "pad.sock", timeout=1.0)
                self.assertEqual(result["stop_reason"], "exited")
                self.assertEqual(result["exit_code"], 0)
                self.assertFalse(result["ok"])
                self.assertIn("exited before bridge", result["error"])
                never.assert_not_called()

                game = FakeGame()
                supervisor = S.SessionSupervisor(
                    "signal-ready", session, "normal", 30, game, None,
                    deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                    action_log=log)
                supervisor._signal_received = signal.SIGTERM
                with patch.object(S, "create_pad", never):
                    result = supervisor.wait_for_bridge(session / "pad.sock", timeout=1.0)
                self.assertEqual(result["stop_reason"], "signal")
                self.assertTrue(game.terminated)
                never.assert_not_called()

                game = FakeGame()
                supervisor = S.SessionSupervisor(
                    "never-ready", session, "normal", 30, game, None,
                    deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                    action_log=log)
                calls = []

                def fail(path):
                    calls.append(path)
                    raise OSError("no socket yet")

                with patch.object(S, "create_pad", side_effect=fail):
                    result = supervisor.wait_for_bridge(session / "pad.sock", timeout=0.05)
                self.assertGreaterEqual(len(calls), 1)
                self.assertFalse(result["ok"])
                self.assertEqual(result["stop_reason"], "bridge_unavailable")
                self.assertIn("no socket yet", result["error"])
                self.assertTrue(game.terminated)

    @patch.object(S, "STOP_GRACE_SECONDS", 0.0)
    def test_control_endpoint_dispatch_and_live_deadline(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            action_log = root / "actions.jsonl"
            action_log.write_text("", encoding="utf-8")
            game = FakeGame()
            pad = FakePad("pad")
            supervisor = S.SessionSupervisor(
                "live-id", root, "normal", 30, game, pad,
                deadline_mono=S.monotonic() + 0.4, deadline_unix=S.wall_time() + 0.4,
                action_log=action_log)
            endpoint = S.ControlEndpoint(root / "ctl.sock", supervisor.handle_control)
            endpoint.start()
            try:
                status = S.send_control_request(endpoint.path, {"cmd": "status"})
                self.assertTrue(status["ok"])
                self.assertTrue(status["running"])
                action = S.send_control_request(endpoint.path, {
                    "cmd": "act", "buttons": "Start", "hold_ms": 40, "lx": 0.5})
                self.assertEqual(action, {"ok": True, "packet": 7})
                self.assertEqual(len(pad.actions), 1)
                self.assertEqual(pad.actions[0]["buttons"], "Start")
                self.assertEqual(pad.actions[0]["lx"], 0.5)
                self.assertEqual(pad.actions[0]["rt"], 0.0)

                axis_only = S.send_control_request(endpoint.path, {
                    "cmd": "act", "buttons": "", "hold_ms": 40, "ly": -0.75})
                self.assertTrue(axis_only["ok"])
                self.assertEqual(pad.actions[1]["buttons"], "")
                self.assertEqual(pad.actions[1]["ly"], -0.75)

                rejected = S.send_control_request(endpoint.path, {
                    "cmd": "act", "buttons": "Start", "hold_ms": 1000})
                self.assertFalse(rejected["ok"])
                self.assertIn("exceed", rejected["error"])
                self.assertEqual(len(pad.actions), 2)

                unsupported = S.send_control_request(endpoint.path, {"cmd": "exec"})
                self.assertFalse(unsupported["ok"])
                extra = S.send_control_request(endpoint.path, {"cmd": "status", "x": 1})
                self.assertFalse(extra["ok"])

                connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    connection.settimeout(2.0)
                    connection.connect(str(endpoint.path))
                    connection.sendall(b"{not-json\n")
                    malformed = json.loads(connection.recv(4096).decode("utf-8").split("\n")[0])
                finally:
                    connection.close()
                self.assertFalse(malformed["ok"])

                time.sleep(0.45)
                expired = S.send_control_request(endpoint.path, {
                    "cmd": "act", "buttons": "Start", "hold_ms": 40})
                self.assertFalse(expired["ok"])
                self.assertIn("deadline", expired["error"])
                self.assertEqual(len(pad.actions), 2)
                lines = [json.loads(line) for line in action_log.read_text().splitlines()]
                self.assertEqual(len(lines), 4)
                self.assertTrue(lines[0]["ok"])
                self.assertEqual(lines[0]["buttons"], "Start")
                self.assertTrue(lines[1]["ok"])
                self.assertEqual(lines[1]["buttons"], "")
                self.assertFalse(lines[2]["ok"])
                self.assertFalse(lines[3]["ok"])
            finally:
                endpoint.close()
            self.assertFalse(Path(endpoint.path).exists())


    def test_supervisor_dual_act_pair_logs_and_shared_deadline(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            action_log = root / "actions.jsonl"
            action_log.write_text("", encoding="utf-8")
            game = FakeGame()
            pad = FakePad("pad", dual=True)
            supervisor = S.SessionSupervisor(
                "dual-id", root, "normal", 30, game, pad,
                deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                action_log=action_log, dual=True)
            self.assertTrue(supervisor.status()["dual"])

            action = S.normalize_action_fields({"buttons": "Start", "hold_ms": 40})
            pad.response = {
                "ok": True, "press_packet": 7, "release_packet": 8,
                "driver_read": {"press": True, "release": True},
                "hold_elapsed_ms": 41.0, "packet": 99,
            }
            self.assertTrue(supervisor.act(action, 1)["ok"])
            self.assertEqual(pad.actions[-1]["player"], 1)
            self.assertEqual(pad.actions[-1]["buttons"], "Start")

            first, second = S.normalize_pair_fields(
                {"buttons": "A", "hold_ms": 180}, {"lx": 0.9, "hold_ms": 180})
            pad.pair_response = {
                "ok": True, "hold_elapsed_ms": 181.5, "packet": 123,
                "slot_1_rejected": True,
                "first": {
                    "ok": True, "press_packet": 10, "release_packet": 11,
                    "driver_read": {"press": True, "release": True},
                    "hold_elapsed_ms": 181.0, "packet": 124,
                    "request": {"buttons": ["a"]}, "press": {"packet": 10},
                    "stage": None,
                },
                "second": {
                    "ok": False, "error": "driver read evidence missing",
                    "press_packet": None, "release_packet": None,
                    "driver_read": {"press": False, "release": False},
                    "hold_elapsed_ms": None, "packet": 125, "stage": "release",
                },
            }
            pair_result = supervisor.act_pair(first, second)
            self.assertTrue(pair_result["ok"])
            self.assertEqual(pad.pair_actions, [(first, second)])
            self.assertEqual(supervisor.status()["actions"], 2)

            lines = [json.loads(line) for line in action_log.read_text().splitlines()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0]["player"], 1)
            self.assertEqual(lines[0]["buttons"], "Start")
            self.assertEqual(lines[0]["press_packet"], 7)
            self.assertNotIn("packet", lines[0])
            self.assertTrue(lines[1]["ok"])
            self.assertEqual(lines[1]["hold_elapsed_ms"], 181.5)
            for key in ("packet", "slot_1_rejected"):
                self.assertNotIn(key, lines[1])
            self.assertEqual(lines[1]["first"]["player"], 0)
            self.assertEqual(lines[1]["first"]["buttons"], "A")
            self.assertEqual(lines[1]["first"]["hold_ms"], 180)
            self.assertEqual(lines[1]["first"]["press_packet"], 10)
            self.assertEqual(lines[1]["first"]["release_packet"], 11)
            self.assertEqual(lines[1]["first"]["driver_read"],
                             {"press": True, "release": True})
            for key in ("packet", "request", "press", "stage"):
                self.assertNotIn(key, lines[1]["first"])
            self.assertEqual(lines[1]["second"]["player"], 1)
            self.assertEqual(lines[1]["second"]["buttons"], "")
            self.assertEqual(lines[1]["second"]["lx"], 0.9)
            self.assertFalse(lines[1]["second"]["ok"])
            self.assertIsNone(lines[1]["second"]["press_packet"])
            self.assertEqual(lines[1]["second"]["error"],
                             "driver read evidence missing")
            for key in ("packet", "stage"):
                self.assertNotIn(key, lines[1]["second"])

            shared_log = root / "shared.jsonl"
            shared_log.write_text("", encoding="utf-8")
            shared_pad = FakePad("pad", dual=True)
            shared_game = FakeGame()
            with patch.object(S, "STOP_GRACE_SECONDS", 0.0):
                shared = S.SessionSupervisor(
                    "shared-id", root, "normal", 30, shared_game, shared_pad,
                    deadline_mono=S.monotonic() + 0.5,
                    deadline_unix=S.wall_time() + 0.5,
                    action_log=shared_log, dual=True)
                pair = S.normalize_pair_fields(
                    {"buttons": "A", "hold_ms": 300},
                    {"buttons": "B", "hold_ms": 300})
                self.assertTrue(shared.act_pair(*pair)["ok"])
                self.assertEqual(len(shared_pad.pair_actions), 1)
                late = S.normalize_pair_fields(
                    {"buttons": "A", "hold_ms": 800},
                    {"buttons": "B", "hold_ms": 800})
                rejected = shared.act_pair(*late)
                self.assertFalse(rejected["ok"])
                self.assertIn("deadline", rejected["error"])
                self.assertEqual(len(shared_pad.pair_actions), 1)
            self.assertEqual(shared.status()["actions"], 2)
            shared_lines = [
                json.loads(line) for line in shared_log.read_text().splitlines()]
            self.assertEqual(len(shared_lines), 2)
            self.assertTrue(shared_lines[0]["ok"])
            self.assertFalse(shared_lines[1]["ok"])
            self.assertIn("deadline", shared_lines[1]["error"])

    def test_supervisor_refuses_pair_and_player1_on_single(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            action_log = root / "actions.jsonl"
            action_log.write_text("", encoding="utf-8")
            game = FakeGame()
            pad = FakePad("pad")
            supervisor = S.SessionSupervisor(
                "single-id", root, "normal", 30, game, pad,
                deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                action_log=action_log)
            self.assertFalse(supervisor.status()["dual"])
            action = S.normalize_action_fields({"buttons": "A", "hold_ms": 40})
            refused = supervisor.act(action, 1)
            self.assertFalse(refused["ok"])
            self.assertIn("dual", refused["error"])
            self.assertEqual(pad.actions, [])
            first, second = S.normalize_pair_fields(
                {"buttons": "A", "hold_ms": 40}, {"buttons": "B", "hold_ms": 40})
            refused_pair = supervisor.act_pair(first, second)
            self.assertFalse(refused_pair["ok"])
            self.assertIn("dual", refused_pair["error"])
            self.assertEqual(pad.pair_actions, [])
            invalid = supervisor.act(action, 2)
            self.assertFalse(invalid["ok"])
            self.assertIn("player", invalid["error"])
            self.assertEqual(pad.actions, [])
            self.assertTrue(supervisor.act(action)["ok"])
            self.assertEqual(len(pad.actions), 1)
            self.assertEqual(pad.actions[0]["player"], 0)
            self.assertEqual(supervisor.status()["actions"], 4)
            lines = [json.loads(line) for line in action_log.read_text().splitlines()]
            self.assertEqual(len(lines), 4)
            self.assertFalse(lines[0]["ok"])
            self.assertEqual(lines[0]["player"], 1)
            self.assertFalse(lines[1]["ok"])
            self.assertEqual(lines[1]["first"]["player"], 0)
            self.assertEqual(lines[1]["second"]["player"], 1)
            self.assertFalse(lines[2]["ok"])
            self.assertTrue(lines[3]["ok"])

    def test_supervisor_serializes_pair_and_act_on_one_lock(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            action_log = root / "actions.jsonl"
            action_log.write_text("", encoding="utf-8")
            game = FakeGame()
            started = threading.Event()
            release = threading.Event()
            order = []

            class BlockingPad(FakePad):
                def act_pair(self, first, second):
                    order.append("pair-start")
                    started.set()
                    release.wait(2.0)
                    order.append("pair-end")
                    return super().act_pair(first, second)

                def act(self, player=0, **kwargs):
                    order.append(f"act-{player}")
                    return super().act(player=player, **kwargs)

            pad = BlockingPad("pad", dual=True)
            supervisor = S.SessionSupervisor(
                "lock-id", root, "normal", 30, game, pad,
                deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                action_log=action_log, dual=True)
            action = S.normalize_action_fields({"buttons": "A", "hold_ms": 40})
            first, second = S.normalize_pair_fields(
                {"buttons": "A", "hold_ms": 40}, {"buttons": "B", "hold_ms": 40})
            results = {}
            pair_thread = threading.Thread(
                target=lambda: results.setdefault(
                    "pair", supervisor.act_pair(first, second)), daemon=True)
            pair_thread.start()
            self.assertTrue(started.wait(1.0))
            act_thread = threading.Thread(
                target=lambda: results.setdefault(
                    "act", supervisor.act(action, 0)), daemon=True)
            act_thread.start()
            time.sleep(0.05)
            self.assertEqual(order, ["pair-start"])
            release.set()
            pair_thread.join(timeout=2.0)
            act_thread.join(timeout=2.0)
            self.assertFalse(pair_thread.is_alive())
            self.assertFalse(act_thread.is_alive())
            self.assertEqual(order, ["pair-start", "pair-end", "act-0"])
            self.assertTrue(results["pair"]["ok"])
            self.assertTrue(results["act"]["ok"])
            self.assertEqual(supervisor.status()["actions"], 2)

    @patch.object(S, "STOP_GRACE_SECONDS", 0.0)
    def test_control_endpoint_dual_player_pair_and_strict_validation(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            action_log = root / "actions.jsonl"
            action_log.write_text("", encoding="utf-8")
            game = FakeGame()
            pad = FakePad("pad", dual=True)
            supervisor = S.SessionSupervisor(
                "dual-endpoint", root, "normal", 30, game, pad,
                deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                action_log=action_log, dual=True)
            endpoint = S.ControlEndpoint(root / "ctl.sock", supervisor.handle_control)
            endpoint.start()
            try:
                status = S.send_control_request(endpoint.path, {"cmd": "status"})
                self.assertTrue(status["ok"])
                self.assertTrue(status["dual"])
                acted = S.send_control_request(endpoint.path, {
                    "cmd": "act", "player": 1, "buttons": "A", "hold_ms": 40})
                self.assertTrue(acted["ok"])
                self.assertEqual(pad.actions[0]["player"], 1)
                paired = S.send_control_request(endpoint.path, {
                    "cmd": "pair",
                    "first": {"buttons": "A", "hold_ms": 40},
                    "second": {"lx": 0.9, "hold_ms": 40},
                })
                self.assertTrue(paired["ok"])
                self.assertEqual(len(pad.pair_actions), 1)
                self.assertEqual(pad.pair_actions[0][0]["buttons"], "A")
                self.assertEqual(pad.pair_actions[0][1]["lx"], 0.9)

                for bad_request in (
                    {"cmd": "pair", "first": {"buttons": "A"}},
                    {"cmd": "pair", "first": {}, "second": {}, "x": 1},
                    {"cmd": "pair", "first": {"buttons": "A", "hold_ms": 40},
                     "second": {"lx": 0.9, "hold_ms": 41}},
                    {"cmd": "pair", "first": {"buttons": "A", "player": 0},
                     "second": {"lx": 0.9, "hold_ms": 40}},
                    {"cmd": "pair", "first": [], "second": {}},
                    {"cmd": "act", "player": True, "buttons": "A", "hold_ms": 40},
                    {"cmd": "act", "player": 2, "buttons": "A", "hold_ms": 40},
                ):
                    response = S.send_control_request(endpoint.path, bad_request)
                    self.assertFalse(response["ok"])
                self.assertEqual(len(pad.actions), 1)
                self.assertEqual(len(pad.pair_actions), 1)
            finally:
                endpoint.close()
            log_lines = [
                json.loads(line) for line in action_log.read_text().splitlines()]
            self.assertEqual(log_lines[0]["player"], 1)
            self.assertEqual(log_lines[1]["first"]["player"], 0)
            self.assertTrue(log_lines[1]["ok"])

    @patch.object(S, "STOP_GRACE_SECONDS", 0.0)
    def test_control_endpoint_single_refuses_pair_and_player1(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            action_log = root / "actions.jsonl"
            action_log.write_text("", encoding="utf-8")
            game = FakeGame()
            pad = FakePad("pad")
            supervisor = S.SessionSupervisor(
                "single-endpoint", root, "normal", 30, game, pad,
                deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                action_log=action_log)
            endpoint = S.ControlEndpoint(root / "ctl.sock", supervisor.handle_control)
            endpoint.start()
            try:
                status = S.send_control_request(endpoint.path, {"cmd": "status"})
                self.assertFalse(status["dual"])
                for request in (
                    {"cmd": "act", "player": 1, "buttons": "A", "hold_ms": 40},
                    {"cmd": "pair",
                     "first": {"buttons": "A", "hold_ms": 40},
                     "second": {"buttons": "B", "hold_ms": 40}},
                ):
                    response = S.send_control_request(endpoint.path, request)
                    self.assertFalse(response["ok"])
                    self.assertIn("dual", response["error"])
                self.assertEqual(pad.actions, [])
                self.assertEqual(pad.pair_actions, [])
                self.assertTrue(S.send_control_request(endpoint.path, {
                    "cmd": "act", "buttons": "A", "hold_ms": 40})["ok"])
                self.assertEqual(pad.actions[0]["player"], 0)
            finally:
                endpoint.close()

    @patch.object(S, "STOP_GRACE_SECONDS", 0.0)
    def test_control_pair_payload_sizes_fit_limits(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            action_log = root / "actions.jsonl"
            action_log.write_text("", encoding="utf-8")
            game = FakeGame()
            pad = FakePad("pad", dual=True)
            buttons = ",".join(["A"] * 100)
            first, second = S.normalize_pair_fields(
                {"buttons": buttons, "hold_ms": 3000, "lx": -0.1234567,
                 "ly": 0.1234567, "rx": -1.0, "ry": 1.0, "lt": 0.0, "rt": 1.0},
                {"buttons": buttons, "hold_ms": 3000, "lx": 1.0,
                 "ly": -1.0, "rx": 0.0, "ry": 0.0, "lt": 1.0, "rt": 0.0})
            request = {"cmd": "pair", "first": first, "second": second}
            raw_request = json.dumps(
                request, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
            self.assertLessEqual(len(raw_request), S.MAX_CONTROL_REQUEST_BYTES)
            detailed_pad_result = {
                "ok": True, "slot_1_rejected": True, "packet": 123456,
                "before_packet": 123455, "press_packet": 123456,
                "release_packet": 123457,
                "driver_read": {"press": True, "release": True},
                "press": {"packet": 123456, "ack_packet": 123456,
                          "driver_read": True, "changed": True,
                          "elapsed_ms": 220.123, "error": None,
                          "timed_out": False, "disconnected": False},
                "release": {"packet": 123457, "ack_packet": 123457,
                            "driver_read": True, "changed": True,
                            "elapsed_ms": 221.456, "error": None,
                            "timed_out": False, "disconnected": False},
                "request": {"buttons": ["a"], "button_mask": 1,
                            "hold_ms": 3000, "lx": 0.0, "ly": 0.0,
                            "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0,
                            "raw": {"lt": 0, "rt": 0, "lx": 0, "ly": 0,
                                    "rx": 0, "ry": 0}},
                "hold_elapsed_ms": 3000.5, "error": None, "stage": None,
                "timed_out": False, "disconnected": False,
            }
            pad.pair_response = {
                "ok": True, "first": detailed_pad_result,
                "second": dict(detailed_pad_result), "hold_elapsed_ms": 3000.5,
            }
            raw_response = json.dumps(
                pad.pair_response, sort_keys=True, allow_nan=False).encode("utf-8") + b"\n"
            self.assertLessEqual(len(raw_response), S.MAX_CONTROL_RESPONSE_BYTES)
            supervisor = S.SessionSupervisor(
                "payload-id", root, "normal", 30, game, pad,
                deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                action_log=action_log, dual=True)
            endpoint = S.ControlEndpoint(root / "ctl.sock", supervisor.handle_control)
            endpoint.start()
            try:
                response = S.send_control_request(endpoint.path, request)
                self.assertTrue(response["ok"])
                self.assertEqual(len(pad.pair_actions), 1)
            finally:
                endpoint.close()


class SessionCLITests(unittest.TestCase):
    def test_start_act_observe_status_stop_flow(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            app = make_app(root / "out")
            output = io.StringIO()
            fake_game = FakeGame()
            fake_pad = FakePad("unused")
            spawned = {"order": []}
            pad_attempts = []

            def fake_popen(arguments, **kwargs):
                spawned["order"].append("spawn")
                spawned["arguments"] = arguments
                spawned["kwargs"] = kwargs
                return fake_game

            def fake_create_pad(path):
                if "spawn" not in spawned["order"]:
                    raise AssertionError("Pad created before game spawn")
                spawned["order"].append("pad")
                pad_attempts.append(path)
                if len(pad_attempts) < 3:
                    raise ConnectionRefusedError("bridge not ready")
                return fake_pad

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S, "create_pad", side_effect=fake_create_pad), \
                 patch.object(S.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(S, "_stdin_should_monitor", return_value=False), \
                 patch.dict(os.environ, {
                     "RESTREET_PERSONAL": "leak",
                     "REX_NATIVE_LIBC_HOOKS": "1",
                 }):
                thread_result = {}

                def run_start():
                    thread_result["code"] = S.start_session(
                        30, app=app, preset="normal", output=output)

                thread = threading.Thread(target=run_start, daemon=True)
                thread.start()
                deadline = time.monotonic() + 5.0
                session_id = None
                while time.monotonic() < deadline:
                    if logs.exists():
                        for entry in logs.iterdir():
                            if (entry / "session.json").exists() and output.getvalue().strip():
                                session_id = entry.name
                                break
                    if session_id is not None:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(session_id)
                started = json.loads(output.getvalue().strip().splitlines()[0])
                self.assertEqual(started["session_id"], session_id)
                self.assertTrue(started["ok"])
                self.assertEqual(spawned["order"][:4], ["spawn", "pad", "pad", "pad"])
                self.assertEqual(len(pad_attempts), 3)
                session_path = logs / session_id
                self.assertTrue((session_path / "frames").is_dir())
                self.assertTrue((session_path / "user").is_dir())
                self.assertTrue((session_path / "cache").is_dir())
                self.assertTrue((session_path / "xdg").is_dir())
                self.assertNotIn("RESTREET_PERSONAL", spawned["kwargs"]["env"])
                self.assertNotIn("REX_NATIVE_LIBC_HOOKS", spawned["kwargs"]["env"])
                self.assertEqual(
                    spawned["kwargs"]["env"]["RESTREET_CAPTURE_INTERVAL_MS"], "500")
                self.assertEqual(
                    spawned["kwargs"]["env"]["RESTREET_CAPTURE_DIR"],
                    str(session_path / "frames"))
                self.assertEqual(
                    spawned["kwargs"]["env"]["RESTREET_CONTROL_MODE"], "agent-cpu")
                self.assertIn("--game_data_root=", spawned["arguments"][1])
                self.assertTrue(spawned["kwargs"]["start_new_session"])

                status_code, status, _ = run_cli(["status", "--session", session_id])
                self.assertEqual(status_code, 0)
                self.assertTrue(status["running"])
                self.assertEqual(status["state"], "running")
                self.assertTrue(status["pad_ready"])
                self.assertLessEqual(status["action_remaining_seconds"], 30)

                act_code, acted, _ = run_cli([
                    "act", "--session", session_id, "--buttons", "Start",
                    "--hold-ms", "40", "--lx", "0.5", "--rt", "1.0"])
                self.assertEqual(act_code, 0)
                self.assertEqual(acted, {"ok": True, "packet": 7})
                self.assertEqual(len(fake_pad.actions), 1)
                self.assertEqual(fake_pad.actions[0], {
                    "player": 0,
                    "buttons": "Start", "hold_ms": 40,
                    "lx": 0.5, "ly": 0.0, "rx": 0.0, "ry": 0.0,
                    "lt": 0.0, "rt": 1.0,
                })
                axis_code, axis_result, _ = run_cli([
                    "act", "--session", session_id, "--hold-ms", "40", "--lx", "0.75"])
                self.assertEqual(axis_code, 0)
                self.assertTrue(axis_result["ok"])
                self.assertEqual(fake_pad.actions[1]["buttons"], "")
                self.assertEqual(fake_pad.actions[1]["lx"], 0.75)
                log_lines = [
                    json.loads(line)
                    for line in (session_path / "actions.jsonl").read_text().splitlines()
                ]
                self.assertEqual(len(log_lines), 2)
                self.assertEqual(log_lines[0]["buttons"], "Start")
                self.assertTrue(log_lines[0]["ok"])
                self.assertEqual(log_lines[1]["buttons"], "")

                observed = {"ok": True, "frame": 5, "image_path": "/local/frame.ppm"}
                with patch.object(restreet, "call_observe", return_value=observed) as observe:
                    obs_code, obs, _ = run_cli([
                        "observe", "--session", session_id, "--after", "2"])
                self.assertEqual(obs_code, 0)
                self.assertEqual(obs, observed)
                observe.assert_called_once_with(
                    session_path / "frames", after=2, timeout=3.0)

                bad_after_code, bad_after, _ = run_cli([
                    "observe", "--session", session_id, "--after", "-2"])
                self.assertEqual(bad_after_code, 1)
                self.assertFalse(bad_after["ok"])

                stop_code, stopped, _ = run_cli(["stop", "--session", session_id])
                self.assertEqual(stop_code, 0)
                self.assertTrue(stopped["stopping"])
                thread.join(timeout=5.0)
                self.assertFalse(thread.is_alive())
                self.assertEqual(thread_result["code"], 0)
                self.assertTrue(fake_game.terminated)
                self.assertFalse(fake_game.killed)
                self.assertTrue(fake_pad.closed)
                result = json.loads((session_path / "result.json").read_text())
                self.assertTrue(result["ok"])
                self.assertEqual(result["exit_code"], 0)
                self.assertEqual(result["stop_reason"], "stop")
                self.assertFalse(result["forced_stop"])
                ended_meta = json.loads((session_path / "session.json").read_text())
                self.assertEqual(ended_meta["state"], "exited")
                self.assertNotIn("control_socket", ended_meta)

                ended_code, ended, _ = run_cli(["status", "--session", session_id])
                self.assertEqual(ended_code, 0)
                self.assertFalse(ended["running"])
                self.assertEqual(ended["state"], "exited")
                self.assertEqual(ended["exit_code"], 0)

                dead_act_code, dead_act, _ = run_cli([
                    "act", "--session", session_id, "--buttons", "Start"])
                self.assertEqual(dead_act_code, 1)
                self.assertFalse(dead_act["ok"])
                dead_obs_code, dead_obs, _ = run_cli(["observe", "--session", session_id])
                self.assertEqual(dead_obs_code, 1)
                self.assertFalse(dead_obs["ok"])

    def test_start_dual_status_act_player_pair_and_shutdown(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            app = make_app(root / "out")
            output = io.StringIO()
            fake_game = FakeGame()
            fake_pad = FakePad("unused", dual=True)
            fake_pad.pair_response = {
                "ok": True, "hold_elapsed_ms": 181.5,
                "first": {"ok": True, "press_packet": 10, "release_packet": 11,
                          "driver_read": {"press": True, "release": True},
                          "hold_elapsed_ms": 181.0, "packet": 55},
                "second": {"ok": True, "press_packet": 12, "release_packet": 13,
                           "driver_read": {"press": True, "release": True},
                           "hold_elapsed_ms": 181.2, "packet": 56},
            }
            pad_calls = []

            def fake_create_pad(path, dual=False):
                pad_calls.append((path, dual))
                return fake_pad

            spawned = {}

            def fake_popen(arguments, **kwargs):
                spawned["arguments"] = arguments
                spawned["kwargs"] = kwargs
                return fake_game

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S, "create_pad", side_effect=fake_create_pad), \
                 patch.object(S.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(S, "_stdin_should_monitor", return_value=False):
                result = {}
                thread = threading.Thread(
                    target=lambda: result.setdefault(
                        "code", S.start_session(
                            30, app=app, preset="normal", output=output, dual=True)),
                    daemon=True)
                thread.start()
                deadline = time.monotonic() + 5.0
                session_id = None
                while time.monotonic() < deadline:
                    if logs.exists():
                        for entry in logs.iterdir():
                            if ((entry / "session.json").exists()
                                    and output.getvalue().strip()):
                                session_id = entry.name
                                break
                    if session_id is not None:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(session_id)
                session_path = logs / session_id
                started = json.loads(output.getvalue().strip().splitlines()[0])
                self.assertTrue(started["ok"])
                self.assertTrue(started["dual"])
                self.assertEqual(
                    spawned["kwargs"]["env"]["RESTREET_CONTROL_MODE"], "ai-ai")
                meta = json.loads((session_path / "session.json").read_text())
                self.assertIs(meta["dual"], True)
                self.assertEqual(pad_calls[-1][1], True)

                status_code, status, _ = run_cli(["status", "--session", session_id])
                self.assertEqual(status_code, 0)
                self.assertTrue(status["dual"])

                act_code, acted, _ = run_cli([
                    "act", "--session", session_id, "--player", "1",
                    "--buttons", "A", "--hold-ms", "40"])
                self.assertEqual(act_code, 0)
                self.assertTrue(acted["ok"])
                self.assertEqual(fake_pad.actions[0]["player"], 1)

                pair_code, paired, _ = run_cli([
                    "pair", "--session", session_id,
                    "--first", '{"buttons":"A","hold_ms":180}',
                    "--second", '{"lx":0.9,"hold_ms":180}'])
                self.assertEqual(pair_code, 0)
                self.assertEqual(paired, fake_pad.pair_response)
                self.assertEqual(len(fake_pad.pair_actions), 1)
                first, second = fake_pad.pair_actions[0]
                self.assertEqual(first, {
                    "buttons": "A", "hold_ms": 180, "lx": 0.0, "ly": 0.0,
                    "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0})
                self.assertEqual(second, {
                    "buttons": "", "hold_ms": 180, "lx": 0.9, "ly": 0.0,
                    "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0})

                status_code, status, _ = run_cli(["status", "--session", session_id])
                self.assertEqual(status_code, 0)
                self.assertEqual(status["actions"], 2)
                log_lines = [
                    json.loads(line)
                    for line in (session_path / "actions.jsonl").read_text().splitlines()
                ]
                self.assertEqual(len(log_lines), 2)
                self.assertEqual(log_lines[0]["player"], 1)
                self.assertEqual(log_lines[0]["buttons"], "A")
                self.assertTrue(log_lines[1]["ok"])
                self.assertEqual(log_lines[1]["first"]["player"], 0)
                self.assertEqual(log_lines[1]["second"]["player"], 1)
                self.assertEqual(log_lines[1]["first"]["press_packet"], 10)
                self.assertEqual(log_lines[1]["second"]["release_packet"], 13)

                stop_code, stopped, _ = run_cli(["stop", "--session", session_id])
                self.assertEqual(stop_code, 0)
                self.assertTrue(stopped["stopping"])
                thread.join(timeout=5.0)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result["code"], 0)
                self.assertTrue(fake_pad.closed)
                ended_meta = json.loads((session_path / "session.json").read_text())
                self.assertIs(ended_meta["dual"], True)
                ended_code, ended, _ = run_cli(["status", "--session", session_id])
                self.assertEqual(ended_code, 0)
                self.assertFalse(ended["running"])
                self.assertTrue(ended["dual"])

    def test_start_human_ai_session_metadata_status_and_stream_one(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            app = make_app(root / "out")
            output = io.StringIO()
            fake_game = FakeGame()
            fake_pad = FakePad("unused", human_ai=True)
            pad_calls = []
            spawned = {}

            def fake_create_pad(path, dual=False, human_ai=False):
                pad_calls.append(
                    {"path": path, "dual": dual, "human_ai": human_ai})
                return fake_pad

            def fake_popen(arguments, **kwargs):
                spawned["arguments"] = arguments
                spawned["kwargs"] = kwargs
                return fake_game

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S, "create_pad", side_effect=fake_create_pad), \
                 patch.object(S.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(S, "_stdin_should_monitor", return_value=False):
                result = {}
                thread = threading.Thread(
                    target=lambda: result.setdefault(
                        "code", S.start_session(
                            30, app=app, preset="normal", output=output,
                            human_ai=True)),
                    daemon=True)
                thread.start()
                deadline = time.monotonic() + 5.0
                session_id = None
                while time.monotonic() < deadline:
                    if logs.exists():
                        for entry in logs.iterdir():
                            if ((entry / "session.json").exists()
                                    and output.getvalue().strip()):
                                session_id = entry.name
                                break
                    if session_id is not None:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(session_id)
                session_path = logs / session_id
                started = json.loads(output.getvalue().strip().splitlines()[0])
                self.assertTrue(started["ok"])
                self.assertTrue(started["human_ai"])
                self.assertFalse(started["dual"])
                self.assertEqual(
                    spawned["kwargs"]["env"]["RESTREET_CONTROL_MODE"],
                    "human-ai")
                meta = json.loads((session_path / "session.json").read_text())
                self.assertIs(meta["human_ai"], True)
                self.assertIs(meta["dual"], False)
                self.assertTrue(pad_calls[-1]["human_ai"])
                self.assertFalse(pad_calls[-1]["dual"])

                status_code, status, _ = run_cli(
                    ["status", "--session", session_id])
                self.assertEqual(status_code, 0)
                self.assertTrue(status["human_ai"])
                self.assertFalse(status["dual"])

                act_code, acted, _ = run_cli([
                    "act", "--session", session_id, "--player", "1",
                    "--buttons", "A", "--hold-ms", "40"])
                self.assertEqual(act_code, 0)
                self.assertTrue(acted["ok"])
                self.assertEqual(fake_pad.actions[0]["player"], 1)

                refused_code, refused, _ = run_cli([
                    "act", "--session", session_id, "--player", "0",
                    "--buttons", "A", "--hold-ms", "40"])
                self.assertEqual(refused_code, 1)
                self.assertFalse(refused["ok"])
                self.assertIn("human-ai", refused["error"])
                self.assertEqual(len(fake_pad.actions), 1)

                stream_code, streamed, _ = run_cli([
                    "stream-one", "--session", session_id, "--player", "1",
                    "--buttons", "B", "--ttl-ms", "400"])
                self.assertEqual(stream_code, 0)
                self.assertTrue(streamed["ok"])
                self.assertEqual(streamed["player"], 1)
                self.assertEqual(streamed["ttl_ms"], 400)
                self.assertEqual(len(fake_pad.stream_actions), 1)
                self.assertEqual(fake_pad.stream_actions[0]["player"], 1)
                self.assertEqual(fake_pad.stream_actions[0]["ttl_ms"], 400)
                self.assertEqual(fake_pad.stream_actions[0]["buttons"], "B")

                stop_code, stopped, _ = run_cli(
                    ["stop", "--session", session_id])
                self.assertEqual(stop_code, 0)
                self.assertTrue(stopped["stopping"])
                thread.join(timeout=5.0)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result["code"], 0)
                self.assertTrue(fake_pad.closed)
                ended_code, ended, _ = run_cli(
                    ["status", "--session", session_id])
                self.assertEqual(ended_code, 0)
                self.assertFalse(ended["running"])
                self.assertTrue(ended["human_ai"])
                self.assertFalse(ended["dual"])

    def test_start_perf_diag_defaults_and_optin_fixture(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            app = make_app(root / "out")
            spawned = []

            def fake_popen(arguments, **kwargs):
                spawned.append((arguments, kwargs))
                return FakeGame(exit_immediately=True, exit_code=0)

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S, "create_pad",
                              side_effect=AssertionError("not ready")), \
                 patch.object(S.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(S, "_stdin_should_monitor", return_value=False), \
                 patch.dict(os.environ, {
                     "RESTREET_PERF_DIAG": "/inherited/runtime.jsonl"}):
                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(app)])
                self.assertEqual(code, 1)
                self.assertEqual(len(spawned), 1)
                default_path = logs / payload["session_id"]
                default_args, default_kwargs = spawned[0]
                self.assertNotIn("RESTREET_PERF_DIAG", default_kwargs["env"])
                self.assertFalse(
                    any("--vulkan_log_present_timing" in str(arg)
                        for arg in default_args))
                self.assertFalse(
                    any(str(arg).startswith("--perf_log_csv=")
                        for arg in default_args))
                default_meta = json.loads(
                    (default_path / "session.json").read_text())
                self.assertIs(default_meta["perf_diag"], False)
                self.assertIs(default_meta["dual"], False)

                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(app), "--perf-diag"])
                self.assertEqual(code, 1)
                self.assertEqual(len(spawned), 2)
                optin_path = logs / payload["session_id"]
                optin_args, optin_kwargs = spawned[1]
                self.assertEqual(
                    optin_kwargs["env"]["RESTREET_PERF_DIAG"],
                    str(optin_path / "runtime.jsonl"))
                self.assertIn(
                    "--vulkan_log_present_timing=true", optin_args)
                self.assertIn(
                    f"--perf_log_csv={optin_path / 'guest-perf.csv'}", optin_args)
                optin_meta = json.loads((optin_path / "session.json").read_text())
                self.assertIs(optin_meta["perf_diag"], True)

    def test_start_sync_timing_opt_in_requires_perf_diag(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            app = make_app(root / "out")
            spawned = []

            def fake_popen(arguments, **kwargs):
                spawned.append((arguments, kwargs))
                return FakeGame(exit_immediately=True, exit_code=0)

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S, "create_pad",
                              side_effect=AssertionError("not ready")), \
                 patch.object(S.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(S, "_stdin_should_monitor", return_value=False):
                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(app)])
                self.assertEqual(code, 1)
                self.assertEqual(len(spawned), 1)
                default_path = logs / payload["session_id"]
                self.assertNotIn(
                    "--vulkan_log_sync_timing=true", spawned[0][0])
                default_meta = json.loads(
                    (default_path / "session.json").read_text())
                self.assertIs(default_meta["sync_timing"], False)

                before = set(logs.iterdir())
                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(app),
                    "--sync-timing"])
                self.assertEqual(code, 1)
                self.assertFalse(payload["ok"])
                self.assertEqual(
                    payload["error"], "sync_timing requires perf_diag")
                self.assertEqual(len(spawned), 1)
                self.assertEqual(set(logs.iterdir()), before)

                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(app),
                    "--perf-diag", "--sync-timing"])
                self.assertEqual(code, 1)
                self.assertEqual(len(spawned), 2)
                optin_path = logs / payload["session_id"]
                optin_args = spawned[1][0]
                self.assertIn("--vulkan_log_present_timing=true", optin_args)
                self.assertIn(
                    f"--perf_log_csv={optin_path / 'guest-perf.csv'}", optin_args)
                self.assertIn("--vulkan_log_sync_timing=true", optin_args)
                optin_meta = json.loads(
                    (optin_path / "session.json").read_text())
                self.assertIs(optin_meta["perf_diag"], True)
                self.assertIs(optin_meta["sync_timing"], True)

                with patch.object(S, "preflight_app",
                                  side_effect=AssertionError("preflight reached")):
                    with self.assertRaisesRegex(
                            S.SessionError, "sync_timing requires perf_diag"):
                        S.start_session(30, app=app, sync_timing=True)

    def test_start_spin_sleep_and_readback_resolve_opt_in(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            app = make_app(root / "out", spin_capable=True)
            plain = make_app(root / "plain")
            spawned = []
            preflights = []

            def fake_popen(arguments, **kwargs):
                spawned.append((arguments, kwargs))
                return FakeGame(exit_immediately=True, exit_code=0)

            def fake_preflight(path):
                preflights.append(path)

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", side_effect=fake_preflight), \
                 patch.object(S, "create_pad",
                              side_effect=AssertionError("not ready")), \
                 patch.object(S.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(S, "_stdin_should_monitor", return_value=False):
                # Default: neither RESTREET_SPIN_SLEEP nor --readback_resolve passed
                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(app)])
                self.assertEqual(code, 1)
                self.assertEqual(len(spawned), 1)
                self.assertNotIn("RESTREET_SPIN_SLEEP", spawned[0][1]["env"])
                self.assertFalse(any(
                    str(a).startswith("--readback_resolve=") for a in spawned[0][0]))
                meta0 = json.loads(
                    (logs / payload["session_id"] / "session.json").read_text())
                self.assertIs(meta0["spin_sleep"], False)
                self.assertIsNone(meta0["readback_resolve"])

                # Opt-in --spin-sleep and --readback-resolve={full,some,fast}
                for mode in ("full", "some", "fast"):
                    code, payload, _ = run_cli([
                        "start", "--seconds", "30", "--app", str(app),
                        "--spin-sleep", "--readback-resolve", mode])
                    self.assertEqual(code, 1)
                    args, kwargs = spawned[-1]
                    self.assertEqual(kwargs["env"].get("RESTREET_SPIN_SLEEP"), "1")
                    self.assertIn(f"--readback_resolve={mode}", args)
                    meta = json.loads(
                        (logs / payload["session_id"] / "session.json").read_text())
                    self.assertIs(meta["spin_sleep"], True)
                    self.assertEqual(meta["readback_resolve"], mode)

                # Missing marker fails before preflight and launch.
                count = len(spawned)
                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(plain),
                    "--spin-sleep"])
                self.assertEqual(code, 1)
                self.assertFalse(payload["ok"])
                self.assertIn("spin_sleep", payload["error"])
                self.assertEqual(len(spawned), count)
                self.assertEqual(len(preflights), count)
                with self.assertRaisesRegex(S.SessionError, "spin_sleep"):
                    S.start_session(30, app=plain, spin_sleep=True)
                self.assertEqual(len(spawned), count)
                self.assertEqual(len(preflights), count)

                with patch.object(S, "preflight_app",
                                  side_effect=AssertionError("preflight reached")):
                    with self.assertRaisesRegex(
                            S.SessionError, "readback_resolve"):
                        S.start_session(30, app=app, readback_resolve="none")

    def test_single_session_cli_refuses_pair_and_player1_before_send(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            make_running_session(logs, session_id="single-cli", dual=False)
            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "send_control_request",
                              side_effect=AssertionError("must not send")) as send:
                code, payload, _ = run_cli([
                    "act", "--session", "single-cli", "--player", "1",
                    "--buttons", "A"])
                self.assertEqual(code, 1)
                self.assertFalse(payload["ok"])
                self.assertIn("dual", payload["error"])
                send.assert_not_called()
                code, payload, _ = run_cli([
                    "pair", "--session", "single-cli",
                    "--first", '{"buttons":"A","hold_ms":180}',
                    "--second", '{"lx":0.9,"hold_ms":180}'])
                self.assertEqual(code, 1)
                self.assertFalse(payload["ok"])
                self.assertIn("dual", payload["error"])
                send.assert_not_called()

    def test_dual_pair_cli_validates_and_sends_normalized_request(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            directory, frames = make_running_session(
                logs, session_id="dual-cli", dual=True)
            meta_path = directory / "session.json"
            response = {
                "ok": True, "hold_elapsed_ms": 180.0,
                "first": {"ok": True}, "second": {"ok": True},
            }
            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "send_control_request",
                              return_value=response) as send:
                for first, second in (
                    ("not-json", '{"buttons":"A","hold_ms":180}'),
                    ('[{"buttons":"A"}]', '{"buttons":"A","hold_ms":180}'),
                    ('{"buttons":"A","hold_ms":180}', '{"lx":0.9}'),
                    ('{"buttons":"A","hold_ms":180}',
                     '{"lx":0.9,"hold_ms":179}'),
                    ('{"buttons":"A","player":0,"hold_ms":180}',
                     '{"lx":0.9,"hold_ms":180}'),
                    ('{"buttons":"A","extra":1,"hold_ms":180}',
                     '{"lx":0.9,"hold_ms":180}'),
                    ('{"buttons":"A","hold_ms":39}',
                     '{"lx":0.9,"hold_ms":39}'),
                ):
                    code, payload, _ = run_cli([
                        "pair", "--session", "dual-cli",
                        "--first", first, "--second", second])
                    self.assertEqual(code, 1)
                    self.assertFalse(payload["ok"])
                send.assert_not_called()

                code, payload, _ = run_cli([
                    "pair", "--session", "dual-cli",
                    "--first", '{"buttons":"A","hold_ms":180}',
                    "--second", '{"lx":0.9,"hold_ms":180}'])
                self.assertEqual(code, 0)
                self.assertEqual(payload, response)
                send.assert_called_once()
                call = send.call_args
                self.assertEqual(call.args[0], "/tmp/restreet-test-ctl.sock")
                self.assertEqual(call.args[1], {
                    "cmd": "pair",
                    "first": {
                        "buttons": "A", "hold_ms": 180, "lx": 0.0, "ly": 0.0,
                        "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0},
                    "second": {
                        "buttons": "", "hold_ms": 180, "lx": 0.9, "ly": 0.0,
                        "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0},
                })
                self.assertAlmostEqual(call.kwargs["timeout"], 10.18)

                send.reset_mock()
                send.return_value = {"ok": True}
                code, payload, _ = run_cli([
                    "pair", "--session", "dual-cli",
                    "--first", '{"buttons":"A"}', "--second", '{"lx":0.9}'])
                self.assertEqual(code, 0)
                sent = send.call_args.args[1]
                self.assertEqual(sent["first"]["hold_ms"], 220)
                self.assertEqual(sent["second"]["hold_ms"], 220)

                send.reset_mock()
                code, payload, _ = run_cli([
                    "act", "--session", "dual-cli", "--player", "1",
                    "--buttons", "A", "--hold-ms", "40"])
                self.assertEqual(code, 0)
                self.assertEqual(send.call_args.args[1]["player"], 1)
                self.assertEqual(send.call_args.args[1]["buttons"], "A")

                send.reset_mock()
                meta = json.loads(meta_path.read_text())
                meta["action_deadline_unix"] = S.wall_time() + 0.05
                meta_path.write_text(json.dumps(meta))
                code, payload, _ = run_cli([
                    "pair", "--session", "dual-cli",
                    "--first", '{"buttons":"A","hold_ms":180}',
                    "--second", '{"lx":0.9,"hold_ms":180}'])
                self.assertEqual(code, 1)
                self.assertIn("exceed", payload["error"])
                send.assert_not_called()

    def test_start_preset_environment_and_immediate_exit(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            default_app = make_app(root / "out")
            candidate = make_app(root / "native", native_capable=True)
            spawned = []
            exit_codes = [0, 3]

            def fake_popen(arguments, **kwargs):
                game = FakeGame(exit_immediately=True, exit_code=exit_codes.pop(0))
                spawned.append((arguments, kwargs, game))
                return game

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "DEFAULT_APP", default_app), \
                 patch.object(S, "NATIVE_CANDIDATE_APP", candidate), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S, "create_pad", side_effect=AssertionError("not ready")), \
                 patch.object(S.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(S, "_stdin_should_monitor", return_value=False):
                normal_out = io.StringIO()
                self.assertEqual(
                    S.start_session(30, preset="normal", output=normal_out), 1)
                native_out = io.StringIO()
                self.assertEqual(
                    S.start_session(30, preset="native", output=native_out), 3)

            self.assertEqual(len(spawned), 2)
            normal_args, normal_kwargs, normal_game = spawned[0]
            native_args, native_kwargs, native_game = spawned[1]
            self.assertNotIn("REX_NATIVE_LIBC_HOOKS", normal_kwargs["env"])
            self.assertEqual(native_kwargs["env"]["REX_NATIVE_LIBC_HOOKS"], "1")
            self.assertEqual(normal_kwargs["env"]["RESTREET_CONTROL_MODE"], "agent-cpu")
            self.assertEqual(native_kwargs["env"]["RESTREET_CONTROL_MODE"], "agent-cpu")
            self.assertEqual(normal_args[0].parts[-4:],
                             ("FIFA Street.app", "Contents", "MacOS", "fifastreet"))
            self.assertFalse(normal_game.terminated)
            self.assertFalse(native_game.terminated)
            for index, (stream, expected_code) in enumerate(
                    ((normal_out, 0), (native_out, 3))):
                lines = stream.getvalue().splitlines()
                self.assertEqual(len(lines), 1)
                payload = json.loads(lines[0])
                self.assertFalse(payload["ok"])
                self.assertIn("session_id", payload)
                self.assertIn("exited before bridge", payload["error"])
                session_path = logs / payload["session_id"]
                result = json.loads((session_path / "result.json").read_text())
                self.assertEqual(result["exit_code"], expected_code)
                self.assertEqual(result["stop_reason"], "exited")
                self.assertFalse(result["ok"])
                self.assertIn("exited before bridge", result["error"])
            with patch.object(S, "LOGS_DIR", logs):
                for stream, expected_code in ((normal_out, 0), (native_out, 3)):
                    payload = json.loads(stream.getvalue().splitlines()[0])
                    status_code, ended, _ = run_cli([
                        "status", "--session", payload["session_id"]])
                    self.assertEqual(status_code, 0)
                    self.assertFalse(ended["ok"])
                    self.assertEqual(ended["state"], "exited")
                    self.assertEqual(ended["exit_code"], expected_code)
                    self.assertIn("exited before bridge", ended["error"])

    def test_start_bridge_unavailable_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            app = make_app(root / "out")
            fake_game = FakeGame()

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S, "BRIDGE_READY_SECONDS", 0.05), \
                 patch.object(S, "create_pad",
                              side_effect=ConnectionRefusedError("no bridge")), \
                 patch.object(S.subprocess, "Popen", return_value=fake_game), \
                 patch.object(S, "_stdin_should_monitor", return_value=False):
                output = io.StringIO()
                code = S.start_session(30, app=app, preset="normal", output=output)

            self.assertEqual(code, 1)
            lines = output.getvalue().splitlines()
            self.assertEqual(len(lines), 1)
            payload = json.loads(lines[0])
            self.assertFalse(payload["ok"])
            self.assertIn("bridge not ready", payload["error"])
            self.assertTrue(fake_game.terminated)
            session_path = logs / payload["session_id"]
            result = json.loads((session_path / "result.json").read_text())
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["stop_reason"], "bridge_unavailable")
            self.assertFalse(result["ok"])

    def test_start_stop_before_bridge_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            app = make_app(root / "out")
            fake_game = FakeGame()
            spawn_ready = threading.Event()
            pad_attempts = []

            def fake_popen(arguments, **kwargs):
                spawn_ready.set()
                return fake_game

            def fail_pad(path):
                pad_attempts.append(path)
                raise ConnectionRefusedError("bridge not ready")

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S, "create_pad", side_effect=fail_pad), \
                 patch.object(S.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(S, "_stdin_should_monitor", return_value=False):
                output = io.StringIO()
                thread_result = {}

                def run_start():
                    thread_result["code"] = S.start_session(
                        30, app=app, preset="normal", output=output)

                thread = threading.Thread(target=run_start, daemon=True)
                thread.start()
                deadline = time.monotonic() + 5.0
                session_id = None
                while time.monotonic() < deadline:
                    if logs.exists():
                        for entry in logs.iterdir():
                            if (entry / "session.json").exists():
                                session_id = entry.name
                                break
                    if session_id is not None:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(session_id)
                self.assertTrue(spawn_ready.is_set())
                stop_code, stopped, _ = run_cli(["stop", "--session", session_id])
                self.assertEqual(stop_code, 0)
                self.assertTrue(stopped["stopping"])
                thread.join(timeout=5.0)
                self.assertFalse(thread.is_alive())

            self.assertNotEqual(thread_result["code"], 0)
            self.assertTrue(fake_game.terminated)
            self.assertFalse(fake_game.killed)
            self.assertTrue(pad_attempts)
            lines = output.getvalue().splitlines()
            self.assertEqual(len(lines), 1)
            payload = json.loads(lines[0])
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["session_id"], session_id)
            self.assertIn("stopped before bridge", payload["error"])
            session_path = logs / session_id
            result = json.loads((session_path / "result.json").read_text())
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["stop_reason"], "stop")
            ended_meta = json.loads((session_path / "session.json").read_text())
            self.assertEqual(ended_meta["state"], "exited")
            self.assertNotIn("control_socket", ended_meta)

    def test_action_log_records_result_evidence_fields_only(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            log = root / "actions.jsonl"
            log.write_text("", encoding="utf-8")
            game = FakeGame()
            pad = FakePad("pad")
            supervisor = S.SessionSupervisor(
                "evidence-id", root, "normal", 30, game, pad,
                deadline_mono=S.monotonic() + 30, deadline_unix=S.wall_time() + 30,
                action_log=log)
            action = S.normalize_action_fields({"buttons": "Start", "hold_ms": 40})

            pad.response = {
                "ok": True, "packet": 9, "before_packet": 5,
                "press_packet": 7, "release_packet": 8,
                "driver_read": {"press": True, "release": True},
                "hold_elapsed_ms": 221.25,
                "press": {"packet": 7, "driver_read": True},
                "release": {"packet": 8, "driver_read": True},
                "request": {"buttons": ["Start"], "button_mask": 16},
                "slot_1_rejected": True, "stage": None,
                "timed_out": False, "disconnected": False,
            }
            self.assertTrue(supervisor.act(action)["ok"])

            pad.response = {
                "ok": False, "error": "driver read evidence missing",
                "packet": 9, "before_packet": 5,
                "press_packet": None, "release_packet": None,
                "driver_read": {"press": False, "release": False},
                "hold_elapsed_ms": None,
                "press": {"packet": None}, "stage": "press",
            }
            self.assertFalse(supervisor.act(action)["ok"])

            pad.response = {"ok": True, "packet": 9}
            self.assertTrue(supervisor.act(action)["ok"])

            lines = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["press_packet"], 7)
            self.assertEqual(lines[0]["release_packet"], 8)
            self.assertEqual(lines[0]["driver_read"],
                             {"press": True, "release": True})
            self.assertEqual(lines[0]["hold_elapsed_ms"], 221.25)
            for key in ("packet", "before_packet", "press", "release", "request",
                        "slot_1_rejected", "stage", "timed_out", "disconnected"):
                self.assertNotIn(key, lines[0])
            self.assertIsNone(lines[1]["press_packet"])
            self.assertIsNone(lines[1]["release_packet"])
            self.assertEqual(lines[1]["driver_read"],
                             {"press": False, "release": False})
            self.assertIsNone(lines[1]["hold_elapsed_ms"])
            self.assertEqual(lines[1]["error"], "driver read evidence missing")
            self.assertNotIn("press", lines[1])
            self.assertNotIn("stage", lines[1])
            for key in S.ACTION_RESULT_FIELDS:
                self.assertNotIn(key, lines[2])

    def test_start_lock_blocks_simultaneous_starts(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw) / "logs"
            app = make_app(Path(raw) / "out")
            with patch.object(S, "LOGS_DIR", logs):
                fd = S.acquire_start_lock()
                try:
                    with patch.object(S, "preflight_app") as preflight, \
                         patch.object(S.subprocess, "Popen") as popen:
                        with self.assertRaises(S.SessionError):
                            S.start_session(30, app=app)
                    preflight.assert_not_called()
                    popen.assert_not_called()
                finally:
                    S.release_start_lock(fd)
                with patch.object(S, "preflight_app",
                                  side_effect=RuntimeError("preflight reached")):
                    with self.assertRaisesRegex(RuntimeError, "preflight reached"):
                        S.start_session(30, app=app)

    def test_start_failure_reports_json_error(self):
        with tempfile.TemporaryDirectory() as raw:
            with patch.object(S, "LOGS_DIR", Path(raw) / "logs"), \
                 patch.object(S, "preflight_app",
                              side_effect=S.SessionError("preflight failed")):
                code, payload, _ = run_cli(["start", "--seconds", "30"])
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("preflight failed", payload["error"])

    def test_observe_enforces_live_deadline_without_touching_frames(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            session_id = "observe-test"
            directory = logs / session_id
            (directory / "frames").mkdir(parents=True)
            (directory / "session.json").write_text(json.dumps({
                "session_id": session_id,
                "state": "running",
                "preset": "normal",
                "seconds": 30,
                "deadline_unix": S.wall_time() - 1,
            }))
            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(restreet, "call_observe") as observe:
                code, payload, _ = run_cli(["observe", "--session", session_id])
            self.assertEqual(code, 1)
            self.assertFalse(payload["ok"])
            observe.assert_not_called()

    def test_start_telemetry_cli_guard_and_environment(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            logs = root / "logs"
            plain = make_app(root / "out")
            capable = make_app(root / "pitch", pitch_capable=True)
            spawned = []

            def fake_popen(arguments, **kwargs):
                spawned.append((arguments, kwargs))
                return FakeGame(exit_immediately=True, exit_code=0)

            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(S, "preflight_app", lambda path: None), \
                 patch.object(S, "create_pad",
                              side_effect=AssertionError("not ready")), \
                 patch.object(S.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(S, "_stdin_should_monitor", return_value=False), \
                 patch.dict(os.environ, {
                     "RESTREET_PITCH_FILE": "/inherited/pitch.bin"}):
                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(plain)])
                self.assertEqual(code, 1)
                self.assertEqual(len(spawned), 1)
                self.assertNotIn("RESTREET_PITCH_FILE", spawned[0][1]["env"])
                meta = json.loads(
                    (logs / payload["session_id"] / "session.json").read_text())
                self.assertFalse(meta.get("telemetry"))

                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(capable),
                    "--telemetry"])
                self.assertEqual(code, 1)
                self.assertEqual(len(spawned), 2)
                session_path = logs / payload["session_id"]
                env = spawned[1][1]["env"]
                self.assertEqual(env["RESTREET_PITCH_FILE"],
                                 str(session_path / "pitch.bin"))
                self.assertTrue(os.path.isabs(env["RESTREET_PITCH_FILE"]))
                self.assertNotEqual(env["RESTREET_PITCH_FILE"],
                                    "/inherited/pitch.bin")
                meta = json.loads(
                    (session_path / "session.json").read_text())
                self.assertTrue(meta["telemetry"])

                code, payload, _ = run_cli([
                    "start", "--seconds", "30", "--app", str(plain),
                    "--telemetry"])
                self.assertEqual(code, 1)
                self.assertFalse(payload["ok"])
                self.assertIn("telemetry", payload["error"])
                self.assertEqual(len(spawned), 2)

    def test_pitch_cli_running_paused_after_and_errors(self):
        with tempfile.TemporaryDirectory() as raw:
            logs = Path(raw)
            directory, frames = make_running_session(
                logs, session_id="pitch-test")
            with patch.object(S, "LOGS_DIR", logs):
                code, result, _ = run_cli(["pitch", "--session", "pitch-test"])
                self.assertEqual(code, 1)
                self.assertIn("--telemetry", result["error"])
            meta = directory / "session.json"
            meta.write_text(json.dumps(dict(json.loads(meta.read_text()), telemetry=True)))
            write_pitch_file(directory / "pitch.bin", seq=5,
                             rejected=2, tick=55)
            (frames / "latest.ppm").write_bytes(b"not an image")
            (frames / S.CAPTURE_PAUSE_REQUEST).write_text("pause\n")
            (frames / S.CAPTURE_PAUSE_ACK).write_text("ack\n")
            (directory / S.CAPTURE_PAUSE_STATE).write_text(json.dumps(
                {"paused": True, "frame": 4, "before_frame": 4}))
            self.assertTrue(S.capture_pause_active(directory, frames))
            with patch.object(S, "LOGS_DIR", logs), \
                 patch.object(restreet, "call_observe",
                              side_effect=AssertionError("no images")), \
                 patch.object(S, "send_control_request",
                              side_effect=AssertionError("no input")):
                code, payload, _ = run_cli([
                    "pitch", "--session", "pitch-test"])
                self.assertEqual(code, 0)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["seq"], 5)
                self.assertEqual(payload["rejected"], 2)
                self.assertEqual(payload["tick"], 55)
                self.assertLessEqual(payload["age_ms"], 300)
                self.assertEqual(payload["players"], [[0, 0, 0.5, 0.25, 0.0]])
                after_code, after_result, _ = run_cli([
                    "pitch", "--session", "pitch-test", "--after", "4", "--full-precision"])
                self.assertEqual(after_code, 0)
                self.assertEqual(after_result["seq"], 5)
                self.assertEqual(after_result["players"][0][3], 0.25390625)
                same_code, same_result, _ = run_cli([
                    "pitch", "--session", "pitch-test", "--after", "5"])
                self.assertEqual(same_code, 1)
                self.assertFalse(same_result["ok"])
                self.assertEqual(same_result["error"], "not_newer")
                bad_code, bad_result, _ = run_cli([
                    "pitch", "--session", "pitch-test", "--after", "-1"])
                self.assertEqual(bad_code, 1)
                self.assertIn("after", bad_result["error"])
                write_pitch_file(directory / "pitch.bin", seq=5,
                                 age_ms=301, rejected=7)
                stale_code, stale_result, _ = run_cli([
                    "pitch", "--session", "pitch-test"])
                self.assertEqual(stale_code, 1)
                self.assertFalse(stale_result["ok"])
                self.assertIn("stale", stale_result["error"])
                self.assertEqual(stale_result["rejected"], 7)
                (directory / "pitch.bin").unlink()
                missing_code, missing_result, _ = run_cli([
                    "pitch", "--session", "pitch-test"])
                self.assertEqual(missing_code, 1)
                self.assertFalse(missing_result["ok"])
                self.assertEqual(missing_result["error"], "missing")
            self.assertEqual((frames / "latest.ppm").read_bytes(),
                             b"not an image")
            self.assertTrue(S.capture_pause_active(directory, frames))

            exited_dir, _ = make_running_session(
                logs, session_id="exited-test")
            write_pitch_file(exited_dir / "pitch.bin")
            meta = json.loads((exited_dir / "session.json").read_text())
            meta["state"] = "exited"
            (exited_dir / "session.json").write_text(json.dumps(meta))
            with patch.object(S, "LOGS_DIR", logs):
                code, payload, _ = run_cli([
                    "pitch", "--session", "exited-test"])
            self.assertEqual(code, 1)
            self.assertFalse(payload["ok"])
            self.assertIn("not running", payload["error"])

    def test_invalid_session_ids_fail_all_commands(self):
        for argv in (
            ["status", "--session", "../x"],
            ["act", "--session", "../x", "--buttons", "Start"],
            ["pair", "--session", "../x", "--first", "{}", "--second", "{}"],
            ["stop", "--session", "../x"],
            ["observe", "--session", "../x"],
            ["pitch", "--session", "../x"],
            ["capture", "--session", "../x", "pause"],
            ["capture", "--session", "../x", "resume"],
        ):
            code, payload, _ = run_cli(argv)
            self.assertEqual(code, 1)
            self.assertFalse(payload["ok"])
            self.assertIn("invalid session id", payload["error"])


if __name__ == "__main__":
    unittest.main()
