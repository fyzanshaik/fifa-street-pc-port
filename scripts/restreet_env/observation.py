"""Read one fresh, validated RGB frame from a continuous capture session.

observe(frames, after=-1, timeout=3.0) waits for a fresh nonblack latest.ppm /
latest-frame.txt pair newer than ``after``, validates it with the same rules as
scripts/verify-macos-capture.py, converts it to a single overwritten PNG in the
session, and returns a JSON-serialisable result dict.

The capture worker writes latest.ppm before latest-frame.txt. Both use atomic
renames, so a reader can still see pairs from adjacent frames; those are
rejected as torn and retried until the deadline. Input capture files are only
read, never modified. The PNG is written to a temp file in the same directory
and renamed over observation.png, so disk use stays bounded to one PNG.
"""

import importlib.util
import json
import math
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path

POLL_SECONDS = 0.025
FUTURE_SKEW_SECONDS = 2.0
MIN_STALE_AGE_SECONDS = 1.5
MAX_STALE_AGE_SECONDS = 12.0
OUTPUT_NAME = "observation.png"
NATIVE_ENV_DISABLE = "RESTREET_OBSERVE_DISABLE_NATIVE"

_HERE = Path(__file__).resolve().parent
_SOURCE_DIR = _HERE.parent
_NATIVE_SOURCE = _HERE / "observe_frame.cpp"
_NATIVE_LOCK = threading.Lock()
_NATIVE_STATE = None
_NATIVE_CHECKED = False
_VERIFIER = None


def _verifier():
    global _VERIFIER
    if _VERIFIER is None:
        path = _SOURCE_DIR / "verify-macos-capture.py"
        spec = importlib.util.spec_from_file_location("restreet_verify_macos_capture", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _VERIFIER = module
    return _VERIFIER


def _reject(category, detail):
    raise _verifier().Rejected(category, detail)


class _DeadlineExceeded(Exception):
    pass


def _native_cache_dir():
    return Path(tempfile.gettempdir()) / ("restreet-env-" + str(os.getuid()))


def _private_cache_dir(path):
    """True only for a real directory owned by us and inaccessible to others."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        except OSError:
            return False
        try:
            info = os.lstat(path)
        except OSError:
            return False
    except OSError:
        return False
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and
            (stat.S_IMODE(info.st_mode) & 0o077) == 0)


def _trusted_binary(path):
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
            (stat.S_IMODE(info.st_mode) & 0o111) != 0 and
            (stat.S_IMODE(info.st_mode) & 0o022) == 0)


def _native_helper(deadline):
    """Compile observe_frame.cpp once into our private cache and return its path."""
    global _NATIVE_STATE, _NATIVE_CHECKED
    disabled = os.environ.get(NATIVE_ENV_DISABLE, "").strip().lower()
    if disabled in ("1", "true", "yes", "on"):
        return None
    with _NATIVE_LOCK:
        if _NATIVE_CHECKED:
            if (_NATIVE_STATE and _trusted_binary(_NATIVE_STATE) and
                    _private_cache_dir(Path(_NATIVE_STATE).parent)):
                return _NATIVE_STATE
            return None
        if not _NATIVE_SOURCE.is_file():
            _NATIVE_CHECKED = True
            _NATIVE_STATE = None
            return None
        compiler = shutil.which("clang++") or "/usr/bin/clang++"
        if not Path(compiler).is_file():
            _NATIVE_CHECKED = True
            _NATIVE_STATE = None
            return None
        try:
            source = _NATIVE_SOURCE.read_bytes()
        except OSError:
            _NATIVE_CHECKED = True
            _NATIVE_STATE = None
            return None
        digest = __import__("hashlib").sha256(
            source + b"\0" + str(compiler).encode("utf-8") + b"\0-O2-std=c++17-zlib"
        ).hexdigest()[:16]
        cache = _native_cache_dir()
        if not _private_cache_dir(cache):
            _NATIVE_CHECKED = True
            _NATIVE_STATE = None
            return None
        binary = cache / ("observe_frame-" + digest)
        if _trusted_binary(binary):
            _NATIVE_STATE = str(binary)
            _NATIVE_CHECKED = True
            return _NATIVE_STATE
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _DeadlineExceeded()
        temp_fd = None
        temp_name = None
        try:
            temp_fd, temp_name = tempfile.mkstemp(dir=str(cache), prefix=".observe_frame.", suffix=".tmp")
            os.close(temp_fd)
            temp_fd = None
            subprocess.run(
                [compiler, "-O2", "-std=c++17", "-o", temp_name, str(_NATIVE_SOURCE), "-lz"],
                check=True, capture_output=True, timeout=min(30.0, remaining),
            )
            os.chmod(temp_name, 0o700)
            if not _trusted_binary(temp_name):
                raise OSError("untrusted helper")
            os.replace(temp_name, binary)
            temp_name = None
            _NATIVE_STATE = str(binary)
            _NATIVE_CHECKED = True
        except subprocess.TimeoutExpired:
            raise _DeadlineExceeded()
        except (OSError, subprocess.SubprocessError):
            _NATIVE_STATE = None
            _NATIVE_CHECKED = True
        finally:
            if temp_fd is not None:
                try:
                    os.close(temp_fd)
                except OSError:
                    pass
            if temp_name is not None:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
        return _NATIVE_STATE


def _max_age(interval_ms):
    return max(MIN_STALE_AGE_SECONDS,
               min(MAX_STALE_AGE_SECONDS, 2.5 * interval_ms / 1000.0 + 0.5))


def _stat_key(info):
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)


def _check_file_age(path, max_age, kind, category, missing_detail):
    try:
        info = os.stat(path)
    except FileNotFoundError:
        _reject(category, missing_detail)
    except OSError:
        _reject(category, kind + "_unreadable")
    if not os.path.isfile(path):
        _reject(category, kind + "_not_regular")
    now = time.time()
    age = now - info.st_mtime
    if age > max_age:
        _reject("stale_capture", kind + "_stale")
    if age < -FUTURE_SKEW_SECONDS:
        _reject("stale_capture", kind + "_future")
    return info, age


def _png_chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data +
            struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def _write_png_python(path, width, height, payload, deadline):
    row_bytes = width * 3
    rows = []
    for row in range(height):
        if (row & 31) == 0 and time.monotonic() >= deadline:
            raise _DeadlineExceeded()
        rows.append(b"\x00" + payload[row * row_bytes:(row + 1) * row_bytes])
    filtered = b"".join(rows)
    if time.monotonic() >= deadline:
        raise _DeadlineExceeded()
    compressed = zlib.compress(filtered, 1)
    if time.monotonic() >= deadline:
        raise _DeadlineExceeded()
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", header) +
           _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b""))
    if time.monotonic() >= deadline:
        raise _DeadlineExceeded()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        written = 0
        while written < len(png):
            if time.monotonic() >= deadline:
                raise _DeadlineExceeded()
            written += os.write(fd, png[written:])
    finally:
        os.close(fd)


def _compute_stats(payload, deadline):
    fnv = 0xCBF29CE484222325
    nonblack = 0
    max_channel = 0
    for offset in range(0, len(payload), 3):
        if (offset & 0xFFFF) == 0 and time.monotonic() >= deadline:
            raise _DeadlineExceeded()
        red = payload[offset]
        green = payload[offset + 1]
        blue = payload[offset + 2]
        if red or green or blue:
            nonblack += 1
        if red > max_channel:
            max_channel = red
        if green > max_channel:
            max_channel = green
        if blue > max_channel:
            max_channel = blue
        fnv = ((fnv ^ red) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
        fnv = ((fnv ^ green) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
        fnv = ((fnv ^ blue) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    if time.monotonic() >= deadline:
        raise _DeadlineExceeded()
    return nonblack, max_channel, fnv


def _render_python(ppm_path, temp_path, deadline):
    verifier = _verifier()
    if time.monotonic() >= deadline:
        raise _DeadlineExceeded()
    image_bytes, error = verifier.read_regular(ppm_path, verifier.MAX_IMAGE_BYTES)
    if error is not None:
        _reject("malformed_image", "missing_image" if error == "missing" else "image_" + error)
    if time.monotonic() >= deadline:
        raise _DeadlineExceeded()
    header = verifier.PPM_HEADER_RE.match(image_bytes)
    if header is None:
        _reject("malformed_image", "bad_ppm_header")
    width = int(header.group(1))
    height = int(header.group(2))
    if width > verifier.MAX_DIMENSION or height > verifier.MAX_DIMENSION:
        _reject("malformed_image", "image_too_large")
    payload = image_bytes[header.end():]
    if len(payload) != width * height * 3:
        _reject("malformed_image", "ppm_size_mismatch")
    nonblack, max_channel, checksum = _compute_stats(payload, deadline)
    _write_png_python(temp_path, width, height, payload, deadline)
    return {
        "width": width,
        "height": height,
        "nonblack": nonblack,
        "max_channel": max_channel,
        "checksum": checksum,
    }


def _render_native(helper, ppm_path, temp_path, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _DeadlineExceeded()
    try:
        completed = subprocess.run(
            [helper, str(ppm_path), str(temp_path)],
            capture_output=True, text=True, timeout=max(0.001, remaining), check=False,
        )
    except subprocess.TimeoutExpired:
        raise _DeadlineExceeded()
    except (OSError, subprocess.SubprocessError):
        return None
    if time.monotonic() >= deadline:
        raise _DeadlineExceeded()
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().splitlines()
        detail = detail[-1] if detail else "helper_failed"
        if detail in ("unreadable", "not_regular", "too_large"):
            _reject("malformed_image", "image_" + detail)
        _reject("malformed_image", detail if detail in ("bad_ppm_header", "ppm_size_mismatch") else "helper_failed")
    try:
        stats = json.loads(completed.stdout)
        return {
            "width": int(stats["width"]),
            "height": int(stats["height"]),
            "nonblack": int(stats["nonblack"]),
            "max_channel": int(stats["max_channel"]),
            "checksum": int(stats["checksum"], 16),
        }
    except (KeyError, TypeError, ValueError):
        _reject("malformed_image", "helper_output")


def _validate_stats(meta, stats):
    if stats["width"] != meta["width"] or stats["height"] != meta["height"]:
        _reject("torn_pair", "image_dimensions_mismatch")
    if stats["nonblack"] != meta["nonblack"]:
        _reject("torn_pair", "nonblack_mismatch")
    if stats["max_channel"] != meta["max_channel"]:
        _reject("torn_pair", "max_channel_mismatch")
    if stats["checksum"] != meta["checksum"]:
        _reject("torn_pair", "checksum_mismatch")
    if stats["nonblack"] == 0 or stats["max_channel"] == 0:
        _reject("blank_output", "all_black")


def _base_result():
    return {
        "ok": False,
        "frame": None,
        "width": None,
        "height": None,
        "checksum": None,
        "elapsed": 0.0,
        "image_path": None,
        "error": None,
        "detail": None,
        "capture_elapsed": None,
        "age": None,
        "attempts": 0,
        "rejected_attempts": 0,
        "rejections": {},
    }


def _inspect(frames_dir, after, deadline, cache, output_png):
    verifier = _verifier()
    meta_path = frames_dir / "latest-frame.txt"
    ppm_path = frames_dir / "latest.ppm"
    if time.monotonic() >= deadline:
        raise _DeadlineExceeded()

    meta_bytes, meta_error = verifier.read_regular(meta_path, verifier.MAX_METADATA_BYTES)
    if meta_error == "missing":
        return None
    if meta_error is not None:
        _reject("malformed_metadata", "metadata_" + meta_error)
    meta = verifier.parse_metadata(meta_bytes)
    verifier.check_session_metadata(frames_dir, meta["interval_ms"])

    max_age = _max_age(meta["interval_ms"])
    meta_stat, meta_age = _check_file_age(
        meta_path, max_age, "metadata", "malformed_metadata", "metadata_missing")
    ppm_stat, ppm_age = _check_file_age(
        ppm_path, max_age, "image", "malformed_image", "missing_image")

    signature = (meta_bytes, _stat_key(meta_stat), _stat_key(ppm_stat))
    if signature in cache:
        cached = cache[signature]
        if cached[0] == "reject":
            raise verifier.Rejected(cached[1], cached[2])
        return ("not_newer", meta)

    temp_fd, temp_name = tempfile.mkstemp(dir=str(frames_dir), prefix=".observation.", suffix=".tmp")
    os.close(temp_fd)
    published = False
    try:
        helper = _native_helper(deadline)
        stats = None
        if helper is not None:
            stats = _render_native(helper, ppm_path, temp_name, deadline)
        if stats is None:
            stats = _render_python(ppm_path, temp_name, deadline)
        _validate_stats(meta, stats)

        if time.monotonic() >= deadline:
            raise _DeadlineExceeded()
        meta_bytes_after, error_after = verifier.read_regular(meta_path, verifier.MAX_METADATA_BYTES)
        if error_after is not None or meta_bytes_after != meta_bytes:
            _reject("torn_pair", "metadata_changed")
        try:
            ppm_stat_after = os.stat(ppm_path)
        except OSError:
            _reject("torn_pair", "image_changed")
        if _stat_key(ppm_stat_after) != _stat_key(ppm_stat):
            _reject("torn_pair", "image_changed")

        if meta["frame"] <= after:
            cache[signature] = ("old",)
            return ("not_newer", meta)

        if time.monotonic() >= deadline:
            raise _DeadlineExceeded()
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, output_png)
        published = True

        meta_bytes_final, error_final = verifier.read_regular(meta_path, verifier.MAX_METADATA_BYTES)
        if error_final is not None or meta_bytes_final != meta_bytes:
            _reject("torn_pair", "metadata_changed")
        if time.monotonic() >= deadline:
            raise _DeadlineExceeded()

        now = time.time()
        if now - meta_stat.st_mtime > max_age or now - ppm_stat.st_mtime > max_age:
            _reject("stale_capture", "file_stale")
        return ("ok", meta, meta_age, ppm_age)
    except verifier.Rejected as rejection:
        if not published:
            cache[signature] = ("reject", rejection.category, rejection.detail)
        raise
    finally:
        if not published:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def observe(frames, *, after=-1, timeout=3.0):
    """Return one fresh validated frame from a continuous capture directory.

    ``frames`` is the directory containing latest-frame.txt, latest.ppm and
    capture-metadata.txt. ``after`` is the last frame index already consumed;
    only a strictly newer frame is accepted. Waits until ``timeout`` seconds.
    """
    started = time.monotonic()
    result = _base_result()
    cache = {}
    rejections = dict(result["rejections"])
    attempts = 0
    last_rejection = None
    saw_metadata = False

    def finish():
        result["elapsed"] = round(time.monotonic() - started, 3)
        result["attempts"] = attempts
        result["rejected_attempts"] = sum(rejections.values())
        result["rejections"] = rejections
        return result

    try:
        frames_path = Path(frames).resolve()
    except (OSError, TypeError, ValueError):
        result["error"] = "bad_arguments"
        result["detail"] = "frames"
        return finish()
    if isinstance(after, bool) or not isinstance(after, int):
        result["error"] = "bad_arguments"
        result["detail"] = "after"
        return finish()
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout < 0:
        result["error"] = "bad_arguments"
        result["detail"] = "timeout"
        return finish()
    if not frames_path.exists():
        result["error"] = "missing_directory"
        result["detail"] = None
        return finish()
    if not frames_path.is_dir():
        result["error"] = "not_a_directory"
        result["detail"] = None
        return finish()

    deadline = started + float(timeout)
    output_png = frames_path / OUTPUT_NAME
    verifier = _verifier()
    while True:
        if time.monotonic() >= deadline:
            break
        attempts += 1
        try:
            outcome = _inspect(frames_path, after, deadline, cache, output_png)
        except _DeadlineExceeded:
            rejections["timeout"] = rejections.get("timeout", 0) + 1
            if last_rejection is None and not saw_metadata:
                last_rejection = ("timeout", "deadline")
            break
        except verifier.Rejected as rejection:
            rejections[rejection.category] = rejections.get(rejection.category, 0) + 1
            last_rejection = (rejection.category, rejection.detail)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(POLL_SECONDS, remaining))
            continue
        except OSError:
            rejections["io_error"] = rejections.get("io_error", 0) + 1
            last_rejection = ("io_error", "filesystem")
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(POLL_SECONDS, remaining))
            continue
        if outcome is None:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(POLL_SECONDS, remaining))
            continue
        if outcome[0] == "not_newer":
            saw_metadata = True
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(POLL_SECONDS, remaining))
            continue

        if time.monotonic() >= deadline:
            rejections["timeout"] = rejections.get("timeout", 0) + 1
            if last_rejection is None:
                last_rejection = ("timeout", "deadline")
            break
        saw_metadata = True
        _, meta, meta_age, ppm_age = outcome
        result.update({
            "ok": True,
            "frame": meta["frame"],
            "width": meta["width"],
            "height": meta["height"],
            "checksum": meta["checksum_text"],
            "image_path": str(output_png),
            "capture_elapsed": meta["elapsed"],
            "age": round(max(meta_age, ppm_age), 3),
        })
        return finish()

    if last_rejection is not None:
        result["error"], result["detail"] = last_rejection
    elif saw_metadata:
        result["error"] = "stale_capture"
        result["detail"] = "no_new_frames"
    else:
        result["error"] = "timeout"
        result["detail"] = "no_capture_metadata"
    return finish()
