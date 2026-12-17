#!/usr/bin/env python3
"""Synthetic offline tests for restreet_env.pitch; no game or real data."""

import json
import math
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import pitch as P

SUCCESS_KEYS = {
    "ok", "seq", "monotonic_ns", "age_ms", "rejected",
    "tick", "play_ticks", "phase", "paused", "clock", "tick_fraction",
    "score", "attempted", "completed", "active",
    "handler", "candidate_team", "candidate_slot",
    "ball", "vector32", "players",
}


def sample_raw(seq=1, *, tick=None, play_ticks=1, phase=2, paused=0, clock=48,
               tick_fraction=12.5, score=(1, 2), attempted=(3, 4),
               completed=(5, 6), active=(7, 8), handler=9,
               candidate_team=1, candidate_slot=2, ball=(1.0, 2.0, 3.0),
               vector32=(4.0, 5.0, 6.0), players=None, count=None):
    if tick is None:
        tick = seq
    if players is None:
        players = [(0, 0, 0.5, 0.25, 0.0), (1, 1, -0.5, -0.25, 1.5)]
    if count is None:
        count = len(players)
    raw = P.SAMPLE_STRUCT.pack(
        tick, play_ticks, phase, paused, clock, float(tick_fraction),
        score[0], score[1], attempted[0], attempted[1],
        completed[0], completed[1], active[0], active[1],
        handler, candidate_team, candidate_slot,
        *[float(v) for v in ball], *[float(v) for v in vector32], count)
    for player in players:
        raw += P.PLAYER_STRUCT.pack(
            player[0], player[1], float(player[2]), float(player[3]),
            float(player[4]))
    if len(raw) > P.SAMPLE_SIZE:
        raise AssertionError("sample overflow")
    return raw + b"\x00" * (P.SAMPLE_SIZE - len(raw))


def put_header(path, latest, rejected=0, magic=P.MAGIC):
    with open(path, "r+b") as handle:
        handle.seek(0)
        handle.write(struct.pack("<8sQQ", magic, latest, rejected))


def put_slot(path, seq, monotonic_ns, raw, stamp=None):
    offset = P.HEADER_SIZE + (seq % P.SLOT_COUNT) * P.SLOT_SIZE
    with open(path, "r+b") as handle:
        handle.seek(offset)
        handle.write(struct.pack("<QQ", seq if stamp is None else stamp,
                                 monotonic_ns))
        handle.write(raw)
        handle.write(b"\x00" * (P.SLOT_SIZE - 16 - len(raw)))


class PitchReadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def new_file(self, rejected=0):
        path = self.dir / "pitch.bin"
        data = bytearray(P.FILE_SIZE)
        struct.pack_into("<8sQQ", data, 0, P.MAGIC, 0, rejected)
        path.write_bytes(data)
        return path

    def test_wrapped_samples_feed_the_pass_evaluator(self):
        from restreet_env.pass_evidence import evaluate
        path = self.new_file()
        for i in range(3):
            raw = sample_raw(
                1023 + i, play_ticks=1, phase=2 + int(i > 0), clock=120 - i,
                attempted=(int(i >= 1), 0), completed=(int(i == 2), 0),
                active=(4 if i == 0 else 2, -1), handler=-1,
                ball=(i * 5, 0, 0.4), candidate_team=0, candidate_slot=4 if i < 2 else 2,
                players=[(4, 0, 0, 0, 0), (2, 0, 10, 0, 0)])
            put_slot(path, 1023 + i, 1_000_000_000 + i * 100_000_000, raw)
        put_header(path, 1025)
        samples = P.history(path, 1023, 1025)
        action = dict(team=0, sent_ns=1_010_000_000, press_packet=3, release_packet=4)
        self.assertTrue(evaluate(samples, **action)["ok"])
        self.assertFalse(evaluate(samples[:-1], **action)["ok"])

    def test_sizes_and_success_flat_json(self):
        self.assertEqual((P.HEADER_SIZE, P.SLOT_SIZE, P.SLOT_COUNT),
                         (64, 768, 1024))
        self.assertEqual(P.SAMPLE_SIZE, 736)
        self.assertEqual(P.SAMPLE_STRUCT.size, 96)
        self.assertEqual(P.PLAYER_STRUCT.size, 20)
        path = self.new_file(rejected=3)
        mono = 1_000_000_000
        raw = sample_raw(7, tick=77, clock=123,
                         players=[(4, 1, 1.25, -2.5, 0.75)])
        put_slot(path, 7, mono, raw)
        put_header(path, 7, rejected=3)
        now = mono + 25_000_000
        with patch.object(P.time, "clock_gettime_ns", return_value=now) as clock:
            result = P.read(path)
        clock.assert_called_once_with(P.time.CLOCK_MONOTONIC)
        self.assertEqual(set(result), SUCCESS_KEYS)
        self.assertTrue(result["ok"])
        self.assertEqual(result["seq"], 7)
        self.assertEqual(result["monotonic_ns"], mono)
        self.assertEqual(result["age_ms"], 25.0)
        self.assertEqual(result["rejected"], 3)
        self.assertEqual(result["tick"], 77)
        self.assertEqual(result["clock"], 123)
        self.assertEqual(result["score"], [1, 2])
        self.assertEqual(result["attempted"], [3, 4])
        self.assertEqual(result["completed"], [5, 6])
        self.assertEqual(result["active"], [7, 8])
        self.assertEqual(result["ball"], [1.0, 2.0, 3.0])
        self.assertEqual(result["vector32"], [4.0, 5.0, 6.0])
        self.assertEqual(result["players"], [[4, 1, 1.25, -2.5, 0.75]])
        json.dumps(result, allow_nan=False)

    def test_after_filter_and_argument_validation(self):
        path = self.new_file(rejected=2)
        mono = 5_000_000_000
        put_slot(path, 5, mono, sample_raw(5))
        put_header(path, 5, rejected=2)
        with patch.object(P.time, "clock_gettime_ns", return_value=mono + 1_000_000):
            self.assertEqual(P.read(path, after=4)["seq"], 5)
            for after in (5, 6, 99):
                result = P.read(path, after=after)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], "not_newer")
                self.assertEqual(result["rejected"], 2)
                self.assertEqual(result["seq"], 5)
            for bad in (-1, True, False, "0", 1.5, None):
                result = P.read(path, after=bad)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], "invalid_after")

    def test_seq_zero_exposes_rejected_and_file_rejections(self):
        path = self.new_file(rejected=9)
        result = P.read(path)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "no_sample")
        self.assertEqual(result["seq"], 0)
        self.assertEqual(result["rejected"], 9)
        put_header(path, 0, rejected=9, magic=b"BADMAGIC")
        result = P.read(path)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "bad_magic")
        missing = self.dir / "missing.bin"
        result = P.read(missing)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "missing")
        self.assertEqual(result["rejected"], 0)

    def test_age_boundary_stale_and_future(self):
        path = self.new_file()
        mono = 10_000_000_000
        put_slot(path, 1, mono, sample_raw(1))
        put_header(path, 1, rejected=4)
        with patch.object(P.time, "clock_gettime_ns",
                          return_value=mono + P.MAX_AGE_NS):
            result = P.read(path)
            self.assertTrue(result["ok"])
            self.assertEqual(result["age_ms"], 300.0)
        with patch.object(P.time, "clock_gettime_ns",
                          return_value=mono + P.MAX_AGE_NS + 1):
            result = P.read(path)
            self.assertFalse(result["ok"])
            self.assertIn("stale", result["error"])
            self.assertEqual(result["rejected"], 4)
            self.assertEqual(result["seq"], 1)
            self.assertGreater(result["age_ms"], 300)
        with patch.object(P.time, "clock_gettime_ns", return_value=mono - 1):
            result = P.read(path)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "invalid_age")
            self.assertEqual(result["rejected"], 4)

    def test_strict_regular_file(self):
        path = self.new_file()
        link = self.dir / "link.bin"
        link.symlink_to(path)
        result = P.read(link)
        self.assertFalse(result["ok"])
        self.assertIn(result["error"], ("not_regular", "unreadable"))
        result = P.read(self.dir)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "not_regular")
        truncated = self.dir / "short.bin"
        truncated.write_bytes(path.read_bytes()[:-1])
        result = P.read(truncated)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "invalid_size")
        oversized = self.dir / "long.bin"
        oversized.write_bytes(path.read_bytes() + b"\x00")
        result = P.read(oversized)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "invalid_size")
        fifo = self.dir / "fifo.bin"
        os.mkfifo(fifo)
        result = P.read(fifo)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "not_regular")

    def test_torn_stamp_before_and_after_checks(self):
        path = self.new_file(rejected=6)
        mono = 20_000_000_000
        put_slot(path, 1, mono, sample_raw(1), stamp=0)
        put_header(path, 1, rejected=6)
        with patch.object(P.time, "clock_gettime_ns", return_value=mono):
            result = P.read(path)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "torn")
        self.assertEqual(result["rejected"], 6)

        put_slot(path, 1, mono, sample_raw(1), stamp=2)
        with patch.object(P.time, "clock_gettime_ns", return_value=mono):
            result = P.read(path)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "torn")

        put_slot(path, 1, mono, sample_raw(1))
        offset = P._slot_offset(1)
        real_pread = os.pread
        calls = {"stamp": 0}

        def fake_pread(fd, size, position):
            if position == offset and size == 8:
                calls["stamp"] += 1
                if calls["stamp"] == 2:
                    return struct.pack("<Q", 0)
            return real_pread(fd, size, position)

        with patch.object(P.os, "pread", side_effect=fake_pread), \
             patch.object(P.time, "clock_gettime_ns", return_value=mono):
            result = P.read(path)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "torn")
        self.assertEqual(calls["stamp"], 2)

    def test_invalid_sample_count_and_nonfinite(self):
        path = self.new_file(rejected=1)
        mono = 30_000_000_000
        put_slot(path, 1, mono, sample_raw(1, count=33, players=[]))
        put_header(path, 1, rejected=1)
        with patch.object(P.time, "clock_gettime_ns", return_value=mono):
            result = P.read(path)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "invalid_sample")
        self.assertEqual(result["rejected"], 1)
        for keyword in ({"tick_fraction": float("nan")},
                        {"ball": (1.0, float("inf"), 0.0)},
                        {"players": [(0, 0, float("nan"), 0.0, 0.0)]}):
            put_slot(path, 1, mono, sample_raw(1, **keyword))
            with patch.object(P.time, "clock_gettime_ns", return_value=mono):
                result = P.read(path)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "invalid_sample")

    def test_ring_wrap_uses_seq_mod_1024(self):
        path = self.new_file()
        mono = 40_000_000_000
        put_slot(path, 1024, mono, sample_raw(1024, tick=1024))
        put_slot(path, 1025, mono, sample_raw(1025, tick=1025))
        self.assertEqual(P._slot_offset(1024), P.HEADER_SIZE)
        self.assertEqual(P._slot_offset(1025), P.HEADER_SIZE + P.SLOT_SIZE)
        put_header(path, 1025)
        with patch.object(P.time, "clock_gettime_ns", return_value=mono):
            result = P.read(path, after=1024)
        self.assertTrue(result["ok"])
        self.assertEqual(result["seq"], 1025)
        self.assertEqual(result["tick"], 1025)


class PitchHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def ring(self, count=0, latest=None, rejected=0, mono=100):
        path = self.dir / "pitch.bin"
        data = bytearray(P.FILE_SIZE)
        for seq in range(1, count + 1):
            offset = P.HEADER_SIZE + (seq % P.SLOT_COUNT) * P.SLOT_SIZE
            struct.pack_into("<QQ", data, offset, seq, mono + seq)
            raw = sample_raw(seq, tick=seq)
            data[offset + 16:offset + 16 + P.SAMPLE_SIZE] = raw
        struct.pack_into("<8sQQ", data, 0, P.MAGIC,
                         count if latest is None else latest, rejected)
        path.write_bytes(data)
        return path

    def test_history_ascending_inclusive_without_age_check(self):
        path = self.ring(4, rejected=2)
        now = 50_000_000_000
        with patch.object(P.time, "clock_gettime_ns", return_value=now):
            result = P.history(path, 2, 4)
        self.assertEqual([item["seq"] for item in result], [2, 3, 4])
        self.assertEqual([item["tick"] for item in result], [2, 3, 4])
        for item in result:
            self.assertEqual(set(item), SUCCESS_KEYS)
            self.assertTrue(item["ok"])
            self.assertEqual(item["rejected"], 2)
            self.assertGreater(item["age_ms"], 300)
            json.dumps(item, allow_nan=False)

    def test_history_max_1024_and_errors(self):
        path = self.ring(1024)
        now = 200_000
        with patch.object(P.time, "clock_gettime_ns", return_value=now):
            result = P.history(path, 1, 1024)
        self.assertEqual(len(result), 1024)
        self.assertEqual(result[0]["seq"], 1)
        self.assertEqual(result[-1]["seq"], 1024)
        for first, last in ((1, 1025), (0, 2), (-1, 1), (3, 2), (True, 2),
                            (1, True), (1, 1024)):
            if first == 1 and last == 1024:
                continue
            with self.assertRaises(ValueError):
                P.history(path, first, last)
        missing_path = self.dir / "missing.bin"
        with self.assertRaises(ValueError):
            P.history(missing_path, 1, 1)
        bad_magic = self.dir / "bad.bin"
        bad_magic.write_bytes(b"\x00" * P.FILE_SIZE)
        with self.assertRaises(ValueError):
            P.history(bad_magic, 1, 1)
        short = self.dir / "short.bin"
        short.write_bytes(path.read_bytes()[:-1])
        with self.assertRaises(ValueError):
            P.history(short, 1, 1)

    def test_history_missing_overwritten_and_bad_stamps(self):
        path = self.ring(4, latest=3)
        with self.assertRaises(ValueError):
            P.history(path, 3, 4)
        path = self.ring(1024, latest=1025)
        with self.assertRaises(ValueError):
            P.history(path, 1, 2)
        path = self.ring(3, latest=3)
        put_slot(path, 2, 102, sample_raw(2), stamp=0)
        with self.assertRaises(ValueError):
            P.history(path, 1, 3)
        put_slot(path, 2, 102, sample_raw(2), stamp=1)
        with self.assertRaises(ValueError):
            P.history(path, 2, 2)
        put_slot(path, 2, 102, sample_raw(2))
        offset = P._slot_offset(2)
        real_pread = os.pread
        calls = {"stamp": 0}

        def fake_pread(fd, size, position):
            if position == offset and size == 8:
                calls["stamp"] += 1
                if calls["stamp"] == 2:
                    return struct.pack("<Q", 0)
            return real_pread(fd, size, position)

        with patch.object(P.os, "pread", side_effect=fake_pread):
            with self.assertRaises(ValueError):
                P.history(path, 2, 2)
        self.assertEqual(calls["stamp"], 2)


if __name__ == "__main__":
    unittest.main()
