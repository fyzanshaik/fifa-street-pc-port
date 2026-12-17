#!/usr/bin/env python3
"""Synthetic offline tests for scripts/restreet-tempo.py; no game or real data."""
import copy
import json
import os
import runpy
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import pitch as P

TEMPO_PATH = SCRIPTS / "restreet-tempo.py"
TEMPO = runpy.run_path(str(TEMPO_PATH))
BASE_NS = 100_000_000_000


def make_sample(seq, mono_ns, *, team=0, slot=0, active=None, candidate=None,
                player=(1.0, 0.0), ball=(0.0, 0.0), positions=None,
                phase=12, paused=0, rejected=0, tick=None, play_ticks=100,
                score=(0, 0), ok=True, player_y=0.0, ball_y=0.0):
    if active is None:
        active = [slot, slot]
    if candidate is None:
        candidate = (team, slot)
    if tick is None:
        tick = seq
    positions = positions or {}
    players = []
    for t in (0, 1):
        for s in range(5):
            if (t, s) in positions:
                x, z = positions[(t, s)]
                y = 0.0
            elif (t, s) == (team, slot):
                x, z = player
                y = player_y
            else:
                x, z = 100.0 + t * 10 + s, 100.0
                y = 0.0
            players.append([s, t, float(x), float(y), float(z)])
    return {
        "ok": ok, "seq": seq, "monotonic_ns": mono_ns, "age_ms": 1.0,
        "rejected": rejected, "tick": tick, "play_ticks": play_ticks,
        "phase": phase, "paused": paused, "clock": 100, "tick_fraction": 0.25,
        "score": list(score), "attempted": [0, 0], "completed": [0, 0],
        "active": list(active), "handler": -1,
        "candidate_team": candidate[0], "candidate_slot": candidate[1],
        "ball": [float(ball[0]), float(ball_y), float(ball[1])],
        "vector32": [0.0, 0.0, 0.0], "players": players,
    }


def at_ms(ms):
    return BASE_NS + int(ms) * 1_000_000


def idle_samples(count=5, step_ms=50, **overrides):
    return [
        make_sample(i + 1, at_ms(i * step_ms), **overrides)
        for i in range(count)
    ]


def run_cli(args, timeout=15):
    return subprocess.run(
        [sys.executable, str(TEMPO_PATH), *args],
        capture_output=True, text=True, timeout=timeout,
    )


def pack_sample(sample):
    players = sample["players"]
    raw = P.SAMPLE_STRUCT.pack(
        sample["tick"], sample["play_ticks"], sample["phase"], sample["paused"],
        sample["clock"], float(sample["tick_fraction"]),
        sample["score"][0], sample["score"][1],
        *sample["attempted"], *sample["completed"], *sample["active"],
        sample["handler"], sample["candidate_team"], sample["candidate_slot"],
        *[float(v) for v in sample["ball"]],
        *[float(v) for v in sample["vector32"]], len(players),
    )
    for row in players:
        raw += P.PLAYER_STRUCT.pack(
            row[0], row[1], float(row[2]), float(row[3]), float(row[4]))
    return raw + b"\x00" * (P.SAMPLE_SIZE - len(raw))


def write_ring(path, samples, latest=None, rejected=0):
    data = bytearray(P.FILE_SIZE)
    for sample in samples:
        seq = sample["seq"]
        offset = P.HEADER_SIZE + (seq % P.SLOT_COUNT) * P.SLOT_SIZE
        struct.pack_into("<QQ", data, offset, seq, sample["monotonic_ns"])
        raw = pack_sample(sample)
        data[offset + 16:offset + 16 + P.SAMPLE_SIZE] = raw
    struct.pack_into(
        "<8sQQ", data, 0, P.MAGIC,
        samples[-1]["seq"] if latest is None else latest, rejected)
    Path(path).write_bytes(data)


class AnalyzeTests(unittest.TestCase):
    def analyze(self, samples, team=0):
        return TEMPO["analyze"](samples, team)

    def test_idle_stationary_episode(self):
        report = self.analyze(idle_samples(10))
        self.assertTrue(report["ok"])
        self.assertFalse(report["insufficient"])
        self.assertEqual(report["samples"], 10)
        self.assertEqual(report["valid_samples"], 10)
        self.assertEqual(report["invalid_samples"], 0)
        self.assertAlmostEqual(report["analyzable_seconds"], 0.45)
        self.assertAlmostEqual(report["stationary_seconds"], 0.45)
        self.assertAlmostEqual(report["stationary_fraction"], 1.0)
        self.assertAlmostEqual(report["longest_stationary_seconds"], 0.45)
        self.assertEqual(report["stationary_episodes"], 1)
        self.assertEqual(report["proxy_episodes"], 1)
        self.assertNotIn("reason", report)
        self.assertIn("proxy", report["proxy_note"].lower())
        self.assertIn("not true possession", report["proxy_note"].lower())

    def test_movement_and_mixed_episodes(self):
        moving = [
            make_sample(i + 1, at_ms(i * 50), player=(1.0 + 0.2 * i, 0.0))
            for i in range(10)
        ]
        report = self.analyze(moving)
        self.assertAlmostEqual(report["analyzable_seconds"], 0.45)
        self.assertAlmostEqual(report["stationary_seconds"], 0.0)
        self.assertAlmostEqual(report["stationary_fraction"], 0.0)
        self.assertAlmostEqual(report["longest_stationary_seconds"], 0.0)
        self.assertEqual(report["stationary_episodes"], 0)
        self.assertEqual(report["proxy_episodes"], 1)

        moving_ball = [
            make_sample(i + 1, at_ms(i * 50), player=(0.0, 0.0),
                        ball=(0.2 * i, 0.0))
            for i in range(10)
        ]
        self.assertEqual(self.analyze(moving_ball)["stationary_episodes"], 0)

        timeline = [
            (1, 0, (1.0, 0.0), (0.0, 0.0)),
            (2, 50, (1.0, 0.0), (0.0, 0.0)),
            (3, 100, (1.0, 0.0), (0.0, 0.0)),
            (4, 150, (1.2, 0.0), (0.2, 0.0)),
            (5, 200, (1.2, 0.0), (0.2, 0.0)),
            (6, 250, (1.2, 0.0), (0.2, 0.0)),
            (7, 300, (1.2, 0.0), (0.2, 0.0)),
        ]
        samples = [
            make_sample(seq, at_ms(ms), player=player, ball=ball)
            for seq, ms, player, ball in timeline
        ]
        mixed = self.analyze(samples)
        self.assertAlmostEqual(mixed["analyzable_seconds"], 0.30)
        self.assertAlmostEqual(mixed["stationary_seconds"], 0.25)
        self.assertAlmostEqual(mixed["stationary_fraction"], 0.833333, places=6)
        self.assertAlmostEqual(mixed["longest_stationary_seconds"], 0.15)
        self.assertEqual(mixed["stationary_episodes"], 2)
        self.assertEqual(mixed["proxy_episodes"], 1)

    def test_gap_breaks_and_exact_150ms_allowed(self):
        samples = [
            make_sample(1, at_ms(0)),
            make_sample(2, at_ms(50)),
            make_sample(3, at_ms(200)),
            make_sample(4, at_ms(351)),
            make_sample(5, at_ms(401)),
        ]
        report = self.analyze(samples)
        self.assertAlmostEqual(report["analyzable_seconds"], 0.25)
        self.assertAlmostEqual(report["longest_stationary_seconds"], 0.20)
        self.assertEqual(report["proxy_episodes"], 2)
        self.assertEqual(report["stationary_episodes"], 2)

    def test_paused_breaks_and_does_not_bridge(self):
        samples = [
            make_sample(1, at_ms(0)),
            make_sample(2, at_ms(50)),
            make_sample(3, at_ms(100), paused=1),
            make_sample(4, at_ms(150)),
            make_sample(5, at_ms(200)),
        ]
        report = self.analyze(samples)
        self.assertAlmostEqual(report["analyzable_seconds"], 0.10)
        self.assertAlmostEqual(report["stationary_seconds"], 0.10)
        self.assertAlmostEqual(report["longest_stationary_seconds"], 0.05)
        self.assertEqual(report["proxy_episodes"], 2)
        self.assertEqual(report["stationary_episodes"], 2)
        self.assertEqual(report["valid_samples"], 5)

    def test_stale_candidate_mismatch_is_ineligible(self):
        stale = idle_samples(4, candidate=(1, 0))
        report = self.analyze(stale)
        self.assertTrue(report["insufficient"])
        self.assertEqual(report["reason"], "no_analyzable_intervals")
        self.assertEqual(report["analyzable_seconds"], 0.0)
        self.assertIsNone(report["stationary_fraction"])
        self.assertIsNone(report["longest_stationary_seconds"])
        self.assertEqual(report["proxy_episodes"], 0)

        missing = idle_samples(4, candidate=(-1, -1))
        self.assertTrue(self.analyze(missing)["insufficient"])

        mixed = [
            make_sample(1, at_ms(0)),
            make_sample(2, at_ms(50)),
            make_sample(3, at_ms(100), candidate=(0, 1)),
            make_sample(4, at_ms(150)),
            make_sample(5, at_ms(200)),
        ]
        report = self.analyze(mixed)
        self.assertAlmostEqual(report["analyzable_seconds"], 0.10)
        self.assertEqual(report["proxy_episodes"], 2)

    def test_interruptions_break_continuity(self):
        def frames(modifier):
            base = idle_samples(3)
            modified = copy.deepcopy(base)
            modifier(modified)
            return modified

        cases = {
            "goal": frames(lambda s: (
                s[1].update(score=[1, 0]), s[2].update(score=[1, 0]))),
            "phase": frames(lambda s: s[1].update(phase=2)),
            "rejected": frames(lambda s: (
                s[1].update(rejected=1), s[2].update(rejected=1))),
            "play_ticks_reset": frames(lambda s: (
                s[0].update(play_ticks=5), s[1].update(play_ticks=4),
                s[2].update(play_ticks=4))),
            "seq_gap": frames(lambda s: s[2].update(seq=4)),
            "seq_regression": frames(lambda s: s[2].update(seq=1)),
            "time_regression": frames(lambda s: s[2].update(monotonic_ns=at_ms(40))),
            "tick_reset": frames(lambda s: (
                s[0].update(tick=10), s[1].update(tick=5), s[2].update(tick=5))),
        }
        for name, samples in cases.items():
            with self.subTest(name=name):
                report = self.analyze(samples)
                if name == "phase":
                    self.assertAlmostEqual(report["analyzable_seconds"], 0.0)
                else:
                    self.assertAlmostEqual(report["analyzable_seconds"], 0.05)
                    self.assertEqual(report["proxy_episodes"], 1)

        changed = [
            make_sample(1, at_ms(0), slot=0, active=[0, 0], candidate=(0, 0)),
            make_sample(2, at_ms(50), slot=1, active=[1, 0], candidate=(0, 1)),
            make_sample(3, at_ms(100), slot=1, active=[1, 0], candidate=(0, 1)),
        ]
        report = self.analyze(changed)
        self.assertAlmostEqual(report["analyzable_seconds"], 0.05)
        self.assertEqual(report["proxy_episodes"], 1)

        missing_seq = [
            make_sample(1, at_ms(0)),
            make_sample(3, at_ms(50)),
            make_sample(4, at_ms(100)),
        ]
        report = self.analyze(missing_seq)
        self.assertAlmostEqual(report["analyzable_seconds"], 0.05)
        self.assertEqual(report["proxy_episodes"], 1)

    def test_bad_data_is_counted_and_breaks_continuity(self):
        def mutate(fn):
            samples = idle_samples(4)
            fn(samples[1])
            return samples

        bad_cases = [
            "not a dict",
            mutate(lambda s: s.clear()),
            mutate(lambda s: s.update(ok=False)),
            mutate(lambda s: s.pop("players")),
            mutate(lambda s: s.update(ball=[float("nan"), 0.0, 0.0])),
            mutate(lambda s: s["players"].append(copy.deepcopy(s["players"][0]))),
            mutate(lambda s: s.update(candidate_team=-1, candidate_slot=5)),
            mutate(lambda s: s.update(paused=True)),
        ]
        for raw in bad_cases:
            samples = idle_samples(4) if isinstance(raw, str) else raw
            if isinstance(raw, str):
                samples[1] = raw
            with self.subTest(raw=repr(raw)[:60]):
                report = self.analyze(samples)
                self.assertAlmostEqual(report["analyzable_seconds"], 0.05)
                self.assertEqual(report["invalid_samples"], 1)
                self.assertEqual(report["valid_samples"], 3)
                self.assertEqual(report["proxy_episodes"], 1)

        report = self.analyze([{"ok": False, "error": "stale_sample"}])
        self.assertTrue(report["insufficient"])
        self.assertEqual(report["reason"], "no_valid_samples")

    def test_planar_thresholds_team_and_insufficient_inputs(self):
        planar = idle_samples(2, player_y=100.0, ball_y=-50.0)
        self.assertFalse(self.analyze(planar)["insufficient"])

        near_edge = idle_samples(2, player=(4.0, 0.0))
        self.assertAlmostEqual(self.analyze(near_edge)["analyzable_seconds"], 0.05)
        too_far = idle_samples(2, player=(4.01, 0.0))
        self.assertTrue(self.analyze(too_far)["insufficient"])

        team_one = idle_samples(3, team=1)
        self.assertFalse(self.analyze(team_one, team=1)["insufficient"])
        self.assertTrue(self.analyze(team_one, team=0)["insufficient"])

        empty = self.analyze([])
        self.assertTrue(empty["insufficient"])
        self.assertEqual(empty["reason"], "no_samples")
        self.assertEqual(empty["analyzable_seconds"], 0.0)
        self.assertIsNone(empty["stationary_fraction"])

        single = self.analyze(idle_samples(1))
        self.assertTrue(single["insufficient"])
        self.assertEqual(single["reason"], "no_analyzable_intervals")


class CliAndRingTests(unittest.TestCase):
    def test_samples_json_array_and_jsonl_path_free(self):
        samples = idle_samples(5)
        with tempfile.TemporaryDirectory(prefix="RESTREET_TEMPO_SENTINEL_") as raw:
            root = Path(raw)
            array_path = root / "samples.json"
            array_path.write_text(json.dumps(samples), encoding="utf-8")
            jsonl_path = root / "samples.jsonl"
            jsonl_path.write_text(
                "".join(json.dumps(item) + "\n" for item in samples),
                encoding="utf-8")
            for flag, path in (("--samples", array_path), ("--samples", jsonl_path)):
                with self.subTest(path=path.name):
                    result = run_cli(["--team", "0", flag, str(path)])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    report = json.loads(result.stdout)
                    self.assertTrue(report["ok"])
                    self.assertAlmostEqual(report["analyzable_seconds"], 0.20)
                    self.assertAlmostEqual(report["longest_stationary_seconds"], 0.20)
                    for forbidden in ("RESTREET_TEMPO_SENTINEL_", raw, "/tmp/", "/Users/"):
                        self.assertNotIn(forbidden, result.stdout)

    def test_bad_cli_inputs_return_path_free_json_errors(self):
        with tempfile.TemporaryDirectory(prefix="RESTREET_TEMPO_SENTINEL_") as raw:
            root = Path(raw)
            broken = root / "broken.json"
            broken.write_text("{not json", encoding="utf-8")
            result = run_cli(["--team", "0", "--samples", str(broken)])
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            self.assertEqual(payload, {"ok": False, "error": "invalid_samples_json"})
            self.assertNotIn(raw, result.stdout + result.stderr)

            missing = root / "missing.json"
            result = run_cli(["--team", "0", "--samples", str(missing)])
            self.assertEqual(json.loads(result.stdout), {"ok": False, "error": "missing_samples"})

            result = run_cli(["--team", "0", "--ring", str(missing)])
            self.assertEqual(json.loads(result.stdout), {"ok": False, "error": "missing_ring"})

            empty = root / "empty.jsonl"
            empty.write_text("", encoding="utf-8")
            result = run_cli(["--team", "1", "--samples", str(empty)])
            self.assertEqual(result.returncode, 0)
            report = json.loads(result.stdout)
            self.assertTrue(report["insufficient"])
            self.assertEqual(report["reason"], "no_samples")

            bad_array = root / "bad.json"
            bad_array.write_text(json.dumps([{"ok": True}, 7]), encoding="utf-8")
            result = run_cli(["--team", "0", "--samples", str(bad_array)])
            self.assertEqual(result.returncode, 0)
            report = json.loads(result.stdout)
            self.assertTrue(report["insufficient"])
            self.assertEqual(report["invalid_samples"], 2)

    def test_cli_argument_validation(self):
        for args in (
            [],
            ["--team", "0"],
            ["--team", "2", "--samples", "x"],
            ["--team", "0", "--ring", "x", "--samples", "y"],
            ["--samples", "x"],
        ):
            with self.subTest(args=args):
                result = run_cli(args, timeout=5)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_offline_ring_reads_latest_span_with_pitch_history(self):
        with tempfile.TemporaryDirectory(prefix="RESTREET_TEMPO_SENTINEL_") as raw:
            root = Path(raw)
            path = root / "pitch.bin"
            samples = idle_samples(5)
            write_ring(path, samples, latest=5)
            result = run_cli(["--team", "0", "--ring", str(path)])
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertAlmostEqual(report["analyzable_seconds"], 0.20)
            self.assertAlmostEqual(report["longest_stationary_seconds"], 0.20)
            self.assertEqual(report["samples"], 5)
            self.assertNotIn(raw, result.stdout + result.stderr)

            empty = root / "empty.bin"
            write_ring(empty, [make_sample(0, at_ms(0))], latest=0)
            result = run_cli(["--team", "0", "--ring", str(empty)])
            self.assertEqual(result.returncode, 0)
            report = json.loads(result.stdout)
            self.assertTrue(report["insufficient"])
            self.assertEqual(report["reason"], "no_samples")

    def test_ring_uses_maximal_latest_1024_slot_span(self):
        with tempfile.TemporaryDirectory(prefix="RESTREET_TEMPO_SENTINEL_") as raw:
            root = Path(raw)
            path = root / "pitch.bin"
            samples = [
                make_sample(seq, at_ms((seq - 7) * 50))
                for seq in range(7, 1031)
            ]
            write_ring(path, samples, latest=1030)
            loaded = TEMPO["read_ring"](str(path))
            self.assertEqual(len(loaded), 1024)
            self.assertEqual(loaded[0]["seq"], 7)
            self.assertEqual(loaded[-1]["seq"], 1030)
            report = TEMPO["analyze"](loaded, 0)
            self.assertAlmostEqual(report["analyzable_seconds"], 1023 * 0.05)
            self.assertEqual(report["proxy_episodes"], 1)


if __name__ == "__main__":
    unittest.main()
