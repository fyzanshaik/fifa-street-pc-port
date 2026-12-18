#!/usr/bin/env python3
"""Synthetic offline tests for scripts/restreet-audio-windows.py."""
import contextlib
from datetime import datetime, timezone
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location(
    "restreet_audio_windows", str(SCRIPTS / "restreet-audio-windows.py"))
subject = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(subject)

EPOCH = 1_800_000_000
MONO = 500_000_000_000_000
OFFSET = EPOCH * 1_000_000_000 - MONO
HEADER = {"type": "session", "version": 1, "steady_anchor_us": 123,
          "unix_anchor_us": EPOCH * 1_000_000}


def write(path, rows):
    text = rows if isinstance(rows, str) else "".join(
        json.dumps(row) + "\n" for row in rows)
    path.write_text(text, encoding="utf-8")


def dense(start, end, step=0.1):
    times, t = [], start
    while t <= end + 1e-9:
        times.append(t)
        t = round(t + step, 6)
    return times


def pitch(times):
    return [{"seq": i + 1, "mono_ns": MONO + int(round(t * 1e9)),
             "rej": 0, "tick": 101 + i, "phase": 12, "paused": 0,
             "score": [0, 0]} for i, t in enumerate(times)]


def live(mono, offset=OFFSET):
    ns = mono + offset
    sec, rem = divmod(ns, 1_000_000_000)
    wall = datetime.fromtimestamp(sec, timezone.utc).replace(
        microsecond=rem // 1000)
    return {"wall_utc": wall.isoformat(), "mono_ns": mono}


def audio(t, sid=1, sil=0, put=0, **kw):
    row = {"type": "audio", "id": sid, "elapsed_us": int(round(t * 1e6)),
           "silence_blocks": sil, "put_failures": put}
    row.update(kw)
    return row


def windows(submit, callback, queue):
    return {"window_submit_gap_max_us": submit,
            "window_callback_gap_max_us": callback, "window_queue_min": queue}


class AudioWindowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def files(self, rows, live_rows=None, runtime=None):
        if rows is not None:
            write(self.dir / "pitch-stream.jsonl", rows)
        if live_rows is not None:
            write(self.dir / "live-samples.jsonl", live_rows)
        if runtime is not None:
            write(self.dir / "runtime.jsonl", runtime)

    def cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = subject.main(["--session-dir", str(self.dir)])
        text = out.getvalue().strip()
        return code, text, json.loads(text)

    def test_active_windows_counts_and_exclusions(self):
        live_rows = [live(MONO), live(MONO + 10_000_000_000)]
        runtime = [HEADER,
            audio(0.5, sil=5, put=1),
            audio(1.5, sil=5, put=1),
            audio(2.5, sil=7, put=2, **windows(1000, 1000, 3)),
            audio(3.5, sil=9, put=3, **windows(71130, 76030, 0)),
            audio(4.5, sil=10, put=3, **windows(1000, 2000, 3)),
            audio(5.5, sil=10, put=3, **windows(5000, 6000, 2)),
            audio(7.0, sil=13, put=4, **windows(2000, 3000, 1)),
            audio(9.0, sil=20, put=5, **windows(999, 999, 4)),
        ]
        self.files(pitch(dense(2.0, 8.0)), live_rows, runtime)
        code, text, report = self.cli()
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        self.assertFalse(report["physical_sound_measured"])
        self.assertNotIn(str(self.dir), text)
        self.assertEqual(text, json.dumps(report, sort_keys=True,
                                          separators=(",", ":")))
        self.assertEqual(report["alignment"]["paired_samples"], 2)
        self.assertEqual(report["alignment"]["offset_spread_ms"], 0.0)
        self.assertEqual(report["active"], {
            "runs": 1, "publications": 61, "intervals": 60,
            "duration_s": 6.0})
        stream = report["streams"]["1"]
        self.assertEqual(stream["reports"], 8)
        self.assertEqual(stream["valid_windows"], 4)
        self.assertEqual(stream["active_silence_blocks"], 6)
        self.assertEqual(stream["active_put_failures"], 2)
        self.assertEqual(stream["excluded_silence_blocks"], 14)
        self.assertEqual(stream["startup_silence_blocks"], 5)
        self.assertEqual(stream["unclassified_silence_blocks"], 9)
        self.assertEqual(stream["max_window_submit_gap_ms"], 71.13)
        self.assertEqual(stream["max_window_callback_gap_ms"], 76.03)
        self.assertEqual(stream["min_window_queue"], 0)
        totals = report["totals"]
        self.assertEqual(totals["valid_windows"], 4)
        self.assertEqual(totals["active_silence_blocks"], 6)
        self.assertEqual(totals["active_put_failures"], 2)
        self.assertEqual(totals["excluded_silence_blocks"], 14)
        self.assertEqual(totals["max_window_submit_gap_ms"], 71.13)

    def test_continuity_splits(self):
        path = self.dir / "pitch.jsonl"
        modifiers = {
            "seq": lambda r: [x.update(seq=x["seq"] + 2) for x in r[2:]],
            "rejected": lambda r: [x.update(rej=1) for x in r[2:]],
            "time": lambda r: r[2].update(mono_ns=r[1]["mono_ns"]),
            "score": lambda r: [x.update(score=[1, 0]) for x in r[2:]],
            "tick": lambda r: [x.update(tick=x["tick"] - 10) for x in r[2:]],
            "hole": lambda r: [x.update(
                mono_ns=x["mono_ns"] + 300_000_000) for x in r[2:]],
        }
        for name, change in modifiers.items():
            rows = pitch([1.0, 1.1, 1.2, 1.3, 1.4])
            change(rows)
            write(path, rows)
            runs, _, pubs, intervals, _ = subject.load_runs(path, OFFSET)
            self.assertEqual((len(runs), pubs, intervals), (2, 5, 3), name)

    def test_alignment_median_and_rejection(self):
        rows = pitch(dense(2.0, 3.0))
        live_rows = [live(MONO), live(MONO + 10_000_000_000, OFFSET + 40_000_000)]
        runtime = [HEADER, audio(2.2, sil=1), audio(2.8, sil=2)]
        self.files(rows, live_rows, runtime)
        code, _, report = self.cli()
        self.assertEqual(code, 0)
        self.assertEqual(report["alignment"]["offset_spread_ms"], 40.0)
        self.assertEqual(report["streams"]["1"]["active_silence_blocks"], 1)
        bad_live = {
            "spread": [live(MONO), live(MONO + 10**9, OFFSET + 51_000_000)],
            "jump": [live(MONO + 10**9), live(MONO)],
            "one": [live(MONO)],
            "duplicate": [live(MONO), live(MONO)],
            "malformed": "{bad\n",
        }
        for name, live_rows in bad_live.items():
            self.files(rows, live_rows, runtime)
            code, text, report = self.cli()
            self.assertEqual(code, 1, name)
            self.assertFalse(report["ok"], name)
            self.assertIn("error", report, name)
            self.assertNotIn(str(self.dir), text)

    def test_missing_malformed_and_reset_fail_closed(self):
        rows = pitch(dense(2.0, 3.0))
        live_rows = [live(MONO), live(MONO + 10_000_000_000)]
        runtime = [HEADER, audio(2.2, sil=1), audio(2.8, sil=2)]
        self.files(rows, live_rows, runtime)
        for filename, error in (("pitch-stream.jsonl", "missing_pitch_stream"),
                                ("live-samples.jsonl", "missing_live_samples"),
                                ("runtime.jsonl", "missing_runtime")):
            path = self.dir / filename
            path.rename(path.with_suffix(".bak"))
            code, _, report = self.cli()
            self.assertEqual((code, report["error"]), (1, error))
            path.with_suffix(".bak").rename(path)
        self.files("{bad\n", live_rows, runtime)
        self.assertEqual(self.cli()[2]["error"], "malformed_pitch_stream")
        self.files(rows, "{bad\n", runtime)
        self.assertEqual(self.cli()[2]["error"], "malformed_live_samples")
        self.files(rows, live_rows, "{bad\n")
        self.assertEqual(self.cli()[2]["error"], "malformed_runtime")
        resets = [
            [HEADER, audio(2.2, sil=2), audio(2.8, sil=1)],
            [HEADER, audio(2.2, sil=1, put=2), audio(2.8, sil=1, put=1)],
            [HEADER, audio(2.8, sil=1), audio(2.2, sil=2)],
        ]
        for bad in resets:
            self.files(rows, live_rows, bad)
            code, _, report = self.cli()
            self.assertEqual((code, report["error"]), (1, "runtime_reset"))

    def test_streaming_per_stream_and_unmeasured(self):
        rows = pitch(dense(2.0, 3.0))
        live_rows = [live(MONO), live(MONO + 10_000_000_000)]
        ignored = [{"type": "stage_summary", "n": i} for i in range(50)]
        ignored += [{"type": "future_record"}, {"type": "frame_point"}]
        runtime = [HEADER] + ignored + [
            audio(2.2, sid=1, sil=1, put=1),
            audio(2.8, sid=1, sil=2, put=2),
            audio(2.2, sid=2, sil=0, put=5, **windows(5000, 6000, 2)),
            audio(2.8, sid=2, sil=3, put=7, **windows(1000, 2000, 1)),
        ]
        self.files(rows, live_rows, runtime)
        code, _, report = self.cli()
        self.assertEqual(code, 0)
        self.assertEqual(report["streams"]["1"]["active_silence_blocks"], 1)
        self.assertEqual(report["streams"]["1"]["active_put_failures"], 1)
        self.assertEqual(report["streams"]["2"]["active_silence_blocks"], 3)
        self.assertEqual(report["streams"]["2"]["active_put_failures"], 2)
        self.assertEqual(report["streams"]["1"]["max_window_submit_gap_ms"], None)
        self.assertEqual(report["streams"]["1"]["max_window_callback_gap_ms"], None)
        self.assertEqual(report["streams"]["1"]["min_window_queue"], None)
        self.assertEqual(report["streams"]["2"]["max_window_submit_gap_ms"], 1.0)
        self.assertEqual(report["streams"]["2"]["max_window_callback_gap_ms"], 2.0)
        self.assertEqual(report["streams"]["2"]["min_window_queue"], 1)
        self.assertIsNone(report["totals"]["max_window_submit_gap_ms"])
        self.assertIsNone(report["totals"]["min_window_queue"])
        self.assertEqual(report["totals"]["active_silence_blocks"], 4)
        self.assertEqual(report["totals"]["active_put_failures"], 3)

    def test_retained_closed_probe_cannot_establish_clean_audio(self):
        rows = pitch(dense(2.0, 5.0))
        pairs = [live(MONO), live(MONO + 10_000_000_000)]
        runtime = [HEADER, audio(2.2, closed=1), audio(3.2, closed=1)]
        self.files(rows, pairs, runtime)
        code, _, report = self.cli()
        self.assertEqual((code, report["error"]), (1, "no_valid_windows"))
        runtime.extend([audio(2.2, sid=2), audio(3.2, sid=2, sil=3, closed=1),
                        audio(4.2, sid=2, sil=3, closed=1)])
        self.files(rows, pairs, runtime)
        code, _, report = self.cli()
        self.assertEqual(code, 0)
        self.assertEqual(report["totals"]["valid_windows"], 1)
        self.assertEqual(report["totals"]["active_silence_blocks"], 3)

    def test_mixed_or_invalid_reports_fail_closed(self):
        rows = pitch(dense(2.0, 4.0))
        pairs = [live(MONO), live(MONO + 10_000_000_000)]
        for extra in (HEADER, audio(2.1), audio(2.2, closed=2),
                      audio(2.2, window_submit_gap_max_us=10**500)):
            with self.subTest(keys=list(extra)):
                self.files(rows, pairs, [HEADER, audio(2.1), extra, audio(3.1)])
                code, _, report = self.cli()
                self.assertEqual(code, 1)
                self.assertFalse(report["ok"])

    def test_worst_silence_window_uses_local_gaps(self):
        paired = [live(MONO), live(MONO + 10_000_000_000)]
        rows = pitch(dense(2.0, 5.0))
        runtime = [HEADER, audio(2.1, sil=10),
                   audio(3.1, sil=13, window_callback_max_us=379, **windows(7000, 8000, 0)),
                   audio(4.1, sil=14, **windows(81000, 95000, 4))]
        self.files(rows, paired, runtime)
        code, _, report = self.cli()
        self.assertEqual(code, 0)
        stream = report["streams"]["1"]
        self.assertEqual(stream["max_window_submit_gap_ms"], 81.0)
        worst = stream["worst_silence_window"]
        self.assertEqual(worst["silence_blocks"], 3)
        self.assertEqual(worst["start_us"], 2100000)
        self.assertEqual(worst["end_us"], 3100000)
        self.assertEqual(worst["max_window_submit_gap_ms"], 7.0)
        self.assertEqual(worst["max_window_callback_gap_ms"], 8.0)
        self.assertEqual(worst["max_callback_duration_ms"], 0.379)
        self.assertIsNone(stream["max_callback_duration_ms"])

    def test_zero_valid_windows_is_not_success(self):
        rows = pitch(dense(2.0, 3.0))
        live_rows = [live(MONO), live(MONO + 10_000_000_000)]
        runtime = [HEADER, audio(0.5, sil=1), audio(1.5, sil=4)]
        self.files(rows, live_rows, runtime)
        code, text, report = self.cli()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "no_valid_windows")
        self.assertEqual(report["totals"]["valid_windows"], 0)
        self.assertEqual(report["totals"]["excluded_silence_blocks"], 4)
        self.assertEqual(report["totals"]["startup_silence_blocks"], 4)
        self.assertNotIn(str(self.dir), text)


if __name__ == "__main__":
    unittest.main()
