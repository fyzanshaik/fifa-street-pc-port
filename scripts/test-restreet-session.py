#!/usr/bin/env python3
"""Offline mocked tests for restreet.py sessions, control endpoint and CLI."""

import contextlib
import io
import json
import os
import signal
import socket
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
    def __init__(self, socket_path):
        self.socket_path = socket_path
        self.actions = []
        self.closed = False
        self.response = {"ok": True, "packet": 7}

    def act(self, **kwargs):
        self.actions.append(kwargs)
        return dict(self.response)

    def close(self):
        self.closed = True


def make_app(root, name="FIFA Street.app", native_capable=False):
    app = Path(root) / name
    macos = app / "Contents/MacOS"
    macos.mkdir(parents=True)
    (macos / "fifastreet").write_bytes(b"fake-host")
    module = b"REX_NATIVE_LIBC_HOOKS\x00" if native_capable else b"normal-module"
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
            self.assertEqual(normal["RESTREET_CONTROL_MODE"], "agent-cpu")
            self.assertEqual(normal["RESTREET_CONTROL_SOCKET"], str(socket_path))
            self.assertEqual(normal["XDG_DATA_HOME"], str(session / "xdg"))
            self.assertEqual(normal["XDG_CONFIG_HOME"], str(session / "xdg/config"))
            self.assertEqual(normal["XDG_CACHE_HOME"], str(session / "xdg/cache"))
            self.assertEqual(normal["HOME"], str(session / "home"))
            native = S.build_game_environment(session, frames, socket_path, "native", base)
            self.assertEqual(native["REX_NATIVE_LIBC_HOOKS"], "1")
            self.assertEqual(native["RESTREET_CONTROL_MODE"], "agent-cpu")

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

    def test_invalid_session_ids_fail_all_commands(self):
        for argv in (
            ["status", "--session", "../x"],
            ["act", "--session", "../x", "--buttons", "Start"],
            ["stop", "--session", "../x"],
            ["observe", "--session", "../x"],
        ):
            code, payload, _ = run_cli(argv)
            self.assertEqual(code, 1)
            self.assertFalse(payload["ok"])
            self.assertIn("invalid session id", payload["error"])


if __name__ == "__main__":
    unittest.main()
