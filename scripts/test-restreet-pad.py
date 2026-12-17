#!/usr/bin/env python3
"""Offline tests for scripts/restreet_env/pad.py against a synthetic bridge.

The in-process AF_UNIX server speaks the 24-byte request / 16-byte response
protocol and models the C++ PadState packet/TTL/driver-read behavior. No game,
game data, GUI, network, SDK or build artifacts are used.

Usage: python3 scripts/test-restreet-pad.py
"""

import importlib.util
import json
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

MAGIC = 0x52535450
VERSION = 1
REQUEST_BYTES = 24
RESPONSE_BYTES = 16
REQUEST_FORMAT = "<IBBBBHBBhhhhI"
RESPONSE_FORMAT = "<IBBBBHHI"
CMD_SET_STATE = 1
CMD_PRESS = 2
CMD_RELEASE = 3
CMD_PING = 4
STATUS_OK = 0
STATUS_PLAYER_NOT_BRIDGED = 6

PAD_PATH = Path(__file__).resolve().parent / "restreet_env" / "pad.py"
_spec = importlib.util.spec_from_file_location("restreet_pad_test_subject", str(PAD_PATH))
pad_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = pad_module
_spec.loader.exec_module(pad_module)


def decode_request(frame):
    (magic, version, command, player, _reserved, buttons, lt, rt,
     lx, ly, rx, ry, hold_ms) = struct.unpack(REQUEST_FORMAT, frame)
    return {
        "magic": magic,
        "version": version,
        "command": command,
        "player": player,
        "buttons": buttons,
        "lt": lt,
        "rt": rt,
        "lx": lx,
        "ly": ly,
        "rx": rx,
        "ry": ry,
        "hold_ms": hold_ms,
    }


def encode_response(status, player, buttons=0, packet=0):
    return struct.pack(
        RESPONSE_FORMAT, MAGIC, VERSION, status, player, 0, buttons, 0, packet
    )


class SyntheticBridge:
    """Minimal game-bridge double with explicit driver-poll and fault modes."""

    def __init__(
        self,
        path,
        *,
        driver_polls=True,
        poll_interval=0.003,
        slot1_status=STATUS_PLAYER_NOT_BRIDGED,
        disconnect_on_command=None,
        delay_on_command=None,
        delay_seconds=0.0,
        before_process=None,
    ):
        self.path = str(path)
        self.driver_polls = driver_polls
        self.poll_interval = poll_interval
        self.slot1_status = slot1_status
        self.disconnect_on_command = disconnect_on_command
        self.delay_on_command = delay_on_command
        self.delay_seconds = delay_seconds
        self.before_process = before_process

        self.lock = threading.Lock()
        self.requests = []
        self.connection_count = 0
        self.closed_connections = 0
        self._owner = 0
        self._next_owner = 1
        self._held = (0, 0, 0, 0, 0, 0, 0)
        self._has_expiry = False
        self._expires_at = 0.0
        self._last = (0, 0, 0, 0, 0, 0, 0)
        self._emitted = False
        self._packet = 0

        self._stop = threading.Event()
        self._listen = None
        self._active_conn = None
        self._accept_thread = None
        self._driver_thread = None

    def start(self):
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        self._listen = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listen.bind(self.path)
        self._listen.listen(4)
        self._listen.settimeout(0.05)
        if self.driver_polls:
            self._driver_thread = threading.Thread(
                target=self._driver_loop, name="synthetic-driver", daemon=True
            )
            self._driver_thread.start()
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="synthetic-accept", daemon=True
        )
        self._accept_thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._listen is not None:
            try:
                self._listen.close()
            except OSError:
                pass
        with self.lock:
            active = self._active_conn
        if active is not None:
            try:
                active.close()
            except OSError:
                pass
        for thread in (self._accept_thread, self._driver_thread):
            if thread is not None:
                thread.join(timeout=2.0)
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def _effective(self, now):
        if self._has_expiry and now >= self._expires_at:
            self._held = (0, 0, 0, 0, 0, 0, 0)
            self._has_expiry = False
            self._expires_at = 0.0
            self._owner = 0
        return self._held

    def _read(self, now):
        effective = self._effective(now)
        if not self._emitted or effective != self._last:
            self._packet = (self._packet + 1) & 0xFFFFFFFF
            self._last = effective
            self._emitted = True
        return effective, self._packet

    def _peek(self, now):
        return self._effective(now), self._packet

    def _set_state(self, sample, hold_ms, now, owner):
        self._held = sample
        if hold_ms:
            self._has_expiry = True
            self._expires_at = now + hold_ms / 1000.0
        else:
            self._has_expiry = False
            self._expires_at = 0.0
        self._owner = owner

    def _clear_owner(self, owner):
        if self._owner == owner:
            self._held = (0, 0, 0, 0, 0, 0, 0)
            self._has_expiry = False
            self._expires_at = 0.0
            self._owner = 0

    def driver_read(self, now=None):
        with self.lock:
            effective, packet = self._read(
                time.monotonic() if now is None else now
            )
            return effective, packet

    def _driver_loop(self):
        while not self._stop.wait(self.poll_interval):
            self.driver_read()

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._listen.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self.lock:
                self.connection_count += 1
                self._active_conn = conn
            self._handle(conn)

    def _handle(self, conn):
        with self.lock:
            owner = self._next_owner
            self._next_owner += 1
        conn.settimeout(0.05)
        buffered = b""
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buffered += chunk
                while len(buffered) >= REQUEST_BYTES:
                    frame = buffered[:REQUEST_BYTES]
                    buffered = buffered[REQUEST_BYTES:]
                    request = decode_request(frame)
                    request["received_at"] = time.monotonic()
                    with self.lock:
                        self.requests.append(request)
                    if self.disconnect_on_command == request["command"]:
                        return
                    if (
                        self.delay_on_command == request["command"]
                        and self.delay_seconds > 0.0
                    ):
                        time.sleep(self.delay_seconds)
                    if self.before_process is not None:
                        self.before_process(request)
                    response = self._process(request, owner)
                    try:
                        conn.sendall(response)
                    except OSError:
                        return
        finally:
            with self.lock:
                self._clear_owner(owner)
                self.closed_connections += 1
                if self._active_conn is conn:
                    self._active_conn = None
            try:
                conn.close()
            except OSError:
                pass

    def _process(self, request, owner):
        if request["magic"] != MAGIC:
            return encode_response(1, request["player"])
        if request["version"] != VERSION:
            return encode_response(2, request["player"])
        if request["command"] not in (
            CMD_SET_STATE, CMD_PRESS, CMD_RELEASE, CMD_PING
        ):
            return encode_response(4, request["player"])
        if request["player"] not in (0, 1):
            return encode_response(5, request["player"])
        if request["player"] != 0:
            return encode_response(self.slot1_status, request["player"])
        status = STATUS_OK
        now = time.monotonic()
        with self.lock:
            sample = (
                request["buttons"],
                request["lt"],
                request["rt"],
                request["lx"],
                request["ly"],
                request["rx"],
                request["ry"],
            )
            if request["command"] == CMD_SET_STATE:
                self._set_state(sample, request["hold_ms"], now, owner)
            elif request["command"] == CMD_PRESS:
                held = list(self._held)
                held[0] |= request["buttons"]
                self._set_state(tuple(held), request["hold_ms"], now, owner)
            elif request["command"] == CMD_RELEASE:
                held = list(self._held)
                if request["buttons"] == 0:
                    held = [0, 0, 0, 0, 0, 0, 0]
                else:
                    held[0] &= ~request["buttons"] & 0xFFFF
                self._held = tuple(held)
                self._has_expiry = False
                self._expires_at = 0.0
            effective, packet = self._peek(now)
        return encode_response(
            status, request["player"], effective[0], packet
        )

    def effective_state(self):
        with self.lock:
            effective, packet = self._peek(time.monotonic())
            return effective, packet

    def snapshot_requests(self):
        with self.lock:
            return list(self.requests)


class PadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="restreet-pad-test-")
        self.socket_path = os.path.join(self._tmp.name, "ctl.sock")

    def tearDown(self):
        self._tmp.cleanup()

    def make_bridge(self, **kwargs):
        bridge = SyntheticBridge(self.socket_path, **kwargs)
        bridge.start()
        self.addCleanup(bridge.stop)
        return bridge

    def wait_for(self, predicate, timeout=1.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    def assert_json_result(self, result):
        self.assertEqual(json.loads(json.dumps(result)), result)

    def assert_no_driver_read(self, result):
        self.assertFalse(result["driver_read"]["press"])
        self.assertFalse(result["driver_read"]["release"])
        self.assertFalse(result["press"]["driver_read"])
        self.assertFalse(result["release"]["driver_read"])
        self.assertIsNone(result["press_packet"])
        self.assertIsNone(result["release_packet"])

    def state_requests(self, bridge):
        return [
            request
            for request in bridge.snapshot_requests()
            if request["command"] == CMD_SET_STATE
        ]

    def test_agent_cpu_requires_slot1_rejected(self):
        bridge = self.make_bridge(slot1_status=0)
        with self.assertRaisesRegex(RuntimeError, "agent-cpu|slot 1"):
            pad_module.Pad(self.socket_path)
        self.assertTrue(
            self.wait_for(lambda: bridge.closed_connections >= 1),
            "rejected constructor must close its connection",
        )
        self.assertEqual(bridge.snapshot_requests()[0]["player"], 1)
        bridge.stop()

        bridge = self.make_bridge()
        pad = pad_module.Pad(self.socket_path)
        try:
            result = pad.act(buttons="A", hold_ms=40)
            self.assertTrue(result["ok"])
            self.assertTrue(result["slot_1_rejected"])
            self.assertEqual(bridge.connection_count, 1)
            players = [
                request["player"]
                for request in bridge.snapshot_requests()
            ]
            self.assertIn(1, players)
            self.assertIn(0, players)
        finally:
            pad.close()

    def test_single_act_sends_movement_button_and_explicit_release(self):
        bridge = self.make_bridge()
        pad = pad_module.Pad(self.socket_path)
        try:
            result = pad.act(
                buttons="A,X",
                hold_ms=40,
                lx=1.0,
                ly=-0.5,
                rx=0.25,
                ry=-0.25,
                lt=0.4,
                rt=0.8,
            )
            self.assertTrue(result["ok"], result.get("error"))
            self.assert_json_result(result)
            self.assertTrue(result["slot_1_rejected"])
            self.assertTrue(result["driver_read"]["press"])
            self.assertTrue(result["driver_read"]["release"])
            self.assertEqual(result["press_packet"], result["press"]["packet"])
            self.assertEqual(
                result["release_packet"], result["release"]["packet"]
            )
            self.assertEqual(result["packet"], result["release_packet"])
            self.assertNotEqual(result["before_packet"], result["press_packet"])
            self.assertNotEqual(result["press_packet"], result["release_packet"])
            self.assertEqual(result["request"]["button_mask"], 0x5000)
            self.assertEqual(result["request"]["buttons"], ["a", "x"])
            self.assertEqual(
                result["request"]["raw"],
                {
                    "lt": 102,
                    "rt": 204,
                    "lx": 32767,
                    "ly": -16384,
                    "rx": 8192,
                    "ry": -8192,
                },
            )
            self.assertGreaterEqual(result["hold_elapsed_ms"], 35.0)

            states = self.state_requests(bridge)
            self.assertEqual(len(states), 2)
            press, release = states
            self.assertEqual(press["player"], 0)
            self.assertEqual(press["buttons"], 0x5000)
            self.assertEqual(press["lt"], 102)
            self.assertEqual(press["rt"], 204)
            self.assertEqual(press["lx"], 32767)
            self.assertEqual(press["ly"], -16384)
            self.assertEqual(press["rx"], 8192)
            self.assertEqual(press["ry"], -8192)
            self.assertEqual(press["hold_ms"], 40)
            self.assertEqual(release["player"], 0)
            self.assertEqual(
                (
                    release["buttons"],
                    release["lt"],
                    release["rt"],
                    release["lx"],
                    release["ly"],
                    release["rx"],
                    release["ry"],
                    release["hold_ms"],
                ),
                (0, 0, 0, 0, 0, 0, 0, 0),
            )
            self.assertEqual(
                bridge.effective_state()[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assertEqual(bridge.connection_count, 1)
        finally:
            pad.close()

    def test_continuous_successive_inputs_share_one_connection(self):
        bridge = self.make_bridge()
        pad = pad_module.Pad(self.socket_path)
        try:
            calls = [
                dict(buttons="dpadup", hold_ms=40),
                dict(buttons="B", hold_ms=40, lx=-1.0, ly=1.0),
                dict(buttons="", hold_ms=40, lx=1.0),
                dict(buttons="   ", hold_ms=40),
            ]
            results = [pad.act(**call) for call in calls]
            for result in results[:3]:
                self.assertTrue(result["ok"], result.get("error"))
                self.assertTrue(result["driver_read"]["press"])
                self.assertTrue(result["driver_read"]["release"])
                self.assert_json_result(result)
            neutral = results[3]
            self.assertTrue(neutral["ok"], neutral.get("error"))
            self.assertFalse(neutral["driver_read"]["press"])
            self.assertFalse(neutral["driver_read"]["release"])
            self.assertFalse(neutral["press"]["driver_read"])
            self.assertFalse(neutral["release"]["driver_read"])
            self.assertFalse(neutral["press"]["changed"])
            self.assertFalse(neutral["release"]["changed"])
            self.assertIsNone(neutral["press_packet"])
            self.assertIsNone(neutral["release_packet"])
            self.assertIsNone(neutral["press"]["packet"])
            self.assertIsNone(neutral["release"]["packet"])
            self.assertEqual(
                neutral["press"]["ack_packet"], neutral["before_packet"]
            )
            self.assertEqual(
                neutral["release"]["ack_packet"], neutral["before_packet"]
            )
            self.assert_json_result(neutral)
            self.assertEqual(bridge.connection_count, 1)
            self.assertTrue(results[0]["press"]["changed"])
            self.assertTrue(results[1]["press"]["changed"])
            self.assertTrue(results[2]["press"]["changed"])
            self.assertNotEqual(
                results[0]["press_packet"], results[1]["press_packet"]
            )
            self.assertNotEqual(
                results[1]["press_packet"], results[2]["press_packet"]
            )

            states = self.state_requests(bridge)
            self.assertEqual(len(states), 2 * len(calls))
            for index in range(0, len(states), 2):
                press = states[index]
                release = states[index + 1]
                if index < 6:
                    self.assertNotEqual(
                        (
                            press["buttons"], press["lt"], press["rt"],
                            press["lx"], press["ly"], press["rx"],
                            press["ry"],
                        ),
                        (0, 0, 0, 0, 0, 0, 0),
                    )
                else:
                    # The neutral request has no pressed sample to transition.
                    self.assertEqual(
                        (
                            press["buttons"], press["lt"], press["rt"],
                            press["lx"], press["ly"], press["rx"],
                            press["ry"],
                        ),
                        (0, 0, 0, 0, 0, 0, 0),
                    )
                self.assertGreater(press["hold_ms"], 0)
                self.assertEqual(
                    (
                        release["buttons"], release["lt"], release["rt"],
                        release["lx"], release["ly"], release["rx"],
                        release["ry"], release["hold_ms"],
                    ),
                    (0, 0, 0, 0, 0, 0, 0, 0),
                )
            self.assertEqual(
                bridge.effective_state()[0], (0, 0, 0, 0, 0, 0, 0)
            )
            before_close = len(bridge.snapshot_requests())
            pad.close()
            pad.close()
            self.assertTrue(
                self.wait_for(lambda: bridge.closed_connections >= 1)
            )
            after_close = pad.act(buttons="A", hold_ms=40)
            self.assertFalse(after_close["ok"])
            self.assertIn("closed", after_close["error"])
            self.assertEqual(len(bridge.snapshot_requests()), before_close)
            self.assertEqual(bridge.connection_count, 1)
        finally:
            pad.close()

    def test_neutral_acknowledgement_is_not_driver_read_evidence(self):
        bridge = self.make_bridge(driver_polls=False)
        pad = pad_module.Pad(
            self.socket_path,
            poll_interval=0.005,
            read_timeout=0.05,
            command_timeout=0.5,
        )
        try:
            started = time.monotonic()
            result = pad.act(buttons="", hold_ms=40)
            elapsed = time.monotonic() - started
            self.assertTrue(result["ok"], result.get("error"))
            self.assertIsNone(result["error"])
            self.assert_no_driver_read(result)
            self.assertFalse(result["press"]["changed"])
            self.assertFalse(result["release"]["changed"])
            self.assertIsNone(result["press"]["packet"])
            self.assertIsNone(result["release"]["packet"])
            self.assertEqual(result["before_packet"], 0)
            self.assertEqual(result["packet"], 0)
            self.assertEqual(result["press"]["ack_packet"], 0)
            self.assertEqual(result["release"]["ack_packet"], 0)
            self.assertGreaterEqual(result["hold_elapsed_ms"], 35.0)
            self.assertLess(elapsed, 0.5)
            self.assert_json_result(result)
            states = self.state_requests(bridge)
            self.assertEqual(len(states), 2)
            self.assertEqual(
                (states[0]["buttons"], states[0]["hold_ms"]), (0, 40)
            )
            self.assertEqual(
                (states[1]["buttons"], states[1]["hold_ms"]), (0, 0)
            )
            self.assertEqual(
                bridge.effective_state()[0], (0, 0, 0, 0, 0, 0, 0)
            )
        finally:
            pad.close()

    def test_initial_neutral_poll_is_not_stale_press_evidence(self):
        bridge = self.make_bridge(driver_polls=False)
        pad = pad_module.Pad(
            self.socket_path,
            poll_interval=0.002,
            read_timeout=0.04,
            command_timeout=0.5,
        )
        triggered = {"done": False}

        def before_process(request):
            if (
                request["player"] == 0
                and request["command"] == CMD_SET_STATE
                and request["buttons"]
                and not triggered["done"]
            ):
                triggered["done"] = True
                bridge.driver_read()  # first driver poll sees only neutral

        bridge.before_process = before_process
        try:
            result = pad.act(buttons="A", hold_ms=40)
            self.assertFalse(result["ok"])
            self.assertTrue(result["timed_out"])
            self.assertIn("timed out", result["error"])
            self.assertEqual(result["before_packet"], 0)
            self.assertEqual(result["press"]["ack_packet"], 1)
            self.assertEqual(result["release"]["ack_packet"], 1)
            self.assertEqual(result["packet"], 1)
            self.assert_no_driver_read(result)
            self.assertIn("timed out", result["press"]["error"])
            self.assertTrue(result["release"]["timed_out"])
            self.assert_json_result(result)
            states = self.state_requests(bridge)
            self.assertEqual(states[0]["buttons"], 0x1000)
            self.assertEqual(states[-1]["buttons"], 0)
            self.assertEqual(
                bridge.effective_state()[0], (0, 0, 0, 0, 0, 0, 0)
            )
        finally:
            pad.close()

    def test_press_and_release_require_packets_after_their_acks(self):
        bridge = self.make_bridge(driver_polls=False)
        pad = pad_module.Pad(
            self.socket_path,
            poll_interval=0.002,
            read_timeout=0.5,
            command_timeout=0.5,
        )
        phase = {
            "command": None,
            "press_read": False,
            "release_read": False,
        }

        def before_process(request):
            if request["player"] != 0:
                return
            if request["command"] == CMD_SET_STATE:
                phase["command"] = (
                    "press" if request["buttons"] else "release"
                )
                if phase["command"] == "press":
                    bridge.driver_read()  # stale neutral packet before press
            elif request["command"] == CMD_PING:
                if phase["command"] == "press" and not phase["press_read"]:
                    phase["press_read"] = True
                    bridge.driver_read()
                elif (
                    phase["command"] == "release"
                    and not phase["release_read"]
                ):
                    phase["release_read"] = True
                    bridge.driver_read()

        bridge.before_process = before_process
        try:
            result = pad.act(buttons="A", hold_ms=40)
            self.assertTrue(result["ok"], result.get("error"))
            self.assertEqual(result["before_packet"], 0)
            self.assertEqual(result["press"]["ack_packet"], 1)
            self.assertEqual(result["press_packet"], 2)
            self.assertEqual(result["release"]["ack_packet"], 2)
            self.assertEqual(result["release_packet"], 3)
            self.assertEqual(result["packet"], 3)
            self.assertTrue(result["driver_read"]["press"])
            self.assertTrue(result["driver_read"]["release"])
            self.assertTrue(result["press"]["driver_read"])
            self.assertTrue(result["release"]["driver_read"])
            self.assertTrue(result["press"]["changed"])
            self.assertTrue(result["release"]["changed"])
            self.assert_json_result(result)
        finally:
            pad.close()

    def test_ttl_expiry_neutral_read_satisfies_release_evidence(self):
        bridge = self.make_bridge(driver_polls=False)
        pad = pad_module.Pad(
            self.socket_path,
            poll_interval=0.002,
            read_timeout=0.5,
            command_timeout=0.5,
        )
        phase = {"press_set": False, "press_read": False, "release_set": False}

        def before_process(request):
            if request["player"] != 0:
                return
            if request["command"] == CMD_SET_STATE:
                if request["buttons"]:
                    phase["press_set"] = True
                elif phase["press_set"] and not phase["release_set"]:
                    time.sleep(0.02)  # let the synthetic TTL expire
                    phase["release_set"] = True
                    bridge.driver_read()
            elif (
                request["command"] == CMD_PING
                and phase["press_set"]
                and not phase["press_read"]
            ):
                phase["press_read"] = True
                bridge.driver_read()

        bridge.before_process = before_process
        try:
            result = pad.act(buttons="A", hold_ms=40)
            self.assertTrue(result["ok"], result.get("error"))
            self.assertEqual(result["before_packet"], 0)
            self.assertEqual(result["press"]["ack_packet"], 0)
            self.assertEqual(result["press_packet"], 1)
            self.assertEqual(result["release"]["ack_packet"], 2)
            self.assertEqual(result["release_packet"], 2)
            self.assertEqual(result["packet"], 2)
            self.assertTrue(result["driver_read"]["press"])
            self.assertTrue(result["driver_read"]["release"])
            self.assertTrue(result["press"]["changed"])
            self.assertTrue(result["release"]["changed"])
            self.assert_json_result(result)
            states = self.state_requests(bridge)
            self.assertEqual([state["buttons"] for state in states],
                             [0x1000, 0])
            self.assertEqual(states[0]["hold_ms"], 40)
            self.assertEqual(states[1]["hold_ms"], 0)
            self.assertEqual(
                bridge.effective_state()[0], (0, 0, 0, 0, 0, 0, 0)
            )
        finally:
            pad.close()

    def test_nonfinite_timing_settings_are_rejected(self):
        bridge = self.make_bridge()
        invalid = [
            0,
            0.0,
            -0.01,
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            "0.01",
            None,
        ]
        try:
            for name in ("poll_interval", "read_timeout", "command_timeout"):
                for value in invalid:
                    with self.subTest(name=name, value=value):
                        with self.assertRaises(ValueError):
                            pad_module.Pad(
                                self.socket_path, **{name: value}
                            )
            self.assertEqual(bridge.connection_count, 0)
            self.assertEqual(bridge.snapshot_requests(), [])
        finally:
            bridge.stop()

    def test_validation_rejects_unsafe_or_malformed_inputs_without_io(self):
        bridge = self.make_bridge()
        pad = pad_module.Pad(self.socket_path)
        try:
            before = len(bridge.snapshot_requests())
            invalid = [
                dict(buttons="Start,B"),
                dict(buttons=" start , b "),
                dict(buttons="Guide"),
                dict(buttons="A,Guide"),
                dict(buttons="Unknown"),
                dict(buttons=123),
                dict(buttons=None),
                dict(hold_ms=39),
                dict(hold_ms=3001),
                dict(hold_ms=True),
                dict(hold_ms=40.0),
                dict(hold_ms="40"),
                dict(lx=float("nan")),
                dict(ly=float("inf")),
                dict(rx=1.0001),
                dict(ry=-1.0001),
                dict(lt=-0.01),
                dict(rt=1.01),
                dict(lt=float("nan")),
                dict(rt=float("inf")),
                dict(buttons="A", lx=True),
            ]
            for kwargs in invalid:
                result = pad.act(**kwargs)
                self.assertFalse(result["ok"], kwargs)
                self.assertIsNotNone(result["error"], kwargs)
                self.assert_no_driver_read(result)
                self.assert_json_result(result)
            self.assertEqual(len(bridge.snapshot_requests()), before)
            self.assertEqual(
                bridge.effective_state()[0], (0, 0, 0, 0, 0, 0, 0)
            )
            spec = pad_module._validate_action(
                " a,x ", 3000, -1.0, 1.0, 0.0, 0.0, 0.0, 1.0
            )
            self.assertEqual(spec["mask"], 0x5000)
            self.assertEqual(spec["raw"]["lx"], -32767)
            self.assertEqual(spec["raw"]["rt"], 255)
            self.assertEqual(spec["hold_ms"], 3000)
            for bad_hold in (39, 3001):
                with self.assertRaises(ValueError):
                    pad_module._validate_action(
                        "", bad_hold, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
                    )
        finally:
            pad.close()

    def test_driver_read_timeout_still_sends_explicit_neutral(self):
        bridge = self.make_bridge(driver_polls=False)
        pad = pad_module.Pad(
            self.socket_path,
            poll_interval=0.005,
            read_timeout=0.06,
            command_timeout=0.5,
        )
        try:
            started = time.monotonic()
            result = pad.act(buttons="Start", hold_ms=40)
            elapsed = time.monotonic() - started
            self.assertFalse(result["ok"])
            self.assertTrue(result["timed_out"])
            self.assertIn("timed out", result["error"])
            self.assert_no_driver_read(result)
            self.assertIsNotNone(result["release"]["ack_packet"])
            self.assertIn("timed out", result["release"]["error"])
            self.assertLess(elapsed, 1.0)
            self.assert_json_result(result)
            states = self.state_requests(bridge)
            self.assertGreaterEqual(len(states), 2)
            self.assertEqual(states[0]["buttons"], 0x0010)
            self.assertEqual(states[0]["hold_ms"], 40)
            neutral = states[-1]
            self.assertEqual(
                (
                    neutral["buttons"], neutral["lt"], neutral["rt"],
                    neutral["lx"], neutral["ly"], neutral["rx"],
                    neutral["ry"], neutral["hold_ms"],
                ),
                (0, 0, 0, 0, 0, 0, 0, 0),
            )
            self.assertEqual(
                bridge.effective_state()[0], (0, 0, 0, 0, 0, 0, 0)
            )
        finally:
            pad.close()

    def test_disconnect_is_reported_and_close_is_idempotent(self):
        bridge = self.make_bridge(disconnect_on_command=CMD_SET_STATE)
        pad = pad_module.Pad(
            self.socket_path,
            poll_interval=0.005,
            read_timeout=0.05,
            command_timeout=0.5,
        )
        try:
            result = pad.act(buttons="A", hold_ms=40)
            self.assertFalse(result["ok"])
            self.assertTrue(result["disconnected"])
            self.assertIn("disconnect", result["error"].lower())
            self.assert_no_driver_read(result)
            self.assert_json_result(result)
            self.assertTrue(
                self.wait_for(lambda: bridge.closed_connections >= 1)
            )
            pad.close()
            pad.close()
            second = pad.act(buttons="B", hold_ms=40)
            self.assertFalse(second["ok"])
            self.assertIn(second["error"], ("pad is closed",
                                            "bridge connection is not available"))
            self.assertEqual(bridge.connection_count, 1)
        finally:
            pad.close()
        bridge.stop()

        bridge = self.make_bridge(
            delay_on_command=CMD_SET_STATE, delay_seconds=0.2
        )
        pad = pad_module.Pad(
            self.socket_path,
            poll_interval=0.005,
            read_timeout=0.05,
            command_timeout=0.05,
        )
        try:
            result = pad.act(buttons="Start", hold_ms=40)
            self.assertFalse(result["ok"])
            self.assertTrue(result["disconnected"])
            self.assertTrue(result["timed_out"])
            self.assertIn("timed out", result["error"].lower())
            self.assertIn(
                "release",
                result,
            )
            self.assert_no_driver_read(result)
            pad.close()
            pad.close()
        finally:
            pad.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
