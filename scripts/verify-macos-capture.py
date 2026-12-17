#!/usr/bin/env python3
"""Verify a live macOS continuous presenter-capture directory.

Reads the latest-frame.txt and latest.ppm pair written by the current
guest_frame_capture continuous mode, waits within a bounded timeout for fresh
frames, and requires changing nonblank output with metadata/image consistency.
Prints one concise JSON object without local paths.
"""

import argparse
import json
import math
import os
import re
import stat
import sys
import time
from datetime import datetime
from pathlib import Path

MIN_INTERVAL_MS = 250
MAX_INTERVAL_MS = 10000
MAX_METADATA_BYTES = 4096
MAX_SESSION_METADATA_BYTES = 1024 * 1024
MAX_DIMENSION = 16384
MAX_IMAGE_BYTES = 256 * 1024 * 1024
MAX_RAW_BYTES = 512 * 1024 * 1024
FNV_OFFSET = 0xCBF29CE484222325
FNV_PRIME = 1099511628211
MASK64 = (1 << 64) - 1

TIMESTAMP_PATTERN = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"
FRAME_RE = re.compile(r"^(0|[1-9][0-9]{0,19})$")
UINT_RE = re.compile(r"^(0|[1-9][0-9]*)$")
POSITIVE_RE = re.compile(r"^[1-9][0-9]*$")
ELAPSED_RE = re.compile(r"^((?:0|[1-9][0-9]*)\.\d{3})s$")
NONBLACK_RE = re.compile(r"^(0|[1-9][0-9]*)/([1-9][0-9]*)$")
CHECKSUM_RE = re.compile(r"^[0-9a-f]{1,16}$")
RESULT_RE = re.compile(r"^[a-z][a-z0-9_]*$")
TIMESTAMP_RE = re.compile(r"^" + TIMESTAMP_PATTERN + r"$")
HEADER_RE = re.compile(
    r"^# ReStreet guest frame capture pid=(0|[1-9][0-9]*)"
    r" started=(" + TIMESTAMP_PATTERN + r") mode=continuous interval_ms=(0|[1-9][0-9]*)"
    r" target=latest\.ppm source=presenter::CaptureGuestOutput$"
)
PPM_HEADER_RE = re.compile(br"^P6\n([1-9][0-9]*) ([1-9][0-9]*)\n255\n")
INITIAL_FRAME_RE = re.compile(br"^frame=(0|[1-9][0-9]{0,19})(?: |\n|$)")


class Rejected(Exception):
    def __init__(self, category, detail):
        super().__init__(f"{category}:{detail}")
        self.category = category
        self.detail = detail


def parse_utc(text):
    if not TIMESTAMP_RE.fullmatch(text):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def read_regular(path, max_bytes):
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
        size = info.st_size
        if size > max_bytes:
            return None, "too_large"
        limit = max_bytes + 1
        first = os.read(fd, size + 1)
        if len(first) == size:
            return first, None
        chunks = [first]
        total = len(first)
        while total < limit:
            remaining = size + 1 - total if total <= size else limit - total
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            return None, "too_large"
        return data, None
    except OSError:
        return None, "unreadable"
    finally:
        os.close(fd)


def expect_field(parts, index, key, category="malformed_metadata"):
    prefix = key + "="
    if index >= len(parts) or not parts[index].startswith(prefix):
        raise Rejected(category, "field_order")
    return parts[index][len(prefix):]


def parse_metadata(data):
    if len(data) > MAX_METADATA_BYTES:
        raise Rejected("malformed_metadata", "too_large")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise Rejected("malformed_metadata", "non_ascii")
    if not text.endswith("\n"):
        raise Rejected("malformed_metadata", "missing_newline")
    line = text[:-1]
    if not line or "\n" in line or "\r" in line:
        raise Rejected("malformed_metadata", "line_format")
    parts = line.split(" ")
    if any(part == "" for part in parts):
        raise Rejected("malformed_metadata", "spacing")
    if len(parts) < 5:
        raise Rejected("malformed_metadata", "field_count")

    frame_text = expect_field(parts, 0, "frame")
    if not FRAME_RE.fullmatch(frame_text) or int(frame_text) > MASK64:
        raise Rejected("malformed_metadata", "bad_frame")
    frame = int(frame_text)

    elapsed_text = expect_field(parts, 1, "elapsed")
    elapsed_match = ELAPSED_RE.fullmatch(elapsed_text)
    if elapsed_match is None:
        raise Rejected("malformed_metadata", "bad_elapsed")
    elapsed = float(elapsed_match.group(1))
    if not math.isfinite(elapsed):
        raise Rejected("malformed_metadata", "bad_elapsed")

    timestamp_text = expect_field(parts, 2, "timestamp")
    timestamp = parse_utc(timestamp_text)
    if timestamp is None:
        raise Rejected("malformed_metadata", "bad_timestamp")

    interval_text = expect_field(parts, 3, "interval_ms")
    if not POSITIVE_RE.fullmatch(interval_text):
        raise Rejected("malformed_metadata", "bad_interval")
    interval_ms = int(interval_text)
    if not MIN_INTERVAL_MS <= interval_ms <= MAX_INTERVAL_MS:
        raise Rejected("malformed_metadata", "bad_interval")

    result = expect_field(parts, 4, "result")
    if not RESULT_RE.fullmatch(result):
        raise Rejected("malformed_metadata", "bad_result")
    if result != "ok":
        raise Rejected("capture_failed", result)
    if len(parts) != 14:
        raise Rejected("malformed_metadata", "field_count")

    width_text = expect_field(parts, 5, "width")
    height_text = expect_field(parts, 6, "height")
    stride_text = expect_field(parts, 7, "stride")
    data_bytes_text = expect_field(parts, 8, "data_bytes")
    nonblack_text = expect_field(parts, 9, "nonblack")
    max_channel_text = expect_field(parts, 10, "max_channel")
    checksum_text = expect_field(parts, 11, "checksum")
    new_frame_text = expect_field(parts, 12, "new_frame")
    file_text = expect_field(parts, 13, "file")

    if not POSITIVE_RE.fullmatch(width_text) or not POSITIVE_RE.fullmatch(height_text):
        raise Rejected("malformed_metadata", "bad_dimensions")
    width = int(width_text)
    height = int(height_text)
    if width > MAX_DIMENSION or height > MAX_DIMENSION:
        raise Rejected("malformed_metadata", "bad_dimensions")

    if not POSITIVE_RE.fullmatch(stride_text):
        raise Rejected("malformed_metadata", "bad_stride")
    stride = int(stride_text)
    if stride > MAX_RAW_BYTES or stride < width * 4:
        raise Rejected("malformed_metadata", "bad_stride")

    if not POSITIVE_RE.fullmatch(data_bytes_text):
        raise Rejected("malformed_metadata", "bad_data_bytes")
    data_bytes = int(data_bytes_text)
    needed = (height - 1) * stride + width * 4
    if data_bytes > MAX_RAW_BYTES or data_bytes < needed:
        raise Rejected("malformed_metadata", "bad_data_bytes")

    nonblack_match = NONBLACK_RE.fullmatch(nonblack_text)
    if nonblack_match is None:
        raise Rejected("malformed_metadata", "bad_nonblack")
    nonblack = int(nonblack_match.group(1))
    total = int(nonblack_match.group(2))
    if total != width * height or nonblack > total:
        raise Rejected("malformed_metadata", "bad_nonblack")

    if not UINT_RE.fullmatch(max_channel_text):
        raise Rejected("malformed_metadata", "bad_max_channel")
    max_channel = int(max_channel_text)
    if max_channel > 255:
        raise Rejected("malformed_metadata", "bad_max_channel")

    if not CHECKSUM_RE.fullmatch(checksum_text):
        raise Rejected("malformed_metadata", "bad_checksum")
    checksum = int(checksum_text, 16)

    if new_frame_text not in ("yes", "no"):
        raise Rejected("malformed_metadata", "bad_new_frame")
    if file_text != "latest.ppm":
        raise Rejected("malformed_metadata", "bad_file")

    return {
        "frame": frame,
        "elapsed": elapsed,
        "timestamp": timestamp,
        "timestamp_text": timestamp_text,
        "interval_ms": interval_ms,
        "result": result,
        "width": width,
        "height": height,
        "stride": stride,
        "data_bytes": data_bytes,
        "nonblack": nonblack,
        "total": total,
        "max_channel": max_channel,
        "checksum_text": checksum_text,
        "checksum": checksum,
        "new_frame": new_frame_text == "yes",
        "file": file_text,
    }


def check_session_metadata(directory, interval_ms):
    data, error = read_regular(directory / "capture-metadata.txt", MAX_SESSION_METADATA_BYTES)
    if error == "missing":
        raise Rejected("malformed_session", "missing_header")
    if error is not None:
        raise Rejected("malformed_session", "bad_header")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise Rejected("malformed_session", "bad_header")
    complete_lines = text.split("\n")[:-1]
    saw_interval_mismatch = False
    saw_fixed = False
    saw_bad_header = False
    for line in complete_lines:
        match = HEADER_RE.fullmatch(line)
        if match is not None:
            if parse_utc(match.group(2)) is None:
                saw_bad_header = True
                continue
            header_interval = int(match.group(3))
            if not MIN_INTERVAL_MS <= header_interval <= MAX_INTERVAL_MS:
                saw_bad_header = True
                continue
            if header_interval == interval_ms:
                return
            saw_interval_mismatch = True
        elif line.startswith("# ReStreet guest frame capture"):
            if "mode=fixed" in line:
                saw_fixed = True
            else:
                saw_bad_header = True
    if saw_interval_mismatch:
        raise Rejected("malformed_session", "interval_mismatch")
    if saw_fixed:
        raise Rejected("malformed_session", "not_continuous")
    if saw_bad_header:
        raise Rejected("malformed_session", "bad_header")
    raise Rejected("malformed_session", "missing_header")


def compute_image_stats(payload, start=0):
    fnv = FNV_OFFSET
    nonblack = 0
    max_channel = 0
    for offset in range(start, len(payload), 3):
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
        for channel in (red, green, blue):
            fnv = ((fnv ^ channel) * FNV_PRIME) & MASK64
    return nonblack, max_channel, fnv


def inspect_pair(directory, meta_bytes):
    meta = parse_metadata(meta_bytes)
    check_session_metadata(directory, meta["interval_ms"])

    image_bytes, error = read_regular(directory / "latest.ppm", MAX_IMAGE_BYTES)
    if error is not None:
        detail = "missing_image" if error == "missing" else "image_" + error
        raise Rejected("malformed_image", detail)

    probe_bytes, probe_error = read_regular(directory / "latest-frame.txt", MAX_METADATA_BYTES)
    if probe_error is not None or probe_bytes != meta_bytes:
        raise Rejected("torn_pair", "metadata_changed")

    header_match = PPM_HEADER_RE.match(image_bytes)
    if header_match is None:
        raise Rejected("malformed_image", "bad_ppm_header")
    image_width = int(header_match.group(1))
    image_height = int(header_match.group(2))
    if image_width > MAX_DIMENSION or image_height > MAX_DIMENSION:
        raise Rejected("malformed_image", "image_too_large")
    payload_start = header_match.end()
    if len(image_bytes) - payload_start != image_width * image_height * 3:
        raise Rejected("malformed_image", "ppm_size_mismatch")
    if image_width != meta["width"] or image_height != meta["height"]:
        raise Rejected("torn_pair", "image_dimensions_mismatch")

    nonblack, max_channel, checksum = compute_image_stats(image_bytes, payload_start)
    if nonblack != meta["nonblack"]:
        raise Rejected("torn_pair", "nonblack_mismatch")
    if max_channel != meta["max_channel"]:
        raise Rejected("torn_pair", "max_channel_mismatch")
    if checksum != meta["checksum"]:
        raise Rejected("torn_pair", "checksum_mismatch")
    if nonblack == 0 or max_channel == 0:
        raise Rejected("blank_output", "all_black")
    return meta


def extract_initial_frame(data):
    if data is None:
        return None
    match = INITIAL_FRAME_RE.match(data)
    if match is None:
        return None
    return int(match.group(1))


def base_result(required_observations):
    return {
        "ok": False,
        "error": None,
        "detail": None,
        "capture_format": "continuous-latest-ppm",
        "required_observations": required_observations,
        "observations": 0,
        "distinct_checksums": 0,
        "fresh": False,
        "changing": False,
        "nonblank": False,
        "rejected_attempts": 0,
        "rejections": {},
        "interval_ms": None,
        "width": None,
        "height": None,
        "first_frame": None,
        "last_frame": None,
        "first_checksum": None,
        "last_checksum": None,
        "timed_out": False,
        "elapsed_seconds": 0.0,
    }


def verify_capture(directory, required_observations, timeout_seconds, poll_seconds):
    start = time.monotonic()
    deadline = start + timeout_seconds

    initial_bytes, initial_error = read_regular(directory / "latest-frame.txt", MAX_METADATA_BYTES)
    baseline = extract_initial_frame(initial_bytes) if initial_error is None else None
    min_frame = baseline
    saw_metadata = initial_error is None
    max_frame_seen = baseline

    accepted = 0
    distinct_checksums = set()
    first_observation = None
    last_observation = None
    previous = None
    rejections = {}
    rejected_attempts = 0
    last_rejection = None
    last_signature = None

    def record_rejection(category, detail):
        nonlocal rejected_attempts, last_rejection
        rejected_attempts += 1
        rejections[category] = rejections.get(category, 0) + 1
        last_rejection = (category, detail)

    while True:
        now = time.monotonic()
        if now >= deadline:
            break
        if accepted >= required_observations and len(distinct_checksums) >= 2:
            break

        meta_bytes, meta_error = read_regular(directory / "latest-frame.txt", MAX_METADATA_BYTES)
        if meta_error == "missing":
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(poll_seconds, remaining))
            continue
        if meta_error is not None:
            signature = ("read_error", meta_error)
            if signature != last_signature:
                last_signature = signature
                record_rejection("malformed_metadata", "metadata_" + meta_error)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(poll_seconds, remaining))
            continue
        saw_metadata = True
        if meta_bytes == last_signature:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(poll_seconds, remaining))
            continue
        last_signature = meta_bytes
        try:
            meta = inspect_pair(directory, meta_bytes)
        except Rejected as rejection:
            record_rejection(rejection.category, rejection.detail)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(poll_seconds, remaining))
            continue

        frame = meta["frame"]
        if max_frame_seen is None or frame > max_frame_seen:
            max_frame_seen = frame
        if min_frame is not None and frame <= min_frame:
            if previous is not None:
                if frame < previous["frame"]:
                    record_rejection("malformed_metadata", "frame_regressed")
                elif frame == previous["frame"]:
                    record_rejection("malformed_metadata", "duplicate_frame")
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(poll_seconds, remaining))
            continue

        try:
            if previous is not None:
                if meta["elapsed"] <= previous["elapsed"]:
                    raise Rejected("malformed_metadata", "elapsed_not_increasing")
                if meta["timestamp"] < previous["timestamp"]:
                    raise Rejected("malformed_metadata", "timestamp_regressed")
                if meta["interval_ms"] != previous["interval_ms"]:
                    raise Rejected("malformed_metadata", "interval_changed")
                if frame == previous["frame"] + 1:
                    expected_new = meta["checksum"] != previous["checksum"]
                    if meta["new_frame"] != expected_new:
                        raise Rejected("malformed_metadata", "new_frame_inconsistent")
            elif frame == 0 and not meta["new_frame"]:
                raise Rejected("malformed_metadata", "new_frame_inconsistent")
        except Rejected as rejection:
            record_rejection(rejection.category, rejection.detail)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(poll_seconds, remaining))
            continue

        accepted += 1
        distinct_checksums.add(meta["checksum"])
        if first_observation is None:
            first_observation = meta
        last_observation = meta
        previous = meta
        min_frame = frame
        if accepted >= required_observations and len(distinct_checksums) >= 2:
            break

    success = accepted >= required_observations and len(distinct_checksums) >= 2
    result = base_result(required_observations)
    result["ok"] = success
    result["observations"] = accepted
    result["distinct_checksums"] = len(distinct_checksums)
    result["fresh"] = accepted > 0
    result["changing"] = len(distinct_checksums) >= 2
    result["nonblank"] = accepted > 0
    result["rejected_attempts"] = rejected_attempts
    result["rejections"] = rejections
    result["timed_out"] = not success
    result["elapsed_seconds"] = round(time.monotonic() - start, 3)
    if last_observation is not None:
        result["interval_ms"] = last_observation["interval_ms"]
        result["width"] = last_observation["width"]
        result["height"] = last_observation["height"]
        result["last_frame"] = last_observation["frame"]
        result["last_checksum"] = last_observation["checksum_text"]
    if first_observation is not None:
        result["first_frame"] = first_observation["frame"]
        result["first_checksum"] = first_observation["checksum_text"]

    if success:
        return result

    if accepted >= required_observations and len(distinct_checksums) < 2:
        result["error"] = "non_changing_output"
        result["detail"] = "identical_frames"
    elif last_rejection is not None:
        result["error"], result["detail"] = last_rejection
    elif accepted == 0 and baseline is not None and max_frame_seen is not None and max_frame_seen <= baseline:
        result["error"] = "stale_capture"
        result["detail"] = "no_new_frames"
    elif accepted == 0 and not saw_metadata:
        result["error"] = "timeout"
        result["detail"] = "no_capture_metadata"
    else:
        result["error"] = "timeout"
        result["detail"] = "insufficient_fresh_frames"
    return result


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="verify-macos-capture.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--dir", required=True,
                        help="capture directory containing latest-frame.txt and latest.ppm")
    parser.add_argument("--observations", type=int, default=2,
                        help="fresh nonblank frames required (2..100, default 2)")
    parser.add_argument("--timeout", type=float, default=15.0,
                        help="overall wait budget in seconds, >0..3600 (default 15)")
    parser.add_argument("--poll", type=float, default=0.05,
                        help="poll interval in seconds, 0.005..5 (default 0.05)")
    args = parser.parse_args(argv)
    if not 2 <= args.observations <= 100:
        parser.error("--observations must be between 2 and 100")
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 3600:
        parser.error("--timeout must be within 0..3600 seconds")
    if not math.isfinite(args.poll) or not 0.005 <= args.poll <= 5:
        parser.error("--poll must be between 0.005 and 5 seconds")
    return args


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    directory = Path(args.dir)
    if not directory.exists():
        result = base_result(args.observations)
        result["error"] = "missing_directory"
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return 1
    if not directory.is_dir():
        result = base_result(args.observations)
        result["error"] = "not_a_directory"
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return 1
    result = verify_capture(directory, args.observations, args.timeout, args.poll)
    print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
