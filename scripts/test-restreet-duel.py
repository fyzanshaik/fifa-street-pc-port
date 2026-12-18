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


def make_pass_sample(seq=1):
    sample = make_sample(seq=seq)
    sample["active"] = [0, 0]
    set_player(sample, 0, 0, 0.0)
    set_player(sample, 0, 1, 10.0)
    for slot in range(2, 5):
        set_player(sample, 0, slot, 50 + slot, 20)
    set_player(sample, 1, 0, 2.0)
    for slot in range(1, 5):
        set_player(sample, 1, slot, 40 + slot, 20)
    sample["ball"] = [0.0, 0.0, 0.0]
    return sample


def make_shot_sample(seq=1):
    sample = make_sample(seq=seq)
    sample["active"] = [0, 0]
    set_player(sample, 0, 0, 55.0)
    set_player(sample, 0, 1, 0.0)
    sample["ball"] = [55.0, 0.0, 0.0]
    sample["candidate_team"] = 0
    sample["candidate_slot"] = 0
    return sample


def make_tackle_sample(seq=1):
    sample = make_sample(seq=seq)
    sample["active"] = [0, 0]
    sample["candidate_team"] = 1
    sample["candidate_slot"] = 0
    set_player(sample, 0, 0, 0.0)
    for slot in range(1, 5):
        set_player(sample, 0, slot, 50 + slot, 20)
    set_player(sample, 1, 0, 1.0)
    for slot in range(1, 5):
        set_player(sample, 1, slot, 40 + slot, 20)
    sample["ball"] = [1.5, 0.0, 0.0]
    return sample


def make_keeper_sample(seq=1, team=0, home_attack="left", **overrides):
    sample = make_sample(seq=seq)
    attack_x = (1.0 if home_attack == "left" else -1.0) * (
        1.0 if team == 0 else -1.0)
    keeper_x = -attack_x * subject.GOAL_X + attack_x * 16.0
    keeper_slot, target_slot = 3, 1
    for slot in range(5):
        set_player(sample, team, slot,
                   keeper_x - attack_x * (40 + slot), 0.0, 30.0 + slot)
        set_player(sample, 1 - team, slot,
                   keeper_x + attack_x * (80 + slot), 0.0, 30.0 + slot)
    set_player(sample, team, keeper_slot, keeper_x, 0.0, 0.0)
    set_player(sample, team, target_slot,
               keeper_x + attack_x * 34.0, 0.0, 0.0)
    set_player(sample, 1 - team, 0,
               keeper_x + attack_x * 10.0, 0.0, 0.0)
    sample["active"][team] = keeper_slot
    sample["handler"] = keeper_slot
    sample["candidate_team"] = team
    sample["candidate_slot"] = keeper_slot
    sample["ball"] = [keeper_x, 4.0, 0.0]
    sample.update(overrides)
    return sample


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
            "continuous": False, "stream_response": None,
            "stream_error": None, "stream_advance": 0.066,
            "release_error": None, "release_response": None,
        }
        opts.update(options)
        self.clock.now = 0.0
        self.clock.sleeps = []
        self.write_meta(**(opts["meta"] or {}))
        pitch = FakePitch(opts["samples"])
        records = {"sends": [], "pairs": [], "streams": [], "releases": [],
                   "events": []}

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
            if command == "stream_pair":
                index = len(records["streams"])
                records["streams"].append(json.loads(json.dumps(payload)))
                self.clock.now += opts["stream_advance"]
                if opts["stream_error"] is not None:
                    raise opts["stream_error"]
                response = opts["stream_response"]
                if response is None:
                    ttl = payload.get("ttl_ms", 350)
                    return {
                        "ok": True,
                        "first": {"ack_packet": 1, "packet": 2,
                                  "ttl_ms": ttl},
                        "second": {"ack_packet": 3, "packet": 4,
                                   "ttl_ms": ttl},
                    }
                if callable(response):
                    return response(index, payload)
                if isinstance(response, list):
                    return dict(response[min(index, len(response) - 1)])
                return dict(response)
            if command == "release_all":
                records["releases"].append(json.loads(json.dumps(payload)))
                if opts["release_error"] is not None:
                    raise opts["release_error"]
                response = opts["release_response"]
                if response is None:
                    return {
                        "ok": True,
                        "first": {"ok": True, "driver_read": True},
                        "second": {"ok": True, "driver_read": True},
                    }
                if callable(response):
                    return response()
                return dict(response)
            raise AssertionError("unexpected control command")

        argv = ["--session", SESSION_ID, "--home-attack", opts["home_attack"],
                "--seconds", str(opts["seconds"])]
        if opts["confirmed"]:
            argv.append("--confirmed-play")
        if opts["flip_z"]:
            argv.append("--flip-z")
        if opts["continuous"]:
            argv.append("--continuous")
        if opts.get("keeper_slots") is not None:
            argv.extend(["--keeper-slots", *map(str, opts["keeper_slots"])])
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


    def test_cli_continuous_flag_defaults_off_and_is_opt_in(self):
        parser = subject.build_parser()
        default = parser.parse_args(
            ["--session", "s", "--home-attack", "left", "--confirmed-play"])
        self.assertFalse(default.continuous)
        enabled = parser.parse_args(
            ["--session", "s", "--home-attack", "left", "--confirmed-play",
             "--continuous"])
        self.assertTrue(enabled.continuous)
        self.assertEqual(enabled.seconds, 5.0)

    def test_continuous_streams_leases_and_releases_all_at_end(self):
        def policy(team, sample, home_attack, flip_z, step):
            return {"lx": 0.25, "ly": -0.5, "buttons": "A", "rt": 0.6}

        summary, records, _pitch = self._run(
            continuous=True, policy=policy,
            samples=[make_sample(i) for i in range(1, 20)])
        self.assertTrue(summary["ok"], summary)
        self.assertEqual(summary["reason"], "time_budget")
        self.assertGreater(summary["commands"], 4)
        self.assertAlmostEqual(summary["cadence_hz"], 15.1515, places=2)
        self.assertEqual(records["pairs"], [])
        self.assertEqual(
            records["events"],
            ["status"]
            + ["stream_pair"] * summary["commands"]
            + ["release_all"],
        )
        self.assertEqual(records["releases"], [{"cmd": "release_all"}])
        self.assertEqual(summary["release_all"], {"ok": True, "error": None})
        self.assertEqual(len(records["streams"]), summary["commands"])
        for payload in records["streams"]:
            self.assertEqual(payload["cmd"], "stream_pair")
            self.assertEqual(payload["ttl_ms"], 350)
            self.assertEqual(
                set(payload), {"cmd", "first", "second", "ttl_ms"})
            for side in ("first", "second"):
                action = payload[side]
                self.assertEqual(
                    set(action),
                    {"lx", "ly", "buttons", "rt", "hold_ms"})
                self.assertEqual(action["hold_ms"], 350)
                self.assertEqual(action["buttons"], "A")
                self.assertEqual(action["rt"], 0.6)
        for _socket, payload, timeout in records["sends"]:
            if payload.get("cmd") == "stream_pair":
                self.assertGreater(timeout, 0)
                self.assertLessEqual(timeout, subject.PAIR_TIMEOUT_SECONDS)

    def test_continuous_always_releases_all_on_stop_conditions(self):
        cases = (
            ("phase_changed", [make_sample(1), make_sample(2, phase=10)], 1),
            ("paused", [make_sample(1), make_sample(2, paused=1)], 1),
            ("score_changed",
             [make_sample(1), make_sample(2, score=[1, 0])], 1),
            ("stale", [{"ok": False, "error": "stale_sample"}], 0),
            ("stale", [RuntimeError("read failed")], 0),
        )
        for reason, samples, commands in cases:
            with self.subTest(reason=reason, samples=samples):
                summary, records, _pitch = self._run(
                    continuous=True, samples=samples,
                    policy=lambda *a: {"lx": 0.0, "ly": 0.0})
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["reason"], reason)
                self.assertEqual(summary["commands"], commands)
                self.assertEqual(len(records["streams"]), commands)
                self.assertEqual(records["releases"], [{"cmd": "release_all"}])
                self.assertEqual(records["events"][-1], "release_all")
                self.assertEqual(records["events"].count("release_all"), 1)

    def test_continuous_stream_errors_still_release_all(self):
        summary, records, _pitch = self._run(
            continuous=True, stream_error=S.SessionError("peer error"))
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["reason"], "input_error")
        self.assertEqual(len(records["streams"]), 1)
        self.assertEqual(records["releases"], [{"cmd": "release_all"}])
        self.assertEqual(records["events"], ["status", "stream_pair",
                                             "release_all"])

        summary, records, _pitch = self._run(
            continuous=True,
            stream_response={
                "ok": True,
                "first": {"ack_packet": 1},
                "second": {"ack_packet": 2},
            })
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["reason"], "input_error")
        self.assertEqual(len(records["streams"]), 1)
        self.assertEqual(records["releases"], [{"cmd": "release_all"}])

    def test_stream_response_evidence_validation(self):
        good = {
            "ok": True,
            "first": {"ack_packet": 1, "packet": 2, "ttl_ms": 350},
            "second": {"ack_packet": 3, "packet": 4, "ttl_ms": 350},
        }
        self.assertTrue(subject._check_stream_response(good, 350))
        cases = (
            None,
            {"ok": False, "first": good["first"], "second": good["second"]},
            {"ok": True, "error": "partial", **{k: good[k] for k in ("first", "second")}},
            {"ok": True, "first": None, "second": good["second"]},
            {"ok": True, "first": {"packet": 2, "ttl_ms": 350},
             "second": good["second"]},
            {"ok": True, "first": {"ack_packet": 1, "ttl_ms": 350},
             "second": good["second"]},
            {"ok": True, "first": {"ack_packet": None, "packet": 2, "ttl_ms": 350},
             "second": good["second"]},
            {"ok": True, "first": {"ack_packet": 1, "packet": None, "ttl_ms": 350},
             "second": good["second"]},
            {"ok": True, "first": {"ack_packet": True, "packet": 2, "ttl_ms": 350},
             "second": good["second"]},
            {"ok": True, "first": {"ack_packet": 1, "packet": -1, "ttl_ms": 350},
             "second": good["second"]},
            {"ok": True, "first": {"ack_packet": 1, "packet": 2.0, "ttl_ms": 350},
             "second": good["second"]},
            {"ok": True, "first": {"ack_packet": 1, "packet": 2},
             "second": good["second"]},
            {"ok": True, "first": {"ack_packet": 1, "packet": 2, "ttl_ms": 349},
             "second": good["second"]},
            {"ok": True, "first": {"ack_packet": 1, "packet": 2, "ttl_ms": True},
             "second": good["second"]},
        )
        for response in cases:
            with self.subTest(response=response):
                self.assertFalse(subject._check_stream_response(response, 350))

    def test_continuous_release_all_failures_surface_and_fail(self):
        cases = (
            ("exception", {"release_error": S.SessionError("peer error")}),
            ("failed",
             {"release_response": {"ok": False, "error": "release failed"}}),
            ("invalid", {"release_response": {}}),
            ("missing", {"release_response": lambda: None}),
        )
        for label, options in cases:
            with self.subTest(label=label):
                summary, records, _pitch = self._run(
                    continuous=True,
                    samples=[make_sample(i) for i in range(1, 20)],
                    policy=lambda *a: {"lx": 0.0, "ly": 0.0},
                    **options)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["reason"], "release_failed")
                self.assertFalse(summary["release_all"]["ok"])
                self.assertTrue(summary["release_all"]["error"])
                self.assertEqual(records["releases"], [{"cmd": "release_all"}])

    def test_continuous_release_all_failure_preserves_prior_reason(self):
        cases = (
            ("input_error",
             {"stream_error": S.SessionError("peer error")},
             {"release_error": S.SessionError("release peer error")}),
            ("paused",
             {"samples": [make_sample(1), make_sample(2, paused=1)],
              "policy": lambda *a: {"lx": 0.0, "ly": 0.0}},
             {"release_response": {"ok": False, "error": "release failed"}}),
        )
        for reason, options, release_options in cases:
            with self.subTest(reason=reason):
                summary, records, _pitch = self._run(
                    continuous=True, **options, **release_options)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["reason"], reason)
                self.assertFalse(summary["release_all"]["ok"])
                self.assertTrue(summary["release_all"]["error"])
                self.assertEqual(records["releases"], [{"cmd": "release_all"}])

    def test_continuous_default_policy_emits_all_actions_end_to_end(self):
        samples = [
            make_sample(seq=1),
            make_pass_sample(seq=2),
            make_shot_sample(seq=3),
            make_tackle_sample(seq=4),
        ]
        summary, records, _pitch = self._run(
            continuous=True, samples=samples)
        self.assertEqual(summary["reason"], "stale")
        self.assertEqual(summary["commands"], 4)
        self.assertEqual(records["releases"], [{"cmd": "release_all"}])
        self.assertEqual(
            records["events"],
            ["status"] + ["stream_pair"] * 4 + ["release_all"])
        buttons = [payload["first"]["buttons"]
                   for payload in records["streams"]]
        self.assertEqual(buttons, ["", "A", "B", "X"])
        triggers = [payload["first"]["rt"]
                    for payload in records["streams"]]
        self.assertEqual(triggers, [0.85, 0.85, 0.85, 0.0])
        for payload in records["streams"]:
            self.assertEqual(payload["ttl_ms"], 350)
            self.assertNotIn("Start", json.dumps(payload))
            self.assertNotIn("Guide", json.dumps(payload))
            self.assertNotIn("release", payload["first"]["buttons"].lower())
            self.assertNotIn("pair", payload)

    def test_continuous_policy_sprint_pass_shot_tackle_conditions(self):
        sprint = subject.choose_continuous_action(
            0, make_sample(), "left", False, 0)
        self.assertEqual(sprint["buttons"], "")
        self.assertEqual(sprint["rt"], subject.SPRINT_RT)
        self.assertLessEqual(sprint["rt"], 0.85)
        self.assertLess(sprint["lx"], 0.0)

        chase = make_sample()
        chase["ball"] = [10.0, 0.0, 0.0]
        chase_action = subject.choose_continuous_action(
            0, chase, "left", False, 0)
        self.assertEqual(chase_action["buttons"], "")
        self.assertEqual(chase_action["rt"], subject.SPRINT_RT)
        self.assertLess(chase_action["lx"], 0.0)

        pass_action = subject.choose_continuous_action(
            0, make_pass_sample(), "left", False, 0)
        self.assertEqual(pass_action["buttons"], "A")
        self.assertEqual(pass_action["rt"], subject.SPRINT_RT)

        shot_action = subject.choose_continuous_action(
            0, make_shot_sample(), "left", False, 0)
        self.assertEqual(shot_action["buttons"], "B")
        self.assertEqual(shot_action["rt"], subject.SPRINT_RT)

        tackle_action = subject.choose_continuous_action(
            0, make_tackle_sample(), "left", False, 0)
        self.assertEqual(tackle_action["buttons"], "X")
        self.assertEqual(tackle_action["rt"], 0.0)

    def test_keeper_distribution_pulses_a_beyond_old_range(self):
        sample = make_keeper_sample()
        before = json.loads(json.dumps(sample))
        first = subject.choose_continuous_action(
            0, sample, "left", False, 0)
        gap = subject.choose_continuous_action(
            0, sample, "left", False, 1)
        retry = subject.choose_continuous_action(
            0, sample, "left", False, 2)
        self.assertEqual(sample, before)
        self.assertEqual(set(first), {"lx", "ly", "buttons", "rt"})
        self.assertEqual(first["buttons"], "A")
        self.assertEqual(gap["buttons"], "")
        self.assertEqual(retry["buttons"], "A")
        for action in (first, gap, retry):
            self.assertEqual(action["rt"], 0.0)
            self.assertAlmostEqual(action["lx"], -1.0)
            self.assertAlmostEqual(action["ly"], 0.0)
        self.assertGreater(34.0, subject.PASS_RANGE)
        self.assertLessEqual(34.0, subject.KEEPER_PASS_RANGE)

    def test_keeper_distribution_chooses_nearest_open_forward(self):
        sample = make_keeper_sample()
        set_player(sample, 0, 4, -50.0, 0.0, 0.0)
        set_player(sample, 0, 2, -20.0, 0.0, 0.0)
        set_player(sample, 1, 1, -20.0, 0.0, 2.0)
        set_player(sample, 0, 1, -10.0, 0.0, 12.0)
        set_player(sample, 0, 0, 10.0, 0.0, -12.0)
        action = subject.choose_continuous_action(
            0, sample, "left", False, 0)
        self.assertEqual(action["buttons"], "A")
        self.assertEqual(action["rt"], 0.0)
        norm = math.hypot(34.0, 12.0)
        self.assertAlmostEqual(action["lx"], -34.0 / norm, places=4)
        self.assertAlmostEqual(action["ly"], 12.0 / norm, places=4)
        flipped = subject.choose_continuous_action(
            0, sample, "left", True, 0)
        self.assertAlmostEqual(flipped["lx"], -34.0 / norm, places=4)
        self.assertAlmostEqual(flipped["ly"], -12.0 / norm, places=4)

    def test_keeper_distribution_handles_both_teams_and_directions(self):
        cases = (
            (0, "left", -1.0),
            (0, "right", 1.0),
            (1, "left", 1.0),
            (1, "right", -1.0),
        )
        for team, home_attack, expected_lx in cases:
            with self.subTest(team=team, home_attack=home_attack):
                sample = make_keeper_sample(
                    team=team, home_attack=home_attack)
                action = subject.choose_continuous_action(
                    team, sample, home_attack, False, 0)
                self.assertEqual(action["buttons"], "A")
                self.assertEqual(action["rt"], 0.0)
                self.assertAlmostEqual(action["lx"], expected_lx)
                self.assertAlmostEqual(action["ly"], 0.0)

    def test_keeper_distribution_guards_ambiguous_loose_and_no_target(self):
        not_own_end = make_keeper_sample()
        set_player(not_own_end, 0, 3, 0.0, 0.0, 0.0)
        set_player(not_own_end, 0, 1, 34.0, 0.0, 0.0)
        set_player(not_own_end, 1, 0, 10.0, 0.0, 0.0)
        not_own_end["ball"] = [0.0, 4.0, 0.0]

        behind = make_keeper_sample()
        set_player(behind, 0, 1, -78.0, 0.0, 0.0)

        covered = make_keeper_sample()
        set_player(covered, 1, 0, -10.0, 0.0, 2.0)

        beyond_range = make_keeper_sample()
        set_player(beyond_range, 0, 1, 37.0, 0.0, 0.0)

        loose = make_keeper_sample()
        loose["ball"][0] += 6.0

        cases = []
        for label, update in (
            ("handler", {"handler": 0}),
            ("no_candidate", {"candidate_team": -1, "candidate_slot": -1}),
            ("candidate_team", {"candidate_team": 1}),
            ("candidate_slot", {"candidate_slot": 0}),
        ):
            sample = make_keeper_sample()
            sample.update(update)
            cases.append((label, sample))
        cases.extend((
            ("not_own_end", not_own_end),
            ("ground_ball", make_keeper_sample(ball=[-44.0, 0.0, 0.0])),
            ("high_ball", make_keeper_sample(ball=[-44.0, 10.0, 0.0])),
            ("loose_xz", loose),
            ("no_forward_target", behind),
            ("covered_target", covered),
            ("target_beyond_range", beyond_range),
        ))
        for label, sample in cases:
            with self.subTest(label=label):
                action = subject.choose_continuous_action(
                    0, sample, "left", False, 0)
                self.assertEqual(action["buttons"], "")

    def test_pressured_pass_aims_at_chosen_open_teammate(self):
        sample = make_sample()
        sample["active"] = [0, 0]
        for slot in range(5):
            set_player(sample, 0, slot, -50.0 - slot, 0.0, 20.0)
            set_player(sample, 1, slot, 40.0 + slot, 0.0, 25.0)
        set_player(sample, 0, 0, 0.0, 0.0, 0.0)
        set_player(sample, 0, 1, 10.0, 0.0, 10.0)
        set_player(sample, 1, 0, 2.0, 0.0, 0.0)
        sample["ball"] = [0.0, 0.0, 0.0]
        action = subject.choose_continuous_action(
            0, sample, "left", False, 0)
        self.assertEqual(action["buttons"], "A")
        self.assertEqual(action["rt"], subject.SPRINT_RT)
        norm = math.hypot(10.0, 10.0)
        self.assertAlmostEqual(action["lx"], -10.0 / norm, places=4)
        self.assertAlmostEqual(action["ly"], 10.0 / norm, places=4)
        flipped = subject.choose_continuous_action(
            0, sample, "left", True, 0)
        self.assertAlmostEqual(flipped["lx"], -10.0 / norm, places=4)
        self.assertAlmostEqual(flipped["ly"], -10.0 / norm, places=4)

        no_target = make_sample()
        no_target["active"] = [0, 0]
        for slot in range(5):
            set_player(no_target, 0, slot, -10.0 - slot, 0.0, 0.0)
            set_player(no_target, 1, slot, 40.0 + slot, 0.0, 0.0)
        set_player(no_target, 0, 0, 0.0, 0.0, 0.0)
        set_player(no_target, 1, 0, 2.0, 0.0, 0.0)
        no_target["ball"] = [0.0, 0.0, 0.0]
        fallback = subject.choose_continuous_action(
            0, no_target, "left", False, 0)
        self.assertEqual(fallback["buttons"], "")
        self.assertEqual(fallback["rt"], subject.SPRINT_RT)
        self.assertAlmostEqual(fallback["lx"], -1.0)
        self.assertAlmostEqual(fallback["ly"], 0.0)

    def test_keeper_distribution_preserves_plain_mode_and_buttons(self):
        sample = make_keeper_sample()
        action = subject.choose_action(0, sample, "left", False, 0)
        self.assertEqual(set(action), {"lx", "ly", "buttons"})
        self.assertEqual(action["buttons"], "")
        self.assertEqual(subject.ALLOWED_BUTTONS, ("", "B"))
        self.assertEqual(subject.ALLOWED_STREAM_BUTTONS, ("", "A", "B", "X"))

    def test_continuous_keeper_distribution_streams_off_gaps(self):
        samples = [make_keeper_sample(seq=i) for i in range(1, 30)]
        summary, records, _pitch = self._run(
            continuous=True, samples=samples)
        self.assertTrue(summary["ok"], summary)
        self.assertEqual(summary["reason"], "time_budget")
        self.assertGreaterEqual(summary["commands"], 4)
        self.assertEqual(len(records["streams"]), summary["commands"])
        for step, payload in enumerate(records["streams"]):
            action = payload["first"]
            self.assertEqual(action["buttons"],
                             "A" if step % subject.KEEPER_PULSE_PERIOD == 0
                             else "")
            self.assertEqual(action["rt"], 0.0)
            self.assertAlmostEqual(action["lx"], -1.0)
            self.assertAlmostEqual(action["ly"], 0.0)
            self.assertEqual(action["hold_ms"], subject.STREAM_TTL_MS)
        self.assertEqual(records["releases"], [{"cmd": "release_all"}])

    def test_keeper_retries_count_one_trajectory_only_after_release(self):
        rows = [make_keeper_sample(seq=i) for i in range(1, 24)]
        for row in rows[4:]:
            row.update(active=[1, 1], candidate_slot=1, handler=1,
                       ball=[-10., 0., 0.], attempted=[1, 0], completed=[1, 0])
        events = []

        def release():
            events.append("neutral")
            return {"ok": True, "first": {"ok": True}, "second": {"ok": True}}

        def history(path, first, last):
            events.append("history")
            return rows[first - 1:last]

        def timestamp(clock):
            self.assertEqual(clock, subject.time.CLOCK_MONOTONIC)
            return BASE_NS + 34_000_000 + round(self.clock.now * 500_000_000)

        with patch.object(subject.P, "history", side_effect=history), \
                patch.object(subject.time, "clock_gettime_ns", side_effect=timestamp):
            summary, _, _ = self._run(continuous=True, samples=rows,
                                       keeper_slots=(3, 1),
                                       release_response=release)
        self.assertEqual(events, ["neutral", "history"])
        self.assertTrue(summary["ok"], summary)
        report = summary["keeper"]
        self.assertEqual(report["scope"], "telemetry_only")
        self.assertEqual(report["acknowledged_pulses"], 2)
        self.assertEqual(len(report["passes"]), 1)
        result = report["passes"][0]
        self.assertEqual((result["actor"], result["receiver"]), (3, 1))
        self.assertEqual((result["request_seq"], result["end_seq"]), (1, 5))
        self.assertEqual(summary["driver_reads"]["pad0"]["press"], 0)

    def test_outfielder_trajectory_is_not_a_keeper_pass(self):
        # In the live second half, away 8 passed to 9 with keeper 5 on the pitch.
        rows = [make_keeper_sample(seq=i, team=1) for i in (1, 2)]
        for row in rows:
            for player in row["players"]:
                if player[1] == 1:
                    player[0] = {0: 5, 1: 9, 2: 7, 3: 8, 4: 6}[player[0]]
            row.update(active=[0, 8], handler=8, candidate_slot=8)
        rows[1].update(active=[0, 9], candidate_slot=9, handler=9,
                       ball=[10., 0., 0.], attempted=[0, 1], completed=[0, 1])
        for slots in (None, [0, 5], [8, 5], [0, 8]):
            with self.subTest(slots=slots), patch.object(subject.P, "history", return_value=rows):
                report = subject._keeper_evidence(
                    None, [(1, 1, BASE_NS + 34_000_000, 0)], 2, "left", slots)
                matched = slots == [0, 8]
                self.assertEqual(len(report["passes"]), int(matched))
                self.assertEqual(len(report["unconfirmed_passes"]), int(not matched))
                self.assertEqual(report["reason"], "observed" if matched else "unconfirmed_role")

    def test_keeper_requires_continuous_play_and_stable_pre_send_pose(self):
        for change in (dict(phase=2), dict(paused=1), dict(rejected=1),
                       dict(seq=4), dict(handler=-1), dict(candidate_slot=1),
                       dict(ball=[-44., 0., 0.]), dict(attempted=[1, 0]),
                       dict(monotonic_ns=BASE_NS + 250_000_000)):
            with self.subTest(change=change):
                rows = [make_keeper_sample(seq=i) for i in (1, 2, 3)]
                rows[1].update(change)
                rows[2].update(active=[1, 1], candidate_slot=1, handler=1,
                               ball=[-10., 0., 0.], attempted=[1, 0], completed=[1, 0])
                with patch.object(subject.P, "history", return_value=rows):
                    report = subject._keeper_evidence(
                        None, [(1, 0, BASE_NS + 67_000_000, 0)], 3, "left")
                self.assertFalse(report["passes"], report)

    def test_keeper_no_attempt_or_unavailable_history(self):
        rows = [make_keeper_sample(seq=i, team=1) for i in range(1, 7)]
        args = (None, [(1, 1, BASE_NS + 34_000_000, 0)], 6, "left")
        with patch.object(subject.P, "history", return_value=rows):
            self.assertEqual(subject._keeper_evidence(*args)["reason"], "no_attempt")
            rows[0]["rejected"] = 1
            self.assertEqual(subject._keeper_evidence(*args)["reason"], "rejected_changed")
        with patch.object(subject.P, "history", side_effect=ValueError("torn")):
            report = subject._keeper_evidence(*args)
            self.assertEqual(report["reason"], "history_unavailable")
            self.assertFalse(report["passes"])

    def test_real_supervisor_continuous_transport_releases_both_slots(self):
        pad_test = runpy.run_path(str(SCRIPTS / "test-restreet-pad.py"))
        bridge_cls = pad_test["SyntheticBridge"]
        cmd_set_state = pad_test["CMD_SET_STATE"]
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
            stream = FakePitch([make_sample(i) for i in range(1, 20)])
            args = subject.build_parser().parse_args([
                "--session", SESSION_ID, "--seconds", "1",
                "--home-attack", "left", "--confirmed-play", "--continuous"])
            with patch.object(subject.P, "read", side_effect=stream.read):
                summary = subject.run_duel(args)
            self.assertTrue(summary["ok"], summary)
            self.assertGreater(summary["commands"], 0)
            self.assertEqual(bridge.connection_count, 1)
            for slot in (0, 1):
                self.assertEqual(bridge.effective_state(slot)[0], (0,) * 7)
            states = [
                request for request in bridge.snapshot_requests()
                if request["command"] == cmd_set_state
            ]
            streamed = 2 * summary["commands"]
            self.assertEqual(len(states), streamed + 2)
            self.assertTrue(
                all(state["hold_ms"] == 350 for state in states[:streamed]))
            self.assertEqual(
                [state["player"] for state in states[streamed:]],
                [0, 1])
            self.assertEqual(
                [state["hold_ms"] for state in states[streamed:]], [0, 0])
            self.assertTrue(
                all(state["buttons"] == 0 for state in states[streamed:]))
            self.assertEqual(
                supervisor.status()["actions"], summary["commands"] + 1)

    def test_supervisor_stream_pair_and_release_control_validation(self):
        class RecordingPad:
            def __init__(self, dual):
                self.dual = dual
                self.calls = []
                self.released = 0

            def stream_pair(self, first, second, ttl_ms=350):
                self.calls.append((first, second, ttl_ms))
                return {
                    "ok": True,
                    "first": {"ack_packet": 1, "packet": 2, "ttl_ms": ttl_ms},
                    "second": {"ack_packet": 3, "packet": 4, "ttl_ms": ttl_ms},
                    "error": None,
                }

            def release_all(self):
                self.released += 1
                return {"ok": True, "first": {}, "second": {}, "error": None}

        game = SimpleNamespace(poll=lambda: None)
        pad = RecordingPad(dual=True)
        supervisor = S.SessionSupervisor(
            "stream-ctl", self.directory, "normal", 30, game, pad=pad,
            deadline_mono=S.monotonic() + 30,
            deadline_unix=S.wall_time() + 30, dual=True)
        response = supervisor.handle_control({
            "cmd": "stream_pair",
            "first": {"buttons": "A", "lx": 1.0},
            "second": {"buttons": "X", "rt": 0.5},
            "ttl_ms": 350,
        })
        self.assertTrue(response["ok"])
        self.assertEqual(len(pad.calls), 1)
        first, second, ttl = pad.calls[0]
        self.assertEqual(ttl, 350)
        self.assertEqual(first["buttons"], "A")
        self.assertEqual(first["hold_ms"], 220)
        self.assertEqual(second["buttons"], "X")
        self.assertEqual(second["rt"], 0.5)
        for bad in (
            {"cmd": "stream_pair", "first": {"buttons": "A"},
             "second": {"buttons": "B"}, "ttl_ms": 99},
            {"cmd": "stream_pair", "first": {"buttons": "A"},
             "second": {"buttons": "B"}, "ttl_ms": 1501},
            {"cmd": "stream_pair", "first": {"buttons": "A"},
             "second": {"buttons": "B"}, "ttl_ms": True},
            {"cmd": "stream_pair", "first": {"buttons": "A"},
             "second": {"buttons": "B"}, "extra": 1},
            {"cmd": "stream_pair", "first": {"buttons": "A", "hold_ms": 39},
             "second": {"buttons": "B", "hold_ms": 181}},
            {"cmd": "stream_pair", "first": {"buttons": "A", "player": 0},
             "second": {"buttons": "B"}},
        ):
            with self.assertRaises(S.SessionError):
                supervisor.handle_control(bad)
        self.assertEqual(len(pad.calls), 1)
        self.assertTrue(supervisor.handle_control(
            {"cmd": "release_all"})["ok"])
        self.assertEqual(pad.released, 1)
        with self.assertRaises(S.SessionError):
            supervisor.handle_control({"cmd": "release_all", "extra": 1})
        self.assertEqual(pad.released, 1)

        single_pad = RecordingPad(dual=False)
        single = S.SessionSupervisor(
            "stream-single", self.directory, "normal", 30, game,
            pad=single_pad, deadline_mono=S.monotonic() + 30,
            deadline_unix=S.wall_time() + 30)
        refused = single.handle_control({
            "cmd": "stream_pair",
            "first": {"buttons": "A"}, "second": {"buttons": "B"},
        })
        self.assertFalse(refused["ok"])
        self.assertIn("dual", refused["error"])
        self.assertEqual(single_pad.calls, [])


if __name__ == "__main__":
    unittest.main()
