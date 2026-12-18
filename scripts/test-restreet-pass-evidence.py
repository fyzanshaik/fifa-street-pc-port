#!/usr/bin/env python3
"""Synthetic offline tests for restreet_env.pass_evidence."""

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from restreet_env import pass_evidence as P

SENT = 5_000_000_000
TRAJECTORY = {"team": 0, "sent_ns": SENT}
PACKETS = dict(TRAJECTORY, press_packet=10, release_packet=11)
MISSING = object()


def snap(seq=10, ns=SENT - 100_000_000, **changes):
    data = {
        "ok": True,
        "seq": seq,
        "monotonic_ns": ns,
        "rejected": 0,
        "tick": 1000 + seq,
        "play_ticks": 1,
        "phase": 2,
        "paused": 0,
        "clock": -15,
        "tick_fraction": 48.0,
        "score": [0, 0],
        "attempted": [3, 2],
        "completed": [2, 1],
        "active": [0, 0],
        "handler": 9,
        "candidate_team": 0,
        "candidate_slot": 0,
        "ball": [100.0, 100.0, 0.0],
        "vector32": [0.0, 0.0, 0.0],
        "players": [
            [0, 0, 100.0, 100.0, 0.0],
            [1, 0, 200.0, 100.0, 0.0],
            [2, 0, 420.0, 100.0, 0.0],
            [3, 0, 600.0, 100.0, 0.0],
            [0, 1, 900.0, 100.0, 0.0],
        ],
    }
    data.update(changes)
    return data


def happy(kickoff=False):
    pre = snap(
        10, SENT - 100_000_000,
        phase=1 if kickoff else 2,
        candidate_team=-1 if kickoff else 0,
        candidate_slot=-1 if kickoff else 0,
    )
    first = snap(
        11, SENT + 200_000_000, attempted=[4, 2], active=[2, 0],
        ball=[220.0, 100.0, 0.0], vector32=[400.0, 0.0, 0.0],
    )
    candidate = snap(
        12, SENT + 400_000_000, attempted=[4, 2], active=[2, 0],
        ball=[420.0, 100.0, 0.0], candidate_slot=2,
    )
    done = snap(
        13, SENT + 600_000_000, attempted=[4, 2], completed=[3, 1],
        active=[2, 0], ball=[420.0, 100.0, 0.0], candidate_slot=2,
    )
    return [pre, first, candidate, done]


class PassEvidenceTests(unittest.TestCase):
    def assert_fail(self, samples, reason, **options):
        result = P.evaluate(samples, **dict(PACKETS, **options))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], reason)
        return result

    def assert_trajectory_fail(self, samples, reason, **options):
        result = P.evaluate_trajectory(samples, **dict(TRAJECTORY, **options))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], reason)
        return result

    def test_normal_pass_evidence_summary(self):
        result = P.evaluate(happy(), **PACKETS)
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "ok")
        self.assertEqual(result["samples"], 4)
        self.assertEqual(result["actor"], 0)
        self.assertEqual(result["receiver"], 2)
        self.assertEqual(result["pre_delay_ns"], 100_000_000)
        self.assertEqual(result["elapsed_ns"], 600_000_000)
        self.assertEqual(result["attempted_delta"], 1)
        self.assertEqual(result["completed_delta"], 1)
        self.assertEqual(result["ball_move"], 320.0)
        self.assertEqual(result["candidate_delay_ns"], 400_000_000)
        self.assertEqual(result["completion_delay_ns"], 200_000_000)

    def test_packetless_trajectory_matches_evidence_shape(self):
        strict = P.evaluate(happy(), **PACKETS)
        trajectory = P.evaluate_trajectory(happy(), **TRAJECTORY)
        self.assertTrue(trajectory["ok"])
        self.assertEqual(trajectory["reason"], "ok")
        self.assertEqual(trajectory, strict)
        self.assertEqual(set(trajectory), set(strict))
        for key in ("press_packet", "release_packet", "driver_read"):
            self.assertNotIn(key, trajectory)

    def test_packetless_argument_validation(self):
        samples = happy()
        for value in (True, 2, -1, 0.0):
            self.assert_trajectory_fail(samples, "bad_team", team=value)
        for value in (True, 1.0, -1):
            self.assert_trajectory_fail(samples, "bad_sent_ns", sent_ns=value)
        self.assert_trajectory_fail([], "no_samples")
        self.assert_trajectory_fail(42, "bad_samples")

    def test_strict_evaluate_requires_press_and_release_packets(self):
        samples = happy()
        with self.assertRaises(TypeError):
            P.evaluate(samples, team=0, sent_ns=SENT)
        with self.assertRaises(TypeError):
            P.evaluate(samples, team=0, sent_ns=SENT, press_packet=10)
        with self.assertRaises(TypeError):
            P.evaluate(samples, team=0, sent_ns=SENT, release_packet=11)
        self.assert_fail(samples, "bad_packets", press_packet=None)
        self.assert_fail(samples, "bad_packets", release_packet=None)

    def test_phase_change_unset_candidate_and_late_completion(self):
        samples = happy(kickoff=True)
        result = P.evaluate(samples, **PACKETS)
        self.assertTrue(result["ok"])
        self.assertEqual(result["receiver"], 2)
        self.assertEqual(result["completion_delay_ns"], 200_000_000)

    def test_completion_before_candidate_is_still_evidence(self):
        samples = happy()
        samples[1]["completed"] = [3, 1]
        samples[2]["completed"] = [3, 1]
        result = P.evaluate(samples, **PACKETS)
        self.assertTrue(result["ok"])
        self.assertLess(result["completion_delay_ns"], 0)

    def test_ignores_unrelated_samples_after_evidence(self):
        samples = happy()
        samples += [{"ok": False}, snap(99, SENT + 900_000_000, score=[4, 0])]
        result = P.evaluate(samples, **PACKETS)
        self.assertTrue(result["ok"])
        self.assertEqual(result["samples"], 4)

    def test_handler_is_not_treated_as_owner(self):
        samples = happy()
        for item, value in zip(samples, (4, 4, 4, 4)):
            item["handler"] = value
        self.assertTrue(P.evaluate(samples, **PACKETS)["ok"])
        samples[1]["handler"] = -1
        samples[2]["handler"] = 123
        self.assertTrue(P.evaluate(samples, **PACKETS)["ok"])

    def test_clock_seconds_and_phase_values_are_ignored(self):
        samples = happy()
        samples[0].update(clock=10, tick_fraction=10.0, phase=-5)
        samples[1].update(clock=-100, tick_fraction=1.0, phase=99)
        samples[2].update(clock=0, tick_fraction=0.0, phase=-1)
        samples[3].update(clock=50, tick_fraction=-3.5, phase=4)
        self.assertTrue(P.evaluate(samples, **PACKETS)["ok"])

    def test_tuple_input_and_exact_window_boundary(self):
        samples = happy()
        samples[3]["monotonic_ns"] = SENT + P.MAX_WINDOW_NS
        self.assertTrue(P.evaluate(tuple(samples), **PACKETS)["ok"])

    def test_bad_arguments(self):
        samples = happy()
        for value in (True, 2, -1, 0.0):
            self.assert_fail(samples, "bad_team", team=value)
        for value in (True, 1.0, -1):
            self.assert_fail(samples, "bad_sent_ns", sent_ns=value)
        for press, release in ((1, 1), (2, 1), (True, 2), (1, True), (-1, 0), (1, 2.0)):
            self.assert_fail(samples, "bad_packets", press_packet=press, release_packet=release)
        self.assert_fail([], "no_samples")
        self.assert_fail(42, "bad_samples")

    def test_malformed_samples(self):
        cases = [
            ("not dict", 42, "malformed_sample"),
            ("missing", MISSING, "malformed_sample"),
            ("ok false", {"ok": False}, "sample_not_ok"),
            ("ok int", {"ok": 1}, "malformed_sample"),
            ("paused true", {"paused": 1}, "paused"),
            ("paused two", {"paused": 2}, "malformed_sample"),
            ("paused bool", {"paused": True}, "malformed_sample"),
            ("seq bool", {"seq": True}, "malformed_sample"),
            ("seq negative", {"seq": -1}, "malformed_sample"),
            ("seq float", {"seq": 1.0}, "malformed_sample"),
            ("time bool", {"monotonic_ns": False}, "malformed_sample"),
            ("time negative", {"monotonic_ns": -1}, "malformed_sample"),
            ("time float", {"monotonic_ns": 1.0}, "malformed_sample"),
            ("rejected negative", {"rejected": -1}, "malformed_sample"),
            ("rejected bool", {"rejected": True}, "malformed_sample"),
            ("rejected float", {"rejected": 0.0}, "malformed_sample"),
            ("tick bool", {"tick": True}, "malformed_sample"),
            ("tick float", {"tick": 1.0}, "malformed_sample"),
            ("play_ticks float", {"play_ticks": 1.5}, "malformed_sample"),
            ("phase float", {"phase": 2.0}, "malformed_sample"),
            ("phase none", {"phase": None}, "malformed_sample"),
            ("clock float", {"clock": 1.0}, "malformed_sample"),
            ("clock bool", {"clock": True}, "malformed_sample"),
            ("tick_fraction nan", {"tick_fraction": float("nan")}, "malformed_sample"),
            ("tick_fraction bool", {"tick_fraction": True}, "malformed_sample"),
            ("handler float", {"handler": 1.0}, "malformed_sample"),
            ("score short", {"score": [0]}, "malformed_sample"),
            ("score bool", {"score": [0, True]}, "malformed_sample"),
            ("score negative", {"score": [-1, 0]}, "malformed_sample"),
            ("attempted type", {"attempted": 0}, "malformed_sample"),
            ("attempted negative", {"attempted": [-1, 0]}, "malformed_sample"),
            ("completed len", {"completed": [0, 0, 0]}, "malformed_sample"),
            ("active short", {"active": [0]}, "malformed_sample"),
            ("active too small", {"active": [-2, 0]}, "malformed_sample"),
            ("active bool", {"active": [True, 0]}, "malformed_sample"),
            ("candidate split", {"candidate_team": 0, "candidate_slot": -1}, "malformed_sample"),
            ("candidate team", {"candidate_team": 2, "candidate_slot": 0}, "malformed_sample"),
            ("candidate slot", {"candidate_team": 0, "candidate_slot": -2}, "malformed_sample"),
            ("candidate float", {"candidate_team": 0.0, "candidate_slot": 0}, "malformed_sample"),
            ("ball short", {"ball": [0, 0]}, "malformed_sample"),
            ("ball nan", {"ball": [0, float("nan"), 0]}, "malformed_sample"),
            ("vector32 bool", {"vector32": [True, 0, 0]}, "malformed_sample"),
            ("players type", {"players": 0}, "malformed_sample"),
            ("player row", {"players": [[0, 0, 1, 2]]}, "malformed_sample"),
            ("player team", {"players": [[0, 2, 1, 2, 3]]}, "malformed_sample"),
            ("player slot", {"players": [[True, 0, 1, 2, 3]]}, "malformed_sample"),
            ("players duplicate", {"players": [[0, 0, 1, 2, 3], [0, 0, 4, 5, 6]]}, "malformed_sample"),
        ]
        for label, changes, reason in cases:
            with self.subTest(label):
                samples = happy()
                if changes is MISSING:
                    samples[1] = {"ok": True}
                elif isinstance(changes, dict):
                    samples[1] = copy.deepcopy(dict(snap(), **changes))
                else:
                    samples[1] = changes
                self.assert_fail(samples, reason)

    def test_sequence_time_and_reset_confounds(self):
        cases = [
            ("seq gap", lambda s: s[2].update(seq=14), "seq_gap"),
            ("seq reset", lambda s: s[2].update(seq=11), "seq_reset"),
            ("time equal", lambda s: s[2].update(monotonic_ns=s[1]["monotonic_ns"]), "time_not_increasing"),
            ("time backwards", lambda s: s[2].update(monotonic_ns=s[1]["monotonic_ns"] - 1), "time_not_increasing"),
            ("rejected increased", lambda s: s[2].update(rejected=1), "rejected_changed"),
            ("rejected reset", lambda s: s[0].update(rejected=1), "rejected_changed"),
            ("tick reset", lambda s: s[2].update(tick=s[1]["tick"] - 1), "reset_tick"),
            ("attempted reset", lambda s: s[2].update(attempted=[3, 2]), "reset_counters"),
            ("completed reset", lambda s: s[3].update(completed=[1, 1]), "reset_counters"),
            ("counter reset", lambda s: s[2].update(play_ticks=0), "play_clock_reset"),
            ("score changed", lambda s: s[2].update(score=[1, 0]), "score_changed"),
            ("paused", lambda s: s[2].update(paused=1), "paused"),
        ]
        for label, mutate, reason in cases:
            with self.subTest(label):
                samples = happy()
                mutate(samples)
                self.assert_fail(samples, reason)

    def test_precondition_confounds_and_3d_distance(self):
        self.assert_fail(happy()[1:], "no_pre_sample")
        samples = happy()
        samples[0]["monotonic_ns"] = SENT - P.MAX_PRE_NS - 1
        self.assert_fail(samples, "pre_stale")
        samples = happy()
        samples[0]["active"] = [-1, 0]
        self.assert_fail(samples, "no_active")
        samples = happy()
        samples[0]["active"] = [4, 0]
        self.assert_fail(samples, "active_not_on_team")
        samples = happy()
        samples[0]["ball"] = [100.0, 100.0, P.NEAR_BALL + 0.01]
        self.assert_fail(samples, "actor_far_from_ball")
        samples = happy()
        samples[0]["ball"] = [100.0, 100.0, P.NEAR_BALL]
        self.assertTrue(P.evaluate(samples, **PACKETS)["ok"])
        samples = happy(kickoff=True)
        samples[0]["candidate_team"], samples[0]["candidate_slot"] = 1, 0
        self.assertTrue(P.evaluate(samples, **PACKETS)["ok"])

    def test_post_send_candidate_transition_required(self):
        samples = happy()
        for item in samples:
            item["candidate_team"], item["candidate_slot"] = 0, 2
        self.assert_fail(samples, "no_receiver_candidate")

        samples = happy()
        samples[0]["candidate_team"], samples[0]["candidate_slot"] = 0, 2
        samples[1]["candidate_team"], samples[1]["candidate_slot"] = 0, 0
        self.assertTrue(P.evaluate(samples, **PACKETS)["ok"])

        samples = happy(kickoff=True)
        samples[1]["candidate_team"], samples[1]["candidate_slot"] = -1, -1
        self.assertTrue(P.evaluate(samples, **PACKETS)["ok"])

        samples = happy()
        samples[0]["candidate_team"], samples[0]["candidate_slot"] = 1, 0
        samples[1]["candidate_team"], samples[1]["candidate_slot"] = 1, 0
        self.assert_fail(samples, "no_receiver_candidate")

    def test_missing_or_delayed_evidence(self):
        self.assert_fail(happy()[:1], "no_post_sample")
        samples = happy()
        for item in samples[1:]:
            item["attempted"], item["completed"] = [3, 2], [2, 1]
        self.assert_fail(samples, "no_attempt")
        samples = happy()
        samples[3]["completed"] = [2, 1]
        self.assert_fail(samples, "no_completion")
        samples = happy()
        for item in samples[1:]:
            item["ball"], item["vector32"] = [100.0, 100.0, 0.0], [10.0, 0.0, 0.0]
        self.assert_fail(samples, "no_ball_move")
        samples = happy()
        for item in samples[1:]:
            item["ball"] = [100.0, 100.0, P.MIN_BALL_MOVE - 0.01]
        self.assert_fail(samples, "no_ball_move")
        samples = happy()
        for item in samples[1:]:
            item["ball"] = [100.0, 100.0, P.MIN_BALL_MOVE]
        self.assert_fail(samples, "receiver_too_far")
        samples[-1]["players"][2][2:] = [100.0, 100.0, 0.0]
        self.assertTrue(P.evaluate(samples, **PACKETS)["ok"])
        samples = happy()
        for item in samples[1:]:
            item["candidate_team"], item["candidate_slot"] = 0, 0
        self.assert_fail(samples, "no_receiver_candidate")

    def test_counter_confounds(self):
        cases = [
            ("multiple attempts", lambda s: s[2].update(attempted=[5, 2]), "multiple_attempts"),
            ("multiple completions", lambda s: s[3].update(completed=[4, 1]), "multiple_completions"),
            ("completion first", lambda s: s[1].update(attempted=[3, 2], completed=[3, 1]), "completion_before_attempt"),
            ("other attempted", lambda s: s[1].update(attempted=[4, 3]), "other_team_counter"),
            ("other completed", lambda s: s[3].update(completed=[3, 2]), "other_team_counter"),
        ]
        for label, mutate, reason in cases:
            with self.subTest(label):
                samples = happy()
                mutate(samples)
                self.assert_fail(samples, reason)
        old_pre = snap(9, SENT - 300_000_000)
        pre = snap(10, SENT - 100_000_000, attempted=[4, 2], completed=[3, 1])
        posts = happy()[1:]
        for item in posts:
            item["completed"] = [3, 1]
        self.assert_fail([old_pre, pre] + posts, "no_attempt")

    def test_impossible_completed_counters_rejected_in_both_apis(self):
        def middle_team_one(samples):
            samples[2]["completed"] = [2, 3]

        def late_team_zero(samples):
            samples[3]["completed"] = [5, 1]

        cases = [
            ("anchor team zero", lambda s: s[0].update(completed=[4, 2])),
            ("middle team one", middle_team_one),
            ("late team zero", late_team_zero),
        ]
        for label, mutate in cases:
            with self.subTest(label):
                samples = happy()
                mutate(samples)
                self.assert_fail(samples, "completed_exceeds_attempted")
                self.assert_trajectory_fail(samples, "completed_exceeds_attempted")

    def test_huge_integer_numeric_fields_are_malformed(self):
        huge = 10 ** 400

        def player_coordinate(samples):
            samples[1]["players"][0][2] = huge

        cases = [
            ("tick fraction", lambda s: s[1].update(tick_fraction=huge)),
            ("negative tick fraction", lambda s: s[0].update(tick_fraction=-huge)),
            ("ball coordinate", lambda s: s[0].update(ball=[-huge, 100.0, 0.0])),
            ("vector coordinate", lambda s: s[1].update(vector32=[0.0, huge, 0.0])),
            ("player coordinate", player_coordinate),
        ]
        for label, mutate in cases:
            with self.subTest(label):
                samples = happy()
                mutate(samples)
                self.assert_fail(samples, "malformed_sample")
                self.assert_trajectory_fail(samples, "malformed_sample")

    def test_candidate_and_active_switch_confounds(self):
        samples = happy()
        samples[2]["candidate_team"] = 1
        self.assert_fail(samples, "opponent_candidate")
        samples = happy()
        samples[2]["candidate_slot"] = 7
        self.assert_fail(samples, "candidate_player_missing")
        samples = happy()
        for item in samples[1:]:
            item["active"] = [1, 0]
            if item is not samples[1]:
                item["candidate_slot"] = 2
        self.assert_fail(samples, "no_active_switch")
        samples = happy()
        samples[1]["active"] = [1, 0]
        samples[2]["active"] = [2, 0]
        samples[3]["active"] = [2, 0]
        samples[2]["candidate_slot"] = 2
        samples[3]["candidate_slot"] = 2
        self.assert_fail(samples, "active_switch_confound")
        samples = happy()
        samples[1]["active"] = [7, 0]
        self.assert_fail(samples, "active_not_on_team")
        samples = happy()
        for item in samples[1:]:
            item["active"] = [-1, 0]
        self.assert_fail(samples, "no_active_switch")

    def test_window_timeout(self):
        samples = happy()
        samples[3]["monotonic_ns"] = SENT + P.MAX_WINDOW_NS + 1
        self.assert_fail(samples, "timeout")
        samples = happy()
        samples[2]["monotonic_ns"] = SENT + 4_900_000_000
        samples[3]["monotonic_ns"] = SENT + 5_100_000_000
        self.assert_fail(samples, "timeout")


if __name__ == "__main__":
    unittest.main()
