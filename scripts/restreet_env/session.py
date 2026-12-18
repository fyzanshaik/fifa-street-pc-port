"""Supervisor and private control endpoint for isolated local ReStreet sessions."""

import fcntl
import json
import math
import os
import re
import runpy
import secrets
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
ROOT = SCRIPTS.parent
BUILD = ROOT / "build/macos"
LOGS_DIR = BUILD / "logs/agent-play"
START_LOCK_NAME = "start.lock"
DEFAULT_APP = BUILD / "out/FIFA Street.app"
NATIVE_CANDIDATE_APP = BUILD / "native-libc/out/FIFA Street.app"
NATIVE_GUEST_MODULE = "Contents/MacOS/libfifastreet_fifadllzf_xex.dylib"
NATIVE_LIBC_MARKER = b"REX_NATIVE_LIBC_HOOKS"
PITCH_FILE_NAME = "pitch.bin"
PITCH_FILE_MARKER = b"RESTREET_PITCH_FILE"
SPIN_SLEEP_MARKER = b"RESTREET_SPIN_SLEEP"
AGENT_CHECK = SCRIPTS / "run-macos-agent-check.py"

MIN_SECONDS = 30.0
MAX_SECONDS = 900.0
STOP_GRACE_SECONDS = 8.0
BRIDGE_READY_SECONDS = 20.0
CAPTURE_INTERVAL_MS = 500
CAPTURE_PAUSE_REQUEST = "pause.request"
CAPTURE_PAUSE_ACK = "pause.ack"
CAPTURE_PAUSE_STATE = "capture-pause.json"
CAPTURE_LOCK_NAME = "capture.lock"
CAPTURE_POLL_SECONDS = 0.02
CAPTURE_METADATA_MAX_BYTES = 4096
CAPTURE_FRAME_RE = re.compile(r"^frame=(0|[1-9][0-9]*)(?: |$)")
MIN_HOLD_MS = 40
MAX_HOLD_MS = 3000
MIN_TTL_MS = 100
MAX_TTL_MS = 1500
DEFAULT_TTL_MS = 350
PRESETS = ("normal", "native")
MAX_CONTROL_REQUEST_BYTES = 8192
MAX_CONTROL_RESPONSE_BYTES = 65536
CONTROL_SOCKET_NAME = "ctl.sock"
PAD_SOCKET_NAME = "pad.sock"
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
BUTTON_TOKEN_RE = re.compile(r"^[A-Za-z0-9_]+$")
SANITIZED_ENV_PREFIXES = ("RESTREET_", "REX_", "FIFASTREET_", "MVK_CONFIG_", "XDG_")
ACTION_FIELDS = ("buttons", "hold_ms", "lx", "ly", "rx", "ry", "lt", "rt")
ACTION_RESULT_FIELDS = ("press_packet", "release_packet", "driver_read", "hold_elapsed_ms")


class SessionError(RuntimeError):
    pass


def monotonic():
    return time.monotonic()


def wall_time():
    return time.time()


def validate_session_id(session_id):
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        raise SessionError("invalid session id")
    return session_id


def new_session_id():
    return time.strftime("%Y%m%d-%H%M%S-", time.gmtime()) + secrets.token_hex(3)


def session_directory(session_id):
    path = LOGS_DIR / validate_session_id(session_id)
    if path.is_symlink():
        raise SessionError("invalid session directory")
    return path


def create_session_directory():
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    for _ in range(10):
        session_id = new_session_id()
        path = LOGS_DIR / session_id
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            continue
        os.chmod(path, 0o700)
        return session_id, path
    raise SessionError("could not allocate session id")


def acquire_start_lock():
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(LOGS_DIR / START_LOCK_NAME), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise SessionError("another session start is in progress") from exc
    return fd


def release_start_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _write_json(path, payload):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp")
    try:
        tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _read_json(path, max_bytes=65536):
    if path.is_symlink():
        raise SessionError("session metadata invalid")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SessionError("session metadata unavailable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            raise SessionError("session metadata invalid")
        data = os.read(fd, max_bytes + 1)
    except OSError as exc:
        raise SessionError("session metadata unreadable") from exc
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise SessionError("session metadata invalid")
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SessionError("session metadata invalid") from exc
    if not isinstance(payload, dict):
        raise SessionError("session metadata invalid")
    return payload


def read_session_metadata(session_id):
    sid = validate_session_id(session_id)
    directory = session_directory(sid)
    if not directory.is_dir():
        raise SessionError("unknown session")
    meta = _read_json(directory / "session.json")
    if meta is None:
        raise SessionError("unknown session")
    if meta.get("session_id") != sid:
        raise SessionError("session metadata mismatch")
    return directory, meta


def validate_seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SessionError("seconds must be a number")
    seconds = float(value)
    if not math.isfinite(seconds) or not MIN_SECONDS <= seconds <= MAX_SECONDS:
        raise SessionError("seconds must be between 30 and 900")
    return seconds


def validate_preset(preset):
    if preset not in PRESETS:
        raise SessionError("preset must be normal or native")
    return preset


def validate_ttl_ms(ttl_ms):
    if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int):
        raise SessionError("ttl_ms must be an integer")
    if not MIN_TTL_MS <= ttl_ms <= MAX_TTL_MS:
        raise SessionError("ttl_ms must be between 100 and 1500")
    return ttl_ms


def _file_contains(path, marker):
    try:
        if not path.is_file():
            return False
        overlap = b""
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1 << 20)
                if not chunk:
                    return False
                data = overlap + chunk
                if marker in data:
                    return True
                overlap = data[-(len(marker) - 1):]
    except OSError:
        return False


def has_native_libc_module(app):
    return _file_contains(app / NATIVE_GUEST_MODULE, NATIVE_LIBC_MARKER)


def has_pitch_telemetry_module(app):
    return _file_contains(Path(app) / NATIVE_GUEST_MODULE, PITCH_FILE_MARKER)


def has_spin_sleep_module(app):
    return _file_contains(Path(app) / NATIVE_GUEST_MODULE, SPIN_SLEEP_MARKER)


def resolve_app(app, preset, telemetry=False, spin_sleep=False):
    preset = validate_preset(preset)
    if app is not None and not str(app).strip():
        raise SessionError("app path is empty")
    if preset == "native":
        candidate = Path(app).expanduser() if app is not None else NATIVE_CANDIDATE_APP
        candidate = candidate.resolve()
        if candidate == DEFAULT_APP.resolve():
            raise SessionError(
                "native preset requires an opt-in native-libc candidate, not the normal app")
        if not candidate.is_dir() or not has_native_libc_module(candidate):
            raise SessionError(
                "native preset requires an opt-in native-libc candidate module")
        resolved = candidate
    else:
        target = Path(app).expanduser() if app is not None else DEFAULT_APP
        resolved = target.resolve()
    if telemetry and not has_pitch_telemetry_module(resolved):
        raise SessionError("telemetry requires a pitch-capable guest module")
    if spin_sleep and not has_spin_sleep_module(resolved):
        raise SessionError("spin_sleep requires a spin-capable guest module")
    return resolved


def preflight_app(app):
    preflight = runpy.run_path(str(AGENT_CHECK)).get("preflight")
    if not callable(preflight):
        raise SessionError("agent preflight unavailable")
    preflight(Path(app))


def sanitized_environment(base=None):
    source = os.environ if base is None else base
    return {key: value for key, value in source.items()
            if not key.startswith(SANITIZED_ENV_PREFIXES)}


def build_game_environment(session, frames, pad_socket, preset, base=None,
                           telemetry=False, dual=False, human_ai=False):
    validate_preset(preset)
    if dual and human_ai:
        raise SessionError("dual and human_ai are mutually exclusive")
    env = sanitized_environment(base)
    session = Path(session)
    xdg = session / "xdg"
    env.update({
        "RESTREET_CAPTURE_DIR": str(frames),
        "RESTREET_CAPTURE_INTERVAL_MS": str(CAPTURE_INTERVAL_MS),
        "RESTREET_CAPTURE_ALLOW_PAUSE": "1",
        "RESTREET_CONTROL_MODE": (
            "human-ai" if human_ai else ("ai-ai" if dual else "agent-cpu")),
        "RESTREET_CONTROL_SOCKET": str(pad_socket),
        "XDG_DATA_HOME": str(xdg),
        "XDG_CONFIG_HOME": str(xdg / "config"),
        "XDG_CACHE_HOME": str(xdg / "cache"),
        "HOME": str(session / "home"),
    })
    if preset == "native":
        env["REX_NATIVE_LIBC_HOOKS"] = "1"
    else:
        env.pop("REX_NATIVE_LIBC_HOOKS", None)
    if telemetry:
        env["RESTREET_PITCH_FILE"] = os.path.abspath(str(session / PITCH_FILE_NAME))
    else:
        env.pop("RESTREET_PITCH_FILE", None)
    return env


def build_game_arguments(binary, data_root, session):
    return [
        binary,
        f"--game_data_root={data_root}",
        f"--user_data_root={session / 'user'}",
        f"--cache_root={session / 'cache'}",
        f"--log_file={session / 'game.log'}",
    ]


def prepare_bundle(app, socket_dir):
    copy = socket_dir / app.name
    shutil.copytree(app, copy, symlinks=True,
                    ignore=shutil.ignore_patterns("logs", "GameData"))
    return copy / "Contents/MacOS/fifastreet", (app / "Contents/MacOS/GameData").resolve()


def create_pad(socket_path, dual=False, human_ai=False):
    from restreet_env.pad import Pad
    if dual and human_ai:
        raise SessionError("dual and human_ai are mutually exclusive")
    if human_ai:
        return Pad(socket_path, human_ai=True)
    if dual:
        return Pad(socket_path, dual=True)
    return Pad(socket_path)


def _normalize_buttons(value):
    if not isinstance(value, str) or len(value) > 256:
        raise SessionError("invalid buttons")
    if not value.strip():
        return ""
    tokens = [token.strip() for token in value.split(",")]
    if any(not token or not BUTTON_TOKEN_RE.fullmatch(token) for token in tokens):
        raise SessionError("invalid button name")
    return ",".join(tokens)


def _validate_number(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SessionError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise SessionError(f"{name} must be within {low}..{high}")
    return number


def validate_player(player):
    if isinstance(player, bool) or not isinstance(player, int) or player not in (0, 1):
        raise SessionError("player must be 0 or 1")
    return player


def _normalize_action_payload(payload, require_buttons):
    if not isinstance(payload, dict):
        raise SessionError("invalid action")
    if set(payload) - set(ACTION_FIELDS):
        raise SessionError("unexpected action field")
    if "buttons" not in payload:
        if require_buttons:
            raise SessionError("buttons required")
        payload = {**payload, "buttons": ""}
    buttons = _normalize_buttons(payload["buttons"])
    hold_ms = payload.get("hold_ms", 220)
    if isinstance(hold_ms, bool) or not isinstance(hold_ms, int):
        raise SessionError("hold_ms must be an integer")
    if not MIN_HOLD_MS <= hold_ms <= MAX_HOLD_MS:
        raise SessionError("hold_ms out of range")
    action = {"buttons": buttons, "hold_ms": hold_ms}
    for name in ("lx", "ly", "rx", "ry"):
        action[name] = _validate_number(payload.get(name, 0.0), name, -1.0, 1.0)
    for name in ("lt", "rt"):
        action[name] = _validate_number(payload.get(name, 0.0), name, 0.0, 1.0)
    return action


def normalize_action_fields(payload):
    return _normalize_action_payload(payload, True)


def normalize_pair_fields(first, second):
    if not isinstance(first, dict) or not isinstance(second, dict):
        raise SessionError("invalid pair action")
    for payload in (first, second):
        if "player" in payload:
            raise SessionError("pair action must not include player")
    first_action = _normalize_action_payload(first, False)
    second_action = _normalize_action_payload(second, False)
    if first_action["hold_ms"] != second_action["hold_ms"]:
        raise SessionError("pair actions must have equal hold_ms")
    return first_action, second_action


def normalize_stream_pair_fields(first, second):
    if not isinstance(first, dict) or not isinstance(second, dict):
        raise SessionError("invalid stream_pair action")
    for payload in (first, second):
        if "player" in payload:
            raise SessionError("stream_pair action must not include player")
    first_action = _normalize_action_payload(first, False)
    second_action = _normalize_action_payload(second, False)
    return first_action, second_action


def _metadata_deadline(meta, action=False):
    mono_key = "action_deadline_mono" if action else "deadline_mono"
    mono_deadline = meta.get(mono_key)
    if mono_deadline is None and action:
        mono_deadline = meta.get("deadline_mono")
    if (mono_deadline is not None and not isinstance(mono_deadline, bool)
            and isinstance(mono_deadline, (int, float))
            and math.isfinite(mono_deadline)):
        return float(mono_deadline) - time.monotonic()
    deadline = meta.get("action_deadline_unix") if action else None
    if deadline is None:
        deadline = meta.get("deadline_unix")
    if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)):
        raise SessionError("session deadline unavailable")
    return float(deadline) - wall_time()


def require_live_metadata(meta, hold_ms=None):
    if meta.get("state") != "running":
        raise SessionError("session is not running")
    remaining = _metadata_deadline(meta, action=hold_ms is not None)
    if remaining <= 0:
        raise SessionError("session deadline expired")
    if hold_ms is not None and hold_ms / 1000.0 > remaining:
        raise SessionError("action would exceed session deadline")
    return remaining


def control_socket_path(session_id):
    directory, meta = read_session_metadata(session_id)
    if meta.get("state") != "running":
        raise SessionError("session is not running")
    socket_path = meta.get("control_socket")
    if (not isinstance(socket_path, str) or not socket_path or "\x00" in socket_path
            or not os.path.isabs(socket_path)
            or len(socket_path.encode("utf-8")) > 103):
        raise SessionError("session control endpoint unavailable")
    return directory, meta, socket_path


def send_control_request(socket_path, payload, timeout=3.0):
    raw = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
    if len(raw) > MAX_CONTROL_REQUEST_BYTES:
        raise SessionError("control request too large")
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(timeout)
    try:
        connection.connect(str(socket_path))
        connection.sendall(raw)
        received = bytearray()
        while True:
            chunk = connection.recv(4096)
            if not chunk:
                break
            received.extend(chunk)
            if len(received) > MAX_CONTROL_RESPONSE_BYTES:
                raise SessionError("control response too large")
            if b"\n" in chunk:
                break
    except socket.timeout as exc:
        raise SessionError("control request timed out") from exc
    except OSError as exc:
        raise SessionError("session not running") from exc
    finally:
        connection.close()
    line = bytes(received).split(b"\n", 1)[0]
    if not line:
        raise SessionError("empty control response")
    try:
        response = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SessionError("invalid control response") from exc
    if not isinstance(response, dict):
        raise SessionError("invalid control response")
    return response


class _ControlHandler(socketserver.StreamRequestHandler):
    def handle(self):
        served = 0
        while True:
            try:
                self.request.settimeout(2.0 if served == 0 else 5.0)
                raw = self.rfile.readline(MAX_CONTROL_REQUEST_BYTES + 1)
                if not raw:
                    if served > 0:
                        return
                    raise SessionError("invalid control request")
                if len(raw) > MAX_CONTROL_REQUEST_BYTES:
                    raise SessionError("control request too large")
                try:
                    request = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise SessionError("invalid control request") from exc
                if not isinstance(request, dict):
                    raise SessionError("invalid control request")
                response = self.server.dispatch(request)
                if not isinstance(response, dict):
                    response = {"ok": False, "error": "invalid control response"}
            except socket.timeout:
                if served > 0:
                    return
                response = {"ok": False, "error": "control request timed out"}
            except SessionError as exc:
                response = {"ok": False, "error": str(exc)}
            except Exception:
                response = {"ok": False, "error": "internal error"}
            try:
                payload = json.dumps(
                    response, sort_keys=True, allow_nan=False).encode("utf-8") + b"\n"
            except (TypeError, ValueError):
                payload = b'{"error":"invalid control response","ok":false}\n'
            try:
                self.wfile.write(payload)
                self.wfile.flush()
            except OSError:
                return
            served += 1
            if response.get("ok") is not True and served == 1:
                return


class _ControlServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, path, dispatch):
        self.dispatch = dispatch
        super().__init__(str(path), _ControlHandler)


class ControlEndpoint:
    """Private newline-delimited JSON control socket; only known commands are dispatched."""

    def __init__(self, path, handler):
        self.path = Path(path)
        self.handler = handler
        self._server = None
        self._thread = None

    def start(self):
        server = _ControlServer(self.path, self.handler)
        os.chmod(self.path, 0o600)
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05},
            name="restreet-control", daemon=True)
        self._thread.start()

    def close(self):
        server, self._server = self._server, None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except OSError:
                pass
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=1.0)
        try:
            self.path.unlink()
        except OSError:
            pass


def stop_child(game, grace=STOP_GRACE_SECONDS):
    if game.poll() is not None:
        return game.returncode, False
    try:
        game.terminate()
    except OSError:
        pass
    try:
        game.wait(timeout=max(0.0, grace))
        return game.returncode, False
    except subprocess.TimeoutExpired:
        if game.poll() is None:
            try:
                game.kill()
            except OSError:
                pass
        game.wait()
        return game.returncode, True


def process_exit_code(exit_code):
    if exit_code is None:
        return 1
    return 128 - exit_code if exit_code < 0 else exit_code


def _capture_file_state(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        raise SessionError("capture state unavailable") from exc
    return "present" if stat.S_ISREG(info.st_mode) else "invalid"


def _remove_capture_file(path):
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise SessionError("capture state unavailable") from exc


def read_last_frame_index(frames):
    path = Path(frames) / "latest-frame.txt"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SessionError("capture metadata unavailable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SessionError("invalid capture metadata")
        data = os.read(fd, CAPTURE_METADATA_MAX_BYTES + 1)
    except OSError as exc:
        raise SessionError("capture metadata unavailable") from exc
    finally:
        os.close(fd)
    if len(data) > CAPTURE_METADATA_MAX_BYTES:
        raise SessionError("invalid capture metadata")
    try:
        line = data.decode("ascii").split("\n", 1)[0]
    except UnicodeDecodeError as exc:
        raise SessionError("invalid capture metadata") from exc
    match = CAPTURE_FRAME_RE.match(line)
    if match is None:
        raise SessionError("invalid capture metadata")
    return int(match.group(1))


def _capture_pause_state(directory):
    try:
        state = _read_json(Path(directory) / CAPTURE_PAUSE_STATE)
    except SessionError as exc:
        raise SessionError("invalid capture pause state") from exc
    if state is None:
        return None
    frame = state.get("frame")
    if state.get("paused") is not True or (frame is not None and (
            isinstance(frame, bool) or not isinstance(frame, int) or frame < 0)):
        raise SessionError("invalid capture pause state")
    return state


def capture_pause_active(directory, frames):
    if _capture_pause_state(directory) is not None:
        return True
    ack_state = _capture_file_state(Path(frames) / CAPTURE_PAUSE_ACK)
    if ack_state == "present":
        return True
    if ack_state == "invalid":
        raise SessionError("invalid capture pause ack")
    return False


def _acquire_capture_lock(directory, deadline):
    path = Path(directory) / CAPTURE_LOCK_NAME
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise SessionError("capture lock unavailable") from exc
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            remaining = deadline - monotonic()
            if remaining <= 0:
                os.close(fd)
                raise SessionError("capture command busy or timed out")
            time.sleep(min(CAPTURE_POLL_SECONDS, remaining))


def _release_capture_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _capture_deadline(meta, timeout):
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise SessionError("timeout must be positive")
    timeout = float(timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        raise SessionError("timeout must be positive")
    remaining = require_live_metadata(meta)
    return monotonic() + min(timeout, remaining)


def _capture_locked_metadata(session_id, timeout):
    directory, meta = read_session_metadata(session_id)
    frames = directory / "frames"
    if not frames.is_dir():
        raise SessionError("session frames unavailable")
    deadline = _capture_deadline(meta, timeout)
    lock_fd = _acquire_capture_lock(directory, deadline)
    try:
        directory, meta = read_session_metadata(session_id)
        frames = directory / "frames"
        if not frames.is_dir():
            raise SessionError("session frames unavailable")
        refreshed = _capture_deadline(meta, timeout)
        return directory, frames, min(deadline, refreshed), lock_fd
    except Exception:
        _release_capture_lock(lock_fd)
        raise


def _capture_wait_sleep(deadline):
    remaining = deadline - monotonic()
    if remaining > 0:
        time.sleep(min(CAPTURE_POLL_SECONDS, remaining))


def capture_pause(session_id, timeout=5.0):
    sid = validate_session_id(session_id)
    directory, frames, deadline, lock_fd = _capture_locked_metadata(sid, timeout)
    pending = None
    try:
        if _capture_pause_state(directory) is not None:
            raise SessionError("capture is already paused")
        if _capture_file_state(frames / CAPTURE_PAUSE_REQUEST) != "missing":
            raise SessionError("stale capture pause request")
        ack_state = _capture_file_state(frames / CAPTURE_PAUSE_ACK)
        if ack_state == "invalid":
            raise SessionError("invalid capture pause ack")
        if ack_state != "missing":
            raise SessionError("stale capture pause ack")
        before = read_last_frame_index(frames)
        request = frames / CAPTURE_PAUSE_REQUEST
        temp = frames / f".{CAPTURE_PAUSE_REQUEST}.{os.getpid()}.{secrets.token_hex(3)}.tmp"
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, b"pause\n")
            finally:
                os.close(fd)
            os.replace(temp, request)
            pending = request
        except OSError as exc:
            raise SessionError("capture pause request unavailable") from exc
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
        ack = frames / CAPTURE_PAUSE_ACK
        while True:
            ack_state = _capture_file_state(ack)
            if ack_state == "invalid":
                raise SessionError("invalid capture pause ack")
            if ack_state == "present":
                break
            if monotonic() >= deadline:
                return {"ok": False, "session_id": sid, "paused": False,
                        "error": "pause ack timeout", "before_frame": before}
            _capture_wait_sleep(deadline)
        after = read_last_frame_index(frames)
        if before is not None and (after is None or after < before):
            raise SessionError("stale capture pause state")
        expected = 0 if after is None else after + 1
        with ack.open("rb") as handle:
            if handle.read(64) != f"paused next_frame={expected}\n".encode("ascii"):
                raise SessionError("capture pause acknowledgement mismatches frame")
        _write_json(directory / CAPTURE_PAUSE_STATE,
                    {"paused": True, "frame": after, "before_frame": before})
        pending = None
        return {"ok": True, "session_id": sid, "paused": True,
                "before_frame": before, "after_frame": after}
    finally:
        try:
            if pending is not None:
                _remove_capture_file(pending)
        finally:
            _release_capture_lock(lock_fd)


def capture_resume(session_id, timeout=5.0):
    sid = validate_session_id(session_id)
    directory, frames, deadline, lock_fd = _capture_locked_metadata(sid, timeout)
    try:
        state = _capture_pause_state(directory)
        request = frames / CAPTURE_PAUSE_REQUEST
        ack = frames / CAPTURE_PAUSE_ACK
        req_state = _capture_file_state(request)
        ack_state = _capture_file_state(ack)
        if state is None:
            if req_state != "missing" or ack_state != "missing":
                raise SessionError("stale capture pause state")
            raise SessionError("capture is not paused")
        if req_state == "invalid" or ack_state == "invalid":
            raise SessionError("invalid capture pause state")
        if ack_state != "present":
            raise SessionError("stale capture pause state")
        before = read_last_frame_index(frames)
        if before != state.get("frame"):
            raise SessionError("stale capture pause state")
        if req_state == "present":
            _remove_capture_file(request)
        while True:
            ack_state = _capture_file_state(ack)
            if ack_state == "missing":
                break
            if ack_state == "invalid":
                raise SessionError("invalid capture pause ack")
            if monotonic() >= deadline:
                return {"ok": False, "session_id": sid, "paused": True,
                        "error": "resume ack drop timeout", "before_frame": before}
            _capture_wait_sleep(deadline)
        while True:
            current = read_last_frame_index(frames)
            if current is not None and (before is None or current > before):
                break
            if monotonic() >= deadline:
                _remove_capture_file(directory / CAPTURE_PAUSE_STATE)
                return {"ok": False, "session_id": sid, "paused": False,
                        "error": "resume new frame timeout", "before_frame": before,
                        "after_frame": current}
            _capture_wait_sleep(deadline)
        _remove_capture_file(directory / CAPTURE_PAUSE_STATE)
        return {"ok": True, "session_id": sid, "paused": False,
                "before_frame": before, "after_frame": current}
    finally:
        _release_capture_lock(lock_fd)


def _stdin_should_monitor():
    try:
        return os.isatty(sys.stdin.fileno())
    except (AttributeError, OSError, ValueError):
        return False


class SessionSupervisor:
    def __init__(self, session_id, session_path, preset, seconds, game, pad=None,
                 deadline_mono=None, deadline_unix=None, started_mono=None,
                 action_log=None, dual=False, human_ai=False):
        if dual and human_ai:
            raise SessionError("dual and human_ai are mutually exclusive")
        self.session_id = session_id
        self.session_path = Path(session_path)
        self.preset = preset
        self.seconds = seconds
        self.game = game
        self.pad = pad
        self.dual = bool(dual)
        self.human_ai = bool(human_ai)
        now = monotonic()
        self.started_mono = now if started_mono is None else started_mono
        self.deadline_mono = now + seconds if deadline_mono is None else deadline_mono
        self.deadline_unix = (
            wall_time() + seconds if deadline_unix is None else deadline_unix)
        self.action_log = (
            Path(action_log) if action_log is not None
            else self.session_path / "actions.jsonl")
        self._state_lock = threading.Lock()
        self._action_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._stopping = False
        self._stop_reason = None
        self._child_rc = None
        self._action_count = 0
        self._signal_received = None
        self._previous_handlers = {}
        self._stdin_started = False

    @property
    def stop_deadline_mono(self):
        return self.deadline_mono - STOP_GRACE_SECONDS

    def install_signals(self):
        if threading.current_thread() is not threading.main_thread():
            return
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                previous = signal.getsignal(signum)
                signal.signal(signum, self._signal_handler)
            except (OSError, ValueError):
                continue
            self._previous_handlers[signum] = previous

    def _signal_handler(self, signum, frame):
        self._signal_received = signum

    def restore_signals(self):
        for signum, previous in self._previous_handlers.items():
            try:
                signal.signal(signum, previous)
            except (OSError, ValueError):
                pass
        self._previous_handlers.clear()

    def start_monitors(self):
        if not self._stdin_started and _stdin_should_monitor():
            self._stdin_started = True
            threading.Thread(
                target=self._watch_stdin, name="restreet-stdin", daemon=True).start()

    def _watch_stdin(self):
        try:
            while True:
                if not os.read(0, 1024):
                    self.request_stop("eof")
                    return
        except OSError:
            return

    def request_stop(self, reason):
        changed = False
        with self._state_lock:
            if not self._stopping:
                self._stopping = True
                self._stop_reason = reason
                changed = True
        self._stop_event.set()
        return changed

    def _drain_signal(self):
        if self._signal_received is not None and not self._stopping:
            self.request_stop("signal")

    def handle_control(self, request):
        if not isinstance(request, dict):
            raise SessionError("invalid control request")
        command = request.get("cmd")
        if command == "status":
            if set(request) != {"cmd"}:
                raise SessionError("unexpected control field")
            return self.status()
        if command == "stop":
            if set(request) != {"cmd"}:
                raise SessionError("unexpected control field")
            changed = self.request_stop("stop")
            return {"ok": True, "session_id": self.session_id, "stopping": True,
                    "already_stopping": not changed}
        if command == "act":
            if set(request) - (set(ACTION_FIELDS) | {"cmd", "player"}):
                raise SessionError("unexpected action field")
            fields = {key: value for key, value in request.items()
                      if key not in ("cmd", "player")}
            player = validate_player(request.get("player", 0))
            try:
                action = normalize_action_fields(fields)
            except SessionError as exc:
                self._record_action(fields, {"ok": False, "error": str(exc)}, player)
                raise
            return self.act(action, player)
        if command == "pair":
            if set(request) != {"cmd", "first", "second"}:
                raise SessionError("unexpected control field")
            first_raw = request.get("first")
            second_raw = request.get("second")
            try:
                first, second = normalize_pair_fields(first_raw, second_raw)
            except SessionError as exc:
                self._record_pair_action(
                    first_raw, second_raw, {"ok": False, "error": str(exc)})
                raise
            return self.act_pair(first, second)
        if command == "stream_pair":
            if set(request) - {"cmd", "first", "second", "ttl_ms"}:
                raise SessionError("unexpected control field")
            if "first" not in request or "second" not in request:
                raise SessionError("stream_pair requires first and second")
            first_raw = request.get("first")
            second_raw = request.get("second")
            ttl_raw = request.get("ttl_ms", DEFAULT_TTL_MS)
            try:
                ttl_ms = validate_ttl_ms(ttl_raw)
                first, second = normalize_stream_pair_fields(
                    first_raw, second_raw
                )
            except SessionError as exc:
                self._record_stream_action(
                    first_raw, second_raw, ttl_raw,
                    {"ok": False, "error": str(exc)})
                raise
            return self.stream_pair(first, second, ttl_ms)
        if command == "stream_one":
            if "action" in request:
                if set(request) - {"cmd", "player", "ttl_ms", "action"}:
                    raise SessionError("unexpected control field")
                fields = request.get("action")
                if not isinstance(fields, dict):
                    raise SessionError("stream_one action must be an object")
            else:
                if set(request) - (set(ACTION_FIELDS) | {"cmd", "player", "ttl_ms"}):
                    raise SessionError("unexpected control field")
                fields = {key: value for key, value in request.items()
                          if key not in ("cmd", "player", "ttl_ms")}
            ttl_raw = request.get("ttl_ms", DEFAULT_TTL_MS)
            player_raw = request.get("player", 1)
            try:
                ttl_ms = validate_ttl_ms(ttl_raw)
                player = validate_player(player_raw)
                action = normalize_action_fields(fields)
            except SessionError as exc:
                self._record_stream_one_action(
                    fields, player_raw, ttl_raw,
                    {"ok": False, "error": str(exc)})
                raise
            return self.stream_one(action, player, ttl_ms)
        if command == "release_all":
            if set(request) != {"cmd"}:
                raise SessionError("unexpected control field")
            return self.release_all()
        raise SessionError("unsupported command")

    def _check_live(self, hold_ms, player=0):
        with self._state_lock:
            stopping, reason = self._stopping, self._stop_reason
        if self.pad is None:
            return "pad not ready"
        if self.human_ai:
            if player != 1:
                return "human-ai sessions only allow player 1"
        elif player != 0 and not self.dual:
            return "player 1 requires a dual session"
        if stopping:
            return f"session is stopping ({reason or 'requested'})"
        if self._child_rc is not None or self.game.poll() is not None:
            return "game is not running"
        remaining = self.stop_deadline_mono - monotonic()
        if remaining <= 0:
            return "session deadline expired"
        if hold_ms / 1000.0 > remaining:
            return "action would exceed session deadline"
        return None

    def act(self, action, player=0):
        with self._action_lock:
            try:
                player = validate_player(player)
            except SessionError as exc:
                result = {"ok": False, "error": str(exc)}
                self._record_action(action, result)
                return result
            error = self._check_live(action["hold_ms"], player)
            if error is not None:
                result = {"ok": False, "error": error}
                self._record_action(action, result, player)
                return result
            kwargs = {
                "buttons": action["buttons"], "hold_ms": action["hold_ms"],
                "lx": action["lx"], "ly": action["ly"], "rx": action["rx"],
                "ry": action["ry"], "lt": action["lt"], "rt": action["rt"],
            }
            if player != 0:
                kwargs["player"] = player
            try:
                result = self.pad.act(**kwargs)
            except Exception as exc:
                result = {"ok": False, "error": f"pad error: {exc}"}
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid pad response"}
            self._record_action(action, result, player)
            return result

    def act_pair(self, first, second):
        with self._action_lock:
            hold_ms = first.get("hold_ms") if isinstance(first, dict) else None
            if (isinstance(hold_ms, bool) or not isinstance(hold_ms, int)
                    or not isinstance(second, dict)
                    or second.get("hold_ms") != hold_ms):
                result = {"ok": False, "error": "pair actions must have equal hold_ms"}
                self._record_pair_action(first, second, result)
                return result
            if not self.dual:
                result = {"ok": False, "error": "pair requires a dual session"}
                self._record_pair_action(first, second, result)
                return result
            error = self._check_live(hold_ms)
            if error is not None:
                result = {"ok": False, "error": error}
                self._record_pair_action(first, second, result)
                return result
            try:
                result = self.pad.act_pair(first, second)
            except Exception as exc:
                result = {"ok": False, "error": f"pad error: {exc}"}
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid pad response"}
            self._record_pair_action(first, second, result)
            return result

    def stream_pair(self, first, second, ttl_ms=DEFAULT_TTL_MS):
        with self._action_lock:
            if not self.dual:
                result = {"ok": False, "error": "stream_pair requires a dual session"}
                self._record_stream_action(first, second, ttl_ms, result)
                return result
            error = self._check_live(ttl_ms)
            if error is not None:
                result = {"ok": False, "error": error}
                self._record_stream_action(first, second, ttl_ms, result)
                return result
            try:
                result = self.pad.stream_pair(first, second, ttl_ms=ttl_ms)
            except Exception as exc:
                result = {"ok": False, "error": f"pad error: {exc}"}
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid pad response"}
            self._record_stream_action(first, second, ttl_ms, result)
            return result

    def stream_one(self, action, player=1, ttl_ms=DEFAULT_TTL_MS):
        with self._action_lock:
            try:
                player = validate_player(player)
            except SessionError as exc:
                result = {"ok": False, "error": str(exc)}
                self._record_stream_one_action(action, player, ttl_ms, result)
                return result
            error = self._check_live(ttl_ms, player)
            if error is not None:
                result = {"ok": False, "error": error}
                self._record_stream_one_action(action, player, ttl_ms, result)
                return result
            try:
                result = self.pad.stream_one(
                    action, ttl_ms=ttl_ms, player=player)
            except Exception as exc:
                result = {"ok": False, "error": f"pad error: {exc}"}
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid pad response"}
            self._record_stream_one_action(action, player, ttl_ms, result)
            return result

    def release_all(self):
        with self._action_lock:
            if self.pad is None:
                result = {"ok": False, "error": "pad not ready"}
            else:
                try:
                    result = self.pad.release_all()
                except Exception as exc:
                    result = {"ok": False, "error": f"pad error: {exc}"}
                if not isinstance(result, dict):
                    result = {"ok": False, "error": "invalid pad response"}
            self._record_release_action(result)
            return result

    def _write_action_entry(self, entry):
        with self._log_lock:
            with self.action_log.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")
                handle.flush()
            self._action_count += 1

    def _record_action(self, fields, result, player=0):
        entry = {"time": round(wall_time(), 3), "session_id": self.session_id,
                 "player": player}
        for key in ACTION_FIELDS:
            if key in fields:
                entry[key] = fields[key]
        entry["ok"] = isinstance(result, dict) and result.get("ok") is True
        if isinstance(result, dict):
            for key in ACTION_RESULT_FIELDS:
                if key in result:
                    entry[key] = result[key]
            if not entry["ok"]:
                error = result.get("error")
                if isinstance(error, str):
                    entry["error"] = error[:512]
        self._write_action_entry(entry)

    def _record_pair_action(self, first, second, result):
        entry = {"time": round(wall_time(), 3), "session_id": self.session_id}
        for side, player, fields in (("first", 0, first), ("second", 1, second)):
            pad_entry = {"player": player}
            if isinstance(fields, dict):
                for key in ACTION_FIELDS:
                    if key in fields:
                        pad_entry[key] = fields[key]
            sub = result.get(side) if isinstance(result, dict) else None
            pad_entry["ok"] = isinstance(sub, dict) and sub.get("ok") is True
            if isinstance(sub, dict):
                for key in ACTION_RESULT_FIELDS:
                    if key in sub:
                        pad_entry[key] = sub[key]
                if not pad_entry["ok"]:
                    error = sub.get("error")
                    if isinstance(error, str):
                        pad_entry["error"] = error[:512]
            entry[side] = pad_entry
        entry["ok"] = isinstance(result, dict) and result.get("ok") is True
        if isinstance(result, dict):
            for key in ACTION_RESULT_FIELDS:
                if key in result and key not in entry:
                    entry[key] = result[key]
            if not entry["ok"]:
                error = result.get("error")
                if isinstance(error, str):
                    entry["error"] = error[:512]
        self._write_action_entry(entry)

    def _record_stream_action(self, first, second, ttl_ms, result):
        entry = {
            "time": round(wall_time(), 3),
            "session_id": self.session_id,
            "ttl_ms": (
                ttl_ms
                if isinstance(ttl_ms, int) and not isinstance(ttl_ms, bool)
                else None
            ),
        }
        for side, player, fields in (("first", 0, first), ("second", 1, second)):
            pad_entry = {"player": player}
            if isinstance(fields, dict):
                for key in ACTION_FIELDS:
                    if key in fields:
                        pad_entry[key] = fields[key]
            sub = result.get(side) if isinstance(result, dict) else None
            if isinstance(sub, dict):
                for key in ("ack_packet", "packet", "ttl_ms"):
                    if key in sub:
                        pad_entry[key] = sub[key]
            entry[side] = pad_entry
        entry["ok"] = isinstance(result, dict) and result.get("ok") is True
        if not entry["ok"] and isinstance(result, dict):
            error = result.get("error")
            if isinstance(error, str):
                entry["error"] = error[:512]
        self._write_action_entry(entry)

    def _record_stream_one_action(self, action, player, ttl_ms, result):
        entry = {
            "time": round(wall_time(), 3),
            "session_id": self.session_id,
            "player": (
                player
                if isinstance(player, int) and not isinstance(player, bool)
                else None
            ),
            "ttl_ms": (
                ttl_ms
                if isinstance(ttl_ms, int) and not isinstance(ttl_ms, bool)
                else None
            ),
        }
        if isinstance(action, dict):
            for key in ACTION_FIELDS:
                if key in action:
                    entry[key] = action[key]
        if isinstance(result, dict):
            for key in ("ack_packet", "packet"):
                if key in result:
                    entry[key] = result[key]
        entry["ok"] = isinstance(result, dict) and result.get("ok") is True
        if not entry["ok"] and isinstance(result, dict):
            error = result.get("error")
            if isinstance(error, str):
                entry["error"] = error[:512]
        self._write_action_entry(entry)

    def _record_release_action(self, result):
        entry = {
            "time": round(wall_time(), 3),
            "session_id": self.session_id,
            "ok": isinstance(result, dict) and result.get("ok") is True,
        }
        if not entry["ok"] and isinstance(result, dict):
            error = result.get("error")
            if isinstance(error, str):
                entry["error"] = error[:512]
        self._write_action_entry(entry)

    def status(self):
        with self._state_lock:
            stopping, stop_reason = self._stopping, self._stop_reason
            child_rc, actions = self._child_rc, self._action_count
        polled = self.game.poll()
        if polled is not None and child_rc is None:
            child_rc = polled
        now = monotonic()
        remaining = self.deadline_mono - now
        action_remaining = self.stop_deadline_mono - now
        if child_rc is not None:
            state = "exited"
        elif stopping or action_remaining <= 0:
            state = "stopping"
        else:
            state = "running"
        payload = {
            "ok": True, "session_id": self.session_id, "running": state == "running",
            "state": state, "preset": self.preset, "seconds": self.seconds,
            "remaining_seconds": round(max(0.0, remaining), 3),
            "action_remaining_seconds": round(max(0.0, action_remaining), 3),
            "deadline_unix": self.deadline_unix, "pad_ready": self.pad is not None,
            "dual": self.dual, "human_ai": self.human_ai,
            "child_pid": getattr(self.game, "pid", None), "exit_code": child_rc,
            "actions": actions,
        }
        if stop_reason is not None:
            payload["stop_reason"] = stop_reason
        return payload

    def wait_for_bridge(self, socket_path, timeout=BRIDGE_READY_SECONDS):
        self.start_monitors()
        ready_deadline = min(monotonic() + max(0.0, timeout), self.stop_deadline_mono)
        last_error = None
        while True:
            self._drain_signal()
            exit_code = self.game.poll()
            if exit_code is not None:
                with self._state_lock:
                    self._child_rc = exit_code
                result = self._make_result(exit_code, "exited", False)
                result.update(
                    ok=False,
                    error="game exited before bridge ready (exit code {})".format(
                        exit_code))
                return result
            if self._stopping:
                return self._finish_stop()
            now = monotonic()
            if now >= self.stop_deadline_mono:
                self.request_stop("deadline")
                return self._finish_stop()
            if now >= ready_deadline:
                detail = f"bridge not ready: {last_error}" if last_error else "bridge not ready"
                self.request_stop("bridge_unavailable")
                return self._finish_stop(error=detail, reason="bridge_unavailable")
            try:
                if self.human_ai:
                    self.pad = create_pad(str(socket_path), human_ai=True)
                elif self.dual:
                    self.pad = create_pad(str(socket_path), dual=True)
                else:
                    self.pad = create_pad(str(socket_path))
            except Exception as exc:
                last_error = str(exc) or type(exc).__name__
            else:
                if self._stopping:
                    return self._finish_stop()
                return None
            wait_for = min(ready_deadline, self.stop_deadline_mono) - monotonic()
            if wait_for > 0:
                self._stop_event.wait(min(0.05, wait_for))

    def supervise(self):
        self.start_monitors()
        while True:
            self._drain_signal()
            exit_code = self.game.poll()
            if exit_code is not None:
                with self._state_lock:
                    self._child_rc = exit_code
                return self._make_result(exit_code, "exited", False)
            if self._stopping:
                break
            remaining = self.stop_deadline_mono - monotonic()
            if remaining <= 0:
                self.request_stop("deadline")
                break
            self._stop_event.wait(min(0.05, max(0.0, remaining)))
        return self._finish_stop()

    def _finish_stop(self, error=None, reason=None):
        with self._state_lock:
            stop_reason = reason or self._stop_reason or "stop"
            exit_code = self._child_rc
        forced = False
        if exit_code is None:
            exit_code = self.game.poll()
        if exit_code is None:
            grace = max(0.0, min(STOP_GRACE_SECONDS, self.deadline_mono - monotonic()))
            exit_code, forced = stop_child(self.game, grace)
        with self._state_lock:
            self._child_rc = exit_code
        result = self._make_result(exit_code, stop_reason, forced)
        if error is not None:
            result.update(ok=False, error=error)
        return result

    def _make_result(self, exit_code, reason, forced):
        result = {
            "ok": exit_code == 0 and not forced, "session_id": self.session_id,
            "preset": self.preset, "exit_code": exit_code, "forced_stop": forced,
            "stop_reason": reason,
            "elapsed_seconds": round(max(0.0, monotonic() - self.started_mono), 3),
        }
        if forced:
            result["error"] = "child required SIGKILL after grace"
        return result


def start_session(seconds, app=None, preset="normal", output=None, telemetry=False,
                  perf_diag=False, dual=False, human_ai=False, sync_timing=False,
                  spin_sleep=False, readback_resolve=None):
    seconds = validate_seconds(seconds)
    preset = validate_preset(preset)
    if dual and human_ai:
        raise SessionError("dual and human_ai are mutually exclusive")
    if readback_resolve is not None and readback_resolve not in ("full", "some", "fast"):
        raise SessionError("readback_resolve must be 'full', 'some', or 'fast'")
    lock_fd = acquire_start_lock()
    try:
        return _start_session_locked(
            seconds, app, preset, output, telemetry, perf_diag, dual,
            sync_timing=sync_timing, spin_sleep=spin_sleep,
            readback_resolve=readback_resolve, human_ai=human_ai)
    finally:
        release_start_lock(lock_fd)


def _announce(output, payload):
    print(json.dumps(payload, sort_keys=True), file=output, flush=True)


def _start_session_locked(seconds, app, preset, output, telemetry=False,
                          perf_diag=False, dual=False, sync_timing=False,
                          spin_sleep=False, readback_resolve=None,
                          human_ai=False):
    if dual and human_ai:
        raise SessionError("dual and human_ai are mutually exclusive")
    if sync_timing and not perf_diag:
        raise SessionError("sync_timing requires perf_diag")
    if readback_resolve is not None and readback_resolve not in ("full", "some", "fast"):
        raise SessionError("readback_resolve must be 'full', 'some', or 'fast'")
    app_path = resolve_app(
        app, preset, telemetry=telemetry, spin_sleep=spin_sleep)
    preflight_app(app_path)
    output = sys.stdout if output is None else output
    session_id, session_path = create_session_directory()
    frames = session_path / "frames"
    frames.mkdir(mode=0o700)
    xdg = session_path / "xdg"
    for directory in (xdg, xdg / "config", xdg / "cache",
                      session_path / "home", session_path / "user", session_path / "cache"):
        directory.mkdir(parents=True, exist_ok=True)
    action_log = session_path / "actions.jsonl"
    action_log.write_text("", encoding="utf-8")
    os.chmod(action_log, 0o600)

    socket_dir = Path(tempfile.mkdtemp(prefix="rst-", dir="/tmp"))
    os.chmod(socket_dir, 0o700)
    control_path = socket_dir / CONTROL_SOCKET_NAME
    pad_socket = socket_dir / PAD_SOCKET_NAME
    started_mono = monotonic()
    started_unix = wall_time()
    deadline_mono = started_mono + seconds
    deadline_unix = started_unix + seconds
    game = pad = endpoint = supervisor = console = result = error = None
    announced = False
    startup_failed = False

    try:
        binary, data_root = prepare_bundle(app_path, socket_dir)
        environment = build_game_environment(
            session_path, frames, pad_socket, preset, telemetry=telemetry,
            dual=dual, human_ai=human_ai)
        arguments = build_game_arguments(binary, data_root, session_path)
        if perf_diag:
            environment["RESTREET_PERF_DIAG"] = str(session_path / "runtime.jsonl")
            arguments.extend(["--vulkan_log_present_timing=true",
                              f"--perf_log_csv={session_path / 'guest-perf.csv'}"])
            if sync_timing:
                arguments.append("--vulkan_log_sync_timing=true")
        if spin_sleep:
            environment["RESTREET_SPIN_SLEEP"] = "1"
        if readback_resolve is not None:
            arguments.append(f"--readback_resolve={readback_resolve}")
        console = (session_path / "console.log").open("wb")
        game = subprocess.Popen(
            arguments, cwd=str(binary.parent), env=environment,
            stdin=subprocess.DEVNULL, stdout=console, stderr=subprocess.STDOUT,
            start_new_session=True)
        supervisor = SessionSupervisor(
            session_id, session_path, preset, seconds, game, None,
            deadline_mono, deadline_unix, started_mono=started_mono,
            action_log=action_log, dual=dual, human_ai=human_ai)
        supervisor.install_signals()
        endpoint = ControlEndpoint(control_path, supervisor.handle_control)
        endpoint.start()
        _write_json(session_path / "session.json", {
            "session_id": session_id, "state": "running", "preset": preset,
            "seconds": seconds, "started_unix": started_unix,
            "deadline_unix": deadline_unix,
            "action_deadline_unix": deadline_unix - STOP_GRACE_SECONDS,
            "deadline_mono": deadline_mono,
            "action_deadline_mono": deadline_mono - STOP_GRACE_SECONDS,
            "pid": os.getpid(), "child_pid": getattr(game, "pid", None),
            "frames": "frames", "action_log": "actions.jsonl",
            "capture_interval_ms": CAPTURE_INTERVAL_MS,
            "telemetry": bool(telemetry), "perf_diag": bool(perf_diag),
            "sync_timing": bool(sync_timing), "spin_sleep": bool(spin_sleep),
            "readback_resolve": readback_resolve, "dual": bool(dual),
            "human_ai": bool(human_ai),
            "control_socket": str(control_path),
        })
        initial = supervisor.wait_for_bridge(
            pad_socket, timeout=min(BRIDGE_READY_SECONDS, max(0.0, seconds - STOP_GRACE_SECONDS)))
        pad = supervisor.pad
        if initial is None:
            _announce(output, {
                "ok": True, "session_id": session_id, "preset": preset,
                "seconds": seconds, "deadline_unix": deadline_unix,
                "telemetry": bool(telemetry), "dual": bool(dual),
                "human_ai": bool(human_ai)})
            announced = True
            result = supervisor.supervise()
        else:
            result = initial
            startup_failed = True
            detail = result.get("error")
            if not isinstance(detail, str) or not detail:
                reason = result.get("stop_reason")
                if reason == "exited":
                    detail = "game exited before bridge ready (exit code {})".format(
                        result.get("exit_code"))
                else:
                    detail = "session stopped before bridge ready ({})".format(
                        reason or "stop")
            _announce(output, {"ok": False, "session_id": session_id,
                               "error": detail})
            announced = True
    except Exception as exc:
        error = str(exc) or type(exc).__name__
    finally:
        if supervisor is not None:
            supervisor.restore_signals()
        exit_code = forced_extra = None
        if game is not None:
            exit_code, forced_extra = stop_child(game)
        if result is None:
            result = {
                "ok": error is None and exit_code == 0 and not forced_extra,
                "session_id": session_id, "preset": preset, "exit_code": exit_code,
                "forced_stop": bool(forced_extra),
                "stop_reason": "error" if error is not None else "exited",
                "elapsed_seconds": round(max(0.0, monotonic() - started_mono), 3)}
            if error is not None:
                result["error"] = error
        if error is not None:
            print(error, file=sys.stderr, flush=True)
            if not announced:
                _announce(output, {"ok": False, "session_id": session_id, "error": error})
        if pad is not None:
            try:
                pad.close()
            except Exception:
                pass
        if endpoint is not None:
            try:
                endpoint.close()
            except Exception:
                pass
        if console is not None:
            try:
                console.close()
            except OSError:
                pass
        try:
            _write_json(session_path / "result.json", result)
        except OSError:
            pass
        try:
            metadata = _read_json(session_path / "session.json") or {}
        except SessionError:
            metadata = {}
        if metadata:
            metadata.update(state="exited", exit_code=result.get("exit_code"),
                            completed_unix=wall_time())
            metadata.pop("control_socket", None)
            try:
                _write_json(session_path / "session.json", metadata)
            except OSError:
                pass
        for cleanup_path in (frames / CAPTURE_PAUSE_REQUEST,
                             frames / CAPTURE_PAUSE_ACK,
                             session_path / CAPTURE_PAUSE_STATE):
            try:
                cleanup_path.unlink()
            except OSError:
                pass
        shutil.rmtree(socket_dir, ignore_errors=True)
    if error is not None:
        return 1
    status = process_exit_code(result.get("exit_code"))
    if startup_failed and status == 0:
        return 1
    return status
