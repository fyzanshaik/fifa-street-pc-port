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
AGENT_CHECK = SCRIPTS / "run-macos-agent-check.py"

MIN_SECONDS = 30.0
MAX_SECONDS = 900.0
STOP_GRACE_SECONDS = 8.0
BRIDGE_READY_SECONDS = 20.0
CAPTURE_INTERVAL_MS = 500
MIN_HOLD_MS = 40
MAX_HOLD_MS = 3000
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


def resolve_app(app, preset):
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
        return candidate
    target = Path(app).expanduser() if app is not None else DEFAULT_APP
    return target.resolve()


def preflight_app(app):
    preflight = runpy.run_path(str(AGENT_CHECK)).get("preflight")
    if not callable(preflight):
        raise SessionError("agent preflight unavailable")
    preflight(Path(app))


def sanitized_environment(base=None):
    source = os.environ if base is None else base
    return {key: value for key, value in source.items()
            if not key.startswith(SANITIZED_ENV_PREFIXES)}


def build_game_environment(session, frames, pad_socket, preset, base=None):
    validate_preset(preset)
    env = sanitized_environment(base)
    xdg = session / "xdg"
    env.update({
        "RESTREET_CAPTURE_DIR": str(frames),
        "RESTREET_CAPTURE_INTERVAL_MS": str(CAPTURE_INTERVAL_MS),
        "RESTREET_CONTROL_MODE": "agent-cpu",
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


def create_pad(socket_path):
    from restreet_env.pad import Pad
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


def normalize_action_fields(payload):
    if not isinstance(payload, dict):
        raise SessionError("invalid action")
    if set(payload) - set(ACTION_FIELDS):
        raise SessionError("unexpected action field")
    if "buttons" not in payload:
        raise SessionError("buttons required")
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


def _metadata_deadline(meta, action=False):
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
        try:
            self.request.settimeout(2.0)
            raw = self.rfile.readline(MAX_CONTROL_REQUEST_BYTES + 1)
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
        except OSError:
            pass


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


def _stdin_should_monitor():
    try:
        return os.isatty(sys.stdin.fileno())
    except (AttributeError, OSError, ValueError):
        return False


class SessionSupervisor:
    def __init__(self, session_id, session_path, preset, seconds, game, pad=None,
                 deadline_mono=None, deadline_unix=None, started_mono=None,
                 action_log=None):
        self.session_id = session_id
        self.session_path = Path(session_path)
        self.preset = preset
        self.seconds = seconds
        self.game = game
        self.pad = pad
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
            if set(request) - (set(ACTION_FIELDS) | {"cmd"}):
                raise SessionError("unexpected action field")
            fields = {key: value for key, value in request.items() if key != "cmd"}
            try:
                action = normalize_action_fields(fields)
            except SessionError as exc:
                self._record_action(fields, {"ok": False, "error": str(exc)})
                raise
            return self.act(action)
        raise SessionError("unsupported command")

    def _check_live(self, hold_ms):
        with self._state_lock:
            stopping, reason = self._stopping, self._stop_reason
        if self.pad is None:
            return "pad not ready"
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

    def act(self, action):
        with self._action_lock:
            error = self._check_live(action["hold_ms"])
            if error is not None:
                result = {"ok": False, "error": error}
                self._record_action(action, result)
                return result
            try:
                result = self.pad.act(
                    buttons=action["buttons"], hold_ms=action["hold_ms"],
                    lx=action["lx"], ly=action["ly"], rx=action["rx"],
                    ry=action["ry"], lt=action["lt"], rt=action["rt"])
            except Exception as exc:
                result = {"ok": False, "error": f"pad error: {exc}"}
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid pad response"}
            self._record_action(action, result)
            return result

    def _record_action(self, fields, result):
        entry = {"time": round(wall_time(), 3), "session_id": self.session_id}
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
        with self._log_lock:
            with self.action_log.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")
                handle.flush()
            self._action_count += 1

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


def start_session(seconds, app=None, preset="normal", output=None):
    seconds = validate_seconds(seconds)
    preset = validate_preset(preset)
    lock_fd = acquire_start_lock()
    try:
        return _start_session_locked(seconds, app, preset, output)
    finally:
        release_start_lock(lock_fd)


def _announce(output, payload):
    print(json.dumps(payload, sort_keys=True), file=output, flush=True)


def _start_session_locked(seconds, app, preset, output):
    app_path = resolve_app(app, preset)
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
        environment = build_game_environment(session_path, frames, pad_socket, preset)
        arguments = build_game_arguments(binary, data_root, session_path)
        console = (session_path / "console.log").open("wb")
        game = subprocess.Popen(
            arguments, cwd=str(binary.parent), env=environment,
            stdin=subprocess.DEVNULL, stdout=console, stderr=subprocess.STDOUT,
            start_new_session=True)
        supervisor = SessionSupervisor(
            session_id, session_path, preset, seconds, game, None,
            deadline_mono, deadline_unix, started_mono=started_mono,
            action_log=action_log)
        supervisor.install_signals()
        endpoint = ControlEndpoint(control_path, supervisor.handle_control)
        endpoint.start()
        _write_json(session_path / "session.json", {
            "session_id": session_id, "state": "running", "preset": preset,
            "seconds": seconds, "started_unix": started_unix,
            "deadline_unix": deadline_unix,
            "action_deadline_unix": deadline_unix - STOP_GRACE_SECONDS,
            "pid": os.getpid(), "child_pid": getattr(game, "pid", None),
            "frames": "frames", "action_log": "actions.jsonl",
            "capture_interval_ms": CAPTURE_INTERVAL_MS,
            "control_socket": str(control_path),
        })
        initial = supervisor.wait_for_bridge(
            pad_socket, timeout=min(BRIDGE_READY_SECONDS, max(0.0, seconds - STOP_GRACE_SECONDS)))
        pad = supervisor.pad
        if initial is None:
            _announce(output, {
                "ok": True, "session_id": session_id, "preset": preset,
                "seconds": seconds, "deadline_unix": deadline_unix})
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
        shutil.rmtree(socket_dir, ignore_errors=True)
    if error is not None:
        return 1
    status = process_exit_code(result.get("exit_code"))
    if startup_failed and status == 0:
        return 1
    return status
