#!/usr/bin/env python3
"""Synthetic offline tests for scripts/restreet-duel.py; no game or private data."""

import contextlib
import importlib.util
import io
import json
import math
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import session as S

_DUEL_PATH = SCRIPTS / "restreet-duel.py"
_spec = importlib.util.spec_from_file_location("restreet_duel_test_subject", str(_DUEL_PATH))
subject = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = subject
_spec.loader.exec_module(subject)

SESSION_ID = "duel-test"
BASE_NS = 10_000_000_000


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)


class FakePitch:
    def __init__(self, samples):
        self.samples = list(samples)
        self.calls = []

    def read(self, path, after=0):
        self.calls.append((path, after))
        if not self.samples:
            raise RuntimeError("unexpected pitch read")
        item = self.samples.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item()
        return dict(item) if isinstance(item, dict) else item


def make_sample(seq=1, tick=None, **overrides):
    if tick is None:
        tick = seq
    players = []
    for team in (0, 1):
        for slot in range(5):
            players.append([slot, team, float(team * 10 + slot), 0.0, 0.0])
    sample = {
        "ok": True, "seq": seq, "monotonic_ns": BASE_NS + seq * 33_000_000,
        "age_ms": 10.0, "rejected": 0, "tick": tick, "play_ticks": seq,
        "phase": 12, "paused": 0, "clock": 48, "tick_fraction": 12.5,
        "score": [0, 0], "attempted": [0, 0], "completed": [0, 0],
        "active": [0, 1], "handler": 0, "candidate_team": -1,
        "candidate_slot": -1, "ball": [0.0, 0.0, 0.0],
        "vector32": [0.0, 0.0, 0.0], "players": players,
    }
    sample.update(overrides)
    return sample


def set_player(sample, team, slot, x, y=0.0, z=0.0):
    for row in sample["players"]:
        if row[0] == slot and row[1] == team:
            row[2], row[3], row[4] = float(x), float(y), float(z)
            return sample
    raise AssertionError("player not found")


def make_act(press=True, release=True, ok=True):
    return {
        "ok": ok, "driver_read": {"press": press, "release": release},
        "press_packet": 1, "release_packet": 2, "hold_elapsed_ms": 160.0,
    }


class DuelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="restreet-duel-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.logs = self.root / "logs"
        self.directory = self.logs / SESSION_ID
        self.directory.mkdir(parents=True)
        self.clock = FakeClock()
        self.addCleanup(patch.stopall)
        patch.object(S, "LOGS_DIR", self.logs).start()
        patch.object(subject, "monotonic", side_effect=self.clock.monotonic).start()
        patch.object(subject, "sleep", side_effect=self.clock.sleep).start()

    def write_meta(self, **overrides):
        now = S.wall_time()
        meta = {
            "session_id": SESSION_ID, "state": "running", "dual": True,
            "telemetry": True, "deadline_unix": now + 600.0,
            "action_deadline_unix": now + 592.0,
            "control_socket": str(self.root / "ctl.sock"),
        }
        meta.update(overrides)
        (self.directory / "session.json").write_text(
            json.dumps(meta), encoding="utf-8")

    def _run(self, **options):
        opts = {
            "samples": [make_sample(i) for i in range(1, 10)],
            "seconds": 1.0, "home_attack": "left", "confirmed": True,
            "flip_z": False, "meta": None, "status_response": None,
            "status_error": None, "pair_response": None, "pair_error": None,
            "pair_hook": None, "pair_advance": 0.16, "policy": None,
        }
        opts.update(options)
        self.clock.now = 0.0
        self.clock.sleeps = []
        self.write_meta(**(opts["meta"] or {}))
        pitch = FakePitch(opts["samples"])
        records = {"sends": [], "pairs": [], "events": []}

        def do_send(socket_path, payload, timeout=3.0):
            records["sends"].append(
                (socket_path, json.loads(json.dumps(payload)), timeout))
            command = payload.get("cmd")
            records["events"].append(command)
            if command == "status":
                if opts["status_error"] is not None:
                    raise opts["status_error"]
                if opts["status_response"] is not None:
                    return dict(opts["status_response"])
                return {"ok": True, "running": True, "dual": True,
                        "state": "running", "actions": 0}
            if command == "pair":
                index = len(records["pairs"])
                records["pairs"].append(json.loads(json.dumps(payload)))
                self.clock.now += opts["pair_advance"]
                if opts["pair_hook"] is not None:
                    opts["pair_hook"](index, payload)
                if opts["pair_error"] is not None:
                    raise opts["pair_error"]
                response = opts["pair_response"]
                if response is None:
                    return {"ok": True, "first": make_act(), "second": make_act()}
                if callable(response):
                    return response(index, payload)
                if isinstance(response, list):
                    return dict(response[min(index, len(response) - 1)])
                return dict(response)
            raise AssertionError("unexpected control command")

        argv = ["--session", SESSION_ID, "--home-attack", opts["home_attack"],
                "--seconds", str(opts["seconds"])]
        if opts["confirmed"]:
            argv.append("--confirmed-play")
        if opts["flip_z"]:
            argv.append("--flip-z")
        args = subject.build_parser().parse_args(argv)
        with patch.object(subject.P, "read", side_effect=pitch.read), \
                patch.object(S, "send_control_request", side_effect=do_send):
            summary = subject.run_duel(args, policy_fn=opts["policy"])
        return summary, records, pitch

    def test_cli_defaults_and_bounds(self):
        parser = subject.build_parser()
        args = parser.parse_args(
            ["--session", "s", "--home-attack", "right", "--confirmed-play"])
        self.assertEqual(args.seconds, 5.0)
        self.assertFalse(args.flip_z)
        self.assertTrue(args.confirmed_play)
        args = parser.parse_args(
            ["--session", "s", "--home-attack", "left", "--seconds", "15",
             "--flip-z", "--confirmed-play"])
        self.assertEqual(args.seconds, 15.0)
        self.assertTrue(args.flip_z)
        for bad in ("0", "15.1", "-1", "nan", "inf"):
            with self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args(
                    ["--session", "s", "--home-attack", "left",
                     "--seconds", bad])
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(["--session", "s", "--confirmed-play"])

    def test_confirmation_required_fails_closed_single_json_summary(self):
        summary, records, pitch = self._run(confirmed=False)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["reason"], "confirmation_required")
        self.assertEqual(summary["commands"], 0)
        self.assertEqual(records["sends"], [])
        self.assertEqual(pitch.calls, [])

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = subject.main(["--session", SESSION_ID, "--home-attack", "left"])
        lines = stdout.getvalue().splitlines()
        self.assertEqual(code, 1)
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertEqual(payload["reason"], "confirmation_required")
        self.assertNotIn(": ", lines[0])

    def test_session_metadata_requirements(self):
        for overrides, reason in (
            ({"state": "exited"}, "session_not_running"),
            ({"dual": False}, "dual_required"),
            ({"dual": None}, "dual_required"),
            ({"telemetry": False}, "telemetry_required"),
        ):
            with self.subTest(overrides=overrides):
                summary, records, pitch = self._run(meta=overrides)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["reason"], reason)
                self.assertEqual(records["sends"], [])
                self.assertEqual(pitch.calls, [])

    def test_status_must_be_running_and_dual(self):
        cases = (
            ({"status_response": {"ok": False, "error": "no"}}, "status_error"),
            ({"status_response": {"ok": True, "running": False, "dual": True}},
             "session_not_running"),
            ({"status_response": {"ok": True, "running": True, "dual": False}},
             "dual_required"),
            ({"status_error": S.SessionError("socket down")}, "input_error"),
        )
        for options, reason in cases:
            with self.subTest(reason=reason):
                summary, records, pitch = self._run(**options)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["reason"], reason)
                self.assertEqual(records["events"], ["status"])
                self.assertEqual(pitch.calls, [])

    def test_metadata_deadline_close_stops_before_input(self):
        summary, records, pitch = self._run(
            meta={"action_deadline_unix": S.wall_time() + 0.01})
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["reason"], "time_budget")
        self.assertEqual(summary["commands"], 0)
        self.assertEqual(records["sends"], [])
        self.assertEqual(pitch.calls, [])

    def test_happy_loop_shares_observation_and_counts_driver_reads(self):
        seen = []

        def policy(team, sample, home_attack, flip_z, step):
            seen.append((team, sample["seq"], step, home_attack, flip_z))
            return {"lx": 0.0, "ly": 0.0, "buttons": ""}

        summary, records, pitch = self._run(policy=policy)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["reason"], "time_budget")
        self.assertEqual(summary["commands"], 5)
        self.assertEqual(summary["cadence_hz"], 5.0)
        self.assertEqual(summary["cadence_ms"], 200.0)
        self.assertEqual(summary["seq"], 5)
        self.assertEqual(summary["score"], [0, 0])
        self.assertEqual(summary["age_ms"], 10.0)
        self.assertEqual(summary["driver_reads"], {
            "pad0": {"press": 5, "release": 5},
            "pad1": {"press": 5, "release": 5},
        })
        self.assertEqual(seen, [
            (0, 1, 0, "left", False), (1, 1, 0, "left", False),
            (0, 2, 1, "left", False), (1, 2, 1, "left", False),
            (0, 3, 2, "left", False), (1, 3, 2, "left", False),
            (0, 4, 3, "left", False), (1, 4, 3, "left", False),
            (0, 5, 4, "left", False), (1, 5, 4, "left", False),
        ])
        self.assertEqual(records["events"], ["status"] + ["pair"] * 5)
        self.assertEqual([call[1] for call in pitch.calls], [0, 1, 2, 3, 4])
        self.assertTrue(all(call[0] == self.directory / S.PITCH_FILE_NAME
                            for call in pitch.calls))
        self.assertEqual(records["sends"][0][2], subject.STATUS_TIMEOUT_SECONDS)
        for _socket, payload, timeout in records["sends"][1:]:
            self.assertEqual(payload["cmd"], "pair")
            self.assertLessEqual(timeout, 1.0)
            self.assertGreaterEqual(timeout, subject.ACTION_RESERVE)
            for side in ("first", "second"):
                action = payload[side]
                self.assertEqual(set(action),
                                 {"lx", "ly", "buttons", "hold_ms"})
                self.assertEqual(action["hold_ms"], 160)
                self.assertIn(action["buttons"], ("", "B"))
                self.assertFalse(any(name in json.dumps(action).lower()
                                     for name in ("start", "guide")))

    def test_real_supervisor_and_pad_transport(self):
        bridge_cls = runpy.run_path(str(SCRIPTS / "test-restreet-pad.py"))["SyntheticBridge"]
        with tempfile.TemporaryDirectory(dir="/tmp") as temp, contextlib.ExitStack() as stack:
            ctl = Path(temp) / "ctl.sock"
            bridge = bridge_cls(Path(temp) / "pad.sock", slot1_status=0)
            bridge.start()
            stack.callback(bridge.stop)
            pad = stack.enter_context(S.create_pad(bridge.path, dual=True))
            game = SimpleNamespace(poll=lambda: None)
            supervisor = S.SessionSupervisor(SESSION_ID, self.directory, "normal", 60,
                                             game, pad=pad, dual=True)
            endpoint = S.ControlEndpoint(ctl, supervisor.handle_control)
            endpoint.start()
            stack.callback(endpoint.close)
            self.write_meta(control_socket=str(ctl))
            stream = FakePitch([make_sample(i) for i in range(1, 6)])
            args = subject.build_parser().parse_args([
                "--session", SESSION_ID, "--seconds", "1",
                "--home-attack", "right", "--confirmed-play"])
            with patch.object(subject.P, "read", side_effect=stream.read):
                summary = subject.run_duel(args)
            self.assertTrue(summary["ok"], summary)
            self.assertEqual(summary["commands"], 5)
            self.assertEqual(bridge.connection_count, 1)
            self.assertEqual(supervisor.status()["actions"], 5)
            for slot in (0, 1):
                self.assertEqual(summary["driver_reads"][f"pad{slot}"],
                                 {"press": 5, "release": 5})
                self.assertFalse(any(bridge.effective_state(slot)[0]))

    def test_driver_read_counts_report_each_pad_stage(self):
        response = {
            "ok": True,
            "first": make_act(True, True),
            "second": make_act(True, False),
        }
        summary, _records, _pitch = self._run(pair_response=response)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["driver_reads"], {
            "pad0": {"press": 5, "release": 5},
            "pad1": {"press": 5, "release": 0},
        })

    def test_stale_and_age_stop_before_input(self):
        cases = (
            ([{"ok": False, "error": "stale_sample", "rejected": 0}], "stale"),
            ([RuntimeError("read failed")], "stale"),
            ([make_sample(seq=1, age_ms=301.0)], "stale"),
        )
        for samples, reason in cases:
            with self.subTest(reason=reason):
                summary, records, _pitch = self._run(samples=samples)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["reason"], reason)
                self.assertEqual(summary["commands"], 0)
                self.assertEqual(records["pairs"], [])

    def test_continuity_and_control_state_stops(self):
        cases = (
            ("rejected_increased", [make_sample(1), make_sample(2, rejected=1)]),
            ("paused", [make_sample(1), make_sample(2, paused=1)]),
            ("score_changed", [make_sample(1), make_sample(2, score=[1, 0])]),
            ("score_changed", [make_sample(1, score=[1, 0]), make_sample(2)]),
            ("stalled_tick", [make_sample(1, tick=7), make_sample(2, tick=7)]),
            ("stalled_tick", [make_sample(1, tick=7), make_sample(2, tick=6)]),
            ("stale", [make_sample(1), make_sample(1, tick=2)]),
        )
        for reason, samples in cases:
            with self.subTest(reason=reason):
                summary, records, _pitch = self._run(samples=samples)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["reason"], reason)
                self.assertEqual(summary["commands"], 1)
                self.assertEqual(len(records["pairs"]), 1)

    def test_rejected_reset_also_fails_closed(self):
        summary, records, _pitch = self._run(
            samples=[make_sample(1, rejected=2), make_sample(2, rejected=1)])
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["reason"], "rejected_changed")
        self.assertEqual(len(records["pairs"]), 1)

    def test_phase_only_phase_12(self):
        summary, records, _pitch = self._run(samples=[make_sample(phase=10)])
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["reason"], "unknown_phase")
        self.assertEqual(records["pairs"], [])
        summary, records, _pitch = self._run(
            samples=[make_sample(1), make_sample(2, phase=10)])
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["reason"], "phase_changed")
        self.assertEqual(len(records["pairs"]), 1)

    def test_malformed_players_and_inactive_slot(self):
        short = make_sample(players=make_sample()["players"][:-1])
        missing = make_sample()
        del missing["players"]
        duplicate = make_sample()
        duplicate["players"][-1] = list(duplicate["players"][0])
        nonfinite = make_sample()
        nonfinite["players"][0][2] = math.nan
        for sample in (short, missing, duplicate, nonfinite):
            with self.subTest(sample=sample):
                summary, records, _pitch = self._run(samples=[sample])
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["reason"], "malformed")
                self.assertEqual(records["pairs"], [])
        for active in ([-1, 1], [0, 99]):
            with self.subTest(active=active):
                summary, records, _pitch = self._run(
                    samples=[make_sample(active=active)])
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["reason"], "inactive_slot")
                self.assertEqual(records["pairs"], [])

    def test_input_errors_fail_closed(self):
        cases = (
            ({"pair_response": {"ok": False, "error": "rejected"}}, 0),
            ({"pair_response": {"ok": True, "first": make_act(ok=False),
                                "second": make_act()}}, 0),
            ({"pair_response": {"ok": True, "first": {"ok": True},
                                "second": make_act()}}, 0),
            ({"pair_response": {"ok": True,
                                "first": {"ok": True,
                                          "driver_read": {"press": 1, "release": True}},
                                "second": make_act()}}, 0),
            ({"pair_error": S.SessionError("peer error")}, 0),
        )
        for options, expected in cases:
            with self.subTest(options=options):
                summary, records, _pitch = self._run(**options)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["reason"], "input_error")
                self.assertEqual(summary["commands"], expected)
                self.assertEqual(summary["seq"], 1)
                self.assertEqual(summary["score"], [0, 0])
                self.assertEqual(len(records["pairs"]), 1)

    def test_delayed_decision_is_discarded_before_send(self):
        def policy(team, sample, home_attack, flip_z, step):
            self.clock.sleep(0.16)
            return {"lx": 1.0, "ly": 0.0}

        summary, records, _pitch = self._run(policy=policy)
        self.assertEqual(summary["reason"], "stale")
        self.assertEqual(records["pairs"], [])

    def test_forbidden_policy_button_is_rejected_before_send(self):
        def policy(team, sample, home_attack, flip_z, step):
            return {"lx": 0.0, "ly": 0.0, "buttons": "Start"}

        summary, records, _pitch = self._run(policy=policy)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["reason"], "input_error")
        self.assertEqual(summary["commands"], 0)
        self.assertEqual(records["pairs"], [])
        self.assertEqual(records["events"], ["status"])

    def test_default_policy_direction_z_flip_and_goal_steering(self):
        sample = make_sample()
        for slot in range(5):
            set_player(sample, 0, slot, 100 + slot, 0, 0)
        set_player(sample, 0, 0, 0, 0, 0)
        sample["active"] = [0, 0]
        sample["ball"] = [10.0, 0.0, 0.0]
        before = json.loads(json.dumps(sample))
        action = subject.choose_action(0, sample, "left", False, 1)
        self.assertEqual(sample, before)
        self.assertAlmostEqual(action["lx"], -1.0)
        self.assertAlmostEqual(action["ly"], 0.0)
        self.assertEqual(action["buttons"], "")

        sample["ball"] = [0.0, 0.0, 10.0]
        self.assertAlmostEqual(
            subject.choose_action(0, sample, "left", False, 1)["ly"], 1.0)
        self.assertAlmostEqual(
            subject.choose_action(0, sample, "left", True, 1)["ly"], -1.0)

        # Active is close to the ball; steering changes only when it is nearest.
        sample["active"] = [0, 0]
        sample["ball"] = [59.0, 0.0, 5.5]
        set_player(sample, 0, 0, 59.0, 0.0, 5.0)
        set_player(sample, 0, 1, 59.0, 0.0, 5.1)
        chase = subject.choose_action(0, sample, "left", False, 1)
        self.assertAlmostEqual(chase["lx"], 0.0)
        self.assertAlmostEqual(chase["ly"], 1.0)
        set_player(sample, 0, 1, 0.0, 0.0, 0.0)
        steer = subject.choose_action(0, sample, "left", False, 1)
        self.assertLess(steer["lx"], 0.0)
        self.assertLess(steer["ly"], 0.0)

        # Team 1 attacks the opposite screen side.
        team1 = make_sample()
        set_player(team1, 1, 0, -59.0, 0.0, 5.0)
        set_player(team1, 1, 1, 0.0, 0.0, 0.0)
        set_player(team1, 1, 2, 1.0, 0.0, 0.0)
        set_player(team1, 1, 3, 2.0, 0.0, 0.0)
        set_player(team1, 1, 4, 3.0, 0.0, 0.0)
        team1["active"] = [0, 0]
        team1["ball"] = [-59.0, 0.0, 5.5]
        action = subject.choose_action(1, team1, "left", False, 1)
        self.assertGreater(action["lx"], 0.0)

    def test_default_policy_occasional_shot_conditions(self):
        sample = make_sample()
        set_player(sample, 0, 0, 55.0, 0.0, 0.0)
        set_player(sample, 0, 1, 0.0, 0.0, 0.0)
        sample["active"] = [0, 0]
        sample["ball"] = [55.0, 0.0, 0.0]
        sample["candidate_team"] = 0
        sample["candidate_slot"] = 0
        shot = subject.choose_action(0, sample, "left", False, 0)
        self.assertEqual(shot["buttons"], "B")
        self.assertEqual(set(shot), {"lx", "ly", "buttons"})
        self.assertEqual(
            subject.choose_action(0, sample, "left", False, 1)["buttons"], "")
        self.assertEqual(
            subject.choose_action(0, sample, "left", False,
                                  subject.SHOT_PERIOD)["buttons"], "B")
        sample["candidate_slot"] = 1
        self.assertEqual(
            subject.choose_action(0, sample, "left", False, 0)["buttons"], "")
        sample["candidate_slot"] = 0
        sample["candidate_team"] = 1
        self.assertEqual(
            subject.choose_action(0, sample, "left", False, 0)["buttons"], "")
        sample["candidate_team"] = 0
        set_player(sample, 0, 0, 20.0, 0.0, 0.0)
        sample["ball"] = [20.0, 0.0, 0.0]
        self.assertEqual(
            subject.choose_action(0, sample, "left", False, 0)["buttons"], "")
        set_player(sample, 0, 0, 55.0, 0.0, 0.0)
        sample["ball"] = [40.0, 0.0, 0.0]
        self.assertEqual(
            subject.choose_action(0, sample, "left", False, 0)["buttons"], "")


if __name__ == "__main__":
    unittest.main()
