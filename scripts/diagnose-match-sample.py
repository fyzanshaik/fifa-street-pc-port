#!/usr/bin/env python3
"""Bounded, low-overhead, read-only live sampler for an already-running PID.

Observes one external PID with macOS ``ps``/``ps -M`` and optionally drains
``<session-dir>/pitch.bin`` through ``restreet_env.pitch``. It never reads
images or user profiles, never signals the target process, and writes compact
JSONL records plus one compact JSON summary on stdout.
"""

import argparse
import ctypes
import ctypes.util
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from restreet_env import pitch as pitch_telemetry  # noqa: E402

MAX_METADATA_BYTES = 4096
STATE_RE = re.compile(r"^[A-Za-z0-9+<>]+$")

_INTERRUPTED = False

HOST_HEALTH_MIN_INTERVAL = 1.0
VM_STAT_PATH = "/usr/bin/vm_stat"
VM_STAT_TIMEOUT_SECONDS = 0.5
THERMAL_STATES = {
    0: "nominal",
    1: "fair",
    2: "serious",
    3: "critical",
}
VM_STAT_COUNTER_FIELDS = (
    "compressions", "decompressions", "swapins", "swapouts", "pageouts",
)
VM_STAT_FIELDS = ("page_size_bytes",) + VM_STAT_COUNTER_FIELDS
HOST_HEALTH_FIELDS = ("thermal_state", "low_power_mode") + VM_STAT_FIELDS
VM_STAT_LABELS = {
    "compressions": "compressions",
    "decompressions": "decompressions",
    "swapins": "swapins",
    "swapouts": "swapouts",
    "pageouts": "pageouts",
}
_OBJC_HANDLES = None


def _default_mono_ns():
    try:
        return time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    except (AttributeError, OSError):
        return time.monotonic_ns()


def _default_wall():
    return datetime.now(timezone.utc)


def _utc_iso(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _compact_json(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def unknown_host_health():
    return {field: None for field in HOST_HEALTH_FIELDS}


def _valid_counter(value, maximum):
    return (isinstance(value, int) and not isinstance(value, bool)
            and 0 <= value <= maximum)


def normalize_host_health(value):
    result = unknown_host_health()
    if not isinstance(value, dict):
        return result
    thermal = value.get("thermal_state")
    if isinstance(thermal, str) and thermal in THERMAL_STATES.values():
        result["thermal_state"] = thermal
    low_power = value.get("low_power_mode")
    if isinstance(low_power, bool):
        result["low_power_mode"] = low_power
    page_size = value.get("page_size_bytes")
    if (_valid_counter(page_size, 1 << 30) and page_size > 0):
        result["page_size_bytes"] = page_size
    for field in VM_STAT_COUNTER_FIELDS:
        counter = value.get(field)
        if _valid_counter(counter, (1 << 64) - 1):
            result[field] = counter
    return result


def parse_vm_stat_output(text):
    result = {field: None for field in VM_STAT_FIELDS}
    if not isinstance(text, str):
        return result
    match = re.search(r"page size of\s+(\d+)\s+bytes", text)
    if match:
        size = int(match.group(1))
        if 0 < size <= (1 << 30):
            result["page_size_bytes"] = size
    for line in text.splitlines():
        label, separator, raw_value = line.partition(":")
        if not separator:
            continue
        field = VM_STAT_LABELS.get(label.strip().lower())
        if field is None:
            continue
        value_text = raw_value.strip()
        if value_text.endswith("."):
            value_text = value_text[:-1].strip()
        if not re.fullmatch(r"\d+", value_text):
            result[field] = None
            continue
        parsed = int(value_text)
        result[field] = (
            parsed if parsed <= (1 << 64) - 1 else None)
    return result


def sample_vm_stat(run_fn=None):
    result = {field: None for field in VM_STAT_FIELDS}
    if run_fn is None:
        run_fn = subprocess.run
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        completed = run_fn(
            [VM_STAT_PATH],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=VM_STAT_TIMEOUT_SECONDS,
            env=env,
        )
    except Exception:
        return result
    output = getattr(completed, "stdout", None)
    if getattr(completed, "returncode", 1) != 0 or not isinstance(output, str):
        return result
    return parse_vm_stat_output(output)


def _typed_msg_send(objc, restype):
    address = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
    if not address:
        raise OSError("objc_msgSend unavailable")
    return ctypes.CFUNCTYPE(
        restype, ctypes.c_void_p, ctypes.c_void_p)(address)


def _load_objc_handles():
    global _OBJC_HANDLES
    if _OBJC_HANDLES is not None:
        return _OBJC_HANDLES
    library_name = (
        ctypes.util.find_library("objc") or "/usr/lib/libobjc.A.dylib")
    objc = ctypes.CDLL(library_name)
    get_class = objc.objc_getClass
    get_class.argtypes = [ctypes.c_char_p]
    get_class.restype = ctypes.c_void_p
    sel_register = objc.sel_registerName
    sel_register.argtypes = [ctypes.c_char_p]
    sel_register.restype = ctypes.c_void_p
    process_class = get_class(b"NSProcessInfo")
    if not process_class:
        raise OSError("NSProcessInfo unavailable")
    selector_names = (
        b"processInfo", b"thermalState", b"isLowPowerModeEnabled")
    selectors = {name: sel_register(name) for name in selector_names}
    if not all(selectors.values()):
        raise OSError("Objective-C selector unavailable")
    handles = {
        "process_class": process_class,
        "sel_process_info": selectors[b"processInfo"],
        "sel_thermal_state": selectors[b"thermalState"],
        "sel_low_power_mode": selectors[b"isLowPowerModeEnabled"],
        "msg_send_object": _typed_msg_send(objc, ctypes.c_void_p),
        "msg_send_long": _typed_msg_send(objc, ctypes.c_long),
        "msg_send_bool": _typed_msg_send(objc, ctypes.c_bool),
    }
    _OBJC_HANDLES = handles
    return handles


def sample_nsprocess_info():
    result = {"thermal_state": None, "low_power_mode": None}
    try:
        handles = _load_objc_handles()
    except Exception:
        return result
    try:
        process = handles["msg_send_object"](
            handles["process_class"], handles["sel_process_info"])
    except Exception:
        return result
    if not process:
        return result
    try:
        raw_thermal = handles["msg_send_long"](
            process, handles["sel_thermal_state"])
        if isinstance(raw_thermal, int) and not isinstance(raw_thermal, bool):
            result["thermal_state"] = THERMAL_STATES.get(raw_thermal)
    except Exception:
        pass
    try:
        low_power = handles["msg_send_bool"](
            process, handles["sel_low_power_mode"])
        if isinstance(low_power, bool):
            result["low_power_mode"] = low_power
    except Exception:
        pass
    return result


def sample_host_health(platform_name=None, nsprocess_info_fn=None,
                       vm_stat_fn=None):
    if platform_name is None:
        platform_name = sys.platform
    if platform_name != "darwin":
        return unknown_host_health()
    combined = unknown_host_health()
    if nsprocess_info_fn is None:
        nsprocess_info_fn = sample_nsprocess_info
    if vm_stat_fn is None:
        vm_stat_fn = sample_vm_stat
    try:
        info = nsprocess_info_fn()
        if isinstance(info, dict):
            combined["thermal_state"] = info.get("thermal_state")
            combined["low_power_mode"] = info.get("low_power_mode")
    except Exception:
        pass
    try:
        vm_stats = vm_stat_fn()
        if isinstance(vm_stats, dict):
            for field in VM_STAT_FIELDS:
                combined[field] = vm_stats.get(field)
    except Exception:
        pass
    return normalize_host_health(combined)


def parse_ps_proc_output(text, pid):
    """Parse ``ps -p PID -o pid=,%cpu=,rss=,vsz=,state=,time=`` output."""
    result = {
        "found": False,
        "exited": False,
        "probe_error": False,
        "state": None,
        "proc": None,
    }
    if not isinstance(text, str):
        result["probe_error"] = True
        return result
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 6:
            continue
        try:
            row_pid = int(fields[0])
            cpu_pct = float(fields[1].replace(",", "."))
            rss_kib = int(fields[2])
            vsz_kib = int(fields[3])
        except ValueError:
            continue
        state = fields[4]
        time_text = fields[5]
        if row_pid != pid:
            continue
        if (not math.isfinite(cpu_pct) or rss_kib < 0 or vsz_kib < 0
                or not STATE_RE.fullmatch(state)):
            continue
        if state.startswith("Z"):
            result["exited"] = True
            result["state"] = state
            return result
        result["found"] = True
        result["state"] = state
        result["proc"] = {
            "pid": row_pid,
            "cpu_pct": cpu_pct,
            "rss_kib": rss_kib,
            "vsz_kib": vsz_kib,
            "state": state,
            "time": time_text,
        }
        return result
    result["exited"] = True
    return result


def sample_proc(pid, timeout=2.0):
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "pid=,%cpu=,rss=,vsz=,state=,time="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"found": False, "exited": False, "probe_error": True,
                "state": None, "proc": None}
    output = completed.stdout
    if not isinstance(output, str):
        return {"found": False, "exited": False, "probe_error": True,
                "state": None, "proc": None}
    if output == "":
        return parse_ps_proc_output(output, pid)
    if completed.returncode != 0:
        return {"found": False, "exited": False, "probe_error": True,
                "state": None, "proc": None}
    parsed = parse_ps_proc_output(output, pid)
    if parsed["state"] is None:
        parsed["probe_error"] = True
    return parsed


def parse_ps_threads_output(text, pid):
    """Parse macOS ``ps -M -p PID`` output.

    The first thread line carries USER PID TT %CPU STAT PRI STIME UTIME COMMAND;
    subsequent thread lines carry PID %CPU STAT PRI STIME UTIME.
    """
    result = {
        "found": False,
        "exited": False,
        "probe_error": False,
        "thread_count": None,
        "threads": [],
    }
    if not isinstance(text, str):
        result["probe_error"] = True
        return result
    threads = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        fields = line.split()
        if (fields[0] == "USER" or "PID" in fields and "%CPU" in fields):
            continue
        parsed = None
        if len(fields) >= 8:
            try:
                row_pid = int(fields[1])
                cpu_pct = float(fields[3].replace(",", "."))
                stat_text, pri_text = fields[4], fields[5]
                stime_text, utime_text = fields[6], fields[7]
                if fields[0] != "USER":
                    parsed = (row_pid, cpu_pct, stat_text, pri_text,
                              stime_text, utime_text)
            except ValueError:
                parsed = None
        if parsed is None and len(fields) >= 6:
            try:
                row_pid = int(fields[0])
                cpu_pct = float(fields[1].replace(",", "."))
                stat_text, pri_text = fields[2], fields[3]
                stime_text, utime_text = fields[4], fields[5]
                parsed = (row_pid, cpu_pct, stat_text, pri_text,
                          stime_text, utime_text)
            except ValueError:
                parsed = None
        if parsed is None:
            continue
        row_pid, cpu_pct, stat_text, pri_text, stime_text, utime_text = parsed
        if row_pid != pid:
            continue
        if (not math.isfinite(cpu_pct) or cpu_pct < 0
                or not STATE_RE.fullmatch(stat_text)):
            continue
        threads.append({
            "i": len(threads) + 1,
            "cpu": round(cpu_pct, 1),
            "stat": stat_text,
            "pri": pri_text,
            "st": stime_text,
            "ut": utime_text,
        })
    if not threads:
        result["exited"] = True
        return result
    result["found"] = True
    result["thread_count"] = len(threads)
    result["threads"] = threads
    return result


def sample_threads(pid, timeout=2.0):
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        completed = subprocess.run(
            ["ps", "-M", "-p", str(pid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"found": False, "exited": False, "probe_error": True,
                "thread_count": None, "threads": []}
    output = completed.stdout
    if not isinstance(output, str):
        return {"found": False, "exited": False, "probe_error": True,
                "thread_count": None, "threads": []}
    if output == "":
        return parse_ps_threads_output(output, pid)
    if completed.returncode != 0 and not output.strip():
        return {"found": False, "exited": False, "probe_error": True,
                "thread_count": None, "threads": []}
    parsed = parse_ps_threads_output(output, pid)
    if not parsed["found"] and not parsed["exited"]:
        parsed["probe_error"] = True
    return parsed


def active_threads(threads, limit=10, min_cpu=1.0):
    selected = [t for t in threads if t.get("cpu", 0.0) >= min_cpu]
    selected.sort(key=lambda t: (-t.get("cpu", 0.0), t.get("i", 0)))
    return [dict(t) for t in selected[:limit]]


def read_frame_meta(session_dir):
    if session_dir is None:
        return None
    path = Path(session_dir) / "frames" / "latest-frame.txt"
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    fd = None
    try:
        fd = os.open(os.fspath(path), flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        if info.st_size <= 0 or info.st_size > MAX_METADATA_BYTES:
            return None
        chunks = []
        remaining = info.st_size + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > MAX_METADATA_BYTES:
            return None
        text = data.decode("ascii")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        if fd is not None:
            os.close(fd)
    text = text.rstrip("\r\n")
    if not text or "\n" in text or "\r" in text:
        return None
    return text


def stat_regular_size(path):
    if path is None:
        return None
    try:
        info = os.stat(os.fspath(path))
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return int(info.st_size)


def _regular_file_exists(path):
    if path is None:
        return False
    try:
        info = os.lstat(os.fspath(path))
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode)


def compact_pitch_row(row):
    players = row.get("players") or []
    return {
        "seq": int(row["seq"]),
        "mono_ns": int(row["monotonic_ns"]),
        "rej": int(row.get("rejected", 0)),
        "tick": row.get("tick"),
        "play_ticks": row.get("play_ticks", row.get("half")),
        "phase": row.get("phase"),
        "paused": row.get("paused"),
        "clock": row.get("clock"),
        "tick_fraction": row.get("tick_fraction"),
        "score": row.get("score"),
        "att": row.get("attempted"),
        "cmp": row.get("completed"),
        "act": row.get("active"),
        "hnd": row.get("handler"),
        "tt": row.get("candidate_team"),
        "ts": row.get("candidate_slot"),
        "npl": len(players),
    }


def drain_pitch(pitch_path, last_seq):
    """Drain new pitch ring records without modifying the file.

    Returns ``(rows, new_last_seq, latest_seq, status, rejected, missed_added,
    raw_rows)`` where ``raw_rows`` are the unchanged ``pitch.history`` dicts.
    """
    if not _regular_file_exists(pitch_path):
        return [], last_seq, None, "missing", 0, 0, []
    try:
        fd = pitch_telemetry._open_regular(pitch_path)
        try:
            latest_seq, rejected = pitch_telemetry._read_header(fd)
        finally:
            os.close(fd)
    except FileNotFoundError:
        return [], last_seq, None, "missing", 0, 0, []
    except (OSError, ValueError) as exc:
        return [], last_seq, None, str(exc) or "unreadable", 0, 0, []

    if latest_seq == 0:
        return [], last_seq, 0, "no_sample", rejected, 0, []

    if last_seq > latest_seq:
        last_seq = 0

    if latest_seq <= last_seq:
        return [], last_seq, latest_seq, "ok", rejected, 0, []

    missed_added = 0
    first = last_seq + 1 if last_seq > 0 else 1
    oldest_available = latest_seq - pitch_telemetry.SLOT_COUNT + 1
    if first < oldest_available:
        if last_seq > 0:
            missed_added = oldest_available - first
        first = oldest_available
    if first < 1:
        first = 1

    last_error = "unreadable"
    for _ in range(2):
        try:
            history = pitch_telemetry.history(pitch_path, first, latest_seq)
            rows = [compact_pitch_row(row) for row in history]
            return (rows, latest_seq, latest_seq, "ok", rejected, missed_added,
                    history)
        except ValueError as exc:
            last_error = str(exc) or "invalid"
            try:
                fd = pitch_telemetry._open_regular(pitch_path)
                try:
                    latest_seq, rejected = pitch_telemetry._read_header(fd)
                finally:
                    os.close(fd)
            except (OSError, ValueError) as header_exc:
                last_error = str(header_exc) or last_error
                break
            if latest_seq <= last_seq:
                return [], last_seq, latest_seq, "ok", rejected, missed_added, []
            oldest_available = latest_seq - pitch_telemetry.SLOT_COUNT + 1
            if first < oldest_available:
                if last_seq > 0:
                    missed_added = max(missed_added,
                                       oldest_available - (last_seq + 1))
                first = oldest_available
            if first < 1:
                first = 1
    return [], last_seq, latest_seq, last_error, rejected, missed_added, []


def _open_positions_output(path):
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    fd = os.open(os.fspath(path), flags, 0o600)
    try:
        return os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise


def _sleep_until(target, monotonic_fn, sleep_fn, should_interrupt):
    while not should_interrupt():
        remaining = target - monotonic_fn()
        if remaining <= 0:
            return
        sleep_fn(min(0.1, remaining))


def run_sampler(pid, session_dir, out_dir, seconds=60.0, interval=1.0,
                ps_proc_fn=None, ps_threads_fn=None,
                monotonic_fn=time.monotonic, mono_ns_fn=_default_mono_ns,
                sleep_fn=time.sleep, should_interrupt=None, wall_fn=_default_wall,
                host_health=False, host_health_fn=None, positions=False):
    if ps_proc_fn is None:
        ps_proc_fn = sample_proc
    if host_health_fn is None:
        host_health_fn = sample_host_health
    if ps_threads_fn is None:
        ps_threads_fn = sample_threads
    if should_interrupt is None:
        should_interrupt = lambda: _INTERRUPTED
    if wall_fn is None:
        wall_fn = _default_wall

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    live_path = out_path / "live-samples.jsonl"
    session_path = Path(session_dir) if session_dir is not None else None
    pitch_path = session_path / "pitch.bin" if session_path is not None else None
    game_log_path = session_path / "game.log" if session_path is not None else None
    console_log_path = (
        session_path / "console.log" if session_path is not None else None)

    live_handle = None
    pitch_handle = None
    positions_handle = None
    try:
        if positions:
            positions_handle = _open_positions_output(
                out_path / "pitch-positions.jsonl")
        live_handle = live_path.open("w", encoding="utf-8")
        if pitch_path is not None and _regular_file_exists(pitch_path):
            pitch_handle = (out_path / "pitch-stream.jsonl").open(
                "w", encoding="utf-8")

        start = monotonic_fn()
        deadline = start + seconds
        next_target = start
        sample_count = 0
        probe_errors = 0
        pitch_rows = 0
        pitch_missed = 0
        pitch_rejected = 0
        last_seq = 0
        last_pitch_record = None
        pitch_status = "disabled" if session_path is None else "missing"
        pitch_latest_seq = None
        pitch_new_count = 0
        pitch_last = None
        sample_taken = False
        host_health_at = None
        host_health_snapshot = unknown_host_health()
        stop_reason = "time_limit"
        process_exited = False

        def poll_pitch():
            nonlocal pitch_handle, last_seq, pitch_rows, pitch_missed
            nonlocal pitch_rejected, last_pitch_record, pitch_status
            nonlocal pitch_latest_seq, pitch_new_count, pitch_last
            if session_path is None:
                pitch_status = "disabled"
                pitch_latest_seq = None
                pitch_new_count = 0
                return
            if pitch_handle is None and _regular_file_exists(pitch_path):
                pitch_handle = (out_path / "pitch-stream.jsonl").open(
                    "w", encoding="utf-8")
            if pitch_path is None or not _regular_file_exists(pitch_path):
                pitch_status = "missing"
                pitch_latest_seq = None
                pitch_new_count = 0
                return
            (rows, new_last, latest_seq, status, rejected, missed_added,
             raw_rows) = drain_pitch(pitch_path, last_seq)
            pitch_status = status
            pitch_latest_seq = latest_seq
            pitch_rejected = rejected
            pitch_missed += missed_added
            pitch_new_count = len(rows)
            if rows:
                if pitch_handle is None:
                    pitch_handle = (out_path / "pitch-stream.jsonl").open(
                        "w", encoding="utf-8")
                for row in rows:
                    pitch_handle.write(_compact_json(row) + "\n")
                pitch_handle.flush()
                if positions_handle is not None:
                    for row in raw_rows:
                        positions_handle.write(_compact_json(row) + "\n")
                    positions_handle.flush()
                pitch_rows += len(rows)
                last_seq = new_last
                last_pitch_record = rows[-1]
                pitch_last = last_pitch_record
            elif last_pitch_record is not None:
                pitch_last = last_pitch_record

        while True:
            if should_interrupt():
                stop_reason = "interrupted"
                break
            now = monotonic_fn()
            if (sample_taken or probe_errors > 0) and now >= deadline:
                stop_reason = "time_limit"
                break

            proc_probe = ps_proc_fn(pid)
            if proc_probe.get("probe_error"):
                probe_errors += 1
                poll_pitch()
                now = monotonic_fn()
                if now >= deadline:
                    stop_reason = "time_limit"
                    break
                next_target += interval
                if next_target <= now:
                    next_target = now + interval
                _sleep_until(min(next_target, deadline), monotonic_fn,
                             sleep_fn, should_interrupt)
                continue
            if proc_probe.get("exited") or not proc_probe.get("found"):
                process_exited = True
                poll_pitch()
                stop_reason = "process_exited"
                break

            threads_probe = ps_threads_fn(pid)
            if threads_probe.get("probe_error"):
                probe_errors += 1
                thread_count = None
                threads = []
            elif threads_probe.get("exited") or not threads_probe.get("found"):
                process_exited = True
                poll_pitch()
                stop_reason = "process_exited"
                break
            else:
                thread_count = threads_probe.get("thread_count")
                if thread_count is None:
                    thread_count = len(threads_probe.get("threads") or [])
                threads = active_threads(threads_probe.get("threads") or [])

            poll_pitch()

            record = {
                "wall_utc": _utc_iso(wall_fn()),
                "mono_ns": int(mono_ns_fn()),
                "proc": proc_probe.get("proc"),
                "thread_count": thread_count,
                "active_threads": threads,
                "frame_meta": read_frame_meta(session_path),
                "game_log_bytes": stat_regular_size(game_log_path),
                "console_log_bytes": stat_regular_size(console_log_path),
                "pitch_status": pitch_status,
                "pitch_latest_seq": pitch_latest_seq,
                "pitch_new_count": pitch_new_count,
                "pitch_rejected": pitch_rejected,
                "pitch_last": pitch_last,
            }
            if host_health:
                now_health = monotonic_fn()
                if (host_health_at is None
                        or now_health - host_health_at
                        >= HOST_HEALTH_MIN_INTERVAL - 1e-9):
                    try:
                        host_health_snapshot = normalize_host_health(
                            host_health_fn())
                    except Exception:
                        host_health_snapshot = unknown_host_health()
                    host_health_at = now_health
                record["host_health"] = host_health_snapshot
            live_handle.write(_compact_json(record) + "\n")
            live_handle.flush()
            sample_count += 1
            sample_taken = True

            now = monotonic_fn()
            if now >= deadline:
                stop_reason = "time_limit"
                break
            next_target += interval
            if next_target <= now:
                next_target = now + interval
            _sleep_until(min(next_target, deadline), monotonic_fn,
                         sleep_fn, should_interrupt)

        if process_exited:
            final_record = {
                "wall_utc": _utc_iso(wall_fn()),
                "mono_ns": int(mono_ns_fn()),
                "event": "process_exited",
                "proc": None,
            }
            live_handle.write(_compact_json(final_record) + "\n")
            live_handle.flush()

        elapsed_seconds = round(max(0.0, monotonic_fn() - start), 3)
        return {
            "sample_count": sample_count,
            "pitch_rows": pitch_rows,
            "pitch_missed": pitch_missed,
            "stop_reason": stop_reason,
            "elapsed_seconds": elapsed_seconds,
            "probe_errors": probe_errors,
        }
    finally:
        if live_handle is not None:
            live_handle.close()
        if pitch_handle is not None:
            pitch_handle.close()
        if positions_handle is not None:
            positions_handle.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="diagnose-match-sample.py",
        description="Bounded read-only live sampler for a running game PID.",
    )
    parser.add_argument("--pid", type=int, required=True,
                        help="external running game PID")
    parser.add_argument("--session-dir", default=None,
                        help="read-only session directory with pitch.bin/logs")
    parser.add_argument("--out-dir", required=True,
                        help="directory for live-samples.jsonl and pitch-stream.jsonl")
    parser.add_argument("--seconds", type=float, default=60.0,
                        help="sampling duration bound in seconds (0.5..900)")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="sampling interval in seconds (0.25..5.0)")
    parser.add_argument("--host-health", action="store_true",
                        help="include <=1Hz Darwin thermal/power/VM health")
    parser.add_argument("--positions", action="store_true",
                        help="also write private pitch-positions.jsonl raw history")
    args = parser.parse_args(argv)
    if args.positions and not args.session_dir:
        parser.error("--positions requires --session-dir")
    if args.pid <= 0:
        parser.error("--pid must be a positive integer")
    if not math.isfinite(args.seconds) or not 0.5 <= args.seconds <= 900.0:
        parser.error("--seconds must be a finite number in [0.5, 900.0]")
    if not math.isfinite(args.interval) or not 0.25 <= args.interval <= 5.0:
        parser.error("--interval must be a finite number in [0.25, 5.0]")
    return args


def _on_signal(signum, frame):
    global _INTERRUPTED
    _INTERRUPTED = True


def main(argv=None):
    args = parse_args(argv)
    global _INTERRUPTED
    _INTERRUPTED = False
    try:
        signal.signal(signal.SIGINT, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)
    except ValueError:
        pass
    summary = run_sampler(
        args.pid,
        args.session_dir,
        args.out_dir,
        seconds=args.seconds,
        interval=args.interval,
        should_interrupt=lambda: _INTERRUPTED,
        host_health=args.host_health,
        positions=args.positions,
    )
    print(_compact_json(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
