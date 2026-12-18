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
        slot0_status=STATUS_OK,
        slot1_status=STATUS_PLAYER_NOT_BRIDGED,
        disconnect_on_command=None,
        delay_on_command=None,
        delay_seconds=0.0,
        fail_press_player=None,
        before_process=None,
    ):
        self.path = str(path)
        self.driver_polls = driver_polls
        self.poll_interval = poll_interval
        self.slot0_status = slot0_status
        self.slot1_status = slot1_status
        self.disconnect_on_command = disconnect_on_command
        self.delay_on_command = delay_on_command
        self.delay_seconds = delay_seconds
        self.fail_press_player = fail_press_player
        self.before_process = before_process

        self.lock = threading.Lock()
        self.requests = []
        self.connection_count = 0
        self.closed_connections = 0
        self._next_owner = 1
        self._slots = {
            player: {
                "owner": 0,
                "held": (0, 0, 0, 0, 0, 0, 0),
                "has_expiry": False,
                "expires_at": 0.0,
                "last": (0, 0, 0, 0, 0, 0, 0),
                "emitted": False,
                "packet": 0,
            }
            for player in (0, 1)
        }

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

    def _effective(self, player, now):
        slot = self._slots[player]
        if slot["has_expiry"] and now >= slot["expires_at"]:
            slot["held"] = (0, 0, 0, 0, 0, 0, 0)
            slot["has_expiry"] = False
            slot["expires_at"] = 0.0
            slot["owner"] = 0
        return slot["held"]

    def _read(self, player, now):
        slot = self._slots[player]
        effective = self._effective(player, now)
        if not slot["emitted"] or effective != slot["last"]:
            slot["packet"] = (slot["packet"] + 1) & 0xFFFFFFFF
            slot["last"] = effective
            slot["emitted"] = True
        return effective, slot["packet"]

    def _peek(self, player, now):
        return self._effective(player, now), self._slots[player]["packet"]

    def _set_state(self, player, sample, hold_ms, now, owner):
        slot = self._slots[player]
        slot["held"] = sample
        if hold_ms:
            slot["has_expiry"] = True
            slot["expires_at"] = now + hold_ms / 1000.0
        else:
            slot["has_expiry"] = False
            slot["expires_at"] = 0.0
        slot["owner"] = owner

    def _clear_owner(self, owner):
        for slot in self._slots.values():
            if slot["owner"] == owner:
                slot["held"] = (0, 0, 0, 0, 0, 0, 0)
                slot["has_expiry"] = False
                slot["expires_at"] = 0.0
                slot["owner"] = 0

    def driver_read(self, now=None, player=0):
        with self.lock:
            effective, packet = self._read(
                player, time.monotonic() if now is None else now
            )
            return effective, packet

    def _driver_loop(self):
        while not self._stop.wait(self.poll_interval):
            for player in (0, 1):
                self.driver_read(player=player)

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
        if request["player"] == 0 and self.slot0_status != STATUS_OK:
            return encode_response(self.slot0_status, request["player"])
        if request["player"] == 1 and self.slot1_status != STATUS_OK:
            return encode_response(self.slot1_status, request["player"])
        if (
            self.fail_press_player == request["player"]
            and request["command"] == CMD_SET_STATE
            and request["buttons"]
        ):
            return encode_response(5, request["player"])
        status = STATUS_OK
        now = time.monotonic()
        player = request["player"]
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
                self._set_state(player, sample, request["hold_ms"], now, owner)
            elif request["command"] == CMD_PRESS:
                held = list(self._slots[player]["held"])
                held[0] |= request["buttons"]
                self._set_state(
                    player, tuple(held), request["hold_ms"], now, owner
                )
            elif request["command"] == CMD_RELEASE:
                slot = self._slots[player]
                held = list(slot["held"])
                if request["buttons"] == 0:
                    held = [0, 0, 0, 0, 0, 0, 0]
                else:
                    held[0] &= ~request["buttons"] & 0xFFFF
                slot["held"] = tuple(held)
                slot["has_expiry"] = False
                slot["expires_at"] = 0.0
            effective, packet = self._peek(player, now)
        return encode_response(
            status, request["player"], effective[0], packet
        )

    def effective_state(self, player=0):
        with self.lock:
            effective, packet = self._peek(player, time.monotonic())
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

    def test_single_rejects_slot1_and_invalid_players_without_io(self):
        bridge = self.make_bridge()
        pad = pad_module.Pad(self.socket_path)
        try:
            before = len(bridge.snapshot_requests())
            for player in (1, True, False, 2, -1, "0", 1.5, None):
                with self.subTest(player=player):
                    result = pad.act(buttons="A", hold_ms=40, player=player)
                    self.assertFalse(result["ok"])
                    self.assertIsNotNone(result["error"])
                    self.assertEqual(result["stage"], "validation")
                    self.assert_no_driver_read(result)
                    self.assert_json_result(result)
            self.assertEqual(len(bridge.snapshot_requests()), before)
            self.assertEqual(
                bridge.effective_state()[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assertTrue(
                pad.act(buttons="A", hold_ms=40, player=0)["ok"]
            )
        finally:
            pad.close()

    def test_dual_constructor_requires_both_slots_on_one_connection(self):
        bridge = self.make_bridge()
        with self.assertRaisesRegex(RuntimeError, "slot 1|dual"):
            pad_module.Pad(self.socket_path, dual=True)
        self.assertTrue(
            self.wait_for(lambda: bridge.closed_connections >= 1)
        )
        bridge.stop()

        bridge = self.make_bridge(slot0_status=6, slot1_status=0)
        with self.assertRaisesRegex(RuntimeError, "slot 0|dual"):
            pad_module.Pad(self.socket_path, dual=True)
        bridge.stop()

        bridge = self.make_bridge(slot1_status=0)
        try:
            with self.assertRaises(ValueError):
                pad_module.Pad(self.socket_path, dual=1)
            self.assertEqual(bridge.connection_count, 0)
            pad = pad_module.Pad(self.socket_path, dual=True)
            try:
                self.assertEqual(bridge.connection_count, 1)
                self.assertFalse(pad._slot_1_rejected)
                players = [
                    request["player"]
                    for request in bridge.snapshot_requests()
                ]
                self.assertIn(0, players)
                self.assertIn(1, players)
                result = pad.act(buttons="A", hold_ms=40, player=1)
                self.assertTrue(result["ok"], result.get("error"))
                self.assertEqual(result["player"], 1)
                self.assertFalse(result["slot_1_rejected"])
                self.assertTrue(result["driver_read"]["press"])
                self.assertTrue(result["driver_read"]["release"])
                self.assertEqual(bridge.connection_count, 1)
                states = self.state_requests(bridge)
                self.assertEqual(
                    [state["player"] for state in states], [1, 1]
                )
                self.assertEqual(states[0]["buttons"], 0x1000)
                self.assertEqual(states[1]["buttons"], 0)
                self.assert_json_result(result)
                before = len(bridge.snapshot_requests())
                pad.close()
                closed = pad.act_pair(
                    {"buttons": "A", "hold_ms": 40},
                    {"buttons": "B", "hold_ms": 40},
                )
                self.assertFalse(closed["ok"])
                self.assertIn("closed", closed["error"])
                self.assertEqual(len(bridge.snapshot_requests()), before)
                self.assert_json_result(closed)
            finally:
                pad.close()
        finally:
            bridge.stop()

    def test_dual_act_pair_sends_both_sets_together_and_holds_once(self):
        bridge = self.make_bridge(slot1_status=0)
        pad = pad_module.Pad(self.socket_path, dual=True)
        try:
            result = pad.act_pair(
                {"buttons": "A,X", "hold_ms": 60, "lx": 1.0, "lt": 0.4},
                {"buttons": "B", "hold_ms": 60, "ry": -0.5, "rt": 0.8},
            )
            self.assertTrue(result["ok"], result.get("error"))
            self.assertIsNone(result["error"])
            self.assert_json_result(result)
            self.assertGreaterEqual(result["hold_elapsed_ms"], 55.0)
            self.assertEqual(
                result["first"]["hold_elapsed_ms"],
                result["hold_elapsed_ms"],
            )
            self.assertEqual(
                result["second"]["hold_elapsed_ms"],
                result["hold_elapsed_ms"],
            )
            for slot, key, mask in (
                (0, "first", 0x5000),
                (1, "second", 0x2000),
            ):
                info = result[key]
                self.assertTrue(info["ok"], info.get("error"))
                self.assertEqual(info["player"], slot)
                self.assertEqual(info["request"]["button_mask"], mask)
                self.assertTrue(info["driver_read"]["press"])
                self.assertTrue(info["driver_read"]["release"])
                self.assertNotEqual(
                    info["before_packet"], info["press_packet"]
                )
                self.assertNotEqual(
                    info["press_packet"], info["release_packet"]
                )
                self.assertEqual(info["packet"], info["release_packet"])
                self.assert_json_result(info)
            self.assertEqual(result["first"]["request"]["raw"]["lx"], 32767)
            self.assertEqual(result["first"]["request"]["raw"]["lt"], 102)
            self.assertEqual(result["second"]["request"]["raw"]["ry"], -16384)
            self.assertEqual(result["second"]["request"]["raw"]["rt"], 204)
            states = self.state_requests(bridge)
            self.assertEqual(
                [state["player"] for state in states], [0, 1, 0, 1]
            )
            self.assertEqual(
                [state["buttons"] for state in states],
                [0x5000, 0x2000, 0, 0],
            )
            self.assertEqual(
                [state["hold_ms"] for state in states], [60, 60, 0, 0]
            )
            requests = bridge.snapshot_requests()
            press_indexes = [
                index
                for index, request in enumerate(requests)
                if request["command"] == CMD_SET_STATE
                and request["buttons"]
            ]
            self.assertEqual(press_indexes[1], press_indexes[0] + 1)
            release_indexes = [
                index
                for index, request in enumerate(requests)
                if request["command"] == CMD_SET_STATE
                and not request["buttons"]
            ]
            self.assertEqual(release_indexes[1], release_indexes[0] + 1)
            self.assertEqual(
                bridge.effective_state(0)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assertEqual(
                bridge.effective_state(1)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assertEqual(bridge.connection_count, 1)
        finally:
            pad.close()

    def test_act_pair_neutral_slot_requires_no_evidence(self):
        bridge = self.make_bridge(slot1_status=0)
        pad = pad_module.Pad(self.socket_path, dual=True)
        try:
            result = pad.act_pair(
                {"buttons": "", "hold_ms": 40},
                {"buttons": "A", "hold_ms": 40},
            )
            self.assertTrue(result["ok"], result.get("error"))
            first, second = result["first"], result["second"]
            self.assertTrue(first["ok"])
            self.assertTrue(second["ok"])
            self.assertFalse(first["driver_read"]["press"])
            self.assertFalse(first["driver_read"]["release"])
            self.assertIsNone(first["press_packet"])
            self.assertIsNone(first["release_packet"])
            self.assertIsNotNone(first["press"]["ack_packet"])
            self.assertIsNotNone(first["release"]["ack_packet"])
            self.assertFalse(first["press"]["changed"])
            self.assertFalse(first["release"]["changed"])
            self.assertTrue(second["driver_read"]["press"])
            self.assertTrue(second["driver_read"]["release"])
            self.assertEqual(
                bridge.effective_state(0)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assertEqual(
                bridge.effective_state(1)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assert_json_result(result)
        finally:
            pad.close()

    def test_act_pair_defaults_shared_hold_to_220ms(self):
        bridge = self.make_bridge(slot1_status=0)
        pad = pad_module.Pad(self.socket_path, dual=True)
        try:
            result = pad.act_pair(
                {"buttons": "A"}, {"buttons": "B"}
            )
            self.assertTrue(result["ok"], result.get("error"))
            self.assertGreaterEqual(result["hold_elapsed_ms"], 215.0)
            states = self.state_requests(bridge)
            self.assertEqual(
                [state["hold_ms"] for state in states], [220, 220, 0, 0]
            )
            self.assertEqual(result["first"]["request"]["hold_ms"], 220)
            self.assertEqual(result["second"]["request"]["hold_ms"], 220)
            self.assert_json_result(result)
        finally:
            pad.close()

    def test_act_pair_validation_happens_before_any_io(self):
        bridge = self.make_bridge(slot1_status=0)
        pad = pad_module.Pad(self.socket_path, dual=True)
        try:
            before = len(bridge.snapshot_requests())
            valid = {"buttons": "A", "hold_ms": 40}
            invalid_pairs = [
                (None, valid),
                (valid, []),
                ("A", valid),
                ({"buttons": "Start,B", "hold_ms": 40}, valid),
                (valid, {"buttons": "Guide", "hold_ms": 40}),
                (valid, {"buttons": "Unknown", "hold_ms": 40}),
                ({"buttons": "A", "hold_ms": 40, "player": 0}, valid),
                (valid, {"buttons": "A", "hold_ms": 40, "extra": 1}),
                (
                    {"buttons": "A", "hold_ms": 40},
                    {"buttons": "B", "hold_ms": 80},
                ),
                (
                    {"buttons": "A", "hold_ms": 40},
                    {"buttons": "B"},
                ),
                ({"buttons": "A", "hold_ms": True}, valid),
                ({"buttons": "A", "hold_ms": 39}, valid),
                ({"buttons": "A", "hold_ms": 3001}, valid),
                (
                    {"buttons": "A", "hold_ms": 40, "lx": float("nan")},
                    valid,
                ),
                (
                    valid,
                    {"buttons": "A", "hold_ms": 40, "rt": float("inf")},
                ),
                (valid, {"buttons": "A", "hold_ms": 40, "lt": True}),
                (valid, {"buttons": "A", "hold_ms": 40, "ly": 1.5}),
            ]
            for first, second in invalid_pairs:
                with self.subTest(first=first, second=second):
                    result = pad.act_pair(first, second)
                    self.assertFalse(result["ok"])
                    self.assertIsNotNone(result["error"])
                    self.assertFalse(result["first"]["ok"])
                    self.assertFalse(result["second"]["ok"])
                    self.assertEqual(
                        result["first"]["stage"], "validation"
                    )
                    self.assertEqual(
                        result["second"]["stage"], "validation"
                    )
                    self.assert_no_driver_read(result["first"])
                    self.assert_no_driver_read(result["second"])
                    self.assert_json_result(result)
            self.assertEqual(len(bridge.snapshot_requests()), before)
            self.assertEqual(
                bridge.effective_state(0)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assertEqual(
                bridge.effective_state(1)[0], (0, 0, 0, 0, 0, 0, 0)
            )
        finally:
            pad.close()

    def test_act_pair_on_single_pad_is_rejected_without_io(self):
        bridge = self.make_bridge()
        pad = pad_module.Pad(self.socket_path)
        try:
            before = len(bridge.snapshot_requests())
            result = pad.act_pair(
                {"buttons": "A", "hold_ms": 40},
                {"buttons": "B", "hold_ms": 40},
            )
            self.assertFalse(result["ok"])
            self.assertIn("dual", result["error"])
            self.assertEqual(len(bridge.snapshot_requests()), before)
            self.assert_json_result(result)
        finally:
            pad.close()

    def test_act_pair_press_and_release_require_packets_after_acks(self):
        bridge = self.make_bridge(slot1_status=0, driver_polls=False)
        pad = pad_module.Pad(
            self.socket_path,
            dual=True,
            poll_interval=0.002,
            read_timeout=0.5,
            command_timeout=0.5,
        )
        phase = {
            "command": {0: None, 1: None},
            "press_read": {0: False, 1: False},
            "release_read": {0: False, 1: False},
        }

        def before_process(request):
            player = request["player"]
            if request["command"] == CMD_SET_STATE:
                phase["command"][player] = (
                    "press" if request["buttons"] else "release"
                )
                if phase["command"][player] == "press":
                    bridge.driver_read(player=player)
            elif request["command"] == CMD_PING:
                if (
                    phase["command"][player] == "press"
                    and not phase["press_read"][player]
                ):
                    phase["press_read"][player] = True
                    bridge.driver_read(player=player)
                elif (
                    phase["command"][player] == "release"
                    and not phase["release_read"][player]
                ):
                    phase["release_read"][player] = True
                    bridge.driver_read(player=player)

        bridge.before_process = before_process
        try:
            result = pad.act_pair(
                {"buttons": "A", "hold_ms": 40},
                {"buttons": "B", "hold_ms": 40},
            )
            self.assertTrue(result["ok"], result.get("error"))
            for key, mask in (("first", 0x1000), ("second", 0x2000)):
                info = result[key]
                self.assertTrue(info["ok"], info.get("error"))
                self.assertEqual(info["before_packet"], 0)
                self.assertEqual(info["press"]["ack_packet"], 1)
                self.assertEqual(info["press_packet"], 2)
                self.assertEqual(info["release"]["ack_packet"], 2)
                self.assertEqual(info["release_packet"], 3)
                self.assertEqual(info["packet"], 3)
                self.assertTrue(info["driver_read"]["press"])
                self.assertTrue(info["driver_read"]["release"])
                self.assertTrue(info["press"]["changed"])
                self.assertTrue(info["release"]["changed"])
                self.assertEqual(info["request"]["button_mask"], mask)
            self.assert_json_result(result)
        finally:
            pad.close()

    def test_act_pair_stale_neutral_reads_are_not_evidence(self):
        bridge = self.make_bridge(slot1_status=0, driver_polls=False)
        pad = pad_module.Pad(
            self.socket_path,
            dual=True,
            poll_interval=0.002,
            read_timeout=0.04,
            command_timeout=0.5,
        )

        def before_process(request):
            if request["command"] == CMD_SET_STATE and request["buttons"]:
                bridge.driver_read(player=request["player"])

        bridge.before_process = before_process
        try:
            result = pad.act_pair(
                {"buttons": "A", "hold_ms": 40},
                {"buttons": "B", "hold_ms": 40},
            )
            self.assertFalse(result["ok"])
            self.assertIsNotNone(result["error"])
            for key in ("first", "second"):
                info = result[key]
                self.assertFalse(info["ok"])
                self.assertTrue(info["timed_out"])
                self.assert_no_driver_read(info)
                self.assertEqual(info["before_packet"], 0)
                self.assertEqual(info["press"]["ack_packet"], 1)
                self.assertEqual(info["release"]["ack_packet"], 1)
                self.assertEqual(info["packet"], 1)
                self.assertIn("timed out", info["error"])
            states = self.state_requests(bridge)
            self.assertEqual(
                [state["player"] for state in states], [0, 1, 0, 1]
            )
            self.assertEqual(
                [state["buttons"] for state in states],
                [0x1000, 0x2000, 0, 0],
            )
            self.assertEqual(
                bridge.effective_state(0)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assertEqual(
                bridge.effective_state(1)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assert_json_result(result)
        finally:
            pad.close()

    def test_first_press_failure_skips_second_press(self):
        bridge = self.make_bridge(slot1_status=0, fail_press_player=0)
        with pad_module.Pad(self.socket_path, dual=True) as pad:
            result = pad.act_pair({"buttons": "A"}, {"buttons": "B"})
            self.assertFalse(result["ok"])
            self.assertFalse(result["second"]["ok"])
            self.assertEqual([s["buttons"] for s in self.state_requests(bridge)],
                             [0x1000, 0, 0])

    def test_act_pair_partial_press_error_neutralizes_both(self):
        bridge = self.make_bridge(slot1_status=0, fail_press_player=1)
        pad = pad_module.Pad(
            self.socket_path,
            dual=True,
            poll_interval=0.002,
            read_timeout=0.5,
            command_timeout=0.5,
        )
        try:
            result = pad.act_pair(
                {"buttons": "A", "hold_ms": 40},
                {"buttons": "B", "hold_ms": 40},
            )
            self.assertFalse(result["ok"])
            self.assertIsNotNone(result["error"])
            self.assertIn("player 1", result["error"])
            self.assertTrue(
                result["first"]["ok"], result["first"].get("error")
            )
            self.assertFalse(result["second"]["ok"])
            self.assertEqual(result["second"]["stage"], "press")
            self.assertIn("bridge status", result["second"]["error"])
            self.assertIsNotNone(result["second"]["press"]["error"])
            states = self.state_requests(bridge)
            self.assertEqual(
                [state["player"] for state in states], [0, 1, 0, 1]
            )
            self.assertEqual(
                [state["buttons"] for state in states],
                [0x1000, 0x2000, 0, 0],
            )
            self.assertEqual(
                bridge.effective_state(0)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assertEqual(
                bridge.effective_state(1)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assertEqual(bridge.connection_count, 1)
            self.assert_json_result(result)
        finally:
            pad.close()

    def test_act_pair_partial_timeout_neutralizes_both_and_keeps_evidence_independent(self):
        bridge = self.make_bridge(slot1_status=0, driver_polls=False)
        pad = pad_module.Pad(
            self.socket_path,
            dual=True,
            poll_interval=0.002,
            read_timeout=0.04,
            command_timeout=0.5,
        )
        phase = {
            "command": {0: None, 1: None},
            "press_read": False,
            "release_read": False,
        }

        def before_process(request):
            player = request["player"]
            if request["command"] == CMD_SET_STATE:
                phase["command"][player] = (
                    "press" if request["buttons"] else "release"
                )
            elif request["command"] == CMD_PING and player == 0:
                if phase["command"][0] == "press" and not phase["press_read"]:
                    phase["press_read"] = True
                    bridge.driver_read(player=0)
                elif (
                    phase["command"][0] == "release"
                    and not phase["release_read"]
                ):
                    phase["release_read"] = True
                    bridge.driver_read(player=0)

        bridge.before_process = before_process
        try:
            result = pad.act_pair(
                {"buttons": "A", "hold_ms": 40},
                {"buttons": "B", "hold_ms": 40},
            )
            self.assertFalse(result["ok"])
            self.assertIn("player 1", result["error"])
            first, second = result["first"], result["second"]
            self.assertTrue(first["ok"], first.get("error"))
            self.assertTrue(first["driver_read"]["press"])
            self.assertTrue(first["driver_read"]["release"])
            self.assertFalse(second["ok"])
            self.assertTrue(second["timed_out"])
            self.assertFalse(second["driver_read"]["press"])
            self.assertFalse(second["driver_read"]["release"])
            self.assertIn("timed out", second["error"])
            states = self.state_requests(bridge)
            self.assertEqual(
                [state["player"] for state in states], [0, 1, 0, 1]
            )
            self.assertEqual(
                [state["buttons"] for state in states],
                [0x1000, 0x2000, 0, 0],
            )
            self.assertEqual(
                bridge.effective_state(0)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assertEqual(
                bridge.effective_state(1)[0], (0, 0, 0, 0, 0, 0, 0)
            )
            self.assert_json_result(result)
        finally:
            pad.close()

    def test_act_pair_per_slot_ttl_expiry_and_neutral_read_evidence(self):
        bridge = self.make_bridge(slot1_status=0, driver_polls=False)
        pad = pad_module.Pad(
            self.socket_path,
            dual=True,
            poll_interval=0.002,
            read_timeout=0.5,
            command_timeout=0.5,
        )
        phase = {
            "command": {0: None, 1: None},
            "press_read": {0: False, 1: False},
            "slot1_still_held": None,
        }

        def before_process(request):
            player = request["player"]
            if request["command"] == CMD_SET_STATE:
                phase["command"][player] = (
                    "press" if request["buttons"] else "release"
                )
                if not request["buttons"] and player == 0:
                    # Force different TTL boundaries without relying on a
                    # scheduler waking within a few milliseconds.
                    with bridge.lock:
                        bridge._slots[0]["expires_at"] = 0.0
                        bridge._slots[1]["expires_at"] = time.monotonic() + 1.0
                    phase["slot1_still_held"] = (
                        bridge.effective_state(1)[0][0]
                    )
                    bridge.driver_read(player=0)
                elif not request["buttons"] and player == 1:
                    with bridge.lock:
                        bridge._slots[1]["expires_at"] = 0.0
                    bridge.driver_read(player=1)
            elif (
                request["command"] == CMD_PING
                and phase["command"][player] == "press"
                and not phase["press_read"][player]
            ):
                phase["press_read"][player] = True
                bridge.driver_read(player=player)

        bridge.before_process = before_process
        try:
            result = pad.act_pair(
                {"buttons": "A", "hold_ms": 100},
                {"buttons": "B", "hold_ms": 100},
            )
            self.assertTrue(result["ok"], result.get("error"))
            self.assertEqual(phase["slot1_still_held"], 0x2000)
            for key in ("first", "second"):
                info = result[key]
                self.assertEqual(info["before_packet"], 0)
                self.assertEqual(info["press"]["ack_packet"], 0)
                self.assertEqual(info["press_packet"], 1)
                self.assertEqual(info["release"]["ack_packet"], 2)
                self.assertEqual(info["release_packet"], 2)
                self.assertTrue(info["driver_read"]["press"])
                self.assertTrue(info["driver_read"]["release"])
                self.assertTrue(info["press"]["changed"])
                self.assertTrue(info["release"]["changed"])
            self.assert_json_result(result)
        finally:
            pad.close()


    def test_stream_pair_refreshes_leases_without_neutral_release(self):
        bridge = self.make_bridge(slot1_status=0)
        pad = pad_module.Pad(self.socket_path, dual=True)
        try:
            started = time.monotonic()
            result = pad.stream_pair(
                {"buttons": "A", "lx": 1.0},
                {"buttons": "B", "rt": 0.8},
                ttl_ms=1500,
            )
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.5)
            self.assertTrue(result["ok"], result.get("error"))
            self.assertIsNone(result["error"])
            self.assert_json_result(result)
            self.assertEqual(set(result), {"ok", "first", "second", "error"})
            for key in ("first", "second"):
                self.assertEqual(
                    set(result[key]), {"ack_packet", "packet", "ttl_ms"}
                )
                self.assertEqual(result[key]["ttl_ms"], 1500)
                self.assertIsNotNone(result[key]["ack_packet"])
                self.assertIsNotNone(result[key]["packet"])
            states = self.state_requests(bridge)
            self.assertEqual(len(states), 2)
            self.assertEqual([state["player"] for state in states], [0, 1])
            self.assertEqual(
                [state["buttons"] for state in states], [0x1000, 0x2000]
            )
            self.assertEqual(
                [state["hold_ms"] for state in states], [1500, 1500]
            )
            self.assertEqual(states[0]["lx"], 32767)
            self.assertEqual(states[1]["rt"], 204)
            self.assertEqual(bridge.effective_state(0)[0][0], 0x1000)
            self.assertEqual(bridge.effective_state(1)[0][0], 0x2000)

            refreshed = pad.stream_pair(
                {"buttons": "X", "lx": -1.0},
                {"buttons": "", "rt": 0.25},
                ttl_ms=350,
            )
            self.assertTrue(refreshed["ok"], refreshed.get("error"))
            states = self.state_requests(bridge)
            self.assertEqual(len(states), 4)
            self.assertEqual(
                [state["player"] for state in states], [0, 1, 0, 1]
            )
            self.assertEqual(
                [state["hold_ms"] for state in states],
                [1500, 1500, 350, 350],
            )
            self.assertEqual(
                [state["buttons"] for state in states],
                [0x1000, 0x2000, 0x4000, 0],
            )
            self.assertEqual(states[3]["rt"], 64)
            self.assertEqual(
                [refreshed["first"]["ttl_ms"], refreshed["second"]["ttl_ms"]],
                [350, 350],
            )
            self.assertEqual(bridge.connection_count, 1)
        finally:
            pad.close()

    def test_stream_pair_validation_and_single_rejection_without_io(self):
        bridge = self.make_bridge(slot1_status=0)
        pad = pad_module.Pad(self.socket_path, dual=True)
        try:
            before = len(bridge.snapshot_requests())
            valid = {"buttons": "A"}
            invalid = [
                (None, valid, 350),
                (valid, [], 350),
                ({"buttons": "Guide"}, valid, 350),
                ({"buttons": "Start,B"}, valid, 350),
                (valid, {"buttons": "Start,B"}, 350),
                ({"buttons": "Unknown"}, valid, 350),
                ({"buttons": "A", "player": 0}, valid, 350),
                (valid, {"buttons": "A", "extra": 1}, 350),
                ({"buttons": "A", "lx": 1.5}, valid, 350),
                (valid, {"buttons": "A", "rt": float("nan")}, 350),
                (valid, {"buttons": "A", "hold_ms": True}, 350),
                (valid, valid, 99),
                (valid, valid, 1501),
                (valid, valid, True),
                (valid, valid, 350.0),
                (valid, valid, "350"),
                (valid, valid, None),
            ]
            for first, second, ttl in invalid:
                with self.subTest(first=first, second=second, ttl=ttl):
                    result = pad.stream_pair(first, second, ttl_ms=ttl)
                    self.assertFalse(result["ok"])
                    self.assertIsNotNone(result["error"])
                    self.assertEqual(
                        set(result), {"ok", "first", "second", "error"}
                    )
                    for key in ("first", "second"):
                        self.assertEqual(
                            set(result[key]),
                            {"ack_packet", "packet", "ttl_ms"},
                        )
                        self.assertIsNone(result[key]["ack_packet"])
                        self.assertIsNone(result[key]["packet"])
                    self.assert_json_result(result)
            self.assertEqual(len(bridge.snapshot_requests()), before)
            self.assertEqual(bridge.effective_state(0)[0], (0,) * 7)
            self.assertEqual(bridge.effective_state(1)[0], (0,) * 7)
        finally:
            pad.close()

        bridge = self.make_bridge()
        pad = pad_module.Pad(self.socket_path)
        try:
            before = len(bridge.snapshot_requests())
            result = pad.stream_pair(
                {"buttons": "A"}, {"buttons": "B"}, ttl_ms=350
            )
            self.assertFalse(result["ok"])
            self.assertIn("dual", result["error"])
            self.assertEqual(len(bridge.snapshot_requests()), before)
        finally:
            pad.close()

    def test_stream_pair_first_failure_skips_second_and_releases_all(self):
        bridge = self.make_bridge(slot1_status=0, fail_press_player=0)
        with pad_module.Pad(self.socket_path, dual=True) as pad:
            result = pad.stream_pair(
                {"buttons": "A", "lx": 1.0},
                {"buttons": "B", "lx": -1.0},
                ttl_ms=350,
            )
            self.assertFalse(result["ok"])
            self.assertIsNotNone(result["error"])
            self.assertIsNone(result["first"]["ack_packet"])
            self.assertIsNone(result["second"]["ack_packet"])
            states = self.state_requests(bridge)
            self.assertEqual(
                [state["player"] for state in states], [0, 0, 1]
            )
            self.assertEqual(
                [state["buttons"] for state in states], [0x1000, 0, 0]
            )
            self.assertFalse(any(state["buttons"] == 0x2000 for state in states))
            for player in (0, 1):
                self.assertEqual(
                    bridge.effective_state(player)[0], (0,) * 7
                )
            self.assert_json_result(result)

    def test_stream_pair_second_failure_releases_both_slots(self):
        bridge = self.make_bridge(slot1_status=0, fail_press_player=1)
        with pad_module.Pad(self.socket_path, dual=True) as pad:
            result = pad.stream_pair(
                {"buttons": "A"}, {"buttons": "B"}, ttl_ms=200
            )
            self.assertFalse(result["ok"])
            self.assertIsNotNone(result["error"])
            self.assertIsNotNone(result["first"]["ack_packet"])
            self.assertIsNone(result["second"]["ack_packet"])
            states = self.state_requests(bridge)
            self.assertEqual(
                [state["player"] for state in states], [0, 1, 0, 1]
            )
            self.assertEqual(
                [state["buttons"] for state in states],
                [0x1000, 0x2000, 0, 0],
            )
            for player in (0, 1):
                self.assertEqual(
                    bridge.effective_state(player)[0], (0,) * 7
                )

    def test_release_all_restores_both_slots_and_reports_driver_reads(self):
        bridge = self.make_bridge(slot1_status=0, driver_polls=False)
        phase = {
            "released": {0: False, 1: False},
            "read": {0: False, 1: False},
        }

        def before_process(request):
            player = request["player"]
            if request["command"] == CMD_SET_STATE and not request["buttons"]:
                phase["released"][player] = True
            elif (
                request["command"] == CMD_PING
                and phase["released"][player]
                and not phase["read"][player]
            ):
                phase["read"][player] = True
                bridge.driver_read(player=player)

        bridge.before_process = before_process
        pad = pad_module.Pad(
            self.socket_path,
            dual=True,
            poll_interval=0.002,
            read_timeout=0.5,
            command_timeout=0.5,
        )
        try:
            stream = pad.stream_pair(
                {"buttons": "A", "lx": 1.0}, {"buttons": "B"}, ttl_ms=500
            )
            self.assertTrue(stream["ok"], stream.get("error"))
            release = pad.release_all()
            self.assertTrue(release["ok"], release.get("error"))
            self.assertIsNone(release["error"])
            self.assert_json_result(release)
            self.assertEqual(release["first"]["player"], 0)
            self.assertEqual(release["second"]["player"], 1)
            for key in ("first", "second"):
                info = release[key]
                self.assertTrue(info["ok"], info.get("error"))
                self.assertIsNotNone(info["ack_packet"])
                self.assertIsNotNone(info["packet"])
                self.assertNotEqual(info["packet"], info["ack_packet"])
                self.assertTrue(info["driver_read"])
                self.assertTrue(info["changed"])
            states = self.state_requests(bridge)
            self.assertEqual(
                [state["player"] for state in states], [0, 1, 0, 1]
            )
            self.assertEqual(
                [state["buttons"] for state in states],
                [0x1000, 0x2000, 0, 0],
            )
            self.assertEqual(
                [state["hold_ms"] for state in states], [500, 500, 0, 0]
            )
            for player in (0, 1):
                self.assertEqual(
                    bridge.effective_state(player)[0], (0,) * 7
                )
            self.assertEqual(bridge.connection_count, 1)
        finally:
            pad.close()

    def test_release_all_neutral_peek_without_packet_advance_succeeds_without_read(self):
        bridge = self.make_bridge(driver_polls=False)
        pad = pad_module.Pad(
            self.socket_path,
            poll_interval=0.002,
            read_timeout=0.5,
            command_timeout=0.5,
        )
        try:
            started = time.monotonic()
            release = pad.release_all(timeout=0.5)
            elapsed = time.monotonic() - started
            self.assertTrue(release["ok"], release.get("error"))
            self.assertIsNone(release["error"])
            self.assertLess(elapsed, 0.2)
            info = release["first"]
            self.assertEqual(info["player"], 0)
            self.assertTrue(info["ok"])
            self.assertIsNotNone(info["ack_packet"])
            self.assertEqual(info["packet"], info["ack_packet"])
            self.assertFalse(info["driver_read"])
            self.assertFalse(info["changed"])
            self.assertIsNone(info["error"])
            self.assertIsNone(release["second"])
            self.assert_json_result(release)
            self.assertEqual(
                bridge.effective_state(0)[0], (0, 0, 0, 0, 0, 0, 0)
            )
        finally:
            pad.close()

    def test_release_all_single_pad_only_touches_slot0(self):
        bridge = self.make_bridge()
        pad = pad_module.Pad(self.socket_path)
        try:
            self.assertTrue(pad.act(buttons="A", hold_ms=40)["ok"])
            release = pad.release_all()
            self.assertTrue(release["ok"], release.get("error"))
            self.assertIsNone(release["second"])
            self.assertEqual(release["first"]["player"], 0)
            self.assertIsNone(release["first"]["error"])
            self.assertFalse(release["first"]["driver_read"])
            self.assertFalse(release["first"]["changed"])
            self.assertEqual(
                release["first"]["packet"], release["first"]["ack_packet"]
            )
            states = self.state_requests(bridge)
            self.assertEqual(
                [state["player"] for state in states], [0, 0, 0]
            )
            self.assertEqual(
                [state["buttons"] for state in states], [0x1000, 0, 0]
            )
            self.assertEqual(bridge.effective_state(0)[0], (0,) * 7)
        finally:
            pad.close()

    def test_human_ai_constructor_requires_slot0_rejected_and_slot1_bridged(self):
        bridge = self.make_bridge(slot1_status=0)
        with self.assertRaisesRegex(
            ValueError, "dual and human_ai are mutually exclusive"
        ):
            pad_module.Pad(self.socket_path, dual=True, human_ai=True)
        self.assertEqual(bridge.connection_count, 0)
        bridge.stop()

        # Slot 0 bridged (status 0) fails: human-ai must prove slot 0 is rejected.
        bridge = self.make_bridge(slot0_status=0, slot1_status=0)
        with self.assertRaisesRegex(RuntimeError, "human-ai|slot 0"):
            pad_module.Pad(self.socket_path, human_ai=True)
        self.assertTrue(
            self.wait_for(lambda: bridge.closed_connections >= 1)
        )
        self.assertEqual(bridge.snapshot_requests()[0]["player"], 0)
        bridge.stop()

        # Slot 1 must be bridged (status 0), otherwise constructor fails.
        bridge = self.make_bridge(
            slot0_status=STATUS_PLAYER_NOT_BRIDGED,
            slot1_status=STATUS_PLAYER_NOT_BRIDGED,
        )
        with self.assertRaisesRegex(RuntimeError, "slot 1"):
            pad_module.Pad(self.socket_path, human_ai=True)
        self.assertTrue(
            self.wait_for(lambda: bridge.closed_connections >= 1)
        )
        bridge.stop()

        bridge = self.make_bridge(
            slot0_status=STATUS_PLAYER_NOT_BRIDGED, slot1_status=0
        )
        pad = pad_module.Pad(self.socket_path, human_ai=True)
        try:
            self.assertTrue(pad._slot_0_rejected)
            self.assertFalse(pad._slot_1_rejected)
            self.assertEqual(bridge.connection_count, 1)
            before = len(bridge.snapshot_requests())
            refused = pad.act(buttons="A", hold_ms=40, player=0)
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["stage"], "validation")
            self.assertIn("player 0", refused["error"])
            self.assert_json_result(refused)
            self.assertEqual(len(bridge.snapshot_requests()), before)
            allowed = pad.act(buttons="A", hold_ms=40, player=1)
            self.assertTrue(allowed["ok"], allowed.get("error"))
            self.assertEqual(allowed["player"], 1)
            self.assertTrue(allowed["driver_read"]["press"])
            self.assertTrue(allowed["driver_read"]["release"])
            states = self.state_requests(bridge)
            self.assertEqual({state["player"] for state in states}, {1})
            self.assertEqual(
                [state["buttons"] for state in states], [0x1000, 0]
            )
            self.assertFalse(
                any(
                    state["player"] == 0
                    for state in bridge.snapshot_requests()
                    if state["command"] == CMD_SET_STATE
                )
            )
        finally:
            pad.close()

    def test_human_ai_stream_one_and_release_all_touch_slot1_only(self):
        bridge = self.make_bridge(
            slot0_status=STATUS_PLAYER_NOT_BRIDGED, slot1_status=0
        )
        pad = pad_module.Pad(self.socket_path, human_ai=True)
        try:
            before = len(bridge.snapshot_requests())
            refused = pad.stream_one(
                {"buttons": "A"}, ttl_ms=300, player=0
            )
            self.assertFalse(refused["ok"])
            self.assertIsNotNone(refused["error"])
            self.assertIn("player 0", refused["error"])
            self.assert_json_result(refused)
            self.assertEqual(len(bridge.snapshot_requests()), before)

            streamed = pad.stream_one(
                {"buttons": "B", "lx": 0.5}, ttl_ms=400, player=1
            )
            self.assertTrue(streamed["ok"], streamed.get("error"))
            self.assertEqual(
                set(streamed),
                {"ok", "player", "ack_packet", "packet", "ttl_ms", "error"},
            )
            self.assertEqual(streamed["player"], 1)
            self.assertEqual(streamed["ttl_ms"], 400)
            self.assertIsNotNone(streamed["ack_packet"])
            self.assertIsNotNone(streamed["packet"])
            self.assertIsNone(streamed["error"])
            self.assert_json_result(streamed)
            states = self.state_requests(bridge)
            self.assertEqual(len(states), 1)
            self.assertEqual(states[0]["player"], 1)
            self.assertEqual(states[0]["buttons"], 0x2000)
            self.assertEqual(states[0]["lx"], 16384)
            self.assertEqual(states[0]["hold_ms"], 400)

            released = pad.release_all()
            self.assertTrue(released["ok"], released.get("error"))
            self.assertIsNone(released["first"])
            self.assertEqual(released["second"]["player"], 1)
            self.assertTrue(released["second"]["ok"])
            self.assertEqual(
                [state["player"] for state in self.state_requests(bridge)],
                [1, 1],
            )
            self.assertEqual(
                [state["buttons"] for state in self.state_requests(bridge)],
                [0x2000, 0],
            )
            self.assertEqual(bridge.effective_state(1)[0], (0,) * 7)
            self.assertFalse(
                any(
                    request["player"] == 0
                    for request in bridge.snapshot_requests()
                    if request["command"] == CMD_SET_STATE
                )
            )
        finally:
            pad.close()

    def test_human_ai_stream_one_error_releases_slot1_only(self):
        bridge = self.make_bridge(
            slot0_status=STATUS_PLAYER_NOT_BRIDGED,
            slot1_status=0,
            fail_press_player=1,
        )
        with pad_module.Pad(self.socket_path, human_ai=True) as pad:
            result = pad.stream_one({"buttons": "A"}, ttl_ms=250, player=1)
            self.assertFalse(result["ok"])
            self.assertIsNotNone(result["error"])
            self.assertIn("bridge status", result["error"])
            states = self.state_requests(bridge)
            self.assertEqual(
                [(state["player"], state["buttons"]) for state in states],
                [(1, 0x1000), (1, 0)],
            )
            self.assertEqual(bridge.effective_state(1)[0], (0,) * 7)

    def test_stream_one_single_and_dual_allowed_players(self):
        bridge = self.make_bridge()
        with pad_module.Pad(self.socket_path) as pad:
            before = len(bridge.snapshot_requests())
            refused = pad.stream_one(
                {"buttons": "A"}, ttl_ms=300, player=1
            )
            self.assertFalse(refused["ok"])
            self.assertIn("player 1", refused["error"])
            self.assertEqual(len(bridge.snapshot_requests()), before)
            allowed = pad.stream_one(
                {"buttons": "A"}, ttl_ms=300, player=0
            )
            self.assertTrue(allowed["ok"], allowed.get("error"))
            self.assertEqual(allowed["player"], 0)
            states = self.state_requests(bridge)
            self.assertEqual(
                [(state["player"], state["hold_ms"]) for state in states],
                [(0, 300)],
            )
        bridge.stop()

        bridge = self.make_bridge(slot1_status=0)
        with pad_module.Pad(self.socket_path, dual=True) as pad:
            for player in (0, 1):
                result = pad.stream_one(
                    {"buttons": "A"}, ttl_ms=350, player=player
                )
                self.assertTrue(result["ok"], result.get("error"))
                self.assertEqual(result["player"], player)
            states = self.state_requests(bridge)
            self.assertEqual(
                [state["player"] for state in states], [0, 1]
            )
            self.assertEqual(
                [state["hold_ms"] for state in states], [350, 350]
            )
            self.assertTrue(pad.release_all()["ok"])
            self.assertEqual(
                [state["player"] for state in self.state_requests(bridge)],
                [0, 1, 0, 1],
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
