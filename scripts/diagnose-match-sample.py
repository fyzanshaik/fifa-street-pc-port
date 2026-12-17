#!/usr/bin/env python3
"""Bounded, low-overhead, read-only live sampler for an already-running PID.

Observes one external PID with macOS ``ps``/``ps -M`` and optionally drains
``<session-dir>/pitch.bin`` through ``restreet_env.pitch``. It never reads
images or user profiles, never signals the target process, and writes compact
JSONL records plus one compact JSON summary on stdout.
"""

import argparse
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

    Returns ``(rows, new_last_seq, latest_seq, status, rejected, missed_added)``.
    """
    if not _regular_file_exists(pitch_path):
        return [], last_seq, None, "missing", 0, 0
    try:
        fd = pitch_telemetry._open_regular(pitch_path)
        try:
            latest_seq, rejected = pitch_telemetry._read_header(fd)
        finally:
            os.close(fd)
    except FileNotFoundError:
        return [], last_seq, None, "missing", 0, 0
    except (OSError, ValueError) as exc:
        return [], last_seq, None, str(exc) or "unreadable", 0, 0

    if latest_seq == 0:
        return [], last_seq, 0, "no_sample", rejected, 0

    if last_seq > latest_seq:
        last_seq = 0

    if latest_seq <= last_seq:
        return [], last_seq, latest_seq, "ok", rejected, 0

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
            return rows, latest_seq, latest_seq, "ok", rejected, missed_added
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
                return [], last_seq, latest_seq, "ok", rejected, missed_added
            oldest_available = latest_seq - pitch_telemetry.SLOT_COUNT + 1
            if first < oldest_available:
                if last_seq > 0:
                    missed_added = max(missed_added,
                                       oldest_available - (last_seq + 1))
                first = oldest_available
            if first < 1:
                first = 1
    return [], last_seq, latest_seq, last_error, rejected, missed_added


def _sleep_until(target, monotonic_fn, sleep_fn, should_interrupt):
    while not should_interrupt():
        remaining = target - monotonic_fn()
        if remaining <= 0:
            return
        sleep_fn(min(0.1, remaining))


def run_sampler(pid, session_dir, out_dir, seconds=60.0, interval=1.0,
                ps_proc_fn=None, ps_threads_fn=None,
                monotonic_fn=time.monotonic, mono_ns_fn=_default_mono_ns,
                sleep_fn=time.sleep, should_interrupt=None, wall_fn=_default_wall):
    if ps_proc_fn is None:
        ps_proc_fn = sample_proc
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

    live_handle = live_path.open("w", encoding="utf-8")
    pitch_handle = None
    try:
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
            rows, new_last, latest_seq, status, rejected, missed_added = (
                drain_pitch(pitch_path, last_seq))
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
        live_handle.close()
        if pitch_handle is not None:
            pitch_handle.close()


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
    args = parser.parse_args(argv)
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
    )
    print(_compact_json(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
