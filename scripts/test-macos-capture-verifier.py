#!/usr/bin/env python3
"""Synthetic fixtures for scripts/verify-macos-capture.py.

These fixtures write PPM and latest-frame.txt pairs in the exact shapes emitted
by the current guest_frame_capture continuous mode and exercise the verifier's
freshness, changing-output, nonblank, stale, malformed and torn-pair checks.
No game, SDK, network or real capture logs are used.

Usage: python3 scripts/test-macos-capture-verifier.py
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

CLI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "verify-macos-capture.py")
WIDTH = 4
HEIGHT = 3
INTERVAL_MS = 250
FNV_OFFSET = 0xCBF29CE484222325
FNV_PRIME = 1099511628211
MASK64 = (1 << 64) - 1

failures = []


def check(condition, message):
    if not condition:
        failures.append(message)
        print(f"FAIL {message}")


def fnv1a(data):
    value = FNV_OFFSET
    for byte in data:
        value = ((value ^ byte) * FNV_PRIME) & MASK64
    return value


def frame_rgb(frame, mode="changing"):
    pixels = []
    for index in range(WIDTH * HEIGHT):
        if mode == "blank":
            red = green = blue = 0
        elif mode == "constant":
            red = 40 + index
            green = 90 + index * 2
            blue = 130 + index * 3
        else:
            red = 20 + ((frame * 37 + index * 13) % 200)
            green = 30 + ((frame * 17 + index * 29) % 180)
            blue = 50 + ((frame * 53 + index * 7) % 150)
        pixels.extend((red & 255, green & 255, blue & 255))
    return bytes(pixels)


def ppm_bytes(rgb):
    header = f"P6\n{WIDTH} {HEIGHT}\n255\n".encode("ascii")
    return header + rgb


def metadata_line(frame, rgb, previous_checksum=None, *, width=WIDTH, height=HEIGHT,
                  stride=None, data_bytes=None, interval_ms=INTERVAL_MS,
                  nonblack=None, total=None, max_channel=None, checksum=None,
                  new_frame=None, elapsed=None, timestamp=None, file_name="latest.ppm",
                  result="ok"):
    if stride is None:
        stride = WIDTH * 4
    if data_bytes is None:
        data_bytes = HEIGHT * stride
    if total is None:
        total = width * height
    if nonblack is None:
        nonblack = sum(1 for offset in range(0, len(rgb), 3)
                       if rgb[offset] or rgb[offset + 1] or rgb[offset + 2])
    if max_channel is None:
        max_channel = max(rgb) if rgb else 0
    if checksum is None:
        checksum = fnv1a(rgb)
    if new_frame is None:
        new_frame = previous_checksum is None or checksum != previous_checksum
    if elapsed is None:
        elapsed = 0.250 + frame * 0.250
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if result != "ok":
        return (
            f"frame={frame} elapsed={elapsed:.3f}s timestamp={timestamp} "
            f"interval_ms={interval_ms} result={result}\n"
        ).encode("ascii")
    return (
        f"frame={frame} elapsed={elapsed:.3f}s timestamp={timestamp} "
        f"interval_ms={interval_ms} result=ok width={width} height={height} "
        f"stride={stride} data_bytes={data_bytes} nonblack={nonblack}/{total} "
        f"max_channel={max_channel} checksum={checksum:x} "
        f"new_frame={'yes' if new_frame else 'no'} file={file_name}\n"
    ).encode("ascii")


def write_atomic(path, data):
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "wb") as handle:
        handle.write(data)
        handle.flush()
    os.replace(temp, path)


def write_header(directory, interval_ms=INTERVAL_MS, line=None):
    if line is None:
        line = (
            "# ReStreet guest frame capture pid=4242 started=2026-01-01T00:00:00Z "
            f"mode=continuous interval_ms={interval_ms} target=latest.ppm "
            "source=presenter::CaptureGuestOutput"
        )
    content = line + "\n"
    if interval_ms is not None and "mode=continuous" in line:
        content += "# fields: frame <i> target <s> elapsed <s> result <...>\n"
    with open(directory / "capture-metadata.txt", "w", encoding="ascii") as handle:
        handle.write(content)


def write_frame(directory, frame, rgb, previous_checksum=None, **overrides):
    ppm = overrides.pop("ppm", None)
    if ppm is None:
        ppm = ppm_bytes(rgb)
    meta = overrides.pop("meta_bytes", None)
    if meta is None:
        meta = metadata_line(frame, rgb, previous_checksum, **overrides)
    write_atomic(directory / "latest.ppm", ppm)
    write_atomic(directory / "latest-frame.txt", meta)
    return fnv1a(rgb)


class StreamWriter(threading.Thread):
    def __init__(self, directory, *, period=0.02, mode="changing", start_frame=0,
                 previous_checksum=None, mutate=None):
        super().__init__(daemon=True)
        self.directory = directory
        self.period = period
        self.mode = mode
        self.frame = start_frame
        self.previous_checksum = previous_checksum
        self.mutate = mutate
        self.stop_event = threading.Event()

    def run(self):
        while not self.stop_event.is_set():
            rgb = frame_rgb(self.frame, self.mode)
            checksum = fnv1a(rgb)
            kwargs = {}
            if self.mutate is not None:
                kwargs = self.mutate(self.frame, rgb, self.previous_checksum) or {}
            write_frame(self.directory, self.frame, rgb, self.previous_checksum, **kwargs)
            self.previous_checksum = checksum
            self.frame += 1
            if self.stop_event.wait(self.period):
                break

    def stop(self):
        self.stop_event.set()
        self.join(timeout=5.0)


def run_cli(directory, observations=2, timeout=2.0, poll=0.01, extra=()):
    result = subprocess.run(
        [sys.executable, CLI, "--dir", str(directory), "--observations", str(observations),
         "--timeout", str(timeout), "--poll", str(poll), *extra],
        capture_output=True, text=True, timeout=10,
    )
    output_not_private = str(directory) not in result.stdout and str(directory) not in result.stderr
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = None
    return result, payload, output_not_private


def with_dir():
    return tempfile.TemporaryDirectory(prefix="restreet-capture-verifier-")


def test_valid_stream():
    with with_dir() as raw:
        directory = os.path.join(raw)
        from pathlib import Path
        root = Path(directory)
        write_header(root)
        writer = StreamWriter(root, period=0.02, mode="changing")
        writer.start()
        try:
            result, payload, clean = run_cli(root, observations=3, timeout=2.0)
        finally:
            writer.stop()
    check(result.returncode == 0, f"valid_stream: exit {result.returncode} {result.stderr.strip()}")
    check(payload is not None, "valid_stream: stdout is not JSON")
    check(clean, "valid_stream: private fixture path leaked into output")
    if payload:
        check(payload["ok"] is True, "valid_stream: ok is not true")
        check(payload["error"] is None and payload["detail"] is None, "valid_stream: unexpected error")
        check(payload["observations"] >= 3, "valid_stream: too few observations")
        check(payload["distinct_checksums"] >= 2, "valid_stream: not changing")
        check(payload["fresh"] and payload["changing"] and payload["nonblank"],
              "valid_stream: flags not set")
        check(payload["interval_ms"] == INTERVAL_MS, "valid_stream: interval mismatch")
        check(payload["width"] == WIDTH and payload["height"] == HEIGHT,
              "valid_stream: dimensions wrong")
        check(payload["timed_out"] is False, "valid_stream: timed out flag set")
        check(payload["last_frame"] > payload["first_frame"], "valid_stream: frames not advancing")


def test_continuation_after_existing_baseline():
    from pathlib import Path
    with with_dir() as raw:
        root = Path(raw)
        write_header(root)
        base_checksum = write_frame(root, 42, frame_rgb(42, "changing"))
        writer = StreamWriter(root, period=0.02, mode="changing", start_frame=43,
                              previous_checksum=base_checksum)
        writer.start()
        try:
            result, payload, clean = run_cli(root, observations=2, timeout=2.0)
        finally:
            writer.stop()
    check(result.returncode == 0, f"baseline_continuation: exit {result.returncode}")
    check(clean, "baseline_continuation: private fixture path leaked")
    if payload:
        check(payload["ok"] is True, "baseline_continuation: not ok")
        check(payload["first_frame"] > 42, "baseline_continuation: accepted stale baseline")


def test_stale_existing_pair():
    from pathlib import Path
    with with_dir() as raw:
        root = Path(raw)
        write_header(root)
        write_frame(root, 42, frame_rgb(42, "changing"))
        result, payload, clean = run_cli(root, observations=2, timeout=0.2)
    check(result.returncode == 1, f"stale_pair: exit {result.returncode}")
    check(clean, "stale_pair: private fixture path leaked")
    if payload:
        check(payload["ok"] is False, "stale_pair: accepted stale pair")
        check(payload["error"] == "stale_capture", f"stale_pair: error {payload['error']}")
        check(payload["observations"] == 0, "stale_pair: observations not zero")


def test_missing_metadata():
    from pathlib import Path
    with with_dir() as raw:
        root = Path(raw)
        write_header(root)
        result, payload, clean = run_cli(root, timeout=0.15)
    check(result.returncode == 1, f"missing_metadata: exit {result.returncode}")
    check(clean, "missing_metadata: private fixture path leaked")
    if payload:
        check(payload["error"] == "timeout" and payload["detail"] == "no_capture_metadata",
              f"missing_metadata: {payload['error']}/{payload['detail']}")


def test_static_output():
    from pathlib import Path
    with with_dir() as raw:
        root = Path(raw)
        write_header(root)
        writer = StreamWriter(root, period=0.02, mode="constant")
        writer.start()
        try:
            result, payload, clean = run_cli(root, observations=2, timeout=0.25)
        finally:
            writer.stop()
    check(result.returncode == 1, f"static_output: exit {result.returncode}")
    check(clean, "static_output: private fixture path leaked")
    if payload:
        check(payload["error"] == "non_changing_output", f"static_output: error {payload['error']}")
        check(payload["observations"] >= 2, "static_output: fresh frames not observed")
        check(payload["changing"] is False, "static_output: changing flag wrong")
        check(payload["nonblank"] is True, "static_output: nonblank flag wrong")
        check(payload["distinct_checksums"] == 1, "static_output: distinct checksums wrong")


def test_blank_output():
    from pathlib import Path
    with with_dir() as raw:
        root = Path(raw)
        write_header(root)
        writer = StreamWriter(root, period=0.02, mode="blank")
        writer.start()
        try:
            result, payload, clean = run_cli(root, timeout=0.2)
        finally:
            writer.stop()
    check(result.returncode == 1, f"blank_output: exit {result.returncode}")
    check(clean, "blank_output: private fixture path leaked")
    if payload:
        check(payload["error"] == "blank_output", f"blank_output: error {payload['error']}")
        check(payload["observations"] == 0, "blank_output: blank frame accepted")
        check(payload["nonblank"] is False, "blank_output: nonblank flag wrong")
        check(payload["rejections"].get("blank_output", 0) >= 1,
              "blank_output: rejection not recorded")


def test_torn_pairs():
    from pathlib import Path
    rgb = frame_rgb(5, "changing")
    true_max = max(rgb)
    wrong_max = true_max + 1 if true_max < 255 else 254
    cases = [
        ("checksum", {"checksum": fnv1a(rgb) ^ 1}, "checksum_mismatch"),
        ("dimensions", {"width": 3, "height": 4, "stride": 12, "data_bytes": 48,
                        "total": 12}, "image_dimensions_mismatch"),
        ("nonblack", {"nonblack": 1}, "nonblack_mismatch"),
        ("max_channel", {"max_channel": wrong_max}, "max_channel_mismatch"),
    ]
    for name, overrides, expected_detail in cases:
        with with_dir() as raw:
            root = Path(raw)
            write_header(root)
            rgb = frame_rgb(5, "changing")
            write_frame(root, 5, rgb, **overrides)
            result, payload, clean = run_cli(root, timeout=0.15)
        check(result.returncode == 1, f"torn_{name}: exit {result.returncode}")
        check(clean, f"torn_{name}: private fixture path leaked")
        if payload:
            check(payload["error"] == "torn_pair", f"torn_{name}: error {payload['error']}")
            check(payload["detail"] == expected_detail,
                  f"torn_{name}: detail {payload['detail']} expected {expected_detail}")
            check(payload["observations"] == 0, f"torn_{name}: torn pair accepted")


def test_malformed_metadata():
    from pathlib import Path
    good_rgb = frame_rgb(0, "changing")
    good_line = metadata_line(0, good_rgb).decode("ascii").rstrip("\n")
    cases = [
        ("result_failure",
         metadata_line(0, good_rgb, result="no_guest_output"),
         "capture_failed", "no_guest_output"),
        ("bad_interval",
         metadata_line(0, good_rgb, interval_ms=100),
         "malformed_metadata", "bad_interval"),
        ("missing_newline",
         metadata_line(0, good_rgb).rstrip(b"\n"),
         "malformed_metadata", "missing_newline"),
        ("bad_checksum",
         metadata_line(0, good_rgb, checksum=1).replace(b"checksum=1 ", b"checksum=XYZ "),
         "malformed_metadata", "bad_checksum"),
        ("bad_stride",
         metadata_line(0, good_rgb, stride=4, data_bytes=48),
         "malformed_metadata", "bad_stride"),
        ("bad_data_bytes",
         metadata_line(0, good_rgb, data_bytes=32),
         "malformed_metadata", "bad_data_bytes"),
        ("bad_nonblack",
         metadata_line(0, good_rgb, nonblack=1, total=11),
         "malformed_metadata", "bad_nonblack"),
        ("bad_file",
         metadata_line(0, good_rgb, file_name="other.ppm"),
         "malformed_metadata", "bad_file"),
        ("bad_elapsed",
         good_line.replace("elapsed=", "elapsed=abc", 1).encode("ascii") + b"\n",
         "malformed_metadata", "bad_elapsed"),
        ("bad_timestamp",
         good_line.replace("timestamp=", "timestamp=2026-99-99T00:00:00Z", 1).encode("ascii") + b"\n",
         "malformed_metadata", "bad_timestamp"),
    ]
    for name, meta, expected_error, expected_detail in cases:
        with with_dir() as raw:
            root = Path(raw)
            write_header(root)
            write_atomic(root / "latest.ppm", ppm_bytes(good_rgb))
            write_atomic(root / "latest-frame.txt", meta)
            result, payload, clean = run_cli(root, timeout=0.12)
        check(result.returncode == 1, f"malformed_{name}: exit {result.returncode}")
        check(clean, f"malformed_{name}: private fixture path leaked")
        if payload:
            check(payload["error"] == expected_error,
                  f"malformed_{name}: error {payload['error']} expected {expected_error}")
            check(payload["detail"] == expected_detail,
                  f"malformed_{name}: detail {payload['detail']} expected {expected_detail}")


def test_malformed_session():
    from pathlib import Path
    with_dir_cases = [
        ("missing_header", None, "missing_header"),
        ("fixed_mode",
         "# ReStreet guest frame capture pid=1 started=2026-01-01T00:00:00Z "
         "mode=fixed schedule=2,5,10,20,40,60 (seconds) "
         "source=presenter::CaptureGuestOutput",
         "not_continuous"),
        ("interval_mismatch",
         "# ReStreet guest frame capture pid=1 started=2026-01-01T00:00:00Z "
         "mode=continuous interval_ms=500 target=latest.ppm "
         "source=presenter::CaptureGuestOutput",
         "interval_mismatch"),
        ("bad_header",
         "# ReStreet guest frame capture this is not a header",
         "bad_header"),
    ]
    for name, header_line, expected_detail in with_dir_cases:
        with with_dir() as raw:
            root = Path(raw)
            if header_line is not None:
                write_header(root, line=header_line)
            rgb = frame_rgb(0, "changing")
            write_frame(root, 0, rgb)
            result, payload, clean = run_cli(root, timeout=0.12)
        check(result.returncode == 1, f"session_{name}: exit {result.returncode}")
        check(clean, f"session_{name}: private fixture path leaked")
        if payload:
            check(payload["error"] == "malformed_session",
                  f"session_{name}: error {payload['error']}")
            check(payload["detail"] == expected_detail,
                  f"session_{name}: detail {payload['detail']} expected {expected_detail}")


def test_malformed_image():
    from pathlib import Path
    cases = [
        ("missing_image", None, "missing_image"),
        ("bad_header", b"P3\n4 3\n255\n" + b"\x00" * 36, "bad_ppm_header"),
        ("truncated", ppm_bytes(frame_rgb(0, "changing"))[:-1], "ppm_size_mismatch"),
        ("extra_byte", ppm_bytes(frame_rgb(0, "changing")) + b"\x00", "ppm_size_mismatch"),
    ]
    for name, image, expected_detail in cases:
        with with_dir() as raw:
            root = Path(raw)
            write_header(root)
            rgb = frame_rgb(0, "changing")
            if image is None:
                write_atomic(root / "latest-frame.txt", metadata_line(0, rgb))
            else:
                write_atomic(root / "latest.ppm", image)
                write_atomic(root / "latest-frame.txt", metadata_line(0, rgb))
            result, payload, clean = run_cli(root, timeout=0.12)
        check(result.returncode == 1, f"image_{name}: exit {result.returncode}")
        check(clean, f"image_{name}: private fixture path leaked")
        if payload:
            check(payload["error"] == "malformed_image",
                  f"image_{name}: error {payload['error']}")
            check(payload["detail"] == expected_detail,
                  f"image_{name}: detail {payload['detail']} expected {expected_detail}")


def test_path_failures_and_usage():
    with with_dir() as raw:
        base = os.path.join(raw)
        missing = os.path.join(base, "does-not-exist")
        result, payload, clean = run_cli(missing, timeout=0.1)
        check(result.returncode == 1, f"missing_dir: exit {result.returncode}")
        check(str(missing) not in result.stdout + result.stderr, "missing_dir: path leaked")
        if payload:
            check(payload["error"] == "missing_directory", f"missing_dir: {payload['error']}")
        regular = os.path.join(base, "file")
        with open(regular, "w") as handle:
            handle.write("x")
        result, payload, _ = run_cli(regular, timeout=0.1)
        check(result.returncode == 1, f"not_dir: exit {result.returncode}")
        if payload:
            check(payload["error"] == "not_a_directory", f"not_dir: {payload['error']}")
    result = subprocess.run(
        [sys.executable, CLI, "--dir", ".", "--observations", "1"],
        capture_output=True, text=True, timeout=10,
    )
    check(result.returncode == 2, f"usage: exit {result.returncode}")


def test_read_regular_edges():
    spec = importlib.util.spec_from_file_location("verify_macos_capture", CLI)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    with with_dir() as raw:
        root = Path(raw)
        content = bytes(range(256)) * 3
        path = root / "data.bin"
        path.write_bytes(content)
        data, error = verifier.read_regular(path, len(content))
        check(data == content and error is None and isinstance(data, bytes),
              "read_regular: exact file bytes")
        data, error = verifier.read_regular(path, len(content) - 1)
        check(data is None and error == "too_large", "read_regular: oversize rejected")
        data, error = verifier.read_regular(root / "missing.bin", 8)
        check(data is None and error == "missing", "read_regular: missing rejected")
        fifo = root / "fifo"
        os.mkfifo(fifo)
        data, error = verifier.read_regular(fifo, 8)
        check(data is None and error == "not_regular", "read_regular: fifo rejected")

        real_read = os.read
        with mock.patch.object(verifier.os, "read",
                               side_effect=lambda fd, n: real_read(fd, min(n, 7))):
            data, error = verifier.read_regular(path, len(content))
        check(data == content and error is None, "read_regular: short reads handled")

        real_fstat = os.fstat

        def shortened_fstat(fd):
            info = real_fstat(fd)
            return SimpleNamespace(st_mode=info.st_mode, st_size=10)

        with mock.patch.object(verifier.os, "fstat", side_effect=shortened_fstat):
            data, error = verifier.read_regular(path, len(content))
            check(data == content and error is None, "read_regular: growth handled")
            data, error = verifier.read_regular(path, 32)
            check(data is None and error == "too_large", "read_regular: growth oversize rejected")

        stats = verifier.compute_image_stats(b"P6" + content, 2)
        check(stats == verifier.compute_image_stats(content),
              "compute_image_stats: offset matches full bytes")


CASES = [
    test_read_regular_edges,
    test_valid_stream,
    test_continuation_after_existing_baseline,
    test_stale_existing_pair,
    test_missing_metadata,
    test_static_output,
    test_blank_output,
    test_torn_pairs,
    test_malformed_metadata,
    test_malformed_session,
    test_malformed_image,
    test_path_failures_and_usage,
]


def main():
    for case in CASES:
        case()
    if failures:
        print(f"{len(failures)} check(s) failed")
        return 1
    print("OK   macOS capture verifier fixture passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
