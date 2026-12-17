#!/usr/bin/env python3
"""Bounded, single-connection controller actions for the ReStreet bridge.

Python 3.9 standard library only. The wire protocol and BridgeConnection are
loaded from scripts/gamepad-macos.py with runpy so the raw client stays in one
place. A Pad owns one persistent AF_UNIX connection, verifies that slot 1 is
rejected (agent-cpu isolation), and always follows an action with an explicit
neutral state, even on timeout or error.
"""

import math
import os
from pathlib import Path
import runpy
import socket
import time

_GAMEPAD_PATH = Path(__file__).resolve().parent.parent / "gamepad-macos.py"
GAMEPAD = runpy.run_path(str(_GAMEPAD_PATH))

MAGIC = GAMEPAD["MAGIC"]
VERSION = GAMEPAD["VERSION"]
REQUEST_FORMAT = GAMEPAD["REQUEST_FORMAT"]
RESPONSE_FORMAT = GAMEPAD["RESPONSE_FORMAT"]
COMMAND_SET_STATE = GAMEPAD["COMMAND_SET_STATE"]
COMMAND_PRESS = GAMEPAD["COMMAND_PRESS"]
COMMAND_RELEASE = GAMEPAD["COMMAND_RELEASE"]
COMMAND_PING = GAMEPAD["COMMAND_PING"]
STATUS_NAMES = GAMEPAD["STATUS_NAMES"]
BUTTONS = GAMEPAD["BUTTONS"]
BUTTON_ALIASES = GAMEPAD["BUTTON_ALIASES"]
BridgeConnection = GAMEPAD["BridgeConnection"]
build_request = GAMEPAD["build_request"]

MIN_HOLD_MS = 40
MAX_HOLD_MS = 3000
STICK_MIN = -1.0
STICK_MAX = 1.0
TRIGGER_MIN = 0.0
TRIGGER_MAX = 1.0
_PLAYER = 0
_GUIDE_BIT = BUTTONS["guide"]
_START_BIT = BUTTONS["start"]
_B_BIT = BUTTONS["b"]


class PadConnectionError(Exception):
    def __init__(self, message, timed_out=False):
        super().__init__(message)
        self.timed_out = bool(timed_out)


class _ActionTimeout(Exception):
    pass


class _BridgeError(Exception):
    pass


def _status_name(status):
    return STATUS_NAMES.get(status, "unknown({})".format(status))


def _finite_number(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("{} must be a number".format(name))
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("{} must be finite".format(name))
    return 0.0 if number == 0.0 else number


def _finite_in_range(name, value, low, high):
    number = _finite_number(name, value)
    if not low <= number <= high:
        raise ValueError("{} must be within {}..{}".format(name, low, high))
    return number


def _positive_finite(name, value):
    number = _finite_number(name, value)
    if number <= 0.0:
        raise ValueError("{} must be positive".format(name))
    return number


def _parse_buttons(buttons):
    if not isinstance(buttons, str):
        raise ValueError("buttons must be a comma-separated string")
    mask = 0
    names = []
    for raw in buttons.split(","):
        token = raw.strip()
        if not token:
            continue
        key = token.lower()
        key = BUTTON_ALIASES.get(key, key)
        if key not in BUTTONS:
            raise ValueError("unknown button: {}".format(token))
        if key not in names:
            names.append(key)
        mask |= BUTTONS[key]
    if mask & _GUIDE_BIT:
        raise ValueError("guide button is not allowed")
    if (mask & _START_BIT) and (mask & _B_BIT):
        raise ValueError("Start+B is reserved for the host exit chord")
    return mask, names


def _validate_action(buttons, hold_ms, lx, ly, rx, ry, lt, rt):
    mask, names = _parse_buttons(buttons)
    if isinstance(hold_ms, bool) or not isinstance(hold_ms, int):
        raise ValueError("hold_ms must be an integer number of milliseconds")
    if not MIN_HOLD_MS <= hold_ms <= MAX_HOLD_MS:
        raise ValueError(
            "hold_ms must be within {}..{}".format(MIN_HOLD_MS, MAX_HOLD_MS)
        )
    lx = _finite_in_range("lx", lx, STICK_MIN, STICK_MAX)
    ly = _finite_in_range("ly", ly, STICK_MIN, STICK_MAX)
    rx = _finite_in_range("rx", rx, STICK_MIN, STICK_MAX)
    ry = _finite_in_range("ry", ry, STICK_MIN, STICK_MAX)
    lt = _finite_in_range("lt", lt, TRIGGER_MIN, TRIGGER_MAX)
    rt = _finite_in_range("rt", rt, TRIGGER_MIN, TRIGGER_MAX)
    raw = {
        "lt": int(round(lt * 255.0)),
        "rt": int(round(rt * 255.0)),
        "lx": int(round(lx * 32767.0)),
        "ly": int(round(ly * 32767.0)),
        "rx": int(round(rx * 32767.0)),
        "ry": int(round(ry * 32767.0)),
    }
    non_neutral = bool(mask or any(raw[field] for field in raw))
    return {
        "mask": mask,
        "names": names,
        "hold_ms": hold_ms,
        "lx": lx,
        "ly": ly,
        "rx": rx,
        "ry": ry,
        "lt": lt,
        "rt": rt,
        "raw": raw,
        "non_neutral": non_neutral,
    }


class Pad:
    """One persistent agent-cpu virtual-pad client with bounded actions."""

    def __init__(
        self,
        socket_path,
        *,
        poll_interval=0.01,
        read_timeout=1.0,
        command_timeout=2.0
    ):
        path = os.fspath(socket_path)
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ValueError("socket_path must be an absolute path")
        self.socket_path = path
        self.poll_interval = _positive_finite("poll_interval", poll_interval)
        self.read_timeout = _positive_finite("read_timeout", read_timeout)
        self.command_timeout = _positive_finite("command_timeout", command_timeout)
        self._connection = None
        self._closed = False
        self._packet = None
        self._may_be_held = False
        self._slot_1_rejected = False

        connection = BridgeConnection(path)
        try:
            if hasattr(connection, "_sock"):
                connection._sock.settimeout(self.command_timeout)
            self._connection = connection
            self._packet = self._verify_isolation(connection)
        except BaseException:
            self._connection = None
            self._closed = True
            try:
                connection.close()
            except Exception:
                pass
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()
        return False

    def _verify_isolation(self, connection):
        try:
            status, player, buttons, packet = connection.command(
                build_request(COMMAND_PING, 1)
            )
        except Exception as exc:
            raise RuntimeError(
                "could not verify slot 1 isolation: {}".format(exc)
            ) from exc
        if player != 1 or status != 6:
            raise RuntimeError(
                "agent-cpu required: slot 1 probe returned status={} player={}".format(
                    _status_name(status), player
                )
            )
        self._slot_1_rejected = True

        try:
            status, player, buttons, packet = connection.command(
                build_request(COMMAND_PING, _PLAYER)
            )
        except Exception as exc:
            raise RuntimeError("slot 0 probe failed: {}".format(exc)) from exc
        if status != 0 or player != _PLAYER:
            raise RuntimeError(
                "slot 0 is not bridged: status={} player={}".format(
                    _status_name(status), player
                )
            )
        if buttons:
            try:
                status, player, buttons, packet = connection.command(
                    build_request(COMMAND_SET_STATE, _PLAYER,
                                  0, 0, 0, 0, 0, 0, 0, 0)
                )
            except Exception as exc:
                raise RuntimeError(
                    "could not clear held buttons on slot 0: {}".format(exc)
                ) from exc
            if status != 0 or player != _PLAYER or buttons != 0:
                raise RuntimeError("could not clear held buttons on slot 0")
        return packet

    def _drop_connection(self):
        connection = self._connection
        self._connection = None
        self._may_be_held = False
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass

    def _send(self, request):
        if self._connection is None:
            raise PadConnectionError("bridge connection is not available")
        try:
            return self._connection.command(request)
        except socket.timeout as exc:
            self._drop_connection()
            raise PadConnectionError(
                "bridge command timed out: {}".format(exc), timed_out=True
            )
        except (OSError, ConnectionError) as exc:
            self._drop_connection()
            raise PadConnectionError("bridge disconnected: {}".format(exc))
        except Exception as exc:
            self._drop_connection()
            raise PadConnectionError("bridge protocol error: {}".format(exc))

    def _check_response(self, response, context, expected_buttons=None):
        status, player, buttons, packet = response
        if status != 0:
            raise _BridgeError(
                "{}: bridge status {} ({})".format(
                    context, _status_name(status), status
                )
            )
        if player != _PLAYER:
            raise _BridgeError(
                "{}: unexpected player {}".format(context, player)
            )
        if expected_buttons is not None and buttons != expected_buttons:
            raise _BridgeError(
                "{}: expected buttons 0x{:04x}, got 0x{:04x}".format(
                    context, expected_buttons, buttons
                )
            )
        return buttons, packet

    def _poll(self, predicate, deadline, context):
        while True:
            response = self._send(build_request(COMMAND_PING, _PLAYER))
            buttons, packet = self._check_response(
                response, context + " ping"
            )
            if predicate(buttons, packet):
                return buttons, packet
            now = time.monotonic()
            if now >= deadline:
                raise _ActionTimeout(
                    "{} timed out waiting for driver read".format(context)
                )
            time.sleep(min(self.poll_interval, max(0.0, deadline - now)))

    def _stage_info(self, with_faults=False):
        info = {
            "packet": None,
            "ack_packet": None,
            "driver_read": False,
            "changed": False,
            "elapsed_ms": None,
            "error": None,
        }
        if with_faults:
            info["timed_out"] = False
            info["disconnected"] = False
        return info

    def _empty_result(self, spec=None, before_packet=None):
        request = None
        if spec is not None:
            request = {
                "buttons": list(spec["names"]),
                "button_mask": spec["mask"],
                "hold_ms": spec["hold_ms"],
                "lx": spec["lx"],
                "ly": spec["ly"],
                "rx": spec["rx"],
                "ry": spec["ry"],
                "lt": spec["lt"],
                "rt": spec["rt"],
                "raw": dict(spec["raw"]),
            }
        return {
            "ok": False,
            "slot_1_rejected": self._slot_1_rejected,
            "packet": self._packet,
            "before_packet": before_packet,
            "press_packet": None,
            "release_packet": None,
            "driver_read": {"press": False, "release": False},
            "press": self._stage_info(),
            "release": self._stage_info(),
            "request": request,
            "hold_elapsed_ms": None,
            "error": None,
            "stage": None,
            "timed_out": False,
            "disconnected": False,
        }

    def _failure(self, error, stage, timed_out=False, disconnected=False):
        result = self._empty_result()
        result["error"] = str(error)
        result["stage"] = stage
        result["timed_out"] = bool(timed_out)
        result["disconnected"] = bool(disconnected)
        return result

    def _neutralize(self, before_packet, press_packet, expect_change):
        started = time.monotonic()
        info = self._stage_info(with_faults=True)
        if self._connection is None:
            info["error"] = "bridge connection is not available"
            return info
        try:
            response = self._send(
                build_request(COMMAND_SET_STATE, _PLAYER,
                              0, 0, 0, 0, 0, 0, 0, 0)
            )
            buttons, ack_packet = self._check_response(
                response, "release", expected_buttons=0
            )
            self._may_be_held = False
            info["ack_packet"] = ack_packet
            self._packet = ack_packet

            if expect_change:
                baseline = (
                    press_packet if press_packet is not None else ack_packet
                )

                def released(buttons_seen, packet):
                    if buttons_seen != 0:
                        raise _BridgeError(
                            "release: effective buttons 0x{:04x}".format(
                                buttons_seen
                            )
                        )
                    return packet != baseline

                deadline = time.monotonic() + self.read_timeout
                _buttons, observed_packet = self._poll(
                    released, deadline, "release"
                )
                info["packet"] = observed_packet
                info["driver_read"] = True
                info["changed"] = True
                self._packet = observed_packet
        except PadConnectionError as exc:
            info["error"] = str(exc)
            info["disconnected"] = True
            if exc.timed_out:
                info["timed_out"] = True
        except _ActionTimeout as exc:
            info["error"] = str(exc)
            info["timed_out"] = True
        except _BridgeError as exc:
            info["error"] = str(exc)
        except Exception as exc:
            info["error"] = "{}: {}".format(type(exc).__name__, exc)
        finally:
            info["elapsed_ms"] = round(
                (time.monotonic() - started) * 1000.0, 3
            )
        return info

    def act(
        self,
        buttons="Start",
        hold_ms=220,
        lx=0.0,
        ly=0.0,
        rx=0.0,
        ry=0.0,
        lt=0.0,
        rt=0.0,
    ):
        """Press one bounded controller state, hold it, then release to neutral."""
        try:
            spec = _validate_action(buttons, hold_ms, lx, ly, rx, ry, lt, rt)
        except ValueError as exc:
            return self._failure(str(exc), "validation")
        if self._closed:
            return self._failure("pad is closed", "closed")
        if self._connection is None:
            return self._failure(
                "bridge connection is not available",
                "connection",
                disconnected=True,
            )

        result = self._empty_result(spec)
        press_info = result["press"]
        release_info = result["release"]
        error = None
        stage = None
        timed_out = False
        disconnected = False
        before_packet = self._packet
        press_ack_ok = False
        started = None
        fatal = None

        try:
            stage = "precheck"
            response = self._send(build_request(COMMAND_PING, _PLAYER))
            buttons_now, before_packet = self._check_response(
                response, "precheck"
            )
            if buttons_now != 0:
                raise _BridgeError(
                    "precheck: pad is not neutral (buttons 0x{:04x})".format(
                        buttons_now
                    )
                )
            self._packet = before_packet
            result["before_packet"] = before_packet

            stage = "press"
            started = time.monotonic()
            raw = spec["raw"]
            request = build_request(
                COMMAND_SET_STATE,
                _PLAYER,
                spec["mask"],
                raw["lt"],
                raw["rt"],
                raw["lx"],
                raw["ly"],
                raw["rx"],
                raw["ry"],
                spec["hold_ms"],
            )
            self._may_be_held = True
            response = self._send(request)
            buttons_acked, ack_packet = self._check_response(
                response, "press", expected_buttons=spec["mask"]
            )
            press_ack_ok = True
            press_info["ack_packet"] = ack_packet
            self._packet = ack_packet

            deadline = min(
                started + spec["hold_ms"] / 1000.0,
                time.monotonic() + self.read_timeout,
            )
            if spec["non_neutral"]:
                hold_end = started + spec["hold_ms"] / 1000.0

                def press_read(buttons_seen, packet):
                    if buttons_seen != spec["mask"]:
                        if (
                            buttons_seen == 0
                            and time.monotonic() >= hold_end
                        ):
                            return False
                        raise _BridgeError(
                            "press: effective buttons 0x{:04x}, expected "
                            "0x{:04x}".format(buttons_seen, spec["mask"])
                        )
                    return packet != ack_packet

                _buttons, observed_packet = self._poll(
                    press_read, deadline, "press"
                )
                press_info["packet"] = observed_packet
                press_info["driver_read"] = True
                press_info["changed"] = True
                self._packet = observed_packet
            press_info["elapsed_ms"] = round(
                (time.monotonic() - started) * 1000.0, 3
            )

            hold_deadline = started + spec["hold_ms"] / 1000.0
            remaining = hold_deadline - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            result["hold_elapsed_ms"] = round(
                (time.monotonic() - started) * 1000.0, 3
            )
        except PadConnectionError as exc:
            error = str(exc)
            stage = stage or "press"
            timed_out = exc.timed_out
            disconnected = True
        except _ActionTimeout as exc:
            error = str(exc)
            stage = stage or "press"
            timed_out = True
        except _BridgeError as exc:
            error = str(exc)
            stage = stage or "press"
        except Exception as exc:
            error = "{}: {}".format(type(exc).__name__, exc)
            stage = stage or "press"
        except BaseException as exc:
            error = "{}: {}".format(type(exc).__name__, exc)
            stage = stage or "press"
            fatal = exc

        if error is not None and stage == "press":
            press_info["error"] = error

        if self._connection is not None:
            release_info = self._neutralize(
                before_packet=before_packet,
                press_packet=press_info["packet"],
                expect_change=bool(
                    spec["non_neutral"] and press_ack_ok
                ),
            )
            if release_info.get("error") and error is None:
                error = release_info["error"]
                timed_out = bool(release_info.get("timed_out"))
                disconnected = bool(
                    release_info.get("disconnected", disconnected)
                )
                stage = "release"
        else:
            release_info["error"] = (
                "bridge connection lost; server clears state on disconnect"
            )
            disconnected = True

        result["release"] = release_info
        result["release_packet"] = release_info["packet"]
        result["packet"] = self._packet
        result["press_packet"] = press_info["packet"]
        result["driver_read"] = {
            "press": bool(press_info["driver_read"]),
            "release": bool(release_info["driver_read"]),
        }
        if spec["non_neutral"]:
            ok = (
                error is None
                and result["driver_read"]["press"]
                and result["driver_read"]["release"]
            )
        else:
            ok = error is None
        if not ok and error is None:
            error = "driver read evidence missing"
            stage = stage or "release"
        result["ok"] = bool(ok)
        result["error"] = error
        result["stage"] = stage
        result["timed_out"] = bool(timed_out)
        result["disconnected"] = bool(disconnected)
        if fatal is not None:
            raise fatal
        return result

    def close(self):
        """Release any held state and close the persistent connection once."""
        if self._closed:
            return
        self._closed = True
        connection = self._connection
        self._connection = None
        if connection is None:
            self._may_be_held = False
            return
        if self._may_be_held:
            try:
                connection.command(
                    build_request(COMMAND_SET_STATE, _PLAYER,
                                  0, 0, 0, 0, 0, 0, 0, 0)
                )
            except Exception:
                pass
        self._may_be_held = False
        try:
            connection.close()
        except Exception:
            pass
