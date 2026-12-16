#!/usr/bin/env python3
"""Offline tests of the live probe's success criteria, bounds and cleanup."""
import io
from pathlib import Path
import runpy
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

runner = runpy.run_path(str(Path(__file__).with_name("run-macos-agent-check.py")))
globals_module = runner["exercise"].__globals__
pad = runner["PAD"]
verify = runner["VERIFY"]
WIDTH, HEIGHT = 3, 2


class Bridge:
    def __init__(self, slot1=False, poll=True):
        self.slot1 = slot1
        self.poll = poll
        self.buttons = 0
        self.packet = 1
        self.last = 0
        self.commands = []

    def command(self, request):
        _, _, cmd, slot, _, mask, *_, ttl = struct.unpack(pad.REQUEST_FORMAT, request)
        self.commands.append(cmd)
        if slot == 1:
            return (0 if self.slot1 else 6), slot, 0, 0
        if cmd == pad.COMMAND_PRESS:
            assert mask == 2 and 0 < ttl <= 1000
            self.buttons = mask
        elif cmd == pad.COMMAND_RELEASE:
            self.buttons = 0
        elif self.poll and self.buttons != self.last:
            self.packet += 1
            self.last = self.buttons
        return 0, slot, self.buttons, self.packet


class FakeGame:
    def __init__(self, hung=False):
        self.returncode = None
        self.hung = hung
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self.hung:
            self.returncode = 0

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fifastreet", timeout or 0)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


def write_capture_header(directory):
    (directory / "capture-metadata.txt").write_text(
        "# ReStreet guest frame capture pid=4242 started=2026-01-01T00:00:00Z "
        "mode=continuous interval_ms=1000 target=latest.ppm "
        "source=presenter::CaptureGuestOutput\n",
        encoding="ascii")


def write_capture_pair(directory, frame, rgb):
    nonblack, max_channel, checksum = verify["compute_image_stats"](rgb)
    stride = WIDTH * 4
    metadata = (
        f"frame={frame} elapsed={frame + 1:.3f}s timestamp=2026-01-01T00:00:00Z "
        f"interval_ms=1000 result=ok width={WIDTH} height={HEIGHT} stride={stride} "
        f"data_bytes={HEIGHT * stride} nonblack={nonblack}/{WIDTH * HEIGHT} "
        f"max_channel={max_channel} checksum={checksum:x} new_frame=yes file=latest.ppm\n"
    )
    (directory / "latest.ppm").write_bytes(
        f"P6\n{WIDTH} {HEIGHT}\n255\n".encode("ascii") + rgb)
    (directory / "latest-frame.txt").write_text(metadata, encoding="ascii")


class ProbeTests(unittest.TestCase):
    def test_driver_observed_both_states(self):
        bridge = Bridge()
        self.assertEqual(runner["check_pad"](bridge)["driver_packets"], [1, 2, 3])
        self.assertEqual(bridge.commands.count(pad.COMMAND_PRESS), 1)

    def test_two_pads_abort_before_press(self):
        bridge = Bridge(slot1=True)
        with self.assertRaises(RuntimeError):
            runner["check_pad"](bridge)
        self.assertNotIn(pad.COMMAND_PRESS, bridge.commands)

    def test_echo_without_driver_poll_fails_and_releases(self):
        bridge = Bridge(poll=False)
        with patch("time.monotonic", side_effect=[0, 1, 2]), self.assertRaises(RuntimeError):
            runner["check_pad"](bridge)
        self.assertEqual(bridge.commands[-1], pad.COMMAND_RELEASE)
        self.assertEqual(bridge.buttons, 0)

    def test_expired_deadline_prevents_press(self):
        bridge = Bridge()
        with patch("time.monotonic", return_value=10.0):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                runner["check_pad"](bridge, deadline=10.0)
        self.assertNotIn(pad.COMMAND_PRESS, bridge.commands)

    def test_unresponsive_bridge_is_bounded_and_closed(self):
        release = threading.Event()
        started = threading.Event()
        closed = []

        class Connection:
            def __init__(self, path):
                started.set()

            def command(self, request):
                release.wait(5)
                raise OSError("closed")

            def close(self):
                closed.append(True)
                release.set()

        start = time.monotonic()
        with patch.object(pad, "BridgeConnection", Connection):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                runner["check_bridge"](Path("/unused/pad"), start + 0.2)
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertTrue(started.is_set())
        self.assertTrue(closed)
        release.set()

    def test_check_frames_rejects_failed_and_invalid_verifier_json(self):
        responses = [
            subprocess.CompletedProcess([], 0, '{"ok": false}\n', ""),
            subprocess.CompletedProcess([], 1, '{"ok": true}\n', "failed\n"),
            subprocess.CompletedProcess([], 0, "not json", ""),
        ]
        for response in responses:
            with patch("subprocess.run", return_value=response), \
                 patch("sys.stderr", new=io.StringIO()):
                with self.assertRaises(RuntimeError):
                    runner["check_frames"](Path("/unused/frames"), time.monotonic() + 60)
        good = subprocess.CompletedProcess([], 0, '{"ok": true}\n', "")
        with patch("subprocess.run", return_value=good):
            self.assertEqual(
                runner["check_frames"](Path("/unused/frames"), time.monotonic() + 60),
                {"ok": True})

    def test_post_release_requires_fresh_valid_nonblack_pair(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            write_capture_header(root)
            write_capture_pair(root, 5, bytes([10, 20, 30] * (WIDTH * HEIGHT)))
            self.assertEqual(runner["read_frame_index"](root), 5)
            with self.assertRaisesRegex(RuntimeError, "no fresh valid"):
                runner["wait_fresh_capture"](root, 5, time.monotonic() + 0.03)
            write_capture_pair(root, 6, bytes(WIDTH * HEIGHT * 3))
            with self.assertRaisesRegex(RuntimeError, "blank_output"):
                runner["wait_fresh_capture"](root, 5, time.monotonic() + 0.03)
            write_capture_pair(root, 7, bytes([40, 50, 60] * (WIDTH * HEIGHT)))
            meta = runner["wait_fresh_capture"](root, 5, time.monotonic() + 0.5)
            self.assertEqual((meta["frame"], meta["width"], meta["height"]),
                             (7, WIDTH, HEIGHT))

    def exercise(self, hung=False):
        game = FakeGame(hung=hung)
        calls = []
        report = {"ok": False}
        error = None

        def bridge(socket_path, deadline):
            calls.append("release")
            return {"slot_1_rejected": True, "driver_packets": [1, 2, 3]}

        def baseline(frames):
            calls.append("baseline")
            return 5

        def fresh(frames, index, deadline):
            calls.append(("fresh", index))
            return {"frame": 8, "width": 640, "height": 480}

        with tempfile.TemporaryDirectory() as raw:
            session = Path(raw) / "session"
            session.mkdir()
            with patch.object(runner["subprocess"], "Popen", return_value=game), \
                 patch.dict(globals_module, {
                     "check_frames": lambda frames, deadline: {"ok": True},
                     "check_bridge": bridge,
                     "read_frame_index": baseline,
                     "wait_fresh_capture": fresh,
                 }), \
                 patch("time.sleep"), patch("sys.stderr", new=io.StringIO()):
                try:
                    runner["exercise"](session, Path("/fake/fifastreet"),
                                       Path("/fake/GameData"), Path("/fake/pad"), report)
                except RuntimeError as exc:
                    error = exc
        return game, calls, report, error

    def test_exercise_reports_final_frame_and_cleans_up(self):
        game, calls, report, error = self.exercise()
        self.assertIsNone(error)
        self.assertEqual(calls, ["release", "baseline", ("fresh", 5)])
        self.assertEqual((report["final_frame"], report["width"], report["height"]),
                         (8, 640, 480))
        self.assertEqual(report["exit_code"], 0)
        self.assertNotIn("forced_stop", report)
        self.assertTrue(game.terminated)
        self.assertFalse(game.killed)

    def test_exercise_records_forced_stop_and_actual_exit(self):
        game, calls, report, error = self.exercise(hung=True)
        self.assertIn("did not exit cleanly", str(error))
        self.assertEqual(calls, ["release", "baseline", ("fresh", 5)])
        self.assertEqual(report["final_frame"], 8)
        self.assertTrue(report["forced_stop"])
        self.assertEqual(report["exit_code"], -9)
        self.assertTrue(game.terminated)
        self.assertTrue(game.killed)


if __name__ == "__main__":
    unittest.main()
