#!/usr/bin/env python3
"""Bounded, low-cost process and frame-metadata sampler for ReStreet agent tests.

Observes one external PID with macOS ps and optionally reads latest-frame.txt
metadata only. Never reads image pixels, never signals the target, and prints
one compact JSON object with no local paths.
"""

import argparse
from datetime import datetime
import json
import math
import os
import re
import signal
import stat
import statistics
import subprocess
import sys
import time


MAX_METADATA_BYTES = 4096
MAX_PID = (1 << 64) - 1
FRAME_RE = re.compile(r"^(0|[1-9][0-9]{0,19})$")
UINT_RE = re.compile(r"^(0|[1-9][0-9]*)$")
POSITIVE_RE = re.compile(r"^[1-9][0-9]*$")
ELAPSED_RE = re.compile(r"^((?:0|[1-9][0-9]*)\.\d{3})s$")
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
NONBLACK_RE = re.compile(r"^(0|[1-9][0-9]*)/([1-9][0-9]*)$")
CHECKSUM_RE = re.compile(r"^[0-9a-fA-F]{1,16}$")
RESULT_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
EXTRA_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
EXTRA_VALUE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
STATE_RE = re.compile(r"^[A-Za-z0-9+<>]{1,16}$")

MEASUREMENT_SEMANTICS = {
    "capture_cadence_is_not_simulation_fps": True,
    "simulation_speed_measured": False,
    "capture_note": (
        "Capture metadata cadence tracks bounded presenter-readback samples "
        "(250-10000 ms) and checksum changes, not guest simulation tick rate, "
        "gameplay FPS, or host presentation rate."
    ),
    "memory_note": (
        "RSS is macOS ps resident set size in MiB, distinct from macOS physical "
        "footprint; bounded-window RSS changes do not establish or rule out a memory leak."
    ),
    "cpu_note": (
        "CPU percent is macOS ps aggregate across threads (100% = one logical core) "
        "and includes any guest busy-waiting or polling."
    ),
    "exit_note": (
        "External PID attach detects process disappearance or zombie state; "
        "exit code is unavailable for non-child PIDs."
    ),
}

_INTERRUPTED = False


def round3(value):
    rounded = round(float(value), 3)
    return 0.0 if rounded == 0 else rounded


def summarize_values(values, delta_key=None):
    if not values:
        return None
    result = {
        "min": round3(min(values)),
        "median": round3(statistics.median(values)),
        "mean": round3(statistics.mean(values)),
        "max": round3(max(values)),
        "first": round3(values[0]),
        "last": round3(values[-1]),
    }
    if delta_key is not None:
        result[delta_key] = round3(values[-1] - values[0])
    return result


def gap_summary_ms(elapsed_values):
    if len(elapsed_values) < 2:
        return None
    gaps = [
        (elapsed_values[index] - elapsed_values[index - 1]) * 1000.0
        for index in range(1, len(elapsed_values))
    ]
    return {
        "min": round3(min(gaps)),
        "median": round3(statistics.median(gaps)),
        "max": round3(max(gaps)),
        "count": len(gaps),
    }


def parse_ps_output(text, pid):
    if isinstance(text, str):
        for line in text.splitlines():
            fields = line.split()
            if not fields:
                continue
            if len(fields) != 4:
                continue
            try:
                row_pid = int(fields[0])
                cpu_percent = float(fields[1].replace(",", "."))
                rss_kib = int(fields[2])
            except ValueError:
                continue
            state = fields[3]
            if row_pid != pid or not math.isfinite(cpu_percent) or rss_kib < 0:
                continue
            if not STATE_RE.fullmatch(state):
                continue
            if state.startswith("Z"):
                return {
                    "found": False,
                    "exited": True,
                    "state": state,
                    "cpu_percent": None,
                    "rss_kib": None,
                }
            return {
                "found": True,
                "exited": False,
                "state": state,
                "cpu_percent": cpu_percent,
                "rss_kib": rss_kib,
            }
    return {
        "found": False,
        "exited": True,
        "state": None,
        "cpu_percent": None,
        "rss_kib": None,
    }


def probe_error_result():
    return {
        "found": False,
        "exited": False,
        "probe_error": True,
        "state": None,
        "cpu_percent": None,
        "rss_kib": None,
    }


def sample_process(pid, timeout=2.0):
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "pid=,%cpu=,rss=,state="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return probe_error_result()
    if completed.returncode not in (0, 1):
        return probe_error_result()
    output = completed.stdout
    if not isinstance(output, str):
        return probe_error_result()
    if output == "":
        return parse_ps_output(output, pid)
    if completed.returncode != 0:
        return probe_error_result()
    parsed = parse_ps_output(output, pid)
    if parsed["state"] is None:
        return probe_error_result()
    return parsed


def read_regular_file(path, max_bytes):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "not_regular"
        if info.st_size > max_bytes:
            return None, "too_large"
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            return None, "too_large"
        return data, None
    except OSError:
        return None, "unreadable"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def resolve_frame_metadata_path(frames_path):
    path = os.fspath(frames_path)
    try:
        info = os.stat(path)
    except OSError:
        info = None
    if info is not None and stat.S_ISDIR(info.st_mode):
        return os.path.join(path, "latest-frame.txt")
    if info is not None:
        return path
    if os.path.basename(os.path.normpath(path)) == "latest-frame.txt":
        return path
    return os.path.join(path, "latest-frame.txt")


def _field(parts, index, key):
    prefix = key + "="
    if index >= len(parts) or not parts[index].startswith(prefix):
        return None
    value = parts[index][len(prefix):]
    return value if value else None


def parse_frame_metadata(data):
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_METADATA_BYTES:
        return None
    try:
        text = bytes(data).decode("ascii")
    except UnicodeDecodeError:
        return None
    if not text.endswith("\n"):
        return None
    line = text[:-1]
    if not line or "\n" in line or "\r" in line:
        return None
    parts = line.split(" ")
    if len(parts) < 5 or any(not part for part in parts):
        return None

    frame_text = _field(parts, 0, "frame")
    if frame_text is None or not FRAME_RE.fullmatch(frame_text):
        return None
    frame = int(frame_text)
    if frame > MAX_PID:
        return None

    elapsed_text = _field(parts, 1, "elapsed")
    elapsed_match = ELAPSED_RE.fullmatch(elapsed_text) if elapsed_text is not None else None
    if elapsed_match is None:
        return None
    elapsed = float(elapsed_match.group(1))
    if not math.isfinite(elapsed):
        return None

    timestamp_text = _field(parts, 2, "timestamp")
    if timestamp_text is None or not TIMESTAMP_RE.fullmatch(timestamp_text):
        return None
    try:
        datetime.strptime(timestamp_text, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None

    interval_text = _field(parts, 3, "interval_ms")
    if interval_text is None or not UINT_RE.fullmatch(interval_text):
        return None
    interval_ms = int(interval_text)

    result = _field(parts, 4, "result")
    if result is None or not RESULT_RE.fullmatch(result):
        return None

    if result != "ok":
        for token in parts[5:]:
            if "=" not in token:
                return None
            key, value = token.split("=", 1)
            if not EXTRA_KEY_RE.fullmatch(key) or not EXTRA_VALUE_RE.fullmatch(value):
                return None
        return {
            "frame": frame,
            "elapsed": elapsed,
            "interval_ms": interval_ms,
            "result": result,
            "width": None,
            "height": None,
            "nonblack": None,
            "checksum": None,
            "new_frame": False,
        }

    if len(parts) != 14:
        return None
    width_text = _field(parts, 5, "width")
    height_text = _field(parts, 6, "height")
    stride_text = _field(parts, 7, "stride")
    data_bytes_text = _field(parts, 8, "data_bytes")
    nonblack_text = _field(parts, 9, "nonblack")
    max_channel_text = _field(parts, 10, "max_channel")
    checksum_text = _field(parts, 11, "checksum")
    new_frame_text = _field(parts, 12, "new_frame")
    file_text = _field(parts, 13, "file")

    if width_text is None or not POSITIVE_RE.fullmatch(width_text):
        return None
    if height_text is None or not POSITIVE_RE.fullmatch(height_text):
        return None
    if stride_text is None or not POSITIVE_RE.fullmatch(stride_text):
        return None
    if data_bytes_text is None or not POSITIVE_RE.fullmatch(data_bytes_text):
        return None

    nonblack_match = NONBLACK_RE.fullmatch(nonblack_text) if nonblack_text is not None else None
    if nonblack_match is None:
        return None
    nonblack = int(nonblack_match.group(1))
    total = int(nonblack_match.group(2))
    if nonblack > total:
        return None

    if max_channel_text is None or not UINT_RE.fullmatch(max_channel_text):
        return None
    if int(max_channel_text) > 255:
        return None
    if checksum_text is None or not CHECKSUM_RE.fullmatch(checksum_text):
        return None
    if new_frame_text not in ("yes", "no"):
        return None
    if file_text != "latest.ppm":
        return None

    return {
        "frame": frame,
        "elapsed": elapsed,
        "interval_ms": interval_ms,
        "result": result,
        "width": int(width_text),
        "height": int(height_text),
        "nonblack": nonblack,
        "checksum": checksum_text.lower(),
        "new_frame": new_frame_text == "yes",
    }


class FrameTracker:
    def __init__(self, frames_path=None):
        self.configured = frames_path is not None
        self.path = resolve_frame_metadata_path(frames_path) if self.configured else None
        self.metadata_seen = False
        self.samples_observed = 0
        self.ok_samples = 0
        self.nonblank_samples = 0
        self.failed_samples = 0
        self.failure_results = {}
        self.malformed_reads = 0
        self.checksums = set()
        self.checksum_changes = 0
        self.new_frame_yes_count = 0
        self.first_frame = None
        self.last_frame = None
        self.frame_index_span = None
        self.interval_ms = None
        self.width = None
        self.height = None
        self.elapsed_span_s = None
        self.capture_sample_rate_per_s = None
        self.observed_ok_rate_per_s = None
        self.distinct_change_rate_per_s = None
        self.inter_sample_gap_ms = None
        self._first_elapsed = None
        self._last_elapsed = None
        self._ok_elapsed = []
        self._last_ok_checksum = None
        self._last_raw = None
        self._last_error = None

    def poll(self):
        if not self.configured:
            return
        data, error = read_regular_file(self.path, MAX_METADATA_BYTES)
        if error is not None:
            if error == "missing":
                self._last_error = None
            else:
                if self._last_error != error:
                    self.malformed_reads += 1
                self._last_error = error
            return
        self._last_error = None
        if data == self._last_raw:
            return
        self._last_raw = data

        record = parse_frame_metadata(data)
        if record is None:
            self.malformed_reads += 1
            return
        frame = record["frame"]
        if self.last_frame is not None:
            if frame == self.last_frame:
                return
            if frame < self.last_frame or record["elapsed"] < self._last_elapsed:
                self.malformed_reads += 1
                return
        self.metadata_seen = True

        if self.samples_observed == 0:
            self.first_frame = frame
            self._first_elapsed = record["elapsed"]
        self.samples_observed += 1
        self.last_frame = frame
        self._last_elapsed = record["elapsed"]
        self.interval_ms = record["interval_ms"]

        if record["result"] == "ok":
            self.ok_samples += 1
            if record["nonblack"] > 0:
                self.nonblank_samples += 1
            checksum = record["checksum"]
            self.checksums.add(checksum)
            if self._last_ok_checksum is not None and checksum != self._last_ok_checksum:
                self.checksum_changes += 1
            self._last_ok_checksum = checksum
            if record["new_frame"]:
                self.new_frame_yes_count += 1
            self._ok_elapsed.append(record["elapsed"])
            self.width = record["width"]
            self.height = record["height"]
        else:
            self.failed_samples += 1
            reason = record["result"]
            self.failure_results[reason] = self.failure_results.get(reason, 0) + 1

        if self.samples_observed:
            self.frame_index_span = self.last_frame - self.first_frame

    def summary(self):
        if self.samples_observed:
            elapsed_span_raw = self._last_elapsed - self._first_elapsed
            self.elapsed_span_s = round3(elapsed_span_raw)
            if elapsed_span_raw > 0:
                self.capture_sample_rate_per_s = round3(
                    (self.last_frame - self.first_frame) / elapsed_span_raw
                )
            else:
                self.capture_sample_rate_per_s = None
        if len(self._ok_elapsed) >= 2:
            ok_span = self._ok_elapsed[-1] - self._ok_elapsed[0]
            if ok_span > 0:
                self.observed_ok_rate_per_s = round3((len(self._ok_elapsed) - 1) / ok_span)
                self.distinct_change_rate_per_s = round3(self.checksum_changes / ok_span)
            else:
                self.observed_ok_rate_per_s = None
                self.distinct_change_rate_per_s = None
        else:
            self.observed_ok_rate_per_s = None
            self.distinct_change_rate_per_s = None
        self.inter_sample_gap_ms = gap_summary_ms(self._ok_elapsed)

        return {
            "configured": self.configured,
            "metadata_seen": self.metadata_seen,
            "samples_observed": self.samples_observed,
            "ok_samples": self.ok_samples,
            "nonblank_samples": self.nonblank_samples,
            "failed_samples": self.failed_samples,
            "failure_results": dict(self.failure_results),
            "malformed_reads": self.malformed_reads,
            "distinct_checksums": len(self.checksums),
            "checksum_changes": self.checksum_changes,
            "new_frame_yes_count": self.new_frame_yes_count,
            "first_frame": self.first_frame,
            "last_frame": self.last_frame,
            "frame_index_span": self.frame_index_span,
            "interval_ms": self.interval_ms,
            "width": self.width,
            "height": self.height,
            "elapsed_span_s": self.elapsed_span_s,
            "capture_sample_rate_per_s": self.capture_sample_rate_per_s,
            "observed_ok_rate_per_s": self.observed_ok_rate_per_s,
            "distinct_change_rate_per_s": self.distinct_change_rate_per_s,
            "inter_sample_gap_ms": self.inter_sample_gap_ms,
        }


def _sleep_until(target, monotonic, sleep_fn, should_interrupt):
    while not should_interrupt():
        remaining = target - monotonic()
        if remaining <= 0:
            return
        sleep_fn(min(0.1, remaining))


def run_sampler(
    pid,
    frames_path=None,
    seconds=30.0,
    interval=0.5,
    *,
    monotonic=time.monotonic,
    sleep_fn=time.sleep,
    process_sampler=None,
    should_interrupt=None,
):
    if process_sampler is None:
        process_sampler = sample_process
    if should_interrupt is None:
        should_interrupt = lambda: _INTERRUPTED

    start = monotonic()
    deadline = start + seconds
    next_target = start
    tracker = FrameTracker(frames_path)
    rss_values = []
    cpu_values = []
    process_found = False
    process_exited = False
    exited_before_bound = False
    exit_detected_elapsed_s = None
    last_state = None
    stop_reason = "time_limit"
    sample_taken = False
    probe_errors = 0

    while True:
        if should_interrupt():
            stop_reason = "interrupted"
            break
        now = monotonic()
        if (sample_taken or probe_errors > 0) and now >= deadline:
            stop_reason = "time_limit" if process_found else "probe_error"
            break

        timeout = 2.0
        sample = process_sampler(pid, timeout)
        tracker.poll()
        sample_elapsed = round3(max(0.0, monotonic() - start))

        if sample.get("probe_error"):
            probe_errors += 1
            now = monotonic()
            if now >= deadline:
                stop_reason = "time_limit" if process_found else "probe_error"
                break
            next_target += interval
            if next_target <= now:
                next_target = now + interval
            _sleep_until(min(next_target, deadline), monotonic, sleep_fn, should_interrupt)
            continue

        if not sample["found"]:
            process_exited = True
            exited_before_bound = True
            exit_detected_elapsed_s = sample_elapsed
            if sample["state"] is not None:
                last_state = sample["state"]
            stop_reason = "process_exited" if process_found else "not_found"
            break

        process_found = True
        sample_taken = True
        rss_values.append(sample["rss_kib"] / 1024.0)
        cpu_values.append(sample["cpu_percent"])
        last_state = sample["state"]

        now = monotonic()
        if now >= deadline:
            stop_reason = "time_limit"
            break
        next_target += interval
        if next_target <= now:
            next_target = now + interval
        _sleep_until(min(next_target, deadline), monotonic, sleep_fn, should_interrupt)

    elapsed_seconds = round3(max(0.0, monotonic() - start))
    return {
        "pid": pid,
        "elapsed_seconds": elapsed_seconds,
        "interval_seconds": round3(interval),
        "duration_bound_seconds": round3(seconds),
        "sample_count": len(rss_values),
        "probe_errors": probe_errors,
        "process_found": process_found,
        "process_exited": process_exited,
        "exited_before_bound": exited_before_bound,
        "exit_detected_elapsed_s": exit_detected_elapsed_s,
        "last_state": last_state,
        "exit_code": None,
        "exit_code_available": False,
        "stop_reason": stop_reason,
        "rss_mib": summarize_values(rss_values, "delta_mib"),
        "cpu_percent": summarize_values(cpu_values),
        "frames": tracker.summary(),
        "measurement_semantics": dict(MEASUREMENT_SEMANTICS),
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="restreet-metrics.py",
        description="Bounded, read-only process and frame-metadata sampler.",
    )
    parser.add_argument("--pid", type=int, required=True, help="external PID to observe")
    parser.add_argument("--frames", default=None, help="capture directory or latest-frame.txt path")
    parser.add_argument("--seconds", type=float, default=30.0, help="maximum observation seconds")
    parser.add_argument("--interval", type=float, default=0.5, help="sampling interval seconds")
    args = parser.parse_args(argv)
    if args.pid <= 0:
        parser.error("--pid must be a positive integer")
    if not math.isfinite(args.seconds) or not (0.0 < args.seconds <= 3600.0):
        parser.error("--seconds must be a finite number in (0, 3600]")
    if not math.isfinite(args.interval) or not (0.05 <= args.interval <= 10.0):
        parser.error("--interval must be a finite number in [0.05, 10.0]")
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
    report = run_sampler(args.pid, args.frames, args.seconds, args.interval)
    print(json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 0 if report["process_found"] else 1


if __name__ == "__main__":
    sys.exit(main())
