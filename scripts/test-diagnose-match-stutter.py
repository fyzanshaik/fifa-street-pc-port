#!/usr/bin/env python3
"""Offline synthetic tests for diagnose-match-stutter.py and diagnose-match-sample.py.

No game launch, no real session data, no image or profile reads. Every fixture
is generated in a temporary directory and establishes parser/classifier
behavior only, never real gameplay performance or causation.
"""

from datetime import datetime, timezone
import importlib.util
import io
import json
import os
import contextlib
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import pitch as P  # noqa: E402


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STUTTER = load_module("diagnose_match_stutter", "diagnose-match-stutter.py")
SAMPLE = load_module("diagnose_match_sample", "diagnose-match-sample.py")

BASE_EPOCH = 1_800_000_000.0
MONO_BASE_NS = 500_000_000_000


def wall_iso(epoch_s):
    return datetime.fromtimestamp(epoch_s, timezone.utc).isoformat()


def wall_utc_second(epoch_s):
    return datetime.fromtimestamp(epoch_s, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def local_log_timestamp(epoch_s):
    dt = datetime.fromtimestamp(epoch_s)
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + "{:03d}".format(
        dt.microsecond // 1000)


def write_game_log(path, entries):
    lines = []
    for epoch_s, message in entries:
        lines.append("[{}] [info] [core] [t1] {}".format(
            local_log_timestamp(epoch_s), message))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def audio_row(elapsed_us, **overrides):
    row = {
        "type": "audio",
        "elapsed_us": elapsed_us,
        "id": 1,
        "stream_channels": 6,
        "device_channels": 6,
        "device_rate": 48000,
        "device_frames": 1024,
        "submitted": 0,
        "consumed": 0,
        "silence_blocks": 0,
        "muted_blocks": 0,
        "callbacks": 0,
        "requested_bytes": 0,
        "put_failures": 0,
        "zero_pcm_blocks": 0,
        "repeated_lag1": 0,
        "repeated_lag4": 0,
        "queue_depth": 0,
        "queue_max": 0,
        "silent_pcm_blocks": 0,
        "nonzero_repeated_lag1": 0,
        "nonzero_repeated_lag4": 0,
        "pcm_samples": 0,
        "pcm_nonfinite_samples": 0,
        "pcm_out_of_range_samples": 0,
        "pcm_peak_bits": 0,
        "submit_gap_max_us": 0,
        "callback_gap_max_us": 0,
        "callback_max_us": 0,
        "closed": False,
    }
    row.update(overrides)
    return row


def runtime_header():
    return {
        "type": "session",
        "version": 1,
        "steady_anchor_us": 1000000,
        "unix_anchor_us": int(BASE_EPOCH * 1_000_000),
        "audio_block_frames": 256,
        "audio_rate": 48000,
        "frame_trace_version": 1,
        "stage_detail_threshold_us": 1000,
    }


def write_jsonl_rows(path, rows, truncated_tail=None):
    text = "".join(json.dumps(row) + "\n" for row in rows)
    if truncated_tail is not None:
        text += truncated_tail
    path.write_text(text, encoding="utf-8")


def write_runtime(path, rows, truncated_tail=None):
    write_jsonl_rows(path, [runtime_header()] + list(rows),
                     truncated_tail=truncated_tail)


def stage_summary(stage, count, total_us, max_us=0, cpu_us=0):
    return {
        "type": "stage_summary",
        "elapsed_us": 1000000,
        "stage": stage,
        "count": count,
        "total_us": total_us,
        "max_us": max_us,
        "active": 0,
        "failures": 0,
        "dropped_events": 0,
        "cpu_us": cpu_us,
    }


def fence_event(start_us, duration_us, key2):
    return {
        "type": "stage_event",
        "stage": "fence_wait",
        "start_us": start_us,
        "end_us": start_us + duration_us,
        "duration_us": duration_us,
        "result": 0,
        "key1": 0,
        "key2": key2,
        "cpu_us": 0,
        "thread_id": 1,
    }


def present_point(elapsed_us, key1):
    return {
        "type": "frame_point",
        "point": "present_queued",
        "elapsed_us": elapsed_us,
        "key1": key1,
        "key2": 0,
        "value": 0,
        "result": 0,
        "thread_id": 1,
    }


def live_sample(epoch_s, mono_ns, cpu_pct, rss_kib, time_text,
                threads=None, thread_count=None, frame_meta=None):
    if threads is None:
        threads = []
    if thread_count is None:
        thread_count = max(1, len(threads))
    return {
        "wall_utc": wall_iso(epoch_s),
        "mono_ns": mono_ns,
        "proc": {
            "pid": 83102,
            "cpu_pct": cpu_pct,
            "rss_kib": rss_kib,
            "vsz_kib": 441635504,
            "state": "R",
            "time": time_text,
        },
        "thread_count": thread_count,
        "active_threads": threads,
        "frame_meta": frame_meta,
        "game_log_bytes": 123,
        "console_log_bytes": 45,
        "pitch_status": "ok",
        "pitch_latest_seq": 1,
        "pitch_new_count": 0,
        "pitch_rejected": 0,
        "pitch_last": None,
    }


def make_thread(i, cpu, ut, st, pri="31T", stat="R"):
    return {"i": i, "cpu": cpu, "stat": stat, "pri": pri, "st": st, "ut": ut}


def build_pitch_rows(seq_start, mono_start_ns, dt_ms_list, phase=12, paused=0,
                     tick_start=0, play_start=0, clock=0):
    rows = []
    seq = seq_start
    mono = mono_start_ns
    tick = tick_start
    play = play_start
    rows.append({
        "seq": seq, "mono_ns": mono, "tick": tick, "play_ticks": play,
        "phase": phase, "paused": paused, "clock": clock,
    })
    for dt_ms in dt_ms_list:
        mono += int(round(dt_ms * 1_000_000))
        seq += 1
        tick += 2
        play += 2
        rows.append({
            "seq": seq, "mono_ns": mono, "tick": tick, "play_ticks": play,
            "phase": phase, "paused": paused, "clock": clock,
        })
    return rows


def pitch_object(rows):
    return [{
        "seq": row["seq"], "mono_ns": row["mono_ns"], "tick": row["tick"],
        "half": row["play_ticks"], "phase": row["phase"],
        "paused": row["paused"], "clock": row["clock"],
    } for row in rows]


def pitch_list(rows):
    return [[
        row["seq"], row["mono_ns"], row["tick"], row["play_ticks"],
        row["phase"], row["paused"], row["clock"], 0.0, [0, 0],
    ] for row in rows]


class StutterAnalyzerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def runtime_fixture(self, rows, name="runtime.jsonl", truncated_tail=None):
        path = self.dir / name
        write_runtime(path, rows, truncated_tail=truncated_tail)
        return path

    def test_window_maxima_reset_while_run_maxima_persist(self):
        path = self.runtime_fixture([
            audio_row(1_000_000, submit_gap_max_us=68000),
            audio_row(2_000_000, submit_gap_max_us=68000, window_submit_gap_max_us=68000,
                      window_submit_gaps_gt_42ms=1, window_queue_min=0),
            audio_row(3_000_000, submit_gap_max_us=68000, window_submit_gap_max_us=5000,
                      window_submit_gaps_gt_42ms=0, window_queue_min=3),
        ])
        report = STUTTER.analyze(runtime_jsonl_path=path)
        windows = report["details"]["runtime_jsonl"]["audio"]["clients"][0]["windows"]
        self.assertNotIn("window_submit_gap_max_us", windows[0])
        self.assertEqual(windows[1]["window_submit_gaps_gt_42ms"], 1)
        self.assertEqual(windows[1]["window_queue_min"], 0)
        self.assertEqual(windows[2]["window_submit_gap_max_us"], 5000)
        self.assertEqual(windows[2]["submit_gap_max_ms"], 68)

    def test_only_game_log_marks_audio_and_cadence_unmeasured(self):
        game = self.dir / "game.log"
        write_game_log(game, [
            (BASE_EPOCH, "audio endpoint 'MacBook Air Speakers': 6 ch, 48000 Hz, format 0x8120; submitting 6 ch"),
            (BASE_EPOCH + 1.0, "Creating graphics pipeline state with VS 1111, PS 2222"),
            (BASE_EPOCH + 2.0, "Frame capture: enabled, writing to /Users/fixture/private/frames"),
        ])
        report = STUTTER.analyze(game_log_path=game)
        self.assertTrue(report["inputs_present"]["game_log"])
        self.assertFalse(report["inputs_present"]["runtime_jsonl"])
        self.assertFalse(report["inputs_present"]["pitch_jsonl"])
        self.assertEqual(report["axes"]["sdl_inserted_silence"]["status"], "unmeasured")
        self.assertEqual(report["axes"]["guest_audio_submission"]["status"], "unmeasured")
        self.assertEqual(report["axes"]["callback_and_scheduling"]["status"], "unmeasured")
        self.assertEqual(report["axes"]["fps_and_cadence"]["status"], "unmeasured")
        silence_summary = report["axes"]["sdl_inserted_silence"]["summary"]
        self.assertIsNone(silence_summary["silence_blocks"])
        self.assertIsNone(silence_summary["inserted_silence_fraction"])
        submission_summary = report["axes"]["guest_audio_submission"]["summary"]
        self.assertIsNone(submission_summary["windows_with_submitted_blocks_per_s_lt_175"])
        self.assertIsNone(submission_summary["submit_gap_max_ms"])
        cadence = report["axes"]["fps_and_cadence"]["summary"]
        self.assertIsNone(cadence["host_presentation"]["host_presents_per_s"])
        self.assertIsNone(cadence["guest_simulation"]["pub_rate_per_s"])
        self.assertTrue(any("unmeasured" in finding.lower()
                            for finding in report["axes"]["sdl_inserted_silence"]["findings"]))
        self.assertTrue(any("unmeasured" in finding.lower()
                            for finding in report["axes"]["fps_and_cadence"]["findings"]))

    def test_sdl_inserted_silence_detected_vs_clean_backend(self):
        dirty = self.runtime_fixture([
            audio_row(0),
            audio_row(1_000_000, submitted=180, consumed=170,
                      silence_blocks=10, callbacks=180),
        ], name="runtime-dirty.jsonl")
        report = STUTTER.analyze(runtime_jsonl_path=dirty)
        axis = report["axes"]["sdl_inserted_silence"]
        self.assertEqual(axis["status"], "measured")
        self.assertEqual(axis["summary"]["silence_blocks"], 10)
        self.assertEqual(axis["summary"]["windows_with_silence_blocks_gt_0"], 1)
        self.assertAlmostEqual(axis["summary"]["inserted_silence_fraction"],
                               10.0 / 180.0, places=4)
        findings = " ".join(axis["findings"])
        self.assertIn("SDL inserted silence detected", findings)
        windows = report["details"]["runtime_jsonl"]["audio"]["clients"][0]["windows"]
        self.assertEqual(windows[1]["silence_blocks"], 10)
        self.assertAlmostEqual(windows[1]["inserted_silence_fraction"],
                               10.0 / 180.0, places=4)

        clean = self.runtime_fixture([
            audio_row(0),
            audio_row(1_000_000, submitted=187, consumed=187,
                      silence_blocks=0, silent_pcm_blocks=0, callbacks=187),
        ], name="runtime-clean.jsonl")
        clean_report = STUTTER.analyze(runtime_jsonl_path=clean)
        clean_axis = clean_report["axes"]["sdl_inserted_silence"]
        self.assertEqual(clean_axis["status"], "measured")
        self.assertEqual(clean_axis["summary"]["silence_blocks"], 0)
        clean_findings = " ".join(clean_axis["findings"]).lower()
        self.assertIn("audible quality", clean_findings)
        self.assertIn("not proven", clean_findings)
        self.assertNotIn("detected", clean_findings)

    def test_guest_audio_submission_starvation_signals(self):
        runtime = self.runtime_fixture([
            audio_row(0),
            audio_row(
                1_000_000,
                submitted=100, consumed=100, silence_blocks=0,
                silent_pcm_blocks=2, nonzero_repeated_lag1=5,
                nonzero_repeated_lag4=0, pcm_samples=1000,
                pcm_nonfinite_samples=3, pcm_out_of_range_samples=1,
                submit_gap_max_us=50000, callback_gap_max_us=10000,
                callback_max_us=500, callbacks=100),
        ])
        report = STUTTER.analyze(runtime_jsonl_path=runtime)
        axis = report["axes"]["guest_audio_submission"]
        self.assertEqual(axis["status"], "measured")
        summary = axis["summary"]
        self.assertEqual(summary["windows_with_submitted_blocks_per_s_lt_175"], 1)
        self.assertEqual(summary["min_submitted_blocks_per_s"], 100.0)
        self.assertEqual(summary["submit_gap_max_ms"], 50.0)
        self.assertGreater(summary["submit_gap_max_ms"], 42.67)
        self.assertEqual(summary["nonzero_repeated_lag1"], 5)
        self.assertEqual(summary["pcm_nonfinite_samples"], 3)
        self.assertEqual(summary["pcm_out_of_range_samples"], 1)
        findings = " ".join(axis["findings"])
        self.assertIn("starvation", findings.lower())
        self.assertIn("42.67", findings)
        self.assertIn("nonzero_repeated_lag1=5", findings)
        self.assertIn("pcm_nonfinite_samples=3", findings)
        windows = report["details"]["runtime_jsonl"]["audio"]["clients"][0]["windows"]
        self.assertEqual(windows[1]["submitted_blocks_per_s"], 100.0)
        self.assertEqual(windows[1]["consumed_blocks_per_s"], 100.0)
        limits = " ".join(report["limits"])
        self.assertIn("run-wide latched maxima", limits)

    def test_callback_scheduling_live_drop_and_catch_up_signals(self):
        runtime = self.runtime_fixture([
            audio_row(0),
            audio_row(
                1_000_000, submitted=187, consumed=187, callbacks=187,
                callback_gap_max_us=60000, callback_max_us=5000),
        ])
        live_path = self.dir / "live-samples.jsonl"
        smooth_threads = [
            make_thread(1, 96.0, "0:10.00", "0:01.00"),
            make_thread(2, 94.0, "0:08.00", "0:01.00"),
            make_thread(3, 5.0, "0:00.00", "0:00.10"),
        ]
        after_smooth_threads = [
            make_thread(1, 96.0, "0:10.95", "0:01.00"),
            make_thread(2, 94.0, "0:08.93", "0:01.00"),
            make_thread(3, 5.0, "0:00.00", "0:00.20"),
        ]
        drop_threads = [
            make_thread(1, 67.0, "0:11.60", "0:01.00", pri="22T"),
            make_thread(2, 65.0, "0:09.58", "0:01.00"),
            make_thread(3, 5.0, "0:00.05", "0:00.30"),
        ]
        samples = [
            live_sample(BASE_EPOCH + 0, MONO_BASE_NS, 340.0, 700 * 1024,
                        "0:05.00", smooth_threads, thread_count=4),
            live_sample(BASE_EPOCH + 1, MONO_BASE_NS + 1_000_000_000, 343.0,
                        700 * 1024, "0:06.00", after_smooth_threads,
                        thread_count=4),
            live_sample(BASE_EPOCH + 2, MONO_BASE_NS + 2_000_000_000, 297.0,
                        (700 - 47) * 1024, "0:07.00", drop_threads,
                        thread_count=4),
        ]
        write_jsonl_rows(live_path, samples)

        # Pitch rows inside the live drop second [M0+1s, M0+2s].
        pattern = [33.0, 33.0, 60.0, 15.0, 33.0, 33.0, 33.0,
                   33.0, 33.0, 33.0, 33.0, 33.0, 33.0, 33.0]
        pitch_rows = build_pitch_rows(
            1, MONO_BASE_NS + 1_100_000_000, pattern)
        pitch_path = self.dir / "pitch.jsonl"
        write_jsonl_rows(pitch_path, pitch_object(pitch_rows))

        report = STUTTER.analyze(
            runtime_jsonl_path=runtime, live_samples_path=live_path,
            pitch_jsonl_paths=[pitch_path])
        axis = report["axes"]["callback_and_scheduling"]
        self.assertEqual(axis["status"], "measured")
        summary = axis["summary"]
        self.assertEqual(summary["callback_gap_max_ms"], 60.0)
        self.assertEqual(summary["callback_max_ms"], 5.0)
        self.assertGreaterEqual(summary["simultaneous_cpu_drop_seconds"], 1)
        self.assertGreaterEqual(summary["priority_decay_observations"], 1)
        self.assertEqual(summary["abrupt_rss_drops"], 1)
        self.assertEqual(summary["pitch_catch_up_bursts"], 1)
        self.assertGreaterEqual(summary["pitch_hitches_in_drop_seconds"], 1)

        live_details = report["details"]["live_samples"]
        self.assertEqual(live_details["abrupt_rss_drops"]["count"], 1)
        self.assertAlmostEqual(
            live_details["abrupt_rss_drops"]["events"][0]["delta_rss_mib"],
            -47.0, places=1)
        self.assertGreaterEqual(live_details["priority_decay"]["observations"], 1)
        self.assertGreaterEqual(
            live_details["thread_cpu_drops"]["cpu_drop_seconds"], 1)
        event = live_details["thread_cpu_drops"]["events"][0]
        self.assertEqual(len(event["threads"]), 2)
        self.assertTrue(any("both_below_80" in reason
                            for reason in event["reasons"]) or
                        any("both_drop" in reason for reason in event["reasons"]))
        pitch_details = report["details"]["pitch"]
        active = pitch_details["active_gameplay"]
        self.assertEqual(active["catch_up"]["hitch_count_gt_50ms"], 1)
        self.assertEqual(
            active["catch_up"]["followed_within_8_intervals_by_lt_22ms"], 1)
        self.assertTrue(active["stalls_gt_50ms"][0]["catch_up_within_8"])
        correlation = live_details["pitch_correlation"]
        self.assertTrue(correlation["available"])
        self.assertGreaterEqual(correlation["inside_cpu_drop_seconds"], 1)
        self.assertGreaterEqual(correlation["inside_rss_drop_seconds"], 1)
        self.assertGreaterEqual(correlation["inside_either_drop_second"], 1)
        findings = " ".join(axis["findings"])
        self.assertIn("Simultaneous multi-thread CPU drop seconds", findings)
        self.assertIn("Abrupt RSS drop", findings)
        self.assertIn("Mach priority decay", findings)
        self.assertIn("catch-up signature", findings)
        self.assertIn("run-wide latched maxima", findings)

    def test_gpu_stall_separation_pipeline_fence_and_capture_phase(self):
        live_path = self.dir / "live.jsonl"
        frame_meta = (
            "frame=0 elapsed=1.000s timestamp={} interval_ms=500 "
            "result=ok width=1280 height=720 stride=5120 data_bytes=3686400 "
            "nonblack=921600/921600 max_channel=255 checksum=abcdef "
            "new_frame=yes file=latest.ppm").format(
                wall_utc_second(BASE_EPOCH + 1.0))
        write_jsonl_rows(live_path, [
            live_sample(BASE_EPOCH + 1.0, MONO_BASE_NS + 1_000_000_000,
                        120.0, 500 * 1024, "0:10.00",
                        [make_thread(1, 96.0, "0:10.00", "0:01.00")],
                        thread_count=2, frame_meta=frame_meta),
        ])

        game = self.dir / "game.log"
        entries = [
            (BASE_EPOCH + 0.0, "Frame capture: enabled, writing to /Users/fixture/private/frames"),
            (BASE_EPOCH + 1.0, "Creating graphics pipeline state with VS 1, PS 2"),
            (BASE_EPOCH + 2.0, "Creating graphics pipeline state with VS 3, PS 4"),
            (BASE_EPOCH + 35.0, "Creating graphics pipeline state with VS 5, PS 6"),
            (BASE_EPOCH + 65.0, "Creating graphics pipeline state with VS 7, PS 8"),
            (BASE_EPOCH + 70.0, "audio endpoint 'MacBook Air Speakers': 6 ch, 48000 Hz, format 0x8120; submitting 6 ch"),
            (BASE_EPOCH + 71.0, "Frame capture: latest frame 1 (1280x720) after 0.50s"),
        ]
        write_game_log(game, entries)

        # Active phase=12 gameplay from t=20s to ~t=22s relative to BASE_EPOCH.
        pitch_rows = build_pitch_rows(
            1, MONO_BASE_NS + 20_000_000_000, [33.333] * 60)
        pitch_path = self.dir / "pitch.jsonl"
        write_jsonl_rows(pitch_path, pitch_object(pitch_rows))

        runtime = self.runtime_fixture([
            stage_summary("fence_wait", 100, 10_000_000, max_us=2_000_000),
            stage_summary("register_wait", 50, 2_000_000, max_us=100_000),
            stage_summary("queue_acquire", 80, 500_000, max_us=10_000),
            stage_summary("graphics_pipeline", 4, 100_000, max_us=50_000),
            stage_summary("host_present", 200, 50_000, max_us=5_000),
            fence_event(2_000_000, 3_200_000, 1),
            fence_event(6_000_000, 2_000_000, 1),
            fence_event(9_000_000, 100_000, 0),
        ])

        report = STUTTER.analyze(
            game_log_path=game, runtime_jsonl_path=runtime,
            pitch_jsonl_paths=[pitch_path], live_samples_path=live_path)
        axis = report["axes"]["gpu_stalls"]
        self.assertEqual(axis["status"], "measured")
        summary = axis["summary"]
        self.assertEqual(summary["pipeline_total"], 4)
        self.assertEqual(summary["pipeline_after_30s"], 2)
        self.assertEqual(summary["pipeline_after_60s"], 1)
        self.assertEqual(summary["pipeline_pre_match"], 2)
        self.assertEqual(summary["pipeline_during_active_gameplay_phase12"], 0)
        self.assertTrue(summary["pipeline_alignment_valid"])
        self.assertEqual(summary["fence_wait_dominant_reason"], "Resolve")
        self.assertAlmostEqual(summary["fence_wait_dominant_share"],
                               5_200_000 / 5_300_000, places=3)
        self.assertEqual(summary["queue_acquire_total_ms"], 500.0)
        self.assertEqual(summary["register_wait_total_ms"], 2000.0)
        self.assertEqual(summary["graphics_pipeline_stage_count"], 4)
        self.assertTrue(summary["capture_phase_bins_valid"])

        pipeline = report["details"]["game_log"]["pipeline_creation"]
        self.assertEqual(pipeline["total"], 4)
        self.assertEqual(pipeline["after_30s"], 2)
        self.assertEqual(pipeline["after_60s"], 1)
        self.assertEqual(pipeline["bursts_30s"], [
            {"start_s": 0, "end_s": 30, "count": 2},
            {"start_s": 30, "end_s": 60, "count": 1},
            {"start_s": 60, "end_s": 90, "count": 1},
        ])
        self.assertTrue(pipeline["alignment_valid"])
        self.assertEqual(pipeline["during_active_gameplay_phase12"], 0)
        self.assertEqual(pipeline["pre_match"], 2)

        runtime_details = report["details"]["runtime_jsonl"]
        reasons = runtime_details["stage_events"]["fence_wait_reasons"]
        self.assertEqual(reasons[0]["reason"], "Resolve")
        self.assertEqual(reasons[0]["count"], 2)
        self.assertEqual(reasons[0]["total_ms"], 5200.0)
        self.assertEqual(reasons[1]["reason"], "Other")
        self.assertEqual(runtime_details["stage_summary"]["fence_wait"]["count"], 100)
        self.assertEqual(runtime_details["stage_summary"]["queue_acquire"]["total_ms"], 500.0)

        pitch_details = report["details"]["pitch"]
        alignment = pitch_details["capture_phase_alignment"]
        self.assertTrue(alignment["valid"])
        self.assertEqual(alignment["anchor_source"], "game_log_frame_capture_enabled")
        self.assertEqual(alignment["interval_ms"], 500)
        self.assertEqual(alignment["active_intervals_binned"], 60)
        bins = pitch_details["capture_phase_bins"]
        self.assertEqual(len(bins), 10)
        self.assertEqual(sum(item["count"] for item in bins), 60)
        self.assertTrue(all(item["count"] > 0 for item in bins))
        self.assertEqual(bins[0]["start_ms"], 0.0)
        self.assertEqual(bins[-1]["end_ms"], 500.0)
        findings = " ".join(axis["findings"])
        self.assertIn("pre-match vs 0 during active phase=12", findings)
        self.assertIn("dominant reason Resolve", findings)
        self.assertIn("500 ms capture-cycle phase binning valid", findings)
        self.assertIn("Queue acquire stage", findings)

    def test_sim_rate_swap_host_repeated_and_capture_cadence_separated(self):
        # phase=10 paused=1 then phase=12 paused=0 must remain separate.
        pre_rows = build_pitch_rows(
            1, MONO_BASE_NS, [100.0] * 10, phase=10, paused=1)
        active_rows = build_pitch_rows(
            len(pre_rows) + 1, MONO_BASE_NS + 2_000_000_000,
            [33.333] * 30, phase=12, paused=0)
        # Keep sequence numbering contiguous across state transition.
        for index, row in enumerate(active_rows):
            row["seq"] = len(pre_rows) + 1 + index
        pitch_path = self.dir / "pitch.jsonl"
        write_jsonl_rows(pitch_path, pitch_object(pre_rows + active_rows))

        game = self.dir / "game.log"
        write_game_log(game, [
            (BASE_EPOCH + 0.0, "VulkanFrameCadence: seconds=30.000 presents=600 repeated=100 skipped=0 new_frame_ms median=50.000 p95=80.000 max=120.000"),
            (BASE_EPOCH + 30.0, "VulkanFrameCadence: seconds=30.000 presents=600 repeated=100 skipped=0 new_frame_ms median=50.000 p95=80.000 max=120.000"),
        ])
        guest = self.dir / "guest-perf.csv"
        guest.write_text(
            "frame_time_us,fps\n20000,1\n22000,1\n0,1\n18000,1\n25000,1\n",
            encoding="utf-8")
        runtime = self.runtime_fixture([
            present_point(1_000_000, 1),
            present_point(2_000_000, 1),
            present_point(3_000_000, 2),
            present_point(4_000_000, 2),
            {"type": "frame_summary", "elapsed_us": 5_000_000,
             "dropped_points": 3},
        ])
        live_path = self.dir / "live-samples.jsonl"
        meta1 = (
            "frame=1 elapsed=1.000s timestamp={} interval_ms=500 "
            "result=ok width=1280 height=720 stride=5120 data_bytes=3686400 "
            "nonblack=921600/921600 max_channel=255 checksum=aa "
            "new_frame=yes file=latest.ppm").format(
                wall_utc_second(BASE_EPOCH + 1.0))
        meta2 = (
            "frame=2 elapsed=1.500s timestamp={} interval_ms=500 "
            "result=ok width=1280 height=720 stride=5120 data_bytes=3686400 "
            "nonblack=921600/921600 max_channel=255 checksum=bb "
            "new_frame=yes file=latest.ppm").format(
                wall_utc_second(BASE_EPOCH + 1.5))
        write_jsonl_rows(live_path, [
            live_sample(BASE_EPOCH + 1.0, MONO_BASE_NS + 1_000_000_000,
                        100.0, 500 * 1024, "0:10.00",
                        [make_thread(1, 50.0, "0:10.00", "0:01.00")],
                        thread_count=2, frame_meta=meta1),
            live_sample(BASE_EPOCH + 2.0, MONO_BASE_NS + 2_000_000_000,
                        100.0, 500 * 1024, "0:11.00",
                        [make_thread(1, 50.0, "0:11.00", "0:01.00")],
                        thread_count=2, frame_meta=meta2),
        ])

        report = STUTTER.analyze(
            game_log_path=game, runtime_jsonl_path=runtime,
            guest_perf_csv_path=guest, pitch_jsonl_paths=[pitch_path],
            live_samples_path=live_path)
        axis = report["axes"]["fps_and_cadence"]
        self.assertEqual(axis["status"], "measured")
        summary = axis["summary"]
        sim = summary["guest_simulation"]
        self.assertTrue(sim["measured"])
        self.assertEqual(sim["interval_count"], 30)
        self.assertAlmostEqual(sim["pub_rate_per_s"], 30.0, delta=0.5)
        self.assertAlmostEqual(sim["tick_rate_per_s"], 60.0, delta=1.0)
        self.assertAlmostEqual(sim["play_tick_rate_per_s"], 60.0, delta=1.0)
        self.assertAlmostEqual(sim["dt_ms"]["p50"], 33.333, places=2)

        states = summary["phase_states"]
        active_state = [state for state in states
                        if state["phase"] == 12 and state["paused"] == 0][0]
        pre_state = [state for state in states
                     if state["phase"] == 10 and state["paused"] == 1][0]
        self.assertEqual(active_state["count"], 30)
        self.assertEqual(pre_state["count"], 10)
        self.assertAlmostEqual(pre_state["dt_ms"]["p50"], 100.0, places=3)
        self.assertAlmostEqual(active_state["dt_ms"]["max"], 33.333, places=2)

        host = summary["host_presentation"]
        self.assertTrue(host["measured"])
        self.assertEqual(host["window_count"], 2)
        self.assertAlmostEqual(host["host_presents_per_s"], 20.0, places=2)
        self.assertAlmostEqual(host["observed_new_outputs_per_s"], 16.667, places=2)
        self.assertEqual(host["total_repeated"], 200)

        swap = summary["guest_swap"]
        self.assertTrue(swap["measured"])
        self.assertEqual(swap["row_count"], 4)
        self.assertEqual(swap["frame_time_ms"]["median"], 21.0)
        self.assertEqual(swap["frame_time_ms"]["p95"], 22.0)
        self.assertEqual(swap["frame_time_ms"]["max"], 25.0)

        repeated = summary["repeated_presents"]
        self.assertTrue(repeated["measured"])
        self.assertEqual(repeated["present_queued_total"], 4)
        self.assertEqual(repeated["repeated_presents"], 2)
        self.assertEqual(repeated["unique_present_keys"], 2)
        self.assertEqual(repeated["dropped_points"], 3)

        capture = summary["capture_cadence"]
        self.assertTrue(capture["measured"])
        self.assertTrue(capture["not_fps"])
        self.assertEqual(capture["interval_ms"], 500)
        self.assertEqual(capture["unique_frames"], 2)
        self.assertEqual(capture["frame_index_span"], 1)
        self.assertAlmostEqual(capture["observed_capture_rate_per_s"], 2.0)
        self.assertNotAlmostEqual(capture["observed_capture_rate_per_s"],
                                  host["observed_new_outputs_per_s"])

        # Sub-sampled 1 Hz polling of a 2 Hz capture stream must still report
        # ~2.0 frames/s from frame index span rather than the 1 Hz poll rate.
        sub_live = self.dir / "subsampled-live.jsonl"
        sub_rows = []
        for step in range(3):
            meta = (
                "frame={} elapsed={:.3f}s timestamp={} interval_ms=500 "
                "result=ok width=1280 height=720 stride=5120 data_bytes=3686400 "
                "nonblack=921600/921600 max_channel=255 checksum=aa{} "
                "new_frame=yes file=latest.ppm").format(
                    10 + step * 2, 10.0 + step * 1.0,
                    wall_utc_second(BASE_EPOCH + 10.0 + step), step)
            sub_rows.append(live_sample(
                BASE_EPOCH + 10.0 + step,
                MONO_BASE_NS + int((10 + step) * 1_000_000_000),
                100.0, 500 * 1024, "0:{:02d}.00".format(10 + step),
                [make_thread(1, 50.0, "0:{:02d}.00".format(10 + step), "0:01.00")],
                thread_count=2, frame_meta=meta))
        write_jsonl_rows(sub_live, sub_rows)
        sub_report = STUTTER.analyze(live_samples_path=sub_live)
        sub_cap = sub_report["axes"]["fps_and_cadence"]["summary"]["capture_cadence"]
        self.assertEqual(sub_cap["frame_index_span"], 4)
        self.assertAlmostEqual(sub_cap["observed_capture_rate_per_s"], 2.0, places=3)
        findings = " ".join(axis["findings"])
        self.assertIn("phase=12, paused=0", findings)
        self.assertIn("phase=10,paused=1", findings)
        self.assertIn("not_fps=true", findings)
        self.assertIn("not display FPS", findings)

        # Capture-pause split stays separate from capture-active gameplay.
        paused_report = STUTTER.analyze(
            game_log_path=game, runtime_jsonl_path=runtime,
            guest_perf_csv_path=guest, pitch_jsonl_paths=[pitch_path],
            live_samples_path=live_path, capture_pause_seq=(12, 22))
        capture_pause = paused_report["details"]["pitch"]["capture_pause"]
        self.assertIsNotNone(capture_pause)
        self.assertEqual(capture_pause["capture_paused"]["count"], 10)
        self.assertEqual(capture_pause["capture_active"]["count"], 20)
        self.assertEqual(
            capture_pause["capture_paused"]["count"]
            + capture_pause["capture_active"]["count"], 30)

    def test_pitch_sequence_gaps_list_object_merge_and_truncated_tail(self):
        base = 1_000_000_000
        rows_a = [
            [1, base, 0, 0, 12, 0, 0, 0.0, [0, 0]],
            [2, base + 33_000_000, 2, 2, 12, 0, 0, 0.0, [0, 0]],
            [3, base + 66_000_000, 4, 4, 12, 0, 0, 0.0, [0, 0]],
            [10, base + 5_066_000_000, 6, 6, 12, 0, 0, 0.0, [0, 0]],
            [11, base + 5_099_000_000, 8, 8, 12, 0, 0, 0.0, [0, 0]],
        ]
        file_a = self.dir / "pitch-a.jsonl"
        write_jsonl_rows(file_a, rows_a)
        file_b = self.dir / "pitch-b.jsonl"
        rows_b = [
            {"seq": 11, "mono_ns": base + 5_099_000_000, "tick": 8,
             "half": 8, "phase": 12, "paused": 0, "clock": 0},
            {"seq": 12, "mono_ns": base + 5_132_000_000, "tick": 10,
             "half": 10, "phase": 12, "paused": 0, "clock": 0},
        ]
        write_jsonl_rows(file_b, rows_b,
                         truncated_tail='{"seq": 13, "mono_ns":')
        report = STUTTER.analyze(pitch_jsonl_paths=[file_a, file_b])
        pitch = report["details"]["pitch"]
        self.assertEqual(pitch["rows"], 6)
        self.assertEqual(pitch["unique_seq"], 6)
        self.assertEqual(pitch["duplicate_seq_count"], 1)
        self.assertEqual(pitch["truncated_final_records"], 1)
        self.assertEqual(pitch["sequence_gaps"]["count"], 1)
        self.assertEqual(pitch["sequence_gaps"]["missing_sequences"], 6)
        active = pitch["active_gameplay"]
        self.assertEqual(active["count"], 4)
        self.assertAlmostEqual(active["dt_ms"]["max"], 33.0, places=3)
        self.assertEqual(active["hitch_counts"]["gt_500ms"], 0)
        self.assertEqual(pitch["active_gameplay"]["stalls_gt_50ms"], [])

    def test_runtime_truncated_final_record_is_tolerated(self):
        runtime = self.runtime_fixture([
            audio_row(0),
            audio_row(1_000_000, submitted=187, consumed=187),
        ], truncated_tail='{"type":"audio","id":1')
        report = STUTTER.analyze(runtime_jsonl_path=runtime)
        runtime_details = report["details"]["runtime_jsonl"]
        self.assertTrue(runtime_details["truncated_final_record"])
        self.assertEqual(len(runtime_details["audio"]["clients"]), 1)
        self.assertEqual(
            runtime_details["audio"]["clients"][0]["cumulative"]["submitted"], 187)

    def test_path_redaction_keep_paths_and_cal_confound_detection(self):
        game = self.dir / "game.log"
        write_game_log(game, [
            (BASE_EPOCH, "audio endpoint 'MacBook Air Speakers': 6 ch, 48000 Hz, format 0x8120; submitting 6 ch"),
            (BASE_EPOCH + 1.0, "Frame capture: enabled, writing to /Users/fixture/private/frames"),
        ])
        console = self.dir / "console.log"
        console.write_text(
            "[mvk-info] Created 3 swapchain images with size (1280, 720)\n"
            "[mvk-warn] example warning\n"
            "[mvk-error] example error\n"
            "CAL8: one\nCAL24: two\nCAL2: three\nCAL46: four\nCALU: five\n",
            encoding="utf-8")
        report = STUTTER.analyze(session_dir=self.dir)
        serialized = json.dumps(report)
        self.assertNotIn("/Users/", serialized)
        self.assertNotIn(str(self.dir), serialized)
        self.assertEqual(report["details"]["game_log"]["source"], "game.log")
        self.assertEqual(report["details"]["console_log"]["source"], "console.log")
        console_details = report["details"]["console_log"]
        self.assertEqual(console_details["swapchain_lines"], 1)
        self.assertEqual(console_details["swapchain_sizes"], ["1280x720"])
        self.assertEqual(console_details["mvk_warn_count"], 1)
        self.assertEqual(console_details["mvk_error_count"], 1)
        self.assertEqual(console_details["cal_debug_count"], 5)
        self.assertEqual(console_details["cal_debug_tokens"], {
            "CAL2": 1, "CAL24": 1, "CAL46": 1, "CAL8": 1, "CALU": 1})
        self.assertTrue(any("CAL" in item for item in report["confounds"]))

        kept = STUTTER.analyze(session_dir=self.dir, keep_paths=True)
        self.assertEqual(kept["details"]["game_log"]["source"], str(game))
        self.assertEqual(kept["details"]["console_log"]["source"], str(console))

    def test_vulkan_resolve_wait_parsing_aggregation_sorting_and_absent(self):
        game = self.dir / "game-resolve.log"
        entries = [
            (BASE_EPOCH + 0.0,
             "Vulkan resolve wait: key=81AB456000100000 calls=4 wait=12.50ms"),
            (BASE_EPOCH + 1.0,
             "Vulkan resolve wait: key=81ab456000100000 calls=2 wait=7.25ms"),
            (BASE_EPOCH + 2.0,
             "Vulkan resolve wait: key=0040000000040000 calls=10 wait=30.00ms"),
            (BASE_EPOCH + 3.0,
             "Vulkan resolve wait: key=0040000000040000 calls=1 wait=5.00ms"),
        ]
        for index in range(18):
            address = 0x10000000 + index
            key = "{:016X}".format((address << 32) | 0x1000)
            entries.append((
                BASE_EPOCH + 4.0 + index,
                "Vulkan resolve wait: key={} calls=1 wait=0.10ms".format(key)))
        write_game_log(game, entries)

        report = STUTTER.analyze(game_log_path=game)
        resolve = report["details"]["game_log"]["resolve_waits"]
        self.assertTrue(resolve["present"])
        self.assertEqual(resolve["total_reports"], 22)
        self.assertEqual(resolve["total_calls"], 35)
        self.assertAlmostEqual(resolve["total_wait_ms"], 56.55, places=3)
        self.assertEqual(len(resolve["top_keys"]), 16)
        top_b = resolve["top_keys"][0]
        self.assertEqual(top_b["key"], "0040000000040000")
        self.assertEqual(top_b["address"], "0x00400000")
        self.assertEqual(top_b["length"], 0x00040000)
        self.assertEqual(top_b["length_mib"], 0.25)
        self.assertEqual(top_b["reports"], 2)
        self.assertEqual(top_b["calls"], 11)
        self.assertEqual(top_b["total_wait_ms"], 35.0)
        self.assertEqual(top_b["mean_wait_ms"], round(35.0 / 11, 3))
        self.assertEqual(top_b["max_report_wait_ms"], 30.0)
        top_a = resolve["top_keys"][1]
        self.assertEqual(top_a["key"], "81AB456000100000")
        self.assertEqual(top_a["address"], "0x81AB4560")
        self.assertEqual(top_a["length"], 0x00100000)
        self.assertEqual(top_a["length_mib"], 1.0)
        self.assertEqual(top_a["reports"], 2)
        self.assertEqual(top_a["calls"], 6)
        self.assertEqual(top_a["total_wait_ms"], 19.75)
        self.assertEqual(top_a["mean_wait_ms"], round(19.75 / 6, 3))
        self.assertEqual(top_a["max_report_wait_ms"], 12.5)
        totals = [item["total_wait_ms"] for item in resolve["top_keys"]]
        self.assertEqual(totals, sorted(totals, reverse=True))
        gpu_summary = report["axes"]["gpu_stalls"]["summary"]
        self.assertEqual(gpu_summary["resolve_waits"], resolve)

        old_game = self.dir / "game-old.log"
        write_game_log(old_game, [
            (BASE_EPOCH + 0.0,
             "audio endpoint 'MacBook Air Speakers': 6 ch, 48000 Hz, format 0x8120; submitting 6 ch"),
        ])
        old_report = STUTTER.analyze(game_log_path=old_game)
        old_resolve = old_report["details"]["game_log"]["resolve_waits"]
        self.assertFalse(old_resolve["present"])
        self.assertEqual(old_resolve["total_reports"], 0)
        self.assertEqual(old_resolve["total_calls"], 0)
        self.assertEqual(old_resolve["total_wait_ms"], 0)
        self.assertEqual(old_resolve["top_keys"], [])
        self.assertEqual(
            old_report["axes"]["gpu_stalls"]["summary"]["resolve_waits"],
            old_resolve)

    def test_host_health_summary_transitions_vm_deltas_partial_and_absent(self):
        live_path = self.dir / "live-health.jsonl"
        health_rows = [
            {
                "thermal_state": "nominal",
                "low_power_mode": False,
                "page_size_bytes": 16384,
                "compressions": 100,
                "decompressions": 10,
                "swapins": 0,
                "swapouts": 0,
                "pageouts": 5,
            },
            {
                "thermal_state": "nominal",
                "low_power_mode": False,
                "page_size_bytes": 16384,
                "compressions": 150,
                "decompressions": 12,
                "swapins": 1,
                "swapouts": 0,
                "pageouts": 7,
            },
            {
                "thermal_state": "fair",
                "low_power_mode": False,
                "page_size_bytes": 16384,
                "compressions": 160,
                "decompressions": 15,
                "swapins": 1,
                "swapouts": 0,
                "pageouts": 7,
            },
            {
                "thermal_state": "serious",
                "low_power_mode": True,
                "page_size_bytes": 16384,
                "compressions": 400,
                "decompressions": 18,
                "swapins": 2,
                "swapouts": 3,
                "pageouts": 8,
            },
            {
                "thermal_state": "nominal",
                "low_power_mode": False,
                "page_size_bytes": 16384,
                "compressions": 410,
                "decompressions": 20,
                "swapins": 2,
                "swapouts": 3,
                "pageouts": 9,
            },
        ]
        mono_offsets_s = [0, 1, 2, 6, 7]
        samples = []
        for index, offset_s in enumerate(mono_offsets_s):
            sample = live_sample(
                BASE_EPOCH + offset_s,
                MONO_BASE_NS + offset_s * 1_000_000_000,
                100.0, 500 * 1024, "0:{:02d}.00".format(offset_s))
            sample["host_health"] = health_rows[index]
            samples.append(sample)
        write_jsonl_rows(live_path, samples)

        report = STUTTER.analyze(live_samples_path=live_path)
        health = report["details"]["live_samples"]["host_health"]
        self.assertTrue(health["present"])
        self.assertEqual(health["sample_count"], 5)
        self.assertEqual(health["thermal_counts"],
                         {"fair": 1, "nominal": 3, "serious": 1})
        self.assertEqual(health["thermal_transitions"], [
            {"mono_ns": MONO_BASE_NS + 2_000_000_000, "elapsed_s": 2.0,
             "from": "nominal", "to": "fair"},
            {"mono_ns": MONO_BASE_NS + 6_000_000_000, "elapsed_s": 6.0,
             "from": "fair", "to": "serious"},
            {"mono_ns": MONO_BASE_NS + 7_000_000_000, "elapsed_s": 7.0,
             "from": "serious", "to": "nominal"},
        ])
        self.assertEqual(health["low_power_mode_seen"], [False, True])
        self.assertEqual(health["vm_deltas"]["compressions"], {
            "total_delta": 310,
            "non_monotonic": False,
            "max_interval_delta": 240,
            "max_interval_elapsed_s": 6.0,
            "max_interval_dt_s": 4.0,
        })
        self.assertEqual(health["vm_deltas"]["decompressions"], {
            "total_delta": 10,
            "non_monotonic": False,
            "max_interval_delta": 3,
            "max_interval_elapsed_s": 2.0,
            "max_interval_dt_s": 1.0,
        })
        self.assertEqual(health["vm_deltas"]["swapins"], {
            "total_delta": 2,
            "non_monotonic": False,
            "max_interval_delta": 1,
            "max_interval_elapsed_s": 1.0,
            "max_interval_dt_s": 1.0,
        })
        self.assertEqual(health["vm_deltas"]["swapouts"], {
            "total_delta": 3,
            "non_monotonic": False,
            "max_interval_delta": 3,
            "max_interval_elapsed_s": 6.0,
            "max_interval_dt_s": 4.0,
        })
        self.assertEqual(health["vm_deltas"]["pageouts"], {
            "total_delta": 4,
            "non_monotonic": False,
            "max_interval_delta": 2,
            "max_interval_elapsed_s": 1.0,
            "max_interval_dt_s": 1.0,
        })
        callback_summary = report["axes"]["callback_and_scheduling"]["summary"]
        self.assertEqual(callback_summary["host_health"], health)

        partial_live = self.dir / "live-health-partial.jsonl"
        partial_rows = [
            {"thermal_state": "nominal", "low_power_mode": None,
             "page_size_bytes": None, "compressions": 5,
             "decompressions": None},
            {"thermal_state": None, "compressions": 8},
            {"thermal_state": "serious", "compressions": 7},
            {"thermal_state": None, "low_power_mode": True,
             "compressions": 7, "decompressions": 2},
            {"thermal_state": None, "low_power_mode": None,
             "page_size_bytes": None, "compressions": None,
             "decompressions": None, "swapins": None, "swapouts": None,
             "pageouts": None},
        ]
        partial_samples = []
        for index, health_row in enumerate(partial_rows):
            sample = live_sample(
                BASE_EPOCH + 10 + index,
                MONO_BASE_NS + (10 + index) * 1_000_000_000,
                100.0, 500 * 1024, "0:{:02d}.00".format(10 + index))
            sample["host_health"] = health_row
            partial_samples.append(sample)
        write_jsonl_rows(partial_live, partial_samples)
        partial = STUTTER.parse_live_samples(partial_live)["host_health"]
        self.assertTrue(partial["present"])
        self.assertEqual(partial["sample_count"], 4)
        self.assertEqual(partial["thermal_counts"], {"nominal": 1, "serious": 1})
        self.assertEqual(partial["thermal_transitions"], [{
            "mono_ns": MONO_BASE_NS + 12_000_000_000,
            "elapsed_s": 2.0,
            "from": "nominal",
            "to": "serious",
        }])
        self.assertEqual(partial["low_power_mode_seen"], [True])
        self.assertEqual(partial["vm_deltas"]["compressions"], {
            "total_delta": None,
            "non_monotonic": True,
            "max_interval_delta": 3,
            "max_interval_elapsed_s": 1.0,
            "max_interval_dt_s": 1.0,
        })
        self.assertEqual(partial["vm_deltas"]["decompressions"], {
            "total_delta": 0,
            "non_monotonic": False,
            "max_interval_delta": None,
            "max_interval_elapsed_s": None,
            "max_interval_dt_s": None,
        })
        for field in ("swapins", "swapouts", "pageouts"):
            self.assertEqual(partial["vm_deltas"][field], {
                "total_delta": None,
                "non_monotonic": None,
                "max_interval_delta": None,
                "max_interval_elapsed_s": None,
                "max_interval_dt_s": None,
            })

        old_live = self.dir / "live-health-absent.jsonl"
        write_jsonl_rows(old_live, [
            live_sample(BASE_EPOCH + 20, MONO_BASE_NS + 20_000_000_000,
                        100.0, 500 * 1024, "0:20.00"),
            live_sample(BASE_EPOCH + 21, MONO_BASE_NS + 21_000_000_000,
                        101.0, 500 * 1024, "0:21.00"),
        ])
        old_report = STUTTER.analyze(live_samples_path=old_live)
        old_health = old_report["details"]["live_samples"]["host_health"]
        self.assertFalse(old_health["present"])
        self.assertEqual(old_health["sample_count"], 0)
        self.assertEqual(old_health["thermal_counts"], {})
        self.assertEqual(old_health["thermal_transitions"], [])
        self.assertEqual(old_health["low_power_mode_seen"], [])
        for field in ("compressions", "decompressions", "swapins",
                      "swapouts", "pageouts"):
            self.assertEqual(old_health["vm_deltas"][field], {
                "total_delta": None,
                "non_monotonic": None,
                "max_interval_delta": None,
                "max_interval_elapsed_s": None,
                "max_interval_dt_s": None,
            })

    def test_cli_json_out_json_only_and_human_summary(self):
        runtime = self.runtime_fixture([
            audio_row(0),
            audio_row(1_000_000, submitted=187, consumed=187,
                      silence_blocks=0, callbacks=187),
        ])
        json_out = self.dir / "report.json"
        command = [
            sys.executable, str(SCRIPTS / "diagnose-match-stutter.py"),
            "--runtime-jsonl", str(runtime), "--json-only",
            "--json-out", str(json_out),
        ]
        completed = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        stdout_report = json.loads(completed.stdout)
        self.assertEqual(stdout_report["schema_version"], 1)
        self.assertEqual(
            set(stdout_report["axes"]),
            {"sdl_inserted_silence", "guest_audio_submission",
             "callback_and_scheduling", "gpu_stalls", "fps_and_cadence"})
        self.assertEqual(json.loads(json_out.read_text(encoding="utf-8")),
                         stdout_report)
        self.assertNotIn("/Users/", completed.stdout)

        human = subprocess.run(
            [sys.executable, str(SCRIPTS / "diagnose-match-stutter.py"),
             "--runtime-jsonl", str(runtime)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, check=False)
        self.assertEqual(human.returncode, 0, human.stderr)
        for text in ("sdl_inserted_silence", "guest_audio_submission",
                     "callback_and_scheduling", "gpu_stalls",
                     "fps_and_cadence", "Confounds:", "Limits:"):
            self.assertIn(text, human.stdout)


# ---------------------------------------------------------------------------
# diagnose-match-sample.py fixtures and tests
# ---------------------------------------------------------------------------

def pitch_raw(tick, half, phase, paused, clock, seconds=0.0,
              score=(0, 0), active=(-1, -1), candidate=(-1, -1),
              ball=(0.0, 0.0, 0.0), players=()):
    raw = P.SAMPLE_STRUCT.pack(
        tick, half, phase, paused, clock, float(seconds),
        score[0], score[1], 0, 0, 0, 0, active[0], active[1],
        -1, candidate[0], candidate[1],
        ball[0], ball[1], ball[2], 0.0, 0.0, 0.0, len(players))
    for slot, team, x, y, z in players:
        raw += P.PLAYER_STRUCT.pack(slot, team, float(x), float(y), float(z))
    return raw + b"\x00" * (P.SAMPLE_SIZE - len(raw))


class PitchPublisher:
    def __init__(self, path):
        self.path = Path(path)
        self.data = bytearray(P.FILE_SIZE)
        self.latest = 0
        self.rejected = 0
        self.payloads = {}

    def _set_header(self):
        struct.pack_into("<8sQQ", self.data, 0, P.MAGIC, self.latest,
                         self.rejected)

    def initialize(self):
        self._set_header()
        self.path.write_bytes(self.data)

    def publish(self, seq, mono_ns, tick=None, half=0, phase=12, paused=0,
                clock=0, **sample):
        if tick is None:
            tick = seq
        offset = P.HEADER_SIZE + (seq % P.SLOT_COUNT) * P.SLOT_SIZE
        struct.pack_into("<QQ", self.data, offset, seq, mono_ns)
        raw = pitch_raw(tick, half, phase, paused, clock, **sample)
        self.data[offset + 16:offset + 16 + len(raw)] = raw
        self.payloads[seq] = (mono_ns, tick, half, phase, paused, clock)
        self.latest = max(self.latest, seq)
        self._set_header()

    def publish_many(self, seqs, mono_start_ns, step_ns=1_000_000_000,
                     phase=12, paused=0):
        for index, seq in enumerate(seqs):
            mono = mono_start_ns + index * step_ns
            self.publish(seq, mono, tick=seq * 2, half=index, phase=phase,
                         paused=paused)
        self.path.write_bytes(self.data)


class SamplerToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def test_ps_proc_and_threads_parsing_zombie_and_missing(self):
        parsed = SAMPLE.parse_ps_proc_output(
            "83102   307.7 600240 441635504 Rs 5:24.26\n", 83102)
        self.assertTrue(parsed["found"])
        self.assertFalse(parsed["exited"])
        self.assertFalse(parsed["probe_error"])
        proc = parsed["proc"]
        self.assertEqual(proc["pid"], 83102)
        self.assertEqual(proc["cpu_pct"], 307.7)
        self.assertEqual(proc["rss_kib"], 600240)
        self.assertEqual(proc["vsz_kib"], 441635504)
        self.assertEqual(proc["state"], "Rs")
        self.assertEqual(proc["time"], "5:24.26")

        zombie = SAMPLE.parse_ps_proc_output(
            "83102 0.0 0 0 Z 0:00.00\n", 83102)
        self.assertFalse(zombie["found"])
        self.assertTrue(zombie["exited"])
        self.assertEqual(zombie["state"], "Z")
        missing = SAMPLE.parse_ps_proc_output("", 83102)
        self.assertFalse(missing["found"])
        self.assertTrue(missing["exited"])
        self.assertTrue(
            SAMPLE.parse_ps_proc_output(None, 83102)["probe_error"])

        lines = ["USER PID TT %CPU STAT PRI STIME UTIME COMMAND"]
        cpus = [96.0, 50.0, 40.0, 30.0, 20.0, 15.0, 10.0, 5.0,
                4.0, 3.0, 2.0, 1.0, 0.5]
        for index, cpu in enumerate(cpus):
            if index == 0:
                lines.append(
                    "alice 100 ?? {:.1f} R 31T 0:01.00 0:10.00 main".format(cpu))
            else:
                lines.append(
                    "          100        {:.1f} R 31T 0:01.00 0:10.00".format(cpu))
        parsed_threads = SAMPLE.parse_ps_threads_output(
            "\n".join(lines) + "\n", 100)
        self.assertTrue(parsed_threads["found"])
        self.assertEqual(parsed_threads["thread_count"], len(cpus))
        threads = parsed_threads["threads"]
        self.assertEqual(threads[0]["i"], 1)
        self.assertEqual(threads[0]["cpu"], 96.0)
        self.assertEqual(threads[0]["pri"], "31T")
        self.assertEqual(threads[0]["st"], "0:01.00")
        self.assertEqual(threads[0]["ut"], "0:10.00")
        active = SAMPLE.active_threads(threads)
        self.assertEqual(len(active), 10)
        self.assertEqual(active[0]["cpu"], 96.0)
        self.assertTrue(all(thread["cpu"] >= 1.0 for thread in active))
        self.assertTrue(all(thread["cpu"] >= active[i + 1]["cpu"]
                            for i, thread in enumerate(active[:-1])))
        self.assertTrue(
            SAMPLE.parse_ps_threads_output(
                "USER PID TT %CPU STAT PRI STIME UTIME COMMAND\n", 100)["exited"])

    def test_sampler_drains_pitch_wrap_detects_missed_and_ignores_decoys(self):
        session = self.dir / "session"
        frames = session / "frames"
        frames.mkdir(parents=True)
        (session / "game.log").write_text("game-log-sentinel\n", encoding="utf-8")
        (session / "console.log").write_text("console-sentinel\n", encoding="utf-8")
        meta_line = (
            "frame=7 elapsed=3.500s timestamp=2026-12-17T11:34:45Z "
            "interval_ms=500 result=ok width=1280 height=720 stride=5120 "
            "data_bytes=3686400 nonblack=921600/921600 max_channel=254 "
            "checksum=abcdef new_frame=yes file=latest.ppm")
        (frames / "latest-frame.txt").write_text(
            meta_line + "\n", encoding="ascii")
        # Decoys that must never be opened or echoed.
        (frames / "latest.ppm").write_text("DECOY-IMAGE-CONTENTS", encoding="ascii")
        for decoy in ("user/profile.json", "home/secret.txt",
                      "xdg/private.json"):
            path = session / decoy
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("DECOY-PROFILE-CONTENTS", encoding="ascii")

        publisher = PitchPublisher(session / "pitch.bin")
        publisher.initialize()
        for seq in range(1, 6):
            publisher.publish(seq, MONO_BASE_NS + seq * 1_000_000_000,
                              tick=seq * 2, half=seq, phase=12, paused=0,
                              clock=seq)
        publisher.path.write_bytes(publisher.data)

        schedule = {}

        def after_t1():
            # Ring overwrite: seq 6..76 missed, readable 77..1100.
            publisher.rejected = 3
            publisher.publish_many(
                list(range(77, 1101)), MONO_BASE_NS + 2_000_000_000)

        def after_t2():
            publisher.publish(1101, MONO_BASE_NS + 63_000_000_000)
            publisher.publish(1102, MONO_BASE_NS + 64_000_000_000)
            publisher.path.write_bytes(publisher.data)

        schedule[101.0] = after_t1
        schedule[102.0] = after_t2
        fired = set()
        clock = {"t": 100.0}

        def monotonic_fn():
            return clock["t"]

        def mono_ns_fn():
            return MONO_BASE_NS + int(round((clock["t"] - 100.0) * 1e9))

        def sleep_fn(amount):
            clock["t"] += amount
            for target in sorted(schedule):
                if target not in fired and clock["t"] + 1e-9 >= target:
                    fired.add(target)
                    schedule[target]()

        def ps_proc_fn(pid):
            return {
                "found": True, "exited": False, "probe_error": False,
                "state": "Rs",
                "proc": {
                    "pid": pid, "cpu_pct": 300.0, "rss_kib": 600000,
                    "vsz_kib": 400000000, "state": "Rs", "time": "5:24.26",
                },
            }

        threads = [
            {"i": index, "cpu": float(20 - index), "stat": "R",
             "pri": "31T", "st": "0:01.00", "ut": "0:02.00"}
            for index in range(1, 15)
        ]

        def ps_threads_fn(pid):
            return {"found": True, "exited": False, "probe_error": False,
                    "thread_count": len(threads), "threads": threads}

        out_dir = self.dir / "out"
        opened = []
        original_open = os.open

        def recording_open(path, flags, *args, **kwargs):
            opened.append(os.fspath(path))
            return original_open(path, flags, *args, **kwargs)

        with patch.object(SAMPLE.os, "open", side_effect=recording_open):
            summary = SAMPLE.run_sampler(
                83102, session, out_dir, seconds=3.0, interval=1.0,
                ps_proc_fn=ps_proc_fn, ps_threads_fn=ps_threads_fn,
                monotonic_fn=monotonic_fn, mono_ns_fn=mono_ns_fn,
                sleep_fn=sleep_fn, should_interrupt=lambda: False,
                wall_fn=lambda: datetime.fromtimestamp(
                    BASE_EPOCH + clock["t"] - 100.0, timezone.utc))

        self.assertEqual(summary["sample_count"], 3)
        self.assertEqual(summary["stop_reason"], "time_limit")
        self.assertEqual(summary["probe_errors"], 0)
        self.assertEqual(summary["pitch_rows"], 5 + 1024 + 2)
        self.assertEqual(summary["pitch_missed"], 71)
        self.assertAlmostEqual(summary["elapsed_seconds"], 3.0, delta=0.1)

        # Only allowed files were opened with os.open.
        forbidden = {"latest.ppm", "profile.json", "secret.txt",
                     "private.json"}
        for path in opened:
            self.assertNotIn(Path(path).name, forbidden)
            self.assertNotIn("/user/", path)
            self.assertNotIn("/home/", path)
            self.assertNotIn("/xdg/", path)
        self.assertIn("latest-frame.txt", {Path(path).name for path in opened})
        self.assertIn("pitch.bin", {Path(path).name for path in opened})

        live_rows = [json.loads(line) for line in
                     (out_dir / "live-samples.jsonl").read_text().splitlines()]
        self.assertEqual(len(live_rows), 3)
        expected_live_keys = {
            "wall_utc", "mono_ns", "proc", "thread_count", "active_threads",
            "frame_meta", "game_log_bytes", "console_log_bytes",
            "pitch_status", "pitch_latest_seq", "pitch_new_count",
            "pitch_rejected", "pitch_last",
        }
        self.assertEqual(set(live_rows[0]), expected_live_keys)
        self.assertEqual(live_rows[0]["frame_meta"], meta_line)
        self.assertEqual(live_rows[0]["game_log_bytes"],
                         len("game-log-sentinel\n"))
        self.assertEqual(live_rows[0]["console_log_bytes"],
                         len("console-sentinel\n"))
        self.assertEqual(len(live_rows[0]["active_threads"]), 10)
        self.assertEqual(live_rows[0]["active_threads"][0]["cpu"], 19.0)
        self.assertEqual(live_rows[0]["pitch_status"], "ok")
        self.assertEqual(live_rows[0]["pitch_new_count"], 5)
        self.assertEqual(live_rows[0]["pitch_latest_seq"], 5)
        self.assertEqual(live_rows[0]["pitch_last"]["seq"], 5)
        self.assertEqual(live_rows[1]["pitch_new_count"], 1024)
        self.assertEqual(live_rows[1]["pitch_latest_seq"], 1100)
        self.assertEqual(live_rows[1]["pitch_rejected"], 3)
        self.assertEqual(live_rows[2]["pitch_new_count"], 2)
        self.assertEqual(live_rows[2]["pitch_latest_seq"], 1102)
        self.assertEqual(live_rows[2]["pitch_last"]["seq"], 1102)
        self.assertNotIn("DECOY", json.dumps(live_rows))

        pitch_rows = [json.loads(line) for line in
                      (out_dir / "pitch-stream.jsonl").read_text().splitlines()]
        self.assertEqual(len(pitch_rows), 1031)
        expected_pitch_keys = {
            "seq", "mono_ns", "rej", "tick", "play_ticks", "phase", "paused",
            "clock", "tick_fraction", "score", "att", "cmp", "act", "hnd", "tt",
            "ts", "npl",
        }
        self.assertEqual(set(pitch_rows[0]), expected_pitch_keys)
        self.assertEqual(pitch_rows[0]["seq"], 1)
        self.assertEqual(pitch_rows[4]["seq"], 5)
        self.assertEqual(pitch_rows[5]["seq"], 77)
        self.assertEqual(pitch_rows[-1]["seq"], 1102)
        self.assertEqual(pitch_rows[5]["rej"], 3)
        self.assertEqual(pitch_rows[0]["score"], [0, 0])
        self.assertEqual(pitch_rows[0]["npl"], 0)
        self.assertFalse((out_dir / "pitch-positions.jsonl").exists())

    def test_sampler_positions_enabled_raw_history_gaps_and_tempo(self):
        session = self.dir / "session-positions"
        session.mkdir()
        publisher = PitchPublisher(session / "pitch.bin")
        publisher.initialize()
        step_ns = 33_333_333

        def publish(seqs):
            for seq in seqs:
                publisher.publish(
                    seq, MONO_BASE_NS + (seq - 1) * step_ns,
                    tick=seq * 2, half=seq * 2, phase=12, paused=0, clock=seq,
                    seconds=0.123456789, score=(0, 0), active=(0, -1),
                    candidate=(0, 0), ball=(1.123456789, 0.5, 2.345678901),
                    players=[(0, 0, 1.0 + seq * 0.000123456789, 0.0, 2.0)])
            publisher.path.write_bytes(publisher.data)

        publish(range(1, 4))
        clock = {"t": 100.0}
        fired = {"published": False}

        def sleep_fn(amount):
            clock["t"] += amount
            if not fired["published"] and clock["t"] >= 101.0:
                fired["published"] = True
                publish(range(4, 1031))

        def ps_proc_fn(pid):
            return {
                "found": True, "exited": False, "probe_error": False,
                "state": "Rs",
                "proc": {"pid": pid, "cpu_pct": 100.0, "rss_kib": 1024,
                         "vsz_kib": 2048, "state": "Rs", "time": "0:01.00"},
            }

        def ps_threads_fn(pid):
            return {"found": True, "exited": False, "probe_error": False,
                    "thread_count": 1,
                    "threads": [{"i": 1, "cpu": 50.0, "stat": "R",
                                 "pri": "31T", "st": "0:00.00",
                                 "ut": "0:01.00"}]}

        history_calls = {"count": 0}
        original_history = SAMPLE.pitch_telemetry.history

        def counting_history(*args, **kwargs):
            history_calls["count"] += 1
            return original_history(*args, **kwargs)

        out_dir = self.dir / "out-positions"
        opened = []
        original_open = os.open

        def recording_open(path, flags, *args, **kwargs):
            opened.append(os.fspath(path))
            return original_open(path, flags, *args, **kwargs)

        with patch.object(SAMPLE.os, "open", side_effect=recording_open), \
                patch.object(SAMPLE.pitch_telemetry, "history",
                             side_effect=counting_history):
            summary = SAMPLE.run_sampler(
                83102, session, out_dir, seconds=2.0, interval=1.0,
                ps_proc_fn=ps_proc_fn, ps_threads_fn=ps_threads_fn,
                monotonic_fn=lambda: clock["t"],
                mono_ns_fn=lambda: MONO_BASE_NS + int(
                    round((clock["t"] - 100.0) * 1e9)),
                sleep_fn=sleep_fn, should_interrupt=lambda: False,
                wall_fn=lambda: datetime.fromtimestamp(
                    BASE_EPOCH + clock["t"] - 100.0, timezone.utc),
                positions=True)

        self.assertEqual(summary["sample_count"], 2)
        self.assertEqual(history_calls["count"], summary["sample_count"])
        self.assertEqual(summary["pitch_rows"], 3 + 1024)
        self.assertEqual(summary["pitch_missed"], 3)
        self.assertEqual(
            {Path(path).name for path in opened},
            {"pitch.bin", "pitch-positions.jsonl", "latest-frame.txt"})

        positions_path = out_dir / "pitch-positions.jsonl"
        self.assertEqual(stat.S_IMODE(os.stat(positions_path).st_mode), 0o600)
        raw_rows = [json.loads(line) for line in
                    positions_path.read_text(encoding="utf-8").splitlines()]
        compact_rows = [json.loads(line) for line in
                        (out_dir / "pitch-stream.jsonl").read_text(
                            encoding="utf-8").splitlines()]
        expected_seqs = [1, 2, 3] + list(range(7, 1031))
        self.assertEqual([row["seq"] for row in raw_rows], expected_seqs)
        self.assertEqual([row["seq"] for row in compact_rows], expected_seqs)
        self.assertEqual(set(compact_rows[0]), {
            "seq", "mono_ns", "rej", "tick", "play_ticks", "phase", "paused",
            "clock", "tick_fraction", "score", "att", "cmp", "act", "hnd", "tt",
            "ts", "npl",
        })
        self.assertNotIn("players", compact_rows[0])
        raw = raw_rows[0]
        self.assertTrue(raw["ok"])
        self.assertEqual(raw["seq"], 1)
        self.assertEqual(raw["monotonic_ns"], MONO_BASE_NS)
        self.assertEqual(raw["rejected"], 0)
        self.assertIn("age_ms", raw)
        self.assertEqual(raw["score"], [0, 0])
        self.assertEqual(raw["active"], [0, -1])
        self.assertEqual(raw["ball"][0], struct.unpack(
            "<f", struct.pack("<f", 1.123456789))[0])
        self.assertEqual(raw["tick_fraction"], struct.unpack(
            "<f", struct.pack("<f", 0.123456789))[0])
        self.assertEqual(len(raw["players"]), 1)
        self.assertEqual(raw["players"][0][:2], [0, 0])
        self.assertEqual(raw["players"][0][2], struct.unpack(
            "<f", struct.pack("<f", 1.000123456789))[0])

        tempo = subprocess.run(
            [sys.executable, str(SCRIPTS / "restreet-tempo.py"),
             "--team", "0", "--samples", str(positions_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, check=False)
        self.assertEqual(tempo.returncode, 0, tempo.stderr)
        report = json.loads(tempo.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["samples"], len(expected_seqs))
        self.assertEqual(report["valid_samples"], len(expected_seqs))
        self.assertEqual(report["invalid_samples"], 0)
        self.assertGreater(report["analyzable_seconds"], 30.0)
        self.assertGreater(report["proxy_episodes"], 0)

    def test_sampler_positions_rejects_existing_and_symlink(self):
        def ps_proc_fn(pid):
            return {
                "found": True, "exited": False, "probe_error": False,
                "state": "R",
                "proc": {"pid": pid, "cpu_pct": 1.0, "rss_kib": 1,
                         "vsz_kib": 1, "state": "R", "time": "0:00.01"},
            }

        def ps_threads_fn(pid):
            return {"found": True, "exited": False, "probe_error": False,
                    "thread_count": 1,
                    "threads": [{"i": 1, "cpu": 1.0, "stat": "R",
                                 "pri": "31T", "st": "0:00.00",
                                 "ut": "0:00.01"}]}

        def run(out_dir):
            return SAMPLE.run_sampler(
                123, None, out_dir, seconds=1.0, interval=1.0,
                ps_proc_fn=ps_proc_fn, ps_threads_fn=ps_threads_fn,
                should_interrupt=lambda: False, positions=True)

        existing = self.dir / "positions-existing"
        existing.mkdir()
        existing_path = existing / "pitch-positions.jsonl"
        existing_path.write_text("KEEP\n", encoding="utf-8")
        previous = existing / "live-samples.jsonl"
        previous.write_text("KEEP\n", encoding="utf-8")
        with self.assertRaises(OSError):
            run(existing)
        self.assertEqual(existing_path.read_text(encoding="utf-8"), "KEEP\n")
        self.assertEqual(previous.read_text(encoding="utf-8"), "KEEP\n")

        linked = self.dir / "positions-linked"
        linked.mkdir()
        target = self.dir / "positions-target.txt"
        target.write_text("TARGET\n", encoding="utf-8")
        os.symlink(target, linked / "pitch-positions.jsonl")
        with self.assertRaises(OSError):
            run(linked)
        self.assertTrue((linked / "pitch-positions.jsonl").is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "TARGET\n")

    def test_sampler_clean_stop_on_exit_zombie_interrupt_and_probe_error(self):
        def found_proc(pid):
            return {
                "found": True, "exited": False, "probe_error": False,
                "state": "R",
                "proc": {"pid": pid, "cpu_pct": 100.0, "rss_kib": 1024,
                         "vsz_kib": 2048, "state": "R", "time": "0:01.00"},
            }

        def found_threads(pid):
            return {"found": True, "exited": False, "probe_error": False,
                    "thread_count": 1,
                    "threads": [{"i": 1, "cpu": 50.0, "stat": "R",
                                 "pri": "31T", "st": "0:00.00",
                                 "ut": "0:01.00"}]}

        # Exit after first sample.
        clock = {"t": 0.0}

        def sleep_advance(amount):
            clock["t"] += amount

        calls = {"proc": 0, "threads": 0}

        def exiting_proc(pid):
            calls["proc"] += 1
            if calls["proc"] == 1:
                return found_proc(pid)
            return {"found": False, "exited": True, "probe_error": False,
                    "state": None, "proc": None}

        def counting_threads(pid):
            calls["threads"] += 1
            return found_threads(pid)

        out_exit = self.dir / "out-exit"
        summary = SAMPLE.run_sampler(
            123, None, out_exit, seconds=10.0, interval=1.0,
            ps_proc_fn=exiting_proc, ps_threads_fn=counting_threads,
            monotonic_fn=lambda: clock["t"],
            mono_ns_fn=lambda: int(clock["t"] * 1e9),
            sleep_fn=sleep_advance, should_interrupt=lambda: False,
            wall_fn=lambda: datetime.fromtimestamp(
                BASE_EPOCH + clock["t"], timezone.utc))
        self.assertEqual(summary["sample_count"], 1)
        self.assertEqual(summary["stop_reason"], "process_exited")
        self.assertEqual(summary["elapsed_seconds"], 1.0)
        rows = [json.loads(line) for line in
                (out_exit / "live-samples.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]["event"], "process_exited")
        self.assertIsNone(rows[-1]["proc"])
        self.assertFalse((out_exit / "pitch-stream.jsonl").exists())

        # Zombie on first probe.
        out_zombie = self.dir / "out-zombie"
        zombie_summary = SAMPLE.run_sampler(
            123, None, out_zombie, seconds=5.0, interval=1.0,
            ps_proc_fn=lambda pid: {
                "found": False, "exited": True, "probe_error": False,
                "state": "Z", "proc": None},
            ps_threads_fn=found_threads,
            monotonic_fn=lambda: 50.0,
            mono_ns_fn=lambda: 5_000_000_000,
            sleep_fn=lambda amount: None,
            should_interrupt=lambda: False,
            wall_fn=lambda: datetime.fromtimestamp(
                BASE_EPOCH, timezone.utc))
        self.assertEqual(zombie_summary["sample_count"], 0)
        self.assertEqual(zombie_summary["stop_reason"], "process_exited")
        zombie_rows = [json.loads(line) for line in
                       (out_zombie / "live-samples.jsonl").read_text().splitlines()]
        self.assertEqual(len(zombie_rows), 1)
        self.assertEqual(zombie_rows[0]["event"], "process_exited")

        # Interrupt after the first sample.
        clock2 = {"t": 0.0, "checks": 0}

        def interrupt_after_one():
            clock2["checks"] += 1
            return clock2["checks"] > 1

        out_interrupt = self.dir / "out-interrupt"
        interrupt_summary = SAMPLE.run_sampler(
            123, None, out_interrupt, seconds=10.0, interval=1.0,
            ps_proc_fn=lambda pid: found_proc(pid),
            ps_threads_fn=found_threads,
            monotonic_fn=lambda: clock2["t"],
            mono_ns_fn=lambda: int(clock2["t"] * 1e9),
            sleep_fn=lambda amount: clock2.__setitem__(
                "t", clock2["t"] + amount),
            should_interrupt=interrupt_after_one,
            wall_fn=lambda: datetime.fromtimestamp(
                BASE_EPOCH + clock2["t"], timezone.utc))
        self.assertEqual(interrupt_summary["stop_reason"], "interrupted")
        self.assertEqual(interrupt_summary["sample_count"], 1)

        # Probe error increments counter and continues until time bound.
        clock3 = {"t": 0.0}
        probe_calls = {"count": 0}

        def error_then_found(pid):
            probe_calls["count"] += 1
            if probe_calls["count"] == 1:
                return {"found": False, "exited": False, "probe_error": True,
                        "state": None, "proc": None}
            return found_proc(pid)

        out_error = self.dir / "out-error"
        error_summary = SAMPLE.run_sampler(
            123, None, out_error, seconds=2.0, interval=1.0,
            ps_proc_fn=error_then_found, ps_threads_fn=found_threads,
            monotonic_fn=lambda: clock3["t"],
            mono_ns_fn=lambda: int(clock3["t"] * 1e9),
            sleep_fn=lambda amount: clock3.__setitem__(
                "t", clock3["t"] + amount),
            should_interrupt=lambda: False,
            wall_fn=lambda: datetime.fromtimestamp(
                BASE_EPOCH + clock3["t"], timezone.utc))
        self.assertEqual(error_summary["probe_errors"], 1)
        self.assertEqual(error_summary["sample_count"], 1)
        self.assertEqual(error_summary["stop_reason"], "time_limit")

    def test_sampler_argument_range_validation(self):
        out = str(self.dir / "out")
        invalid = [
            ["--pid", "0", "--out-dir", out],
            ["--pid", "1", "--out-dir", out, "--seconds", "0.4"],
            ["--pid", "1", "--out-dir", out, "--seconds", "900.1"],
            ["--pid", "1", "--out-dir", out, "--seconds", "nan"],
            ["--pid", "1", "--out-dir", out, "--interval", "0.24"],
            ["--pid", "1", "--out-dir", out, "--interval", "5.1"],
            ["--pid", "1", "--out-dir", out, "--interval", "inf"],
        ]
        for argv in invalid:
            with self.subTest(argv=argv):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as context:
                        SAMPLE.parse_args(argv)
                self.assertEqual(context.exception.code, 2)

        parsed = SAMPLE.parse_args([
            "--pid", "1", "--out-dir", out, "--seconds", "0.5",
            "--interval", "0.25"])
        self.assertEqual(parsed.seconds, 0.5)
        self.assertEqual(parsed.interval, 0.25)
        self.assertFalse(parsed.positions)
        parsed = SAMPLE.parse_args([
            "--pid", "1", "--out-dir", out, "--seconds", "900",
            "--interval", "5.0"])
        self.assertEqual(parsed.seconds, 900.0)
        self.assertEqual(parsed.interval, 5.0)
        self.assertFalse(parsed.positions)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            SAMPLE.parse_args(["--pid", "1", "--out-dir", out, "--positions"])
        parsed = SAMPLE.parse_args([
            "--pid", "1", "--out-dir", out, "--seconds", "0.5",
            "--session-dir", out, "--positions"])
        self.assertTrue(parsed.positions)


if __name__ == "__main__":
    unittest.main()
