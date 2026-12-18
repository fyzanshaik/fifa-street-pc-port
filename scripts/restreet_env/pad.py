#!/usr/bin/env python3
"""Bounded, single-connection controller actions for the ReStreet bridge.

Python 3.9 standard library only. The wire protocol and BridgeConnection are
loaded from scripts/gamepad-macos.py with runpy so the raw client stays in one
place. A Pad owns one persistent AF_UNIX connection. Single-pad mode verifies
that slot 1 is rejected (agent-cpu isolation); dual mode requires both slots 0
and 1 on the same bridge; human-ai mode verifies slot 0 is rejected and only
bridges slot 1. Every action always follows with an explicit neutral state,
even on timeout or error.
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
MIN_TTL_MS = 100
MAX_TTL_MS = 1500
STICK_MIN = -1.0
STICK_MAX = 1.0
TRIGGER_MIN = 0.0
TRIGGER_MAX = 1.0
_PLAYER = 0
_PLAYERS = (0, 1)
_ACTION_FIELDS = ("buttons", "hold_ms", "lx", "ly", "rx", "ry", "lt", "rt")
_ACTION_DEFAULTS = {
    "buttons": "Start",
    "hold_ms": 220,
    "lx": 0.0,
    "ly": 0.0,
    "rx": 0.0,
    "ry": 0.0,
    "lt": 0.0,
    "rt": 0.0,
}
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


def _neutral_request(player):
    return build_request(COMMAND_SET_STATE, player)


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


def _validate_ttl_ms(ttl_ms):
    if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int):
        raise ValueError("ttl_ms must be an integer number of milliseconds")
    if not MIN_TTL_MS <= ttl_ms <= MAX_TTL_MS:
        raise ValueError(
            "ttl_ms must be within {}..{}".format(MIN_TTL_MS, MAX_TTL_MS)
        )
    return ttl_ms


def _validate_player(player, dual, human_ai=False):
    if isinstance(player, bool) or not isinstance(player, int):
        raise ValueError("player must be an integer slot")
    if player not in _PLAYERS:
        raise ValueError("unknown player slot: {}".format(player))
    if human_ai:
        if player != 1:
            raise ValueError("player 0 is not allowed on a human-ai pad")
        return player
    if player == 1 and not dual:
        raise ValueError("player 1 is not allowed on a single-slot pad")
    return player


def _validate_action_dict(action, label):
    if not isinstance(action, dict):
        raise ValueError("{} action must be a dictionary".format(label))
    for key in action:
        if key not in _ACTION_DEFAULTS:
            raise ValueError(
                "{} action has unknown field: {}".format(label, key)
            )
    values = dict(_ACTION_DEFAULTS)
    values.update(action)
    return _validate_action(
        values["buttons"],
        values["hold_ms"],
        values["lx"],
        values["ly"],
        values["rx"],
        values["ry"],
        values["lt"],
        values["rt"],
    )


class Pad:
    """One persistent virtual-pad client with bounded actions."""

    def __init__(
        self,
        socket_path,
        dual=False,
        *,
        human_ai=False,
        poll_interval=0.01,
        read_timeout=1.0,
        command_timeout=2.0
    ):
        path = os.fspath(socket_path)
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ValueError("socket_path must be an absolute path")
        if not isinstance(dual, bool):
            raise ValueError("dual must be a boolean")
        if not isinstance(human_ai, bool):
            raise ValueError("human_ai must be a boolean")
        if dual and human_ai:
            raise ValueError("dual and human_ai are mutually exclusive")
        self.socket_path = path
        self.dual = dual
        self.human_ai = human_ai
        self.poll_interval = _positive_finite("poll_interval", poll_interval)
        self.read_timeout = _positive_finite("read_timeout", read_timeout)
        self.command_timeout = _positive_finite("command_timeout", command_timeout)
        self._connection = None
        self._closed = False
        self._packets = {0: None, 1: None}
        self._may_be_held = {0: False, 1: False}
        self._slot_0_rejected = False
        self._slot_1_rejected = False

        connection = BridgeConnection(path)
        try:
            if hasattr(connection, "_sock"):
                connection._sock.settimeout(self.command_timeout)
            self._connection = connection
            self._packets = self._verify_connection(connection)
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

    def _verify_connection(self, connection):
        if self.human_ai:
            try:
                status, player, _buttons, _packet = connection.command(
                    build_request(COMMAND_PING, 0)
                )
            except Exception as exc:
                raise RuntimeError(
                    "could not verify slot 0 isolation: {}".format(exc)
                ) from exc
            if player != 0 or status != 6:
                raise RuntimeError(
                    "human-ai required: slot 0 probe returned status={} "
                    "player={}".format(_status_name(status), player)
                )
            self._slot_0_rejected = True

            try:
                status, player, buttons, packet = connection.command(
                    build_request(COMMAND_PING, 1)
                )
            except Exception as exc:
                raise RuntimeError("slot 1 probe failed: {}".format(exc)) from exc
            if status != 0 or player != 1:
                raise RuntimeError(
                    "slot 1 is not bridged: status={} player={}".format(
                        _status_name(status), player
                    )
                )
            if buttons:
                try:
                    status, player, buttons, packet = connection.command(
                        _neutral_request(1)
                    )
                except Exception as exc:
                    raise RuntimeError(
                        "could not clear held buttons on slot 1: {}".format(exc)
                    ) from exc
                if status != 0 or player != 1 or buttons != 0:
                    raise RuntimeError("could not clear held buttons on slot 1")
            return {1: packet}

        if self.dual:
            packets = {}
            for player in _PLAYERS:
                try:
                    status, response_player, buttons, packet = connection.command(
                        build_request(COMMAND_PING, player)
                    )
                except Exception as exc:
                    raise RuntimeError(
                        "dual slot {} probe failed: {}".format(player, exc)
                    ) from exc
                if status != 0 or response_player != player:
                    raise RuntimeError(
                        "dual pad requires slots 0 and 1 bridged: slot {} probe "
                        "returned status={} player={}".format(
                            player, _status_name(status), response_player
                        )
                    )
                if buttons:
                    try:
                        status, response_player, buttons, packet = (
                            connection.command(_neutral_request(player))
                        )
                    except Exception as exc:
                        raise RuntimeError(
                            "could not clear held buttons on slot {}: {}".format(
                                player, exc
                            )
                        ) from exc
                    if status != 0 or response_player != player or buttons != 0:
                        raise RuntimeError(
                            "could not clear held buttons on slot {}".format(player)
                        )
                packets[player] = packet
            return packets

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
                    _neutral_request(_PLAYER)
                )
            except Exception as exc:
                raise RuntimeError(
                    "could not clear held buttons on slot 0: {}".format(exc)
                ) from exc
            if status != 0 or player != _PLAYER or buttons != 0:
                raise RuntimeError("could not clear held buttons on slot 0")
        return {0: packet}

    def _drop_connection(self):
        connection = self._connection
        self._connection = None
        self._may_be_held = {0: False, 1: False}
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

    def _check_response(
        self, response, context, expected_buttons=None, player=_PLAYER
    ):
        status, response_player, buttons, packet = response
        if status != 0:
            raise _BridgeError(
                "{}: bridge status {} ({})".format(
                    context, _status_name(status), status
                )
            )
        if response_player != player:
            raise _BridgeError(
                "{}: unexpected player {}".format(context, response_player)
            )
        if expected_buttons is not None and buttons != expected_buttons:
            raise _BridgeError(
                "{}: expected buttons 0x{:04x}, got 0x{:04x}".format(
                    context, expected_buttons, buttons
                )
            )
        return buttons, packet

    def _poll_players(self, predicates, deadline, context):
        observed = {}
        errors = {}
        pending = list(predicates)
        first_round = True
        while pending:
            if not first_round and time.monotonic() >= deadline:
                break
            first_round = False
            for player in list(pending):
                try:
                    response = self._send(build_request(COMMAND_PING, player))
                    buttons, packet = self._check_response(
                        response, context + " ping", player=player
                    )
                    if predicates[player](buttons, packet):
                        observed[player] = (buttons, packet)
                        pending.remove(player)
                except (PadConnectionError, _BridgeError) as exc:
                    errors[player] = exc
                    pending.remove(player)
                    if isinstance(exc, PadConnectionError):
                        for rest in pending:
                            errors[rest] = exc
                        pending.clear()
                        break
            if not pending:
                break
            now = time.monotonic()
            if now >= deadline:
                break
            time.sleep(min(self.poll_interval, max(0.0, deadline - now)))
        for player in pending:
            errors[player] = _ActionTimeout(
                "{} timed out waiting for driver read".format(context)
            )
        return observed, errors

    def _poll(self, predicate, deadline, context, player=_PLAYER):
        observed, errors = self._poll_players(
            {player: predicate}, deadline, context
        )
        if player in errors:
            raise errors[player]
        return observed[player]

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

    def _empty_result(self, spec=None, before_packet=None, player=None):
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
            "player": player,
            "slot_1_rejected": self._slot_1_rejected,
            "packet": self._packets.get(player) if player in _PLAYERS else None,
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

    def _failure(
        self, error, stage, timed_out=False, disconnected=False, player=None
    ):
        result = self._empty_result(player=player)
        result["error"] = str(error)
        result["stage"] = stage
        result["timed_out"] = bool(timed_out)
        result["disconnected"] = bool(disconnected)
        return result

    def _record_failure(
        self,
        result,
        stage,
        error,
        timed_out=False,
        disconnected=False,
        press_stage=False,
    ):
        message = str(error)
        result["error"] = message
        result["stage"] = stage
        result["timed_out"] = bool(timed_out)
        result["disconnected"] = bool(disconnected)
        if press_stage:
            result["press"]["error"] = message

    def _neutralize_many(self, targets):
        started = time.monotonic()
        infos = {
            player: self._stage_info(with_faults=True)
            for player in targets
        }
        acks = {}
        if self._connection is None:
            for player in targets:
                infos[player]["error"] = "bridge connection is not available"
            elapsed = round((time.monotonic() - started) * 1000.0, 3)
            for info in infos.values():
                info["elapsed_ms"] = elapsed
            return infos
        try:
            for player in targets:
                info = infos[player]
                try:
                    response = self._send(_neutral_request(player))
                    _buttons, ack_packet = self._check_response(
                        response, "release", expected_buttons=0, player=player
                    )
                    self._may_be_held[player] = False
                    info["ack_packet"] = ack_packet
                    self._packets[player] = ack_packet
                    acks[player] = ack_packet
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

            predicates = {}
            for player, target in targets.items():
                if not target["expect_change"] or player not in acks:
                    continue
                baseline = (
                    target["press_packet"]
                    if target["press_packet"] is not None
                    else acks[player]
                )

                def make_released(baseline=baseline):
                    def released(buttons_seen, packet):
                        if buttons_seen != 0:
                            raise _BridgeError(
                                "release: effective buttons 0x{:04x}".format(
                                    buttons_seen
                                )
                            )
                        return packet != baseline

                    return released

                predicates[player] = make_released()
            if predicates:
                deadline = time.monotonic() + self.read_timeout
                observed, errors = self._poll_players(
                    predicates, deadline, "release"
                )
                for player, (_buttons, observed_packet) in observed.items():
                    info = infos[player]
                    info["packet"] = observed_packet
                    info["driver_read"] = True
                    info["changed"] = True
                    self._packets[player] = observed_packet
                for player, exc in errors.items():
                    info = infos[player]
                    info["error"] = str(exc)
                    if (
                        isinstance(exc, _ActionTimeout)
                        or getattr(exc, "timed_out", False)
                    ):
                        info["timed_out"] = True
                    if isinstance(exc, PadConnectionError):
                        info["disconnected"] = True
        finally:
            elapsed = round((time.monotonic() - started) * 1000.0, 3)
            for info in infos.values():
                info["elapsed_ms"] = elapsed
        return infos

    def _execute(self, entries, hold_ms):
        results = {
            player: self._empty_result(spec, player=player)
            for player, spec in entries
        }
        press_ack_ok = {player: False for player, _spec in entries}
        fatal = None
        current_stage = "precheck"
        try:
            aborted = False
            for player, _spec in entries:
                result = results[player]
                try:
                    response = self._send(build_request(COMMAND_PING, player))
                    buttons_now, before_packet = self._check_response(
                        response, "precheck", player=player
                    )
                    if buttons_now != 0:
                        raise _BridgeError(
                            "precheck: pad is not neutral (buttons 0x{:04x})".format(
                                buttons_now
                            )
                        )
                    self._packets[player] = before_packet
                    result["before_packet"] = before_packet
                except PadConnectionError as exc:
                    self._record_failure(
                        result,
                        "precheck",
                        exc,
                        timed_out=exc.timed_out,
                        disconnected=True,
                    )
                    aborted = True
                except _ActionTimeout as exc:
                    self._record_failure(result, "precheck", exc, timed_out=True)
                    aborted = True
                except _BridgeError as exc:
                    self._record_failure(result, "precheck", exc)
                    aborted = True
                except Exception as exc:
                    self._record_failure(
                        result,
                        "precheck",
                        "{}: {}".format(type(exc).__name__, exc),
                    )
                    aborted = True

            if aborted:
                for player, _spec in entries:
                    result = results[player]
                    if result["error"] is None:
                        result["error"] = "precheck aborted"
                        result["stage"] = "precheck"
            else:
                current_stage = "press"
                started = time.monotonic()
                hold_deadline = started + hold_ms / 1000.0
                for player, spec in entries:
                    result = results[player]
                    if player == 1 and len(entries) == 2 and (
                        not press_ack_ok[0] or time.monotonic() >= hold_deadline
                    ):
                        self._record_failure(
                            result, "press", "paired press aborted", press_stage=True
                        )
                        break
                    raw = spec["raw"]
                    request = build_request(
                        COMMAND_SET_STATE,
                        player,
                        spec["mask"],
                        raw["lt"],
                        raw["rt"],
                        raw["lx"],
                        raw["ly"],
                        raw["rx"],
                        raw["ry"],
                        spec["hold_ms"],
                    )
                    self._may_be_held[player] = True
                    try:
                        response = self._send(request)
                        _buttons_acked, ack_packet = self._check_response(
                            response,
                            "press",
                            expected_buttons=spec["mask"],
                            player=player,
                        )
                        press_ack_ok[player] = True
                        result["press"]["ack_packet"] = ack_packet
                        self._packets[player] = ack_packet
                    except PadConnectionError as exc:
                        self._record_failure(
                            result,
                            "press",
                            exc,
                            timed_out=exc.timed_out,
                            disconnected=True,
                            press_stage=True,
                        )
                    except _ActionTimeout as exc:
                        self._record_failure(
                            result, "press", exc, timed_out=True, press_stage=True
                        )
                    except _BridgeError as exc:
                        self._record_failure(
                            result, "press", exc, press_stage=True
                        )
                    except Exception as exc:
                        self._record_failure(
                            result,
                            "press",
                            "{}: {}".format(type(exc).__name__, exc),
                            press_stage=True,
                        )

                press_deadline = min(
                    hold_deadline, time.monotonic() + self.read_timeout
                )
                predicates = {}
                for player, spec in entries:
                    if not spec["non_neutral"] or not press_ack_ok[player]:
                        continue
                    ack_packet = results[player]["press"]["ack_packet"]

                    def make_press_read(spec=spec, ack_packet=ack_packet):
                        def press_read(buttons_seen, packet):
                            if buttons_seen != spec["mask"]:
                                if (
                                    buttons_seen == 0
                                    and time.monotonic() >= hold_deadline
                                ):
                                    return False
                                raise _BridgeError(
                                    "press: effective buttons 0x{:04x}, expected "
                                    "0x{:04x}".format(buttons_seen, spec["mask"])
                                )
                            return packet != ack_packet

                        return press_read

                    predicates[player] = make_press_read()
                if predicates:
                    observed, errors = self._poll_players(
                        predicates, press_deadline, "press"
                    )
                    for player, (_buttons, observed_packet) in observed.items():
                        result = results[player]
                        result["press"]["packet"] = observed_packet
                        result["press"]["driver_read"] = True
                        result["press"]["changed"] = True
                        self._packets[player] = observed_packet
                    for player, exc in errors.items():
                        result = results[player]
                        if result["error"] is None:
                            self._record_failure(
                                result,
                                "press",
                                exc,
                                timed_out=(
                                    isinstance(exc, _ActionTimeout)
                                    or getattr(exc, "timed_out", False)
                                ),
                                disconnected=isinstance(exc, PadConnectionError),
                                press_stage=True,
                            )
                now = time.monotonic()
                for player, _spec in entries:
                    result = results[player]
                    if result["stage"] != "press":
                        result["press"]["elapsed_ms"] = round(
                            (now - started) * 1000.0, 3
                        )
                if all(results[player]["error"] is None for player, _ in entries):
                    remaining = hold_deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(remaining)
                    hold_elapsed = round(
                        (time.monotonic() - started) * 1000.0, 3
                    )
                    for player, _spec in entries:
                        results[player]["hold_elapsed_ms"] = hold_elapsed
        except BaseException as exc:
            fatal = exc
            for player, _spec in entries:
                result = results[player]
                if result["error"] is None:
                    result["error"] = "{}: {}".format(type(exc).__name__, exc)
                    result["stage"] = current_stage
                    if current_stage == "press":
                        result["press"]["error"] = result["error"]

        if self._connection is not None:
            targets = {
                player: {
                    "press_packet": results[player]["press"]["packet"],
                    "expect_change": bool(
                        spec["non_neutral"] and press_ack_ok[player]
                    ),
                }
                for player, spec in entries
            }
            infos = self._neutralize_many(targets)
            for player, _spec in entries:
                results[player]["release"] = infos[player]
        else:
            for player, _spec in entries:
                result = results[player]
                result["release"]["error"] = (
                    "bridge connection lost; server clears state on disconnect"
                )
                result["disconnected"] = True

        for player, spec in entries:
            result = results[player]
            release_info = result["release"]
            if release_info.get("error") and result["error"] is None:
                result["error"] = release_info["error"]
                result["timed_out"] = bool(release_info.get("timed_out"))
                result["disconnected"] = bool(
                    release_info.get("disconnected", result["disconnected"])
                )
                result["stage"] = "release"
            result["release_packet"] = release_info["packet"]
            result["packet"] = self._packets[player]
            result["press_packet"] = result["press"]["packet"]
            result["driver_read"] = {
                "press": bool(result["press"]["driver_read"]),
                "release": bool(release_info["driver_read"]),
            }
            if spec["non_neutral"]:
                ok = (
                    result["error"] is None
                    and result["driver_read"]["press"]
                    and result["driver_read"]["release"]
                )
            else:
                ok = result["error"] is None
            if not ok and result["error"] is None:
                result["error"] = "driver read evidence missing"
                result["stage"] = result["stage"] or "release"
            result["ok"] = bool(ok)
        if fatal is not None:
            raise fatal
        return results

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
        player=0,
    ):
        """Press one bounded controller state, hold it, then release to neutral."""
        try:
            spec = _validate_action(
                buttons, hold_ms, lx, ly, rx, ry, lt, rt
            )
            player = _validate_player(player, self.dual, self.human_ai)
        except ValueError as exc:
            safe_player = (
                player
                if isinstance(player, int) and not isinstance(player, bool)
                else None
            )
            return self._failure(str(exc), "validation", player=safe_player)
        if self._closed:
            return self._failure("pad is closed", "closed", player=player)
        if self._connection is None:
            return self._failure(
                "bridge connection is not available",
                "connection",
                disconnected=True,
                player=player,
            )
        return self._execute([(player, spec)], spec["hold_ms"])[player]

    def _pair_failure(self, message, stage, timed_out=False, disconnected=False):
        return {
            "ok": False,
            "first": self._failure(
                message,
                stage,
                timed_out=timed_out,
                disconnected=disconnected,
                player=0,
            ),
            "second": self._failure(
                message,
                stage,
                timed_out=timed_out,
                disconnected=disconnected,
                player=1,
            ),
            "hold_elapsed_ms": None,
            "error": message,
        }

    def act_pair(self, first, second):
        """Press slot 0 and slot 1 together for one shared bounded hold."""
        errors = []
        first_spec = None
        second_spec = None
        try:
            first_spec = _validate_action_dict(first, "first")
        except ValueError as exc:
            errors.append(str(exc))
        try:
            second_spec = _validate_action_dict(second, "second")
        except ValueError as exc:
            errors.append(str(exc))
        if errors:
            return self._pair_failure("; ".join(errors), "validation")
        if first_spec["hold_ms"] != second_spec["hold_ms"]:
            return self._pair_failure(
                "act_pair requires equal hold_ms", "validation"
            )
        if not self.dual:
            return self._pair_failure(
                "act_pair requires a dual pad", "validation"
            )
        if self._closed:
            return self._pair_failure("pad is closed", "closed")
        if self._connection is None:
            return self._pair_failure(
                "bridge connection is not available",
                "connection",
                disconnected=True,
            )
        results = self._execute(
            [(0, first_spec), (1, second_spec)], first_spec["hold_ms"]
        )
        first_result = results[0]
        second_result = results[1]
        errors = []
        for player, result in ((0, first_result), (1, second_result)):
            if result["error"] is not None:
                errors.append("player {}: {}".format(player, result["error"]))
        error = "; ".join(errors) if errors else None
        ok = first_result["ok"] and second_result["ok"] and error is None
        return {
            "ok": bool(ok),
            "first": first_result,
            "second": second_result,
            "hold_elapsed_ms": first_result["hold_elapsed_ms"],
            "error": error,
        }

    def _stream_failure(self, message, ttl_ms):
        ttl_value = (
            ttl_ms
            if isinstance(ttl_ms, int) and not isinstance(ttl_ms, bool)
            else None
        )

        def side():
            return {"ack_packet": None, "packet": None, "ttl_ms": ttl_value}

        return {
            "ok": False,
            "first": side(),
            "second": side(),
            "error": message,
        }

    def stream_pair(self, first, second, ttl_ms=350, timeout=None):
        """Send lease-refreshed slot 0 and slot 1 states without a neutral release."""
        errors = []
        first_spec = second_spec = None
        try:
            first_spec = _validate_action_dict(first, "first")
        except ValueError as exc:
            errors.append(str(exc))
        try:
            second_spec = _validate_action_dict(second, "second")
        except ValueError as exc:
            errors.append(str(exc))
        try:
            ttl_ms = _validate_ttl_ms(ttl_ms)
        except ValueError as exc:
            errors.append(str(exc))
        validated_timeout = timeout
        if timeout is not None:
            try:
                validated_timeout = _positive_finite("timeout", timeout)
            except ValueError as exc:
                errors.append(str(exc))
        if errors:
            return self._stream_failure("; ".join(errors), ttl_ms)
        if not self.dual:
            return self._stream_failure(
                "stream_pair requires a dual pad", ttl_ms
            )
        if self._closed:
            return self._stream_failure("pad is closed", ttl_ms)
        if self._connection is None:
            return self._stream_failure(
                "bridge connection is not available", ttl_ms
            )
        result = {
            "ok": False,
            "first": {"ack_packet": None, "packet": None, "ttl_ms": ttl_ms},
            "second": {"ack_packet": None, "packet": None, "ttl_ms": ttl_ms},
            "error": None,
        }
        try:
            for player, spec, key in (
                (0, first_spec, "first"),
                (1, second_spec, "second"),
            ):
                raw = spec["raw"]
                request = build_request(
                    COMMAND_SET_STATE,
                    player,
                    spec["mask"],
                    raw["lt"],
                    raw["rt"],
                    raw["lx"],
                    raw["ly"],
                    raw["rx"],
                    raw["ry"],
                    ttl_ms,
                )
                self._may_be_held[player] = bool(spec["non_neutral"])
                response = self._send(request)
                _buttons, ack_packet = self._check_response(
                    response,
                    "stream",
                    expected_buttons=spec["mask"],
                    player=player,
                )
                self._packets[player] = ack_packet
                result[key]["ack_packet"] = ack_packet
                result[key]["packet"] = ack_packet
        except (PadConnectionError, _BridgeError) as exc:
            result["error"] = str(exc)
        except Exception as exc:
            result["error"] = "{}: {}".format(type(exc).__name__, exc)
        if result["error"] is not None:
            try:
                self.release_all(timeout=validated_timeout)
            except Exception:
                pass
            return result
        result["ok"] = True
        return result

    def _stream_one_failure(self, message, ttl_ms, player):
        ttl_value = (
            ttl_ms
            if isinstance(ttl_ms, int) and not isinstance(ttl_ms, bool)
            else None
        )
        player_value = (
            player
            if isinstance(player, int) and not isinstance(player, bool)
            else None
        )
        return {
            "ok": False,
            "player": player_value,
            "ack_packet": None,
            "packet": None,
            "ttl_ms": ttl_value,
            "error": message,
        }

    def stream_one(self, action, ttl_ms=350, player=1, timeout=None):
        """Send a lease-refreshed state for one bridged slot."""
        errors = []
        spec = None
        try:
            spec = _validate_action_dict(action, "stream")
        except ValueError as exc:
            errors.append(str(exc))
        try:
            ttl_ms = _validate_ttl_ms(ttl_ms)
        except ValueError as exc:
            errors.append(str(exc))
        validated_timeout = timeout
        if timeout is not None:
            try:
                validated_timeout = _positive_finite("timeout", timeout)
            except ValueError as exc:
                errors.append(str(exc))
        try:
            player = _validate_player(player, self.dual, self.human_ai)
        except ValueError as exc:
            errors.append(str(exc))
        if errors:
            return self._stream_one_failure("; ".join(errors), ttl_ms, player)
        if self._closed:
            return self._stream_one_failure("pad is closed", ttl_ms, player)
        if self._connection is None:
            return self._stream_one_failure(
                "bridge connection is not available", ttl_ms, player
            )
        result = {
            "ok": False,
            "player": player,
            "ack_packet": None,
            "packet": None,
            "ttl_ms": ttl_ms,
            "error": None,
        }
        try:
            raw = spec["raw"]
            request = build_request(
                COMMAND_SET_STATE,
                player,
                spec["mask"],
                raw["lt"],
                raw["rt"],
                raw["lx"],
                raw["ly"],
                raw["rx"],
                raw["ry"],
                ttl_ms,
            )
            self._may_be_held[player] = bool(spec["non_neutral"])
            response = self._send(request)
            _buttons, ack_packet = self._check_response(
                response,
                "stream",
                expected_buttons=spec["mask"],
                player=player,
            )
            self._packets[player] = ack_packet
            result["ack_packet"] = ack_packet
            result["packet"] = ack_packet
        except (PadConnectionError, _BridgeError) as exc:
            result["error"] = str(exc)
        except Exception as exc:
            result["error"] = "{}: {}".format(type(exc).__name__, exc)
        if result["error"] is not None:
            try:
                self.release_all(timeout=validated_timeout)
            except Exception:
                pass
            return result
        result["ok"] = True
        return result

    def _release_side(self, player):
        return {
            "player": player,
            "ok": False,
            "ack_packet": None,
            "packet": None,
            "driver_read": False,
            "changed": False,
            "error": None,
        }

    def release_all(self, timeout=None):
        """Send explicit neutral states and confirm ack plus neutral GET."""
        if self.human_ai:
            sides = {1: self._release_side(1)}
        else:
            sides = {0: self._release_side(0)}
            if self.dual:
                sides[1] = self._release_side(1)
        result = {
            "ok": False,
            "first": sides.get(0),
            "second": sides.get(1),
            "error": None,
        }
        try:
            wait = (
                self.read_timeout
                if timeout is None
                else _positive_finite("timeout", timeout)
            )
        except ValueError as exc:
            message = str(exc)
            result["error"] = message
            for side in sides.values():
                side["error"] = message
            return result
        if self._closed:
            message = "pad is closed"
            result["error"] = message
            for side in sides.values():
                side["error"] = message
            return result
        if self._connection is None:
            message = "bridge connection is not available"
            result["error"] = message
            for side in sides.values():
                side["error"] = message
            return result
        acks = {}
        for player, side in sides.items():
            try:
                response = self._send(_neutral_request(player))
                _buttons, ack_packet = self._check_response(
                    response,
                    "release",
                    expected_buttons=0,
                    player=player,
                )
                self._may_be_held[player] = False
                self._packets[player] = ack_packet
                side["ack_packet"] = ack_packet
                side["packet"] = ack_packet
                acks[player] = ack_packet
            except PadConnectionError as exc:
                side["error"] = str(exc)
            except _BridgeError as exc:
                side["error"] = str(exc)
            except Exception as exc:
                side["error"] = "{}: {}".format(type(exc).__name__, exc)
        confirmed = set()
        if acks:
            predicates = {}

            def make_neutral_read():
                def neutral_read(buttons_seen, _packet):
                    if buttons_seen != 0:
                        raise _BridgeError(
                            "release: effective buttons 0x{:04x}".format(
                                buttons_seen
                            )
                        )
                    return True

                return neutral_read

            for player in acks:
                predicates[player] = make_neutral_read()
            deadline = time.monotonic() + wait
            observed, errors = self._poll_players(
                predicates, deadline, "release"
            )
            for player, (_buttons, packet) in observed.items():
                side = sides[player]
                side["packet"] = packet
                side["changed"] = packet != acks[player]
                side["driver_read"] = side["changed"]
                self._packets[player] = packet
                confirmed.add(player)
            for player, exc in errors.items():
                sides[player]["error"] = str(exc)
        messages = []
        for player, side in sides.items():
            side["ok"] = (
                side["error"] is None
                and player in acks
                and player in confirmed
            )
            if not side["ok"]:
                if side["error"] is None:
                    side["error"] = "neutral state not confirmed"
                messages.append("player {}: {}".format(player, side["error"]))
        result["ok"] = all(side["ok"] for side in sides.values())
        result["error"] = "; ".join(messages) if messages else None
        return result

    def close(self):
        """Release any held state and close the persistent connection once."""
        if self._closed:
            return
        self._closed = True
        connection = self._connection
        self._connection = None
        if connection is None:
            if self.human_ai:
                self._may_be_held[1] = False
            else:
                self._may_be_held = {0: False, 1: False}
            return
        players = (1,) if self.human_ai else _PLAYERS
        for player in players:
            if not self._may_be_held[player]:
                continue
            try:
                connection.command(_neutral_request(player))
            except Exception:
                pass
        if self.human_ai:
            self._may_be_held[1] = False
        else:
            self._may_be_held = {0: False, 1: False}
        try:
            connection.close()
        except Exception:
            pass
