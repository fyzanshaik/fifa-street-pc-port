#!/usr/bin/env python3
"""Offline tests for scripts/restreet-metrics.py using dummy Python fixtures only."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
METRICS_PATH = SCRIPT_DIR / "restreet-metrics.py"
METRICS = runpy.run_path(str(METRICS_PATH))


def spawn_sleeper(seconds):
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
    else:
        process.wait(timeout=3)


def dead_pid():
    process = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    process.wait(timeout=5)
    return process.pid


def run_cli(args, timeout=15):
    return subprocess.run(
        [sys.executable, str(METRICS_PATH), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def ok_line(frame, elapsed, checksum, new_frame, nonblack,
            width=64, height=32, interval_ms=250):
    total = width * height
    return (
        f"frame={frame} elapsed={elapsed:.3f}s timestamp=2026-01-01T00:00:00Z "
        f"interval_ms={interval_ms} result=ok width={width} height={height} "
        f"stride={width * 4} data_bytes={height * width * 4} "
        f"nonblack={nonblack}/{total} max_channel=255 checksum={checksum} "
        f"new_frame={new_frame} file=latest.ppm\n"
    )


def fail_line(frame, elapsed, result, extra=""):
    return (
        f"frame={frame} elapsed={elapsed:.3f}s timestamp=2026-01-01T00:00:00Z "
        f"interval_ms=250 result={result}{extra}\n"
    )


def write_metadata(directory, text):
    root = Path(directory)
    temporary = root / "latest-frame.txt.tmp"
    temporary.write_text(text, encoding="ascii")
    os.replace(temporary, root / "latest-frame.txt")


def all_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from all_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from all_keys(child)


def fake_clock_pair():
    clock = [0.0]

    def read():
        return clock[0]

    def sleep(delay):
        clock[0] += delay

    return clock, read, sleep


class PureUnitTests(unittest.TestCase):
    def test_summarize_values_and_gaps(self):
        summary = METRICS["summarize_values"]([1.0, 2.0, 4.0], "delta_mib")
        self.assertEqual(summary, {
            "min": 1.0,
            "median": 2.0,
            "mean": 2.333,
            "max": 4.0,
            "first": 1.0,
            "last": 4.0,
            "delta_mib": 3.0,
        })
        cpu = METRICS["summarize_values"]([0.0, 12.3456])
        self.assertEqual(cpu["min"], 0.0)
        self.assertEqual(cpu["max"], 12.346)
        self.assertNotIn("delta_mib", cpu)
        self.assertIsNone(METRICS["summarize_values"]([]))
        self.assertEqual(METRICS["round3"](-0.0001), 0.0)
        self.assertEqual(METRICS["gap_summary_ms"]([0.25, 0.5, 0.75, 1.25]), {
            "min": 250.0,
            "median": 250.0,
            "max": 500.0,
            "count": 3,
        })
        self.assertIsNone(METRICS["gap_summary_ms"]([1.0]))

    def test_parse_ps_output_valid_zombie_and_malformed(self):
        valid = METRICS["parse_ps_output"]("  4321  12.5 2048 S+\n", 4321)
        self.assertEqual(valid, {
            "found": True,
            "exited": False,
            "state": "S+",
            "cpu_percent": 12.5,
            "rss_kib": 2048,
        })
        comma_cpu = METRICS["parse_ps_output"]("4321 12,5 2048 S\n", 4321)
        self.assertEqual(comma_cpu["cpu_percent"], 12.5)
        for state in ("Z", "Z+"):
            zombie = METRICS["parse_ps_output"](f"4321 0.0 1024 {state}\n", 4321)
            self.assertEqual(zombie, {
                "found": False,
                "exited": True,
                "state": state,
                "cpu_percent": None,
                "rss_kib": None,
            })
        for bad in (
            "",
            "4321 1.0 100\n",
            "4322 1.0 100 S\n",
            "4321 nope 100 S\n",
            "4321 1.0 -1 S\n",
            "4321 nan 100 S\n",
            "4321 1.0 100 /Users/private\n",
        ):
            parsed = METRICS["parse_ps_output"](bad, 4321)
            self.assertFalse(parsed["found"])
            self.assertIsNone(parsed["state"])

    def test_sample_process_probe_error_boundaries(self):
        expected_probe_error = {
            "found": False,
            "exited": False,
            "probe_error": True,
            "state": None,
            "cpu_percent": None,
            "rss_kib": None,
        }

        def sample(returncode, stdout):
            completed = subprocess.CompletedProcess([], returncode, stdout=stdout)
            with mock.patch.object(subprocess, "run", return_value=completed):
                return METRICS["sample_process"](4321)

        self.assertEqual(sample(0, "  4321  12.5 2048 S+\n"), {
            "found": True,
            "exited": False,
            "state": "S+",
            "cpu_percent": 12.5,
            "rss_kib": 2048,
        })
        self.assertEqual(sample(0, "4321 0.0 1024 Z+\n"), {
            "found": False,
            "exited": True,
            "state": "Z+",
            "cpu_percent": None,
            "rss_kib": None,
        })
        for returncode in (0, 1):
            self.assertEqual(sample(returncode, ""), {
                "found": False,
                "exited": True,
                "state": None,
                "cpu_percent": None,
                "rss_kib": None,
            })
        for returncode, stdout in (
            (0, "garbage\n"),
            (0, "4322 1.0 100 S\n"),
            (0, "4321 1.0 100 /Users/private\n"),
            (1, "garbage\n"),
            (1, "4321 1.0 100 S\n"),
            (2, ""),
            (-9, ""),
        ):
            with self.subTest(returncode=returncode, stdout=stdout):
                self.assertEqual(sample(returncode, stdout), expected_probe_error)
        for error in (OSError("ps unavailable"), subprocess.TimeoutExpired(["ps"], 2.0)):
            with mock.patch.object(subprocess, "run", side_effect=error):
                self.assertEqual(METRICS["sample_process"](4321), expected_probe_error)

    def test_parse_frame_metadata_ok_failed_and_malformed(self):
        valid_bytes = ok_line(7, 2.5, "AbCd1234", "yes", 100).encode("ascii")
        parsed = METRICS["parse_frame_metadata"](valid_bytes)
        self.assertEqual(parsed, {
            "frame": 7,
            "elapsed": 2.5,
            "interval_ms": 250,
            "result": "ok",
            "width": 64,
            "height": 32,
            "nonblack": 100,
            "checksum": "abcd1234",
            "new_frame": True,
        })
        failed = METRICS["parse_frame_metadata"](
            fail_line(8, 2.75, "no_guest_output").encode("ascii")
        )
        self.assertEqual(failed["result"], "no_guest_output")
        self.assertIsNone(failed["checksum"])
        self.assertFalse(failed["new_frame"])
        invalid_image = METRICS["parse_frame_metadata"](
            fail_line(9, 3.0, "invalid_image",
                      " reason=bad_stride width=64 height=32 stride=2 data_bytes=1"
                      ).encode("ascii")
        )
        self.assertEqual(invalid_image["result"], "invalid_image")

        valid_text = ok_line(7, 2.5, "abcd1234", "yes", 100)
        malformed = [
            b"",
            b"no newline",
            b"\xff\n",
            valid_text.rstrip("\n").encode("ascii"),
            valid_text.replace(" ", "  ", 1).encode("ascii"),
            fail_line(1, 0.0, "../evil").encode("ascii"),
            fail_line(1, 0.0, "no_guest_output", " bad").encode("ascii"),
            valid_text.replace("result=ok", "result=ok extra").encode("ascii"),
            valid_text.replace("checksum=abcd1234", "checksum=zzzz").encode("ascii"),
            valid_text.replace("new_frame=yes", "new_frame=maybe").encode("ascii"),
            valid_text.replace("file=latest.ppm", "file=/tmp/x.ppm").encode("ascii"),
            valid_text.replace("elapsed=2.500s", "elapsed=2.5s").encode("ascii"),
            valid_text.replace("nonblack=100/2048", "nonblack=3000/2048").encode("ascii"),
            valid_text.replace("timestamp=2026-01-01T00:00:00Z",
                               "timestamp=2026-99-99T00:00:00Z").encode("ascii"),
        ]
        for data in malformed:
            self.assertIsNone(METRICS["parse_frame_metadata"](data), data)

    def test_cli_defaults_and_boundaries(self):
        args = METRICS["parse_args"](["--pid", "7"])
        self.assertEqual(args.pid, 7)
        self.assertIsNone(args.frames)
        self.assertEqual(args.seconds, 30.0)
        self.assertEqual(args.interval, 0.5)
        args = METRICS["parse_args"]([
            "--pid", "7", "--seconds", "3600", "--interval", "10.0",
        ])
        self.assertEqual(args.seconds, 3600.0)
        self.assertEqual(args.interval, 10.0)
        args = METRICS["parse_args"]([
            "--pid", "7", "--seconds", "0.001", "--interval", "0.05",
        ])
        self.assertEqual(args.interval, 0.05)


class ProcessCliTests(unittest.TestCase):
    def test_live_process_reaches_time_limit(self):
        process = spawn_sleeper(10)
        try:
            result = run_cli([
                "--pid", str(process.pid), "--seconds", "0.5", "--interval", "0.05",
            ])
        finally:
            stop_process(process)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["process_found"])
        self.assertFalse(report["process_exited"])
        self.assertFalse(report["exited_before_bound"])
        self.assertEqual(report["stop_reason"], "time_limit")
        self.assertIsNone(report["exit_detected_elapsed_s"])
        self.assertIsNone(report["exit_code"])
        self.assertIs(report["exit_code_available"], False)
        self.assertIsInstance(report["last_state"], str)
        self.assertGreaterEqual(report["sample_count"], 2)
        self.assertEqual(report["duration_bound_seconds"], 0.5)
        self.assertEqual(report["interval_seconds"], 0.05)
        self.assertGreaterEqual(report["elapsed_seconds"], 0.3)
        self.assertLess(report["elapsed_seconds"], 3.0)
        self.assertEqual(set(report["rss_mib"]), {
            "min", "median", "mean", "max", "first", "last", "delta_mib",
        })
        self.assertEqual(set(report["cpu_percent"]), {
            "min", "median", "mean", "max", "first", "last",
        })
        self.assertGreater(report["rss_mib"]["min"], 0.0)
        self.assertGreater(report["rss_mib"]["max"], 0.0)
        self.assertGreaterEqual(report["cpu_percent"]["min"], 0.0)
        self.assertGreaterEqual(report["cpu_percent"]["max"], 0.0)
        self.assertFalse(report["frames"]["configured"])

    def test_early_process_exit_stops_before_bound(self):
        process = spawn_sleeper(0.8)
        started = time.monotonic()
        try:
            result = run_cli([
                "--pid", str(process.pid), "--seconds", "10", "--interval", "0.05",
            ], timeout=8)
            wall_seconds = time.monotonic() - started
        finally:
            stop_process(process)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["process_found"])
        self.assertTrue(report["process_exited"])
        self.assertTrue(report["exited_before_bound"])
        self.assertEqual(report["stop_reason"], "process_exited")
        self.assertIsNone(report["exit_code"])
        self.assertIs(report["exit_code_available"], False)
        self.assertIsNotNone(report["exit_detected_elapsed_s"])
        self.assertGreaterEqual(report["sample_count"], 1)
        self.assertLess(report["elapsed_seconds"], 5.0)
        self.assertLess(wall_seconds, 5.0)
        self.assertLess(report["elapsed_seconds"], report["duration_bound_seconds"])

    def test_non_existent_pid_returns_one_and_valid_json(self):
        result = run_cli([
            "--pid", str(dead_pid()), "--seconds", "1.0", "--interval", "0.05",
        ])
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertFalse(report["process_found"])
        self.assertTrue(report["process_exited"])
        self.assertTrue(report["exited_before_bound"])
        self.assertEqual(report["stop_reason"], "not_found")
        self.assertEqual(report["sample_count"], 0)
        self.assertIsNone(report["rss_mib"])
        self.assertIsNone(report["cpu_percent"])
        self.assertIsNone(report["exit_code"])
        self.assertIs(report["exit_code_available"], False)
        self.assertIsInstance(report["exit_detected_elapsed_s"], float)
        self.assertGreaterEqual(report["exit_detected_elapsed_s"], 0.0)
        self.assertLess(report["exit_detected_elapsed_s"], 1.0)

    def test_cli_argument_validation(self):
        cases = [
            [],
            ["--pid", "0"],
            ["--pid", "-1"],
            ["--pid", "abc"],
            ["--pid", "1", "--seconds", "0"],
            ["--pid", "1", "--seconds", "-1"],
            ["--pid", "1", "--seconds", "3600.001"],
            ["--pid", "1", "--seconds", "nan"],
            ["--pid", "1", "--seconds", "inf"],
            ["--pid", "1", "--seconds", "abc"],
            ["--pid", "1", "--interval", "0.049"],
            ["--pid", "1", "--interval", "10.001"],
            ["--pid", "1", "--interval", "nan"],
            ["--pid", "1", "--interval", "inf"],
            ["--pid", "1", "--interval", "abc"],
        ]
        for args in cases:
            with self.subTest(args=args):
                result = run_cli(args, timeout=5)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")


class FrameMetadataTests(unittest.TestCase):
    def test_dynamic_metadata_stream(self):
        process = spawn_sleeper(10)
        with tempfile.TemporaryDirectory(prefix="restreet-metrics-stream-") as raw:
            stream = [
                fail_line(0, 0.0, "no_guest_output"),
                ok_line(1, 0.25, "aaaaaaaa", "yes", 0),
                ok_line(2, 0.50, "aaaaaaaa", "no", 100),
                ok_line(3, 0.75, "bbbbbbbb", "yes", 2048),
                fail_line(4, 1.0, "write_failed",
                          " width=64 height=32 data_bytes=8192"),
                ok_line(5, 1.25, "cccccccc", "yes", 2048),
            ]
            metrics_process = subprocess.Popen(
                [
                    sys.executable, str(METRICS_PATH),
                    "--pid", str(process.pid),
                    "--frames", raw,
                    "--seconds", "1.8",
                    "--interval", "0.05",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                for index, line in enumerate(stream):
                    write_metadata(raw, line)
                    if index + 1 < len(stream):
                        time.sleep(0.25)
                stdout, stderr = metrics_process.communicate(timeout=10)
            finally:
                if metrics_process.poll() is None:
                    metrics_process.kill()
                    metrics_process.communicate()
                stop_process(process)
        self.assertEqual(metrics_process.returncode, 0, stderr)
        report = json.loads(stdout)
        self.assertTrue(report["process_found"])
        self.assertEqual(report["stop_reason"], "time_limit")
        frames = report["frames"]
        self.assertTrue(frames["configured"])
        self.assertTrue(frames["metadata_seen"])
        self.assertEqual(frames["samples_observed"], 6)
        self.assertEqual(frames["ok_samples"], 4)
        self.assertEqual(frames["nonblank_samples"], 3)
        self.assertEqual(frames["failed_samples"], 2)
        self.assertEqual(frames["failure_results"], {
            "no_guest_output": 1,
            "write_failed": 1,
        })
        self.assertEqual(frames["malformed_reads"], 0)
        self.assertEqual(frames["distinct_checksums"], 3)
        self.assertEqual(frames["checksum_changes"], 2)
        self.assertEqual(frames["new_frame_yes_count"], 3)
        self.assertEqual(frames["first_frame"], 0)
        self.assertEqual(frames["last_frame"], 5)
        self.assertEqual(frames["frame_index_span"], 5)
        self.assertEqual(frames["interval_ms"], 250)
        self.assertEqual(frames["width"], 64)
        self.assertEqual(frames["height"], 32)
        self.assertEqual(frames["elapsed_span_s"], 1.25)
        self.assertEqual(frames["capture_sample_rate_per_s"], 4.0)
        self.assertEqual(frames["observed_ok_rate_per_s"], 3.0)
        self.assertEqual(frames["distinct_change_rate_per_s"], 2.0)
        self.assertEqual(frames["inter_sample_gap_ms"], {
            "min": 250.0,
            "median": 250.0,
            "max": 500.0,
            "count": 3,
        })

    def test_zombie_ps_output_is_treated_as_exited(self):
        clock, read, sleep = fake_clock_pair()
        samples = iter([
            {
                "found": True,
                "exited": False,
                "state": "S",
                "cpu_percent": 1.5,
                "rss_kib": 2048,
            },
            {
                "found": False,
                "exited": True,
                "state": "Z+",
                "cpu_percent": None,
                "rss_kib": None,
            },
        ])
        report = METRICS["run_sampler"](
            4242, None, 5.0, 0.5,
            monotonic=read,
            sleep_fn=sleep,
            process_sampler=lambda pid, timeout: next(samples),
            should_interrupt=lambda: False,
        )
        self.assertEqual(clock[0], 0.5)
        self.assertTrue(report["process_found"])
        self.assertTrue(report["process_exited"])
        self.assertTrue(report["exited_before_bound"])
        self.assertEqual(report["stop_reason"], "process_exited")
        self.assertEqual(report["last_state"], "Z+")
        self.assertEqual(report["sample_count"], 1)
        self.assertEqual(report["exit_detected_elapsed_s"], 0.5)
        self.assertIsNone(report["exit_code"])

        clock[0] = 0.0
        zombie = METRICS["run_sampler"](
            4242, None, 5.0, 0.5,
            monotonic=read,
            sleep_fn=sleep,
            process_sampler=lambda pid, timeout:
                METRICS["parse_ps_output"]("4242 0.0 1024 Z\n", 4242),
            should_interrupt=lambda: False,
        )
        self.assertFalse(zombie["process_found"])
        self.assertTrue(zombie["process_exited"])
        self.assertEqual(zombie["stop_reason"], "not_found")
        self.assertEqual(zombie["last_state"], "Z")

    def test_missing_directory_and_file_are_safe(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            missing_dir = root / "absent"
            tracker = METRICS["FrameTracker"](missing_dir)
            tracker.poll()
            tracker.poll()
            summary = tracker.summary()
            self.assertTrue(summary["configured"])
            self.assertFalse(summary["metadata_seen"])
            self.assertEqual(summary["samples_observed"], 0)
            self.assertEqual(summary["malformed_reads"], 0)
            self.assertIsNone(summary["first_frame"])
            self.assertIsNone(summary["elapsed_span_s"])

            empty_dir = root / "empty"
            empty_dir.mkdir()
            tracker = METRICS["FrameTracker"](empty_dir)
            tracker.poll()
            tracker.poll()
            summary = tracker.summary()
            self.assertFalse(summary["metadata_seen"])
            self.assertEqual(summary["samples_observed"], 0)
            self.assertEqual(summary["malformed_reads"], 0)

    def test_non_regular_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            directory_capture = root / "directory_capture"
            directory_capture.mkdir()
            (directory_capture / "latest-frame.txt").mkdir()
            tracker = METRICS["FrameTracker"](directory_capture)
            tracker.poll()
            tracker.poll()
            summary = tracker.summary()
            self.assertFalse(summary["metadata_seen"])
            self.assertEqual(summary["malformed_reads"], 1)

            if hasattr(os, "mkfifo"):
                fifo_capture = root / "fifo_capture"
                fifo_capture.mkdir()
                os.mkfifo(fifo_capture / "latest-frame.txt")
                tracker = METRICS["FrameTracker"](fifo_capture)
                tracker.poll()
                tracker.poll()
                summary = tracker.summary()
                self.assertFalse(summary["metadata_seen"])
                self.assertEqual(summary["malformed_reads"], 1)

    def test_oversized_and_malformed_reads_are_bounded_and_deduped(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            metadata_path = root / "latest-frame.txt"
            metadata_path.write_bytes(b"x" * 4097)
            tracker = METRICS["FrameTracker"](root)
            tracker.poll()
            tracker.poll()
            summary = tracker.summary()
            self.assertFalse(summary["metadata_seen"])
            self.assertEqual(summary["malformed_reads"], 1)

            write_metadata(root, "garbage line\n")
            tracker.poll()
            tracker.poll()
            self.assertEqual(tracker.summary()["malformed_reads"], 2)

            bad_ok = ok_line(1, 0.25, "aaaaaaaa", "yes", 10).replace(
                " file=latest.ppm", "")
            write_metadata(root, bad_ok)
            tracker.poll()
            self.assertEqual(tracker.summary()["malformed_reads"], 3)

            write_metadata(root, ok_line(1, 0.25, "aaaaaaaa", "yes", 10))
            tracker.poll()
            tracker.poll()
            summary = tracker.summary()
            self.assertEqual(summary["malformed_reads"], 3)
            self.assertEqual(summary["samples_observed"], 1)
            self.assertEqual(summary["ok_samples"], 1)
            self.assertTrue(summary["metadata_seen"])

            write_metadata(root, ok_line(1, 0.50, "bbbbbbbb", "yes", 10))
            tracker.poll()
            summary = tracker.summary()
            self.assertEqual(summary["samples_observed"], 1)
            self.assertEqual(summary["distinct_checksums"], 1)
            self.assertEqual(summary["checksum_changes"], 0)

            write_metadata(root, ok_line(2, 0.50, "aaaaaaaa", "no", 10))
            tracker.poll()
            summary = tracker.summary()
            self.assertEqual(summary["samples_observed"], 2)
            self.assertEqual(summary["distinct_checksums"], 1)
            self.assertEqual(summary["checksum_changes"], 0)
            self.assertEqual(summary["new_frame_yes_count"], 1)

            # Frame or elapsed regressions must be rejected as malformed without corrupting spans.
            write_metadata(root, ok_line(1, 0.75, "cccccccc", "yes", 10))
            tracker.poll()
            write_metadata(root, ok_line(3, 0.40, "dddddddd", "yes", 10))
            tracker.poll()
            summary = tracker.summary()
            self.assertEqual(summary["samples_observed"], 2)
            self.assertEqual(summary["last_frame"], 2)
            self.assertEqual(summary["malformed_reads"], 5)
            self.assertGreaterEqual(summary["elapsed_span_s"], 0.0)

    def test_probe_error_does_not_falsely_mark_process_exited(self):
        clock, read, sleep = fake_clock_pair()
        samples = iter([
            {
                "found": True,
                "exited": False,
                "state": "S",
                "cpu_percent": 2.0,
                "rss_kib": 4096,
            },
            {
                "found": False,
                "exited": False,
                "probe_error": True,
                "state": None,
                "cpu_percent": None,
                "rss_kib": None,
            },
        ])
        report = METRICS["run_sampler"](
            4242, None, 1.0, 0.5,
            monotonic=read,
            sleep_fn=sleep,
            process_sampler=lambda pid, timeout: next(samples),
            should_interrupt=lambda: False,
        )
        self.assertTrue(report["process_found"])
        self.assertFalse(report["process_exited"])
        self.assertFalse(report["exited_before_bound"])
        self.assertEqual(report["stop_reason"], "time_limit")
        self.assertEqual(report["probe_errors"], 1)
        self.assertEqual(report["sample_count"], 1)

        clock[0] = 0.0
        all_errors = METRICS["run_sampler"](
            4242, None, 0.5, 0.5,
            monotonic=read,
            sleep_fn=sleep,
            process_sampler=lambda pid, timeout: {
                "found": False,
                "exited": False,
                "probe_error": True,
                "state": None,
                "cpu_percent": None,
                "rss_kib": None,
            },
            should_interrupt=lambda: False,
        )
        self.assertFalse(all_errors["process_found"])
        self.assertFalse(all_errors["process_exited"])
        self.assertEqual(all_errors["stop_reason"], "probe_error")
        self.assertEqual(all_errors["probe_errors"], 1)

    def test_interrupted_sampler_sets_stop_reason(self):
        clock, read, sleep = fake_clock_pair()

        report = METRICS["run_sampler"](
            4242, None, 5.0, 0.5,
            monotonic=read,
            sleep_fn=sleep,
            process_sampler=lambda pid, timeout: {
                "found": True,
                "exited": False,
                "state": "S",
                "cpu_percent": 0.5,
                "rss_kib": 1024,
            },
            should_interrupt=lambda: clock[0] > 0.0,
        )
        self.assertEqual(report["stop_reason"], "interrupted")
        self.assertTrue(report["process_found"])
        self.assertFalse(report["process_exited"])
        self.assertEqual(report["sample_count"], 1)

    def test_measurement_semantics_and_no_fps_keys(self):
        clock, read, sleep = fake_clock_pair()
        report = METRICS["run_sampler"](
            4242, None, 0.2, 0.1,
            monotonic=read,
            sleep_fn=sleep,
            process_sampler=lambda pid, timeout: {
                "found": True,
                "exited": False,
                "state": "S",
                "cpu_percent": 1.0,
                "rss_kib": 1024,
            },
            should_interrupt=lambda: False,
        )
        semantics = report["measurement_semantics"]
        self.assertIs(semantics["capture_cadence_is_not_simulation_fps"], True)
        self.assertIs(semantics["simulation_speed_measured"], False)
        for note in ("capture_note", "memory_note", "cpu_note", "exit_note"):
            self.assertIsInstance(semantics[note], str)
            self.assertTrue(semantics[note])
        self.assertIn("250-10000 ms", semantics["capture_note"])
        self.assertIn("guest simulation tick rate", semantics["capture_note"])
        self.assertIn("physical footprint", semantics["memory_note"])
        self.assertIn("100% = one logical core", semantics["cpu_note"])
        self.assertIn("non-child", semantics["exit_note"])
        keys = set(all_keys(report))
        self.assertNotIn("fps", keys)
        self.assertNotIn("simulation_fps", keys)

    def test_path_sanitization_normal_and_missing_pid(self):
        process = spawn_sleeper(10)
        sentinel = "RESTREET_SENTINEL_7QZ9_"
        missing_process = dead_pid()
        with tempfile.TemporaryDirectory(prefix=sentinel) as raw:
            self.assertIn(sentinel, raw)
            write_metadata(raw, ok_line(0, 0.0, "abcd1234", "yes", 10))
            try:
                normal = run_cli([
                    "--pid", str(process.pid), "--frames", raw,
                    "--seconds", "0.3", "--interval", "0.05",
                ])
                missing = run_cli([
                    "--pid", str(missing_process),
                    "--frames", os.path.join(raw, "latest-frame.txt"),
                    "--seconds", "1.0", "--interval", "0.05",
                ])
            finally:
                stop_process(process)
        for result, expected_code in ((normal, 0), (missing, 1)):
            with self.subTest(returncode=expected_code):
                self.assertEqual(result.returncode, expected_code, result.stderr)
                json.loads(result.stdout)
                for forbidden in (sentinel, raw, "/Users/", "/tmp/", "/var/"):
                    self.assertNotIn(forbidden, result.stdout)


if __name__ == "__main__":
    unittest.main()
