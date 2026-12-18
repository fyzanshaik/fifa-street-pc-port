"""Deterministic, zero-AI match provisioning for isolated ReStreet sessions.

Drives a fresh FIFA Street session through the offline menu route using
frame-verified button pulses, then gates completion on the authoritative pitch
telemetry ring. Only standard-library Python is used.
"""

import math
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

from . import pitch as P
from . import session as S

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_IMAGE_PIXELS = 8_000_000
GRID_COLS = 16
GRID_ROWS = 9
MODES = ("ai-vs-ai", "ai-vs-cpu")
MATCH_TYPES = ("five-a-side", "custom-2min")
START_SCREENS = ("boot", "title", "autosave", "main_menu")
DEFAULT_HOLD_MS = 160
KICKOFF_HOLD_MS = 160
KICKOFF_GRACE_S = 2.0


class ProvisionError(RuntimeError):
    def __init__(self, code, detail=None):
        super().__init__(code if detail is None else f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass
class ProvisionConfig:
    mode: str = "ai-vs-cpu"
    match_type: str = "five-a-side"
    identical_teams: bool = True
    away_team_offset: int = 0
    kickoff: bool = False
    start_screen: str = "boot"
    require_dual: bool = False
    max_steps: int = 64
    max_retries: int = 3
    timeout_s: float = 180.0
    step_timeout_s: float = 6.5
    settle_timeout_s: float = 2.5
    ready_timeout_s: float = 45.0
    kickoff_grace_s: float = KICKOFF_GRACE_S
    kickoff_wait_s: float = 10.0
    poll_interval_s: float = 0.15

    @property
    def effective_away_offset(self):
        if self.away_team_offset > 0:
            return self.away_team_offset
        if self.identical_teams:
            return 0
        return 1

    @property
    def effective_identical(self):
        return self.effective_away_offset == 0

    def validate(self):
        if self.mode not in MODES:
            raise ProvisionError("invalid_mode", str(self.mode))
        if self.match_type not in MATCH_TYPES:
            raise ProvisionError("invalid_match_type", str(self.match_type))
        if self.start_screen not in START_SCREENS:
            raise ProvisionError("invalid_start_screen", str(self.start_screen))
        offset = self.away_team_offset
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 20:
            raise ProvisionError("invalid_away_team_offset")
        if isinstance(self.max_steps, bool) or not isinstance(self.max_steps, int) or self.max_steps < 1:
            raise ProvisionError("invalid_max_steps")
        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int) or self.max_retries < 0:
            raise ProvisionError("invalid_max_retries")
        for name in ("timeout_s", "step_timeout_s", "settle_timeout_s",
                     "ready_timeout_s", "kickoff_grace_s", "kickoff_wait_s",
                     "poll_interval_s"):
            value = getattr(self, name)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(float(value)) or value <= 0):
                raise ProvisionError("invalid_" + name)
        return self


def _paeth(a, b, c):
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_rgb(data):
    """Decode an 8-bit RGB non-interlaced PNG into (width, height, rgb)."""
    if not isinstance(data, (bytes, bytearray)):
        return None
    if not bytes(data[:8]) == PNG_SIGNATURE:
        return None
    pos = len(PNG_SIGNATURE)
    width = height = None
    idat = bytearray()
    while pos + 12 <= len(data):
        length = struct.unpack_from(">I", data, pos)[0]
        kind = bytes(data[pos + 4:pos + 8])
        start = pos + 8
        end = start + length
        if end + 4 > len(data):
            return None
        chunk = bytes(data[start:end])
        pos = end + 4
        if kind == b"IHDR":
            if length != 13:
                return None
            (width, height, bit_depth, color_type, compression,
             filter_method, interlace) = struct.unpack(">IIBBBBB", chunk)
            if (width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS
                    or bit_depth != 8 or color_type != 2 or compression != 0
                    or filter_method != 0 or interlace != 0):
                return None
        elif kind == b"IDAT":
            if width is None:
                return None
            idat.extend(chunk)
        elif kind == b"IEND":
            break
    if width is None or not idat:
        return None
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    row_bytes = width * 3
    if len(raw) != (row_bytes + 1) * height:
        return None
    rgb = bytearray(height * row_bytes)
    previous = bytearray(row_bytes)
    for y in range(height):
        base = y * (row_bytes + 1)
        filter_type = raw[base]
        row = bytearray(raw[base + 1:base + 1 + row_bytes])
        if filter_type == 0:
            pass
        elif filter_type == 1:
            for i in range(3, row_bytes):
                row[i] = (row[i] + row[i - 3]) & 0xFF
        elif filter_type == 2:
            for i in range(row_bytes):
                row[i] = (row[i] + previous[i]) & 0xFF
        elif filter_type == 3:
            for i in range(row_bytes):
                left = row[i - 3] if i >= 3 else 0
                row[i] = (row[i] + ((left + previous[i]) >> 1)) & 0xFF
        elif filter_type == 4:
            for i in range(row_bytes):
                left = row[i - 3] if i >= 3 else 0
                up = previous[i]
                up_left = previous[i - 3] if i >= 3 else 0
                row[i] = (row[i] + _paeth(left, up, up_left)) & 0xFF
        else:
            return None
        rgb[y * row_bytes:(y + 1) * row_bytes] = row
        previous = row
    return width, height, bytes(rgb)


def _coarse_grid_hash(width, height, rgb, x_range=(0.0, 1.0), y_range=(0.0, 1.0)):
    x_start = int(width * x_range[0])
    x_end = min(width, max(x_start + 1, int(width * x_range[1])))
    y_start = int(height * y_range[0])
    y_end = min(height, max(y_start + 1, int(height * y_range[1])))
    region_w = x_end - x_start
    region_h = y_end - y_start
    acc = 0xCBF29CE484222325
    for gy in range(GRID_ROWS):
        y0 = y_start + gy * region_h // GRID_ROWS
        y1 = max(y0 + 1, y_start + (gy + 1) * region_h // GRID_ROWS)
        ys = (
            min(y_end - 1, y0),
            min(y_end - 1, (y0 + y1 - 1) // 2),
            min(y_end - 1, max(y0, y1 - 1)),
        )
        for gx in range(GRID_COLS):
            x0 = x_start + gx * region_w // GRID_COLS
            x1 = max(x0 + 1, x_start + (gx + 1) * region_w // GRID_COLS)
            xs = (
                min(x_end - 1, x0),
                min(x_end - 1, (x0 + x1 - 1) // 2),
                min(x_end - 1, max(x0, x1 - 1)),
            )
            red = green = blue = 0
            for yy in ys:
                row_base = yy * width * 3
                for xx in xs:
                    index = row_base + xx * 3
                    red += rgb[index]
                    green += rgb[index + 1]
                    blue += rgb[index + 2]
            r4 = (red // 9) >> 4
            g4 = (green // 9) >> 4
            b4 = (blue // 9) >> 4
            for value in (r4, g4, b4):
                acc = ((acc ^ value) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return f"{acc:016x}"


def _sample_thumbnail(width, height, rgb):
    """Return 16x9 RGB cell averages for blink/shimmer-resistant screen diffing."""
    cells = []
    for gy in range(GRID_ROWS):
        y = min(height - 1, int((gy + 0.5) * height / GRID_ROWS))
        row_base = y * width * 3
        for gx in range(GRID_COLS):
            x = min(width - 1, int((gx + 0.5) * width / GRID_COLS))
            idx = row_base + x * 3
            cells.append((rgb[idx], rgb[idx + 1], rgb[idx + 2]))
    return tuple(cells)


def _thumbnail_diff(a, b):
    if not a or not b or len(a) != len(b):
        return 255.0, 255.0
    total = 0.0
    max_cell = 0.0
    for ca, cb in zip(a, b):
        d = (abs(ca[0] - cb[0]) + abs(ca[1] - cb[1]) + abs(ca[2] - cb[2])) / 3.0
        total += d
        if d > max_cell:
            max_cell = d
    return total / len(a), max_cell


def _signatures_match(sig_a, sig_b, *, major_change=False):
    """True when two observations represent the same screen (ignoring blink/shimmer)."""
    if sig_a is None or sig_b is None:
        return False
    ta = sig_a.get("thumbnail") if isinstance(sig_a, dict) else None
    tb = sig_b.get("thumbnail") if isinstance(sig_b, dict) else None
    if ta is not None and tb is not None:
        mean_d, max_d = _thumbnail_diff(ta, tb)
        if major_change:
            return mean_d < 8.5
        return mean_d < 3.5 and max_d < 26.0
    va = sig_a.get("signature") if isinstance(sig_a, dict) else sig_a
    vb = sig_b.get("signature") if isinstance(sig_b, dict) else sig_b
    return va == vb


def _detect_ea_offline_banner(width, height, rgb):
    """True when the top-right 'NOT CONNECTED TO EA SERVERS' red menu banner is visible."""
    if width < 64 or height < 36:
        return None
    x0, x1 = int(width * 0.78), int(width * 0.96)
    y0, y1 = int(height * 0.075), int(height * 0.135)
    r = g = b = n = 0
    for y in range(y0, y1, 2):
        row_base = y * width * 3
        for x in range(x0, x1, 2):
            idx = row_base + x * 3
            r += rgb[idx]
            g += rgb[idx + 1]
            b += rgb[idx + 2]
            n += 1
    if n == 0:
        return None
    mr, mg, mb = r / n, g / n, b / n
    return bool(mr > 70.0 and (mr - mg) > 20.0 and (mr - mb) > 20.0)


def frame_signature(observation):
    """Return checksum plus coarse whole-frame and centre-ROI perceptual hashes."""
    result = {
        "ok": False, "checksum": None, "grid_hash": None,
        "roi_hash": None, "signature": None, "thumbnail": None,
        "ea_offline_banner": None,
    }
    if not isinstance(observation, dict) or observation.get("ok") is False:
        return result
    checksum = observation.get("checksum")
    if checksum is not None:
        result["checksum"] = str(checksum)
    image_path = observation.get("image_path")
    if isinstance(image_path, (str, bytes, Path)):
        try:
            raw = Path(image_path).read_bytes()
        except (OSError, TypeError, ValueError):
            raw = None
        if raw is not None:
            decoded = decode_png_rgb(raw)
            if decoded is not None:
                width, height, rgb = decoded
                result["grid_hash"] = _coarse_grid_hash(width, height, rgb)
                result["roi_hash"] = _coarse_grid_hash(
                    width, height, rgb, (0.25, 0.75), (0.25, 0.75))
                result["thumbnail"] = _sample_thumbnail(width, height, rgb)
                result["ea_offline_banner"] = _detect_ea_offline_banner(width, height, rgb)
    parts = []
    if result["grid_hash"] is not None:
        parts.append("g:" + result["grid_hash"])
    if result["roi_hash"] is not None:
        parts.append("r:" + result["roi_hash"])
    if not parts and result["checksum"] is not None:
        parts.append(result["checksum"])
    if parts:
        result["signature"] = "|".join(parts)
        result["ok"] = True
    return result


class SessionDriver:
    """Transport contract implemented by live sessions and deterministic mocks."""
    dual = False
    telemetry = True
    session_id = None

    def observe(self, after=-1, timeout=3.0):
        raise NotImplementedError

    def act(self, player, buttons, hold_ms=DEFAULT_HOLD_MS):
        raise NotImplementedError

    def pair(self, first, second):
        raise NotImplementedError

    def release_all(self):
        raise NotImplementedError

    def read_pitch(self, after=0):
        raise NotImplementedError

    def close(self):
        pass


class LiveSessionDriver(SessionDriver):
    def __init__(self, session_id):
        self.session_id = S.validate_session_id(session_id)
        directory, meta, socket_path = S.control_socket_path(self.session_id)
        self.directory = directory
        self.meta = meta
        self.socket_path = socket_path
        self.dual = meta.get("dual") is True
        self.telemetry = meta.get("telemetry") is True
        self.frames = directory / "frames"
        self.pitch_path = directory / S.PITCH_FILE_NAME

    def observe(self, after=-1, timeout=3.0):
        from .observation import observe
        return observe(self.frames, after=after, timeout=timeout)

    def _request(self, payload, timeout):
        try:
            return S.send_control_request(self.socket_path, payload, timeout=timeout)
        except S.SessionError as exc:
            return {"ok": False, "error": str(exc)}

    def act(self, player, buttons, hold_ms=DEFAULT_HOLD_MS):
        try:
            player = S.validate_player(player)
            if player != 0 and not self.dual:
                return {"ok": False, "error": "player 1 requires a dual session"}
            fields = S.normalize_action_fields({
                "buttons": buttons, "hold_ms": hold_ms})
            S.require_live_metadata(self.meta, hold_ms=fields["hold_ms"])
        except S.SessionError as exc:
            return {"ok": False, "error": str(exc)}
        return self._request(
            {"cmd": "act", "player": player, **fields},
            timeout=max(5.0, fields["hold_ms"] / 1000.0 + 10.0))

    def pair(self, first, second):
        try:
            if not self.dual:
                return {"ok": False, "error": "pair requires a dual session"}
            first_fields, second_fields = S.normalize_pair_fields(first, second)
            S.require_live_metadata(
                self.meta, hold_ms=first_fields["hold_ms"])
        except S.SessionError as exc:
            return {"ok": False, "error": str(exc)}
        return self._request(
            {"cmd": "pair", "first": first_fields, "second": second_fields},
            timeout=max(5.0, first_fields["hold_ms"] / 1000.0 + 10.0))

    def release_all(self):
        return self._request({"cmd": "release_all"}, timeout=5.0)

    def read_pitch(self, after=0):
        if not self.telemetry:
            return {"ok": False, "error": "telemetry_unavailable"}
        return P.read(self.pitch_path, after=after)


@dataclass(frozen=True)
class MenuStep:
    name: str
    kind: str = "act"
    player: int = 0
    buttons: str = "A"
    second_buttons: str = "A"
    hold_ms: int = DEFAULT_HOLD_MS
    require_stable: bool = True
    decline_save: bool = False


def build_recipe(config, start_screen=None):
    screen = config.start_screen if start_screen is None else start_screen
    steps = []

    def act(name, player=0, buttons="A", **kwargs):
        steps.append(MenuStep(name=name, player=player, buttons=buttons, **kwargs))

    def pair(name, **kwargs):
        steps.append(MenuStep(name=name, kind="pair", **kwargs))

    if screen in ("boot", "title"):
        act("title_start", buttons="Start")
    if screen in ("boot", "title", "autosave"):
        act("autosave_ack", buttons="A")
    act("hit_the_streets", buttons="A")
    if config.match_type == "five-a-side":
        act("select_five_a_side", buttons="A")
    else:
        act("move_to_custom_match", buttons="DPadUp")
        act("confirm_custom_match", buttons="A")
        act("select_slot_1", buttons="A")
        act("confirm_custom_settings", buttons="A")
        act("decline_save_custom_match", buttons="B", decline_save=True)
    if config.mode == "ai-vs-ai":
        act("assign_away_pad_right", player=1, buttons="DPadRight")
    act("confirm_sides", buttons="A")
    offset = config.effective_away_offset
    if config.mode == "ai-vs-ai":
        pair("select_leagues", buttons="A", second_buttons="A")
        for index in range(offset):
            act(f"move_away_club_{index + 1}", player=1, buttons="DPadRight")
        pair("confirm_clubs", buttons="A", second_buttons="A")
    else:
        act("select_home_league", buttons="A")
        act("select_home_club", buttons="A")
        act("select_away_league", buttons="A")
        for index in range(offset):
            act(f"move_away_club_{index + 1}", player=0, buttons="DPadRight")
        act("select_away_club", buttons="A")
    act("dismiss_tutorial", buttons="A")
    act("kick_off", buttons="A", require_stable=False)
    return steps


def infer_home_attack(sample):
    xs = {0: [], 1: []}
    for row in sample.get("players") or ():
        try:
            _slot, team, x, _y, _z = row
            team = int(team)
            if team in xs:
                xs[team].append(float(x))
        except (TypeError, ValueError):
            continue
    if not xs[0] or not xs[1]:
        return None
    home = sum(xs[0]) / len(xs[0])
    away = sum(xs[1]) / len(xs[1])
    if abs(home - away) < 10.0:
        return None
    return "left" if home < away else "right"


def kicking_pad_from_sample(sample):
    players = sample.get("players") or ()
    ball = sample.get("ball")
    if isinstance(ball, (list, tuple)) and len(ball) >= 3 and players:
        bx = float(ball[0])
        bz = float(ball[2])
        best_team = None
        best_distance = None
        for row in players:
            try:
                _slot, team, x, _y, z = row
                team = int(team)
                distance = (float(x) - bx) ** 2 + (float(z) - bz) ** 2
            except (TypeError, ValueError):
                continue
            if team not in (0, 1):
                continue
            if best_distance is None or distance < best_distance:
                best_distance = distance
                best_team = team
        if best_team is not None:
            return best_team
    active = sample.get("active") or []
    if len(active) > 0 and int(active[0]) >= 0:
        return 0
    if len(active) > 1 and int(active[1]) >= 0:
        return 1
    return None


def _sample_fields(sample):
    active = sample.get("active")
    if not isinstance(active, (list, tuple)) or len(active) < 2:
        active = [-1, -1]
    score = sample.get("score")
    if isinstance(score, (list, tuple)) and len(score) >= 2:
        score_value = [int(score[0]), int(score[1])]
    else:
        score_value = None
    phase = sample.get("phase")
    clock = sample.get("clock")
    return {
        "phase": int(phase) if phase is not None else None,
        "score": score_value,
        "clock": int(clock) if clock is not None else None,
        "active_pads": [int(active[0]), int(active[1])],
        "home_attack": infer_home_attack(sample),
    }


def _base_report(config, driver):
    try:
        identical = config.effective_identical
    except Exception:
        identical = bool(config.identical_teams)
    return {
        "ok": False,
        "session_id": getattr(driver, "session_id", None),
        "mode": config.mode,
        "match_type": config.match_type,
        "identical_teams": identical,
        "steps": 0,
        "transitions": 0,
        "retries": 0,
        "elapsed_s": 0.0,
        "active_pads": None,
        "phase": None,
        "score": None,
        "clock": None,
        "home_attack": None,
        "kickoff_nudged": False,
        "release_all_ok": False,
        "error": None,
    }


class MatchProvisioner:
    def __init__(self, driver, config, *, start_screen=None, clock=None, sleep=None):
        self.driver = driver
        self.config = config
        self.start_screen = config.start_screen if start_screen is None else start_screen
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._deadline = 0.0
        self.last_frame = -1
        self.last_observation = None
        self.last_signature = None
        self.last_pitch = None
        self.steps_sent = 0
        self.transitions = 0
        self.retries = 0
        self.kickoff_nudged = False

    def _now(self):
        return self._clock()

    def _wait(self, seconds):
        if seconds > 0:
            self._sleep(seconds)

    def _observe(self, timeout):
        if self._now() >= self._deadline:
            raise ProvisionError("timeout")
        try:
            observation = self.driver.observe(
                after=self.last_frame, timeout=timeout)
        except ProvisionError:
            raise
        except Exception as exc:
            raise ProvisionError(
                "observe_failed", str(exc) or type(exc).__name__) from exc
        if not isinstance(observation, dict) or observation.get("ok") is not True:
            return None
        frame = observation.get("frame")
        if isinstance(frame, int) and frame > self.last_frame:
            self.last_frame = frame
        signature = frame_signature(observation)
        if not signature["ok"]:
            raise ProvisionError("invalid_observation", "missing frame signature")
        self.last_observation = observation
        self.last_signature = signature["signature"]
        self.last_sig_obj = signature
        return observation, signature

    def _wait_stable(self, deadline, *, change_from=None, require_stable=True,
                     min_stable_frames=2, major_change=False):
        last_sig = None
        stable_run = 0
        changed_latest = None
        needed = max(2, int(min_stable_frames))
        while self._now() < deadline:
            remaining = deadline - self._now()
            started = self._now()
            observation = self._observe(max(0.01, min(self.config.poll_interval_s, remaining)))
            if observation is not None:
                obs, signature = observation
                if change_from is not None and _signatures_match(
                        signature, change_from, major_change=major_change):
                    last_sig = None
                    stable_run = 0
                else:
                    if change_from is not None:
                        changed_latest = (obs, signature)
                        if not require_stable:
                            return obs, signature
                    if last_sig is not None and _signatures_match(signature, last_sig):
                        stable_run += 1
                        if stable_run >= needed:
                            return obs, signature
                    else:
                        last_sig = signature
                        stable_run = 1
            elapsed = self._now() - started
            if elapsed < self.config.poll_interval_s:
                self._wait(self.config.poll_interval_s - elapsed)
        return changed_latest

    def _ensure_baseline(self, *, is_boot_title=False):
        wait_s = max(self.config.settle_timeout_s, 12.0) if is_boot_title else self.config.settle_timeout_s
        min_frames = 3 if is_boot_title else 2
        deadline = min(self._deadline, self._now() + wait_s)
        stable = self._wait_stable(deadline, min_stable_frames=min_frames)
        if stable is not None:
            return stable
        if self.last_observation is not None and self.last_signature is not None:
            sig_obj = getattr(self, "last_sig_obj", None) or {"signature": self.last_signature}
            return self.last_observation, sig_obj
        raise ProvisionError("no_frame")

    def _send_step(self, step):
        if step.decline_save and step.buttons != "B":
            raise ProvisionError("unsafe_save_action", step.name)
        if step.kind == "pair":
            first = {"buttons": step.buttons, "hold_ms": step.hold_ms}
            second = {"buttons": step.second_buttons, "hold_ms": step.hold_ms}
            try:
                result = self.driver.pair(first, second)
            except Exception as exc:
                result = {"ok": False, "error": str(exc) or type(exc).__name__}
        else:
            try:
                result = self.driver.act(step.player, step.buttons, step.hold_ms)
            except Exception as exc:
                result = {"ok": False, "error": str(exc) or type(exc).__name__}
        if not isinstance(result, dict) or result.get("ok") is not True:
            detail = result.get("error") if isinstance(result, dict) else None
            raise ProvisionError(
                "action_failed", f"{step.name}: {detail or 'unknown'}")

    def _run_step(self, step):
        attempt = 0
        while True:
            if self._now() >= self._deadline:
                raise ProvisionError("timeout", step.name)
            if self.steps_sent >= self.config.max_steps:
                raise ProvisionError("max_steps_exceeded")
            is_boot = (step.name == "title_start" and self.steps_sent == 0 and self.start_screen == "boot")
            _baseline_obs, baseline_sig = self._ensure_baseline(is_boot_title=is_boot)
            try:
                self._send_step(step)
            except ProvisionError as exc:
                if (step.name == "title_start"
                        and exc.code == "action_failed"
                        and "driver read" in (exc.detail or "")
                        and attempt < self.config.max_retries):
                    self.retries += 1
                    attempt += 1
                    self._wait(2.0)
                    continue
                raise
            self.steps_sent += 1
            deadline = min(self._deadline, self._now() + self.config.step_timeout_s)
            transition = self._wait_stable(
                deadline,
                change_from=baseline_sig,
                require_stable=step.require_stable,
                major_change=(step.name == "title_start"),
            )
            if transition is not None:
                self.transitions += 1
                if isinstance(transition[1], dict) and transition[1].get("thumbnail") is not None:
                    self._wait(0.45)
                return transition
            self.retries += 1
            attempt += 1
            max_r = max(self.config.max_retries, 8) if step.name == "title_start" else self.config.max_retries
            if attempt > max_r:
                raise ProvisionError("transition_timeout", step.name)

    def _enter_offline_main_menu(self):
        """Deterministically advance past EA intro, Press Start & Autosave into Main Menu."""
        probe = self._observe(min(3.0, max(0.2, self._deadline - self._now())))
        if probe is None:
            return False
        _obs, sig = probe
        if sig.get("ea_offline_banner") is None:
            return False
        buttons_cycle = ("Start", "A")
        idx = 0
        boot_deadline = min(self._deadline, self._now() + 45.0)
        while self._now() < boot_deadline:
            if sig.get("ea_offline_banner") is True:
                self._wait(0.8)
                return True
            if self.steps_sent >= self.config.max_steps:
                raise ProvisionError("max_steps_exceeded")
            btn = buttons_cycle[idx % len(buttons_cycle)]
            idx += 1
            try:
                self._send_step(MenuStep(name=f"boot_{btn.lower()}", buttons=btn))
                self.steps_sent += 1
            except ProvisionError as exc:
                if exc.code == "action_failed" and "driver read" in (exc.detail or ""):
                    self._wait(1.5)
                else:
                    raise
            self._wait(1.4)
            next_probe = self._observe(min(2.0, max(0.2, boot_deadline - self._now())))
            if next_probe is not None:
                _obs, sig = next_probe
        if sig.get("ea_offline_banner") is True:
            self._wait(0.8)
            return True
        raise ProvisionError("transition_timeout", "boot_to_main_menu")

    def _provision_menus(self):
        steps = build_recipe(self.config, self.start_screen)
        if self.start_screen == "boot":
            if self._enter_offline_main_menu():
                steps = [s for s in steps if s.name not in ("title_start", "autosave_ack")]
                self.transitions += 2
        for step in steps:
            self._run_step(step)

    def _read_pitch(self):
        try:
            sample = self.driver.read_pitch(after=0)
        except Exception:
            return None
        return sample if isinstance(sample, dict) else None

    def _wait_match_ready(self):
        deadline = min(self._deadline, self._now() + self.config.ready_timeout_s)
        phase2_since = None
        nudged_at = None
        while self._now() < deadline:
            if self._now() >= self._deadline:
                raise ProvisionError("timeout", "match readiness")
            started = self._now()
            sample = self._read_pitch()
            if sample is not None and sample.get("ok") is True:
                self.last_pitch = sample
                phase = int(sample.get("phase", -1))
                paused = int(sample.get("paused", 0))
                active = sample.get("active") or [-1, -1]
                active0 = int(active[0]) if len(active) > 0 else -1
                active1 = int(active[1]) if len(active) > 1 else -1
                if paused == 0 and phase in (2, 12):
                    if self.config.mode == "ai-vs-ai" and active1 < 0:
                        raise ProvisionError(
                            "dual_side_not_assigned",
                            "pad 1 has no active player on the pitch")
                    if active0 >= 0:
                        if phase == 12 or not self.config.kickoff:
                            return sample
                        if phase2_since is None:
                            phase2_since = self._now()
                        if nudged_at is None and (self._now() - phase2_since) >= self.config.kickoff_grace_s:
                            pad = kicking_pad_from_sample(sample)
                            available = pad is not None and (
                                pad == 0 or (self.config.mode == "ai-vs-ai"
                                             and getattr(self.driver, "dual", False)))
                            if available:
                                if self.steps_sent >= self.config.max_steps:
                                    raise ProvisionError("max_steps_exceeded")
                                try:
                                    result = self.driver.act(
                                        pad, "A", KICKOFF_HOLD_MS)
                                except Exception as exc:
                                    result = {"ok": False, "error": str(exc)}
                                if not isinstance(result, dict) or result.get("ok") is not True:
                                    detail = result.get("error") if isinstance(result, dict) else None
                                    raise ProvisionError(
                                        "action_failed",
                                        f"kickoff_nudge: {detail or 'unknown'}")
                                self.steps_sent += 1
                                self.kickoff_nudged = True
                            nudged_at = self._now()
                        if nudged_at is not None and (self._now() - nudged_at) >= self.config.kickoff_wait_s:
                            raise ProvisionError("kickoff_nudge_timeout")
                else:
                    phase2_since = None
                    nudged_at = None
            elapsed = self._now() - started
            if elapsed < self.config.poll_interval_s:
                self._wait(self.config.poll_interval_s - elapsed)
        raise ProvisionError("match_not_ready")

    def _release_all(self):
        try:
            result = self.driver.release_all()
        except Exception:
            return False
        return isinstance(result, dict) and result.get("ok") is True

    def _close(self):
        close = getattr(self.driver, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def run(self):
        started = self._now()
        report = _base_report(self.config, self.driver)
        try:
            self.config.validate()
            self._deadline = started + float(self.config.timeout_s)
            if getattr(self.driver, "telemetry", True) is False:
                raise ProvisionError("telemetry_required")
            if not hasattr(self.driver, "read_pitch"):
                raise ProvisionError("telemetry_required")
            if ((self.config.mode == "ai-vs-ai" or self.config.require_dual)
                    and getattr(self.driver, "dual", True) is not True):
                raise ProvisionError("dual_session_required")
            self._provision_menus()
            sample = self._wait_match_ready()
            fields = _sample_fields(sample)
            report.update(fields)
            report["kickoff_nudged"] = self.kickoff_nudged
            report["ok"] = True
        except ProvisionError as exc:
            report["error"] = exc.code
            if exc.detail:
                report["detail"] = exc.detail
            if self.last_pitch is not None:
                report.update(_sample_fields(self.last_pitch))
                report["kickoff_nudged"] = self.kickoff_nudged
        except Exception as exc:
            report["error"] = "internal_error"
            report["detail"] = str(exc) or type(exc).__name__
        finally:
            release_ok = self._release_all()
            report["steps"] = self.steps_sent
            report["transitions"] = self.transitions
            report["retries"] = self.retries
            report["elapsed_s"] = round(self._now() - started, 3)
            report["release_all_ok"] = release_ok
            if report["ok"] and not release_ok:
                report["ok"] = False
                report["error"] = "release_failed"
            self._close()
        return report


def provision_match(driver, config, *, start_screen=None, clock=None, sleep=None):
    return MatchProvisioner(
        driver, config, start_screen=start_screen, clock=clock, sleep=sleep
    ).run()


def _read_client_pitch(client, pitch_path, after=0):
    if hasattr(client, "read_pitch"):
        try:
            return client.read_pitch(after=after)
        except TypeError:
            return client.read_pitch()
    if pitch_path is None:
        return {"ok": False, "error": "pitch_unavailable"}
    return P.read(Path(pitch_path), after=after)


def _client_act(client, player, buttons, hold_ms):
    if not hasattr(client, "act"):
        return {"ok": False, "error": "unsupported client"}
    try:
        return client.act(player, buttons, hold_ms)
    except Exception as exc:
        return {"ok": False, "error": str(exc) or type(exc).__name__}


def _wait_client_sample(client, pitch_path, predicate, deadline,
                        clock, sleep, poll_interval_s, after=0):
    while clock() < deadline:
        sample = _read_client_pitch(client, pitch_path, after=after)
        if isinstance(sample, dict) and sample.get("ok") is True and predicate(sample):
            return sample
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(poll_interval_s, remaining))
    return None


def _is_halftime_sample(sample, half_clock):
    if sample.get("ok") is not True:
        return False
    if int(sample.get("clock", -1)) != int(half_clock):
        return False
    return (int(sample.get("paused", 0)) != 0
            or int(sample.get("phase", -1)) not in (2, 12))


def resume_halftime(client, pitch_path, *, half_clock=1200, timeout_s=15.0,
                    hold_ms=180, poll_interval_s=0.15, clock=None, sleep=None):
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    deadline = clock() + float(timeout_s)
    halftime = _wait_client_sample(
        client, pitch_path,
        lambda sample: _is_halftime_sample(sample, half_clock),
        deadline, clock, sleep, poll_interval_s)
    if halftime is None:
        return {"ok": False, "error": "halftime_not_reached"}
    before_seq = int(halftime.get("seq", 0) or 0)
    result = _client_act(client, 0, "A", hold_ms)
    if not isinstance(result, dict) or result.get("ok") is not True:
        detail = result.get("error") if isinstance(result, dict) else None
        return {"ok": False, "error": "action_failed", "detail": detail}

    def resumed(sample):
        if int(sample.get("seq", 0) or 0) <= before_seq:
            return False
        return (int(sample.get("paused", 0)) == 0
                and int(sample.get("phase", -1)) in (2, 12))

    sample = _wait_client_sample(
        client, pitch_path, resumed, deadline, clock, sleep,
        poll_interval_s, after=before_seq)
    if sample is None:
        return {"ok": False, "error": "halftime_resume_timeout"}
    fields = _sample_fields(sample)
    fields.update(ok=True, seq=int(sample.get("seq", 0) or 0))
    return fields


def restart_match(client, pitch_path, *, timeout_s=20.0, confirm_delay_s=2.5,
                  hold_ms=180, poll_interval_s=0.15, clock=None, sleep=None):
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    deadline = clock() + float(timeout_s)

    def post_match(sample):
        if int(sample.get("clock", -1)) > 0:
            return False
        return (int(sample.get("paused", 0)) != 0
                or int(sample.get("phase", -1)) not in (2, 12))

    post = _wait_client_sample(
        client, pitch_path, post_match, deadline, clock, sleep, poll_interval_s)
    if post is None:
        return {"ok": False, "error": "post_match_not_reached"}
    before_seq = int(post.get("seq", 0) or 0)

    def reset(sample):
        if int(sample.get("seq", 0) or 0) <= before_seq:
            return False
        if int(sample.get("paused", 0)) != 0:
            return False
        if int(sample.get("phase", -1)) not in (2, 12):
            return False
        score = sample.get("score")
        if not (isinstance(score, (list, tuple)) and len(score) >= 2):
            return False
        if int(score[0]) != 0 or int(score[1]) != 0:
            return False
        return int(sample.get("clock", 0)) > 0

    for attempt in range(2):
        if clock() >= deadline:
            break
        result = _client_act(client, 0, "A", hold_ms)
        if not isinstance(result, dict) or result.get("ok") is not True:
            detail = result.get("error") if isinstance(result, dict) else None
            return {"ok": False, "error": "action_failed", "detail": detail}
        wait_for = confirm_delay_s if attempt == 0 else max(0.0, deadline - clock())
        poll_deadline = min(deadline, clock() + wait_for)
        sample = _wait_client_sample(
            client, pitch_path, reset, poll_deadline, clock, sleep,
            poll_interval_s, after=before_seq)
        if sample is not None:
            fields = _sample_fields(sample)
            fields.update(ok=True, pulses=attempt + 1,
                          seq=int(sample.get("seq", 0) or 0))
            return fields
    return {"ok": False, "error": "restart_timeout"}
