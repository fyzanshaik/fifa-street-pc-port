#!/usr/bin/env python3
"""Offline tests for restreet_env.football_actions.

No game, GUI, SDK, build artifacts or network are used. The replay test reads
the ignored local pitch telemetry log when present.
"""

import json
import math
import sys
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import football_actions as FA
from restreet_env import pad


def base_players():
    return [
        [0, 0, -52.0, 0.0, 0.0],
        [1, 0, -28.0, 0.0, 2.0],
        [2, 0, -5.0, 0.0, -14.0],
        [3, 0, -5.0, 0.0, 14.0],
        [4, 0, 20.0, 0.0, 1.0],
        [5, 1, 52.0, 0.0, 0.0],
        [6, 1, 25.0, 0.0, -2.0],
        [7, 1, 0.0, 0.0, -15.0],
        [8, 1, 0.0, 0.0, 15.0],
        [9, 1, -22.0, 0.0, 0.0],
    ]


def sample(
    seq=1,
    *,
    tick=None,
    ns=None,
    phase=12,
    paused=0,
    ball=(0.0, 0.4, 0.0),
    players=None,
    active=(4, 9),
    score=(0, 0),
    attempted=(0, 0),
    completed=(0, 0),
    handler=-1,
    candidate_team=-1,
    candidate_slot=-1,
    clock=100,
):
    if tick is None:
        tick = seq * 2
    if ns is None:
        ns = 1_000_000_000 + seq * 33_333_333
    return {
        "ok": True,
        "seq": seq,
        "monotonic_ns": ns,
        "age_ms": 5.0,
        "rejected": 0,
        "tick": tick,
        "play_ticks": seq,
        "phase": phase,
        "paused": paused,
        "clock": clock,
        "tick_fraction": 0.0,
        "score": list(score),
        "attempted": list(attempted),
        "completed": list(completed),
        "active": list(active),
        "handler": handler,
        "candidate_team": candidate_team,
        "candidate_slot": candidate_slot,
        "ball": list(ball),
        "vector32": [0.0, 0.0, 0.0],
        "players": [list(row) for row in (players or base_players())],
    }


def set_player(players, team, slot, x, y, z):
    for row in players:
        if row[0] == slot and row[1] == team:
            row[2], row[3], row[4] = float(x), float(y), float(z)
            return
    players.append([slot, team, float(x), float(y), float(z)])


def player_entry_players():
    # Compact 5v5 where team 0 active slot 4 sits near the ball at center.
    players = base_players()
    set_player(players, 0, 4, 0.0, 0.0, 0.0)
    return players


class SchemaTests(unittest.TestCase):
    def test_legal_buttons_and_combos_validate(self):
        legal = [
            "",
            "A",
            "B",
            "X",
            "Y",
            "LB",
            "RB",
            "DPadUp",
            "DPadDown",
            "DPadLeft",
            "DPadRight",
            "LeftThumb",
            "RightThumb",
            "LB,A",
            "LB,B",
            "LB,X",
            "LB,Y",
        ]
        for buttons in legal:
            with self.subTest(buttons=buttons):
                action = FA.make_full_stream_action(buttons=buttons)
                self.assertEqual(set(action), set(FA.FULL_STREAM_FIELDS))
                self.assertEqual(action["hold_ms"], FA.TICK_MS)
                spec = pad._validate_action_dict(action, "test")
                if buttons == "LeftThumb":
                    self.assertEqual(action["buttons"], "lthumb")
                    self.assertEqual(spec["mask"] & FA._pad.BUTTONS["lthumb"], FA._pad.BUTTONS["lthumb"])
                elif buttons == "RightThumb":
                    self.assertEqual(action["buttons"], "rthumb")
                    self.assertEqual(spec["mask"] & FA._pad.BUTTONS["rthumb"], FA._pad.BUTTONS["rthumb"])
                elif buttons == "LB,A":
                    expected = FA._pad.BUTTONS["lshoulder"] | FA._pad.BUTTONS["a"]
                    self.assertEqual(spec["mask"], expected)

    def test_axes_and_defaults(self):
        action = FA.make_full_stream_action(
            buttons="A",
            hold_ms=200,
            lx=-1.0,
            ly=1.0,
            rx=-0.5,
            ry=0.5,
            lt=1.0,
            rt=0.85,
        )
        self.assertEqual(set(action), set(FA.FULL_STREAM_FIELDS))
        pad._validate_action_dict(action, "test")
        default = FA.make_full_stream_action()
        self.assertEqual(default["buttons"], "")
        self.assertEqual(default["lx"], 0.0)
        self.assertEqual(default["hold_ms"], 50)
        pad._validate_action_dict(default, "test")

    def test_forbidden_and_invalid_buttons_rejected(self):
        for buttons in ("Guide", "Start,B", "B,Start", "guide,a", "Z", "A,Unknown"):
            with self.subTest(buttons=buttons):
                with self.assertRaises(ValueError):
                    FA.make_full_stream_action(buttons=buttons)

    def test_invalid_fields_rejected_by_pad(self):
        with self.assertRaises(ValueError):
            FA.make_full_stream_action(lx=1.5)
        with self.assertRaises(ValueError):
            FA.make_full_stream_action(lt=-0.1)
        with self.assertRaises(ValueError):
            FA.make_full_stream_action(hold_ms=39)
        with self.assertRaises(ValueError):
            FA.make_full_stream_action(hold_ms=True)


class CoordinateAndTransformTests(unittest.TestCase):
    def test_stick_mapping_matches_reference(self):
        lx, ly = FA._stick_to(0.0, 0.0, 10.0, 0.0, False)
        self.assertAlmostEqual(lx, -1.0)
        self.assertAlmostEqual(ly, 0.0)
        lx, ly = FA._stick_to(0.0, 0.0, 0.0, 10.0, False)
        self.assertAlmostEqual(lx, 0.0)
        self.assertAlmostEqual(ly, 1.0)
        lx, ly = FA._stick_to(0.0, 0.0, 0.0, 10.0, True)
        self.assertAlmostEqual(ly, -1.0)

    def test_attack_direction_resolution(self):
        self.assertEqual(FA.attack_x_from("left"), 1.0)
        self.assertEqual(FA.attack_x_from("right"), -1.0)
        self.assertEqual(FA.attack_x_from("+x"), 1.0)
        self.assertEqual(FA.attack_x_from("-x"), -1.0)
        self.assertEqual(FA.attack_x_from("left", team=0, home_attack="left"), 1.0)
        self.assertEqual(FA.attack_x_from("left", team=1, home_attack="left"), -1.0)
        with self.assertRaises(ValueError):
            FA.attack_x_from("sideways")

    def test_heading_local_to_camera_rotation(self):
        self.assertEqual(FA.transform_local_to_camera(1.0, 0.0, 1.0, 0.0), (-1.0, 0.0))
        self.assertEqual(FA.transform_local_to_camera(0.0, 1.0, 1.0, 0.0), (0.0, 1.0))
        self.assertEqual(FA.transform_local_to_camera(1.0, 0.0, -1.0, 0.0), (1.0, 0.0))
        self.assertEqual(FA.transform_local_to_camera(0.0, 1.0, -1.0, 0.0), (0.0, -1.0))
        self.assertEqual(FA.transform_local_to_camera(1.0, 0.0, 0.0, 1.0), (0.0, 1.0))
        self.assertEqual(FA.transform_local_to_camera(0.0, 1.0, 0.0, 1.0), (1.0, 0.0))
        self.assertEqual(
            FA.transform_local_to_camera(0.0, 1.0, 1.0, 0.0, flip_z=True),
            (0.0, -1.0),
        )


class TrackerTests(unittest.TestCase):
    def test_roles_all_five_for_both_teams(self):
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        snap = tracker.update(sample(1))
        self.assertEqual(snap.role_of(0, 0), "GK")
        self.assertEqual(snap.role_of(0, 1), "FIXO")
        self.assertEqual(snap.role_of(0, 2), "LW")
        self.assertEqual(snap.role_of(0, 3), "RW")
        self.assertEqual(snap.role_of(0, 4), "PIVOT")
        self.assertEqual(set(snap.teams[0].values() and [p.role for p in snap.teams[0].values()]), set(FA.ROLES))
        self.assertEqual(snap.role_of(1, 5), "GK")
        self.assertEqual(snap.role_of(1, 6), "FIXO")
        self.assertEqual(snap.role_of(1, 7), "LW")
        self.assertEqual(snap.role_of(1, 8), "RW")
        self.assertEqual(snap.role_of(1, 9), "PIVOT")
        self.assertEqual(
            set(p.role for p in snap.teams[1].values()), set(FA.ROLES)
        )

    def test_role_hysteresis_keeps_small_swaps_stable(self):
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        snap1 = tracker.update(sample(1))
        players = base_players()
        # Small crossing on the wings: LW slightly ahead in z, RW slightly behind.
        set_player(players, 0, 2, -5.0, 0.0, 1.0)
        set_player(players, 0, 3, -5.0, 0.0, -1.0)
        snap2 = tracker.update(sample(2, players=players))
        self.assertEqual(snap2.role_of(0, 2), snap1.role_of(0, 2))
        self.assertEqual(snap2.role_of(0, 3), snap1.role_of(0, 3))
        # Large swap switches labels.
        set_player(players, 0, 2, -5.0, 0.0, 12.0)
        set_player(players, 0, 3, -5.0, 0.0, -12.0)
        snap3 = tracker.update(sample(3, players=players))
        self.assertEqual(snap3.role_of(0, 2), "RW")
        self.assertEqual(snap3.role_of(0, 3), "LW")

    def test_velocity_heading_marker_and_ball_state(self):
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        players1 = player_entry_players()
        set_player(players1, 0, 4, 0.0, 0.0, 0.0)
        snap1 = tracker.update(sample(1, ball=(0.0, 0.4, 0.0), players=players1))
        self.assertFalse(snap1.airborne)
        players2 = [list(row) for row in players1]
        set_player(players2, 0, 4, 0.5, 0.0, 0.0)
        snap2 = tracker.update(
            sample(2, ball=(1.0, 3.0, 0.0), players=players2)
        )
        self.assertTrue(snap2.airborne)
        active = snap2.teammates[4]
        self.assertAlmostEqual(active.vx, 15.0, delta=0.1)
        self.assertAlmostEqual(active.speed, 15.0, delta=0.1)
        self.assertAlmostEqual(active.hx, 1.0, delta=1e-3)
        self.assertAlmostEqual(active.hz, 0.0, delta=1e-3)
        self.assertAlmostEqual(snap2.ball_velocity[0], 30.0, delta=0.2)
        self.assertGreater(snap2.ball_speed, 20.0)
        self.assertGreater(active.marker_distance, 0.0)
        self.assertLess(snap2.teammates[1].marker_distance, 100.0)
        self.assertTrue(active.is_active)
        self.assertEqual(snap1.seq, 1)
        self.assertEqual(snap2.seq, 2)

    def test_duplicate_seq_idempotent_and_reset_hygiene(self):
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        s1 = sample(1)
        snap1 = tracker.update(s1)
        self.assertIs(tracker.update(s1), snap1)
        # Sequence gap resets velocity but does not raise or lose roles.
        players = player_entry_players()
        set_player(players, 0, 4, 5.0, 0.0, 0.0)
        snap2 = tracker.update(sample(5, players=players))
        self.assertEqual(snap2.role_of(0, 4), "PIVOT")
        self.assertGreaterEqual(tracker.stats["resets"], 1)
        self.assertEqual(snap2.ball_speed, 0.0)
        # Paused sample resets cleanly too.
        snap3 = tracker.update(sample(6, paused=1, players=players))
        self.assertFalse(snap3.is_play)

    def test_possession_states(self):
        # Ours
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        players = player_entry_players()
        set_player(players, 0, 4, 0.0, 0.0, 0.0)
        snap = tracker.update(sample(1, ball=(0.5, 0.4, 0.0), players=players))
        self.assertEqual(snap.possession, "ours")
        self.assertEqual(snap.possession_team, 0)
        # Theirs
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        players2 = player_entry_players()
        set_player(players2, 1, 9, -3.0, 0.0, 0.0)
        snap = tracker.update(sample(1, ball=(-3.0, 0.4, 0.0), players=players2))
        self.assertEqual(snap.possession, "theirs")
        self.assertEqual(snap.possession_team, 1)
        # Loose: ball far from everyone.
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        far_players = []
        for i, row in enumerate(base_players()):
            far_players.append([row[0], row[1], -45.0 if row[1] == 0 else 45.0, 0.0, 30.0])
        snap = tracker.update(sample(1, ball=(0.0, 0.4, -25.0), players=far_players))
        self.assertEqual(snap.possession, "loose")
        self.assertEqual(snap.possession_team, -1)
        # Keeper hold: keeper near own goal, ball held.
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        keeper_players = player_entry_players()
        set_player(keeper_players, 0, 0, -55.0, 0.0, 0.0)
        snap = tracker.update(
            sample(
                1,
                ball=(-54.5, 2.5, 0.0),
                players=keeper_players,
                handler=0,
                candidate_team=0,
                candidate_slot=0,
            )
        )
        self.assertEqual(snap.possession, "keeper_hold")
        self.assertEqual(snap.possession_team, 0)
        self.assertEqual(snap.handler, 0)

    def test_passing_lanes_open_blocked_and_dynamic_clearance(self):
        def setup(opponent_prev_x, opponent_x):
            tracker = FA.TacticalTracker(team=0, attack_dir="left")
            players = base_players()
            # Carrier slot 4 at center; target slot 3 straight +Z at (0, 15).
            set_player(players, 0, 4, 0.0, 0.0, 0.0)
            set_player(players, 0, 3, 0.0, 0.0, 15.0)
            set_player(players, 0, 2, 0.0, 0.0, -15.0)
            set_player(players, 1, 5, 55.0, 0.0, 0.0)
            set_player(players, 1, 6, 30.0, 0.0, 20.0)
            set_player(players, 1, 7, 20.0, 0.0, 20.0)
            set_player(players, 1, 8, 20.0, 0.0, -20.0)
            set_player(players, 1, 9, -20.0, 0.0, 0.0)
            # blocker near lane to slot 3, potentially moving toward it
            set_player(players, 1, 7, opponent_prev_x, 0.0, 7.5)
            tracker.update(sample(1, ball=(0.0, 0.4, 0.0), players=players))
            set_player(players, 1, 7, opponent_x, 0.0, 7.5)
            return tracker.update(sample(2, ball=(0.0, 0.4, 0.0), players=players))

        top_blocked = setup(3.0, 0.0)
        lane3 = top_blocked.passing_lanes[3]
        self.assertLess(lane3.clearance, FA.MIN_LANE_CLEARANCE)
        self.assertFalse(lane3.open)
        lane2 = top_blocked.passing_lanes[2]
        self.assertTrue(lane2.open)
        self.assertGreater(lane2.clearance, FA.MIN_LANE_CLEARANCE)

        stationary = setup(2.5, 2.5)
        moving_in = setup(6.0, 0.5)
        self.assertLess(
            moving_in.passing_lanes[3].clearance,
            stationary.passing_lanes[3].clearance,
        )

    def test_shooting_window_chooses_corner_away_from_keeper(self):
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        players = player_entry_players()
        set_player(players, 0, 4, 30.0, 0.0, 0.0)
        set_player(players, 1, 5, 58.0, 0.0, 4.0)
        snap = tracker.update(sample(1, ball=(30.0, 0.4, 0.0), players=players))
        self.assertTrue(snap.shooting.in_range)
        self.assertEqual(snap.shooting.best_corner, "bottom")
        self.assertLess(snap.shooting.target_z, 0.0)
        tracker2 = FA.TacticalTracker(team=0, attack_dir="left")
        players2 = player_entry_players()
        set_player(players2, 0, 4, 30.0, 0.0, 0.0)
        set_player(players2, 1, 5, 58.0, 0.0, -4.0)
        snap2 = tracker2.update(sample(1, ball=(30.0, 0.4, 0.0), players=players2))
        self.assertEqual(snap2.shooting.best_corner, "top")
        self.assertGreater(snap2.shooting.target_z, 0.0)

    def test_defensive_danger_high_low(self):
        high_players = player_entry_players()
        set_player(high_players, 1, 9, -45.0, 0.0, 0.0)
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        high = tracker.update(sample(1, ball=(-46.0, 0.4, 0.0), players=high_players))
        low_players = player_entry_players()
        set_player(low_players, 1, 9, 40.0, 0.0, 0.0)
        set_player(low_players, 0, 4, 20.0, 0.0, 0.0)
        tracker2 = FA.TacticalTracker(team=0, attack_dir="left")
        low = tracker2.update(sample(1, ball=(20.0, 0.4, 0.0), players=low_players))
        self.assertGreater(high.defensive_danger, 0.5)
        self.assertLess(low.defensive_danger, 0.2)
        self.assertEqual(high.possession, "theirs")
        self.assertEqual(low.possession, "ours")


class CompilerTests(unittest.TestCase):
    def make_compiler(self, attack_dir="left"):
        compiler = FA.ActionCompiler(team=0, attack_dir=attack_dir)
        compiler.observe(sample(1))
        return compiler

    def assert_valid_ticks(self, ticks):
        self.assertTrue(ticks)
        for tick in ticks:
            self.assertEqual(set(tick), set(FA.FULL_STREAM_FIELDS))
            pad._validate_action_dict(tick, "test")
            self.assertEqual(tick["hold_ms"], FA.TICK_MS)
        return ticks

    def assert_clean_release(self, ticks):
        last = ticks[-1]
        self.assertEqual(last["buttons"], "")
        self.assertEqual(last["lx"], 0.0)
        self.assertEqual(last["ly"], 0.0)
        self.assertEqual(last["rx"], 0.0)
        self.assertEqual(last["ry"], 0.0)
        self.assertEqual(last["lt"], 0.0)
        self.assertEqual(last["rt"], 0.0)

    def test_every_semantic_action_compiles_and_validates(self):
        compiler = self.make_compiler()
        snap = compiler.snapshot()
        calls = [
            ("move", lambda: compiler.move("forward", snap, ticks=2)),
            ("sprint", lambda: compiler.sprint("right", snap, ticks=2)),
            ("street_control", lambda: compiler.street_control(snap, ticks=2)),
            ("stand_on_ball", lambda: compiler.stand_on_ball()),
            ("short_pass", lambda: compiler.short_pass(2, 0.6, snap)),
            ("through_pass", lambda: compiler.through_pass(2, 0.7, snap)),
            ("lob_pass", lambda: compiler.lob_pass(2, 0.7, snap)),
            ("flair_pass", lambda: compiler.flair_pass(2, snap)),
            ("give_and_go", lambda: compiler.give_and_go(2, snap)),
            ("flick_up", lambda: compiler.flick_up()),
            ("set_tactics", lambda: compiler.set_tactics("up")),
            ("shoot", lambda: compiler.shoot("top", 0.8, snap)),
            ("flair_shot", lambda: compiler.flair_shot("bottom", 0.9, snap)),
            ("ball_roll_left", lambda: compiler.ball_roll_left(snap)),
            ("ball_roll_right", lambda: compiler.ball_roll_right(snap)),
            ("stepover", lambda: compiler.stepover(snap)),
            ("roulette", lambda: compiler.roulette(snap)),
            ("elastico", lambda: compiler.elastico(snap)),
            ("heel_flick", lambda: compiler.heel_flick(snap)),
            ("jockey", lambda: compiler.jockey(snap, ticks=2)),
            ("contain_press", lambda: compiler.contain_press(snap, ticks=2)),
            ("standing_tackle", lambda: compiler.standing_tackle(snap)),
            ("switch_defender", lambda: compiler.switch_defender()),
            ("rush_keeper", lambda: compiler.rush_keeper(snap, ticks=2)),
        ]
        for name, call in calls:
            with self.subTest(action=name):
                ticks = self.assert_valid_ticks(call())
                self.assert_clean_release(ticks)
                # compile() dispatch also works.
                if name in (
                    "move",
                    "sprint",
                    "street_control",
                    "stand_on_ball",
                    "short_pass",
                    "through_pass",
                    "lob_pass",
                    "flair_pass",
                    "give_and_go",
                    "flick_up",
                    "set_tactics",
                    "shoot",
                    "flair_shot",
                    "ball_roll_left",
                    "ball_roll_right",
                    "stepover",
                    "roulette",
                    "elastico",
                    "heel_flick",
                    "jockey",
                    "contain_press",
                    "standing_tackle",
                    "switch_defender",
                    "rush_keeper",
                ):
                    params = {}
                    if "pass" in name or name == "give_and_go":
                        params["target_slot"] = 2
                    if name == "set_tactics":
                        params["mode"] = "down"
                    dispatched = self.assert_valid_ticks(
                        compiler.compile(name, snap, **params)
                    )
                    self.assert_clean_release(dispatched)
        # skill_* alias accepted.
        self.assert_clean_release(
            self.assert_valid_ticks(compiler.compile("skill_roulette", snap))
        )

    def test_charge_durations_and_button_combos(self):
        compiler = self.make_compiler()
        snap = compiler.snapshot()
        for power, expected in ((0.4, 1), (0.7, 2), (1.0, 3)):
            ticks = compiler.short_pass(2, power, snap)
            self.assertEqual(len(ticks), expected + 1)
            self.assertTrue(all(t["buttons"] == "A" for t in ticks[:-1]))
            self.assertEqual(ticks[-1]["buttons"], "")
        for action in (compiler.through_pass, compiler.lob_pass):
            for power, expected in ((0.4, 2), (0.7, 3), (1.0, 4)):
                ticks = action(2, power, snap)
                self.assertEqual(len(ticks), expected + 1)
        for power, expected in ((0.6, 2), (0.8, 4), (1.0, 5)):
            ticks = compiler.shoot("top", power, snap)
            self.assertEqual(len(ticks), expected + 1)
            self.assertTrue(all(t["buttons"] == "B" for t in ticks[:-1]))
            flair = compiler.flair_shot("top", power, snap)
            self.assertEqual(len(flair), expected + 1)
            self.assertTrue(all(t["buttons"] == "LB,B" for t in flair[:-1]))
        flair_pass = compiler.flair_pass(2, snap)
        self.assertTrue(all(t["buttons"] == "LB,A" for t in flair_pass[:-1]))
        give_go = compiler.give_and_go(2, snap)
        self.assertTrue(any(t["buttons"] == "LB,A" for t in give_go))
        self.assertTrue(
            any(t["buttons"] == "" and t["rt"] == 1.0 and t["lx"] < 0 for t in give_go)
        )
        self.assert_clean_release(give_go)
        for tick in compiler.switch_defender():
            pad._validate_action_dict(tick, "test")
        switch = compiler.switch_defender()
        self.assertEqual(switch[0]["buttons"], "LB")
        self.assertEqual(switch[-1]["buttons"], "")
        self.assertEqual(compiler.set_tactics("up")[0]["buttons"], "DPadUp")
        self.assertEqual(compiler.set_tactics("down")[0]["buttons"], "DPadDown")
        self.assertEqual(compiler.set_tactics("left")[0]["buttons"], "DPadLeft")
        self.assertEqual(compiler.set_tactics("right")[0]["buttons"], "DPadRight")
        self.assertEqual(compiler.stand_on_ball()[0]["buttons"], "rthumb")
        self.assertEqual(compiler.flick_up()[0]["buttons"], "RB")
        with self.assertRaises(ValueError):
            compiler.set_tactics("diagonal")
        with self.assertRaises(ValueError):
            compiler.short_pass(2, 0.2, snap)
        with self.assertRaises(ValueError):
            compiler.shoot("top", 0.5, snap)
        with self.assertRaises(ValueError):
            compiler.shoot("side", 0.8, snap)
        with self.assertRaises(ValueError):
            compiler.short_pass(9, 0.5, snap)

    def test_movement_directions_follow_attack_direction(self):
        left = self.make_compiler("left")
        right = self.make_compiler("right")
        self.assertEqual(left.move("forward")[0]["lx"], -1.0)
        self.assertEqual(left.move("back")[0]["lx"], 1.0)
        self.assertEqual(left.move("left")[0]["ly"], -1.0)
        self.assertEqual(left.move("right")[0]["ly"], 1.0)
        self.assertAlmostEqual(
            math.hypot(left.move("forward_right")[0]["lx"], left.move("forward_right")[0]["ly"]),
            1.0,
            delta=0.01,
        )
        # Team 0 attacking right attacks -X.
        self.assertEqual(right.move("forward")[0]["lx"], 1.0)
        self.assertEqual(right.move("back")[0]["lx"], -1.0)
        # Team-relative right for attack -X is -Z in world (screen down).
        self.assertEqual(right.move("right")[0]["ly"], -1.0)
        self.assertEqual(right.move("left")[0]["ly"], 1.0)
        self.assertEqual(left.sprint("forward", ticks=3)[0]["rt"], 1.0)
        self.assertEqual(left.street_control(ticks=2)[0]["lt"], 1.0)
        self.assertEqual(left.jockey(ticks=2)[0]["lt"], 1.0)
        contain = left.contain_press(ticks=2)[0]
        self.assertEqual(contain["buttons"], "A")
        contain_lt = left.contain_press(ticks=2, mode="lt_rt")[0]
        self.assertEqual(contain_lt["buttons"], "")
        self.assertEqual(contain_lt["lt"], 1.0)
        self.assertEqual(contain_lt["rt"], 1.0)

    def test_pass_lead_and_through_space_aim(self):
        compiler = self.make_compiler()
        # Move target slot 2 so its velocity is +Z, then pass should aim ahead.
        players1 = base_players()
        set_player(players1, 0, 4, 0.0, 0.0, 0.0)
        set_player(players1, 0, 2, 0.0, 0.0, -12.0)
        compiler.observe(sample(2, players=players1))
        players2 = base_players()
        set_player(players2, 0, 4, 0.0, 0.0, 0.0)
        set_player(players2, 0, 2, 0.0, 0.0, -11.4)
        snap = compiler.observe(sample(3, players=players2))
        target = snap.teammates[2]
        self.assertGreater(target.vz, 5.0)
        lane = snap.passing_lanes[2]
        self.assertGreater(lane.aim_z, target.z)
        ticks = compiler.short_pass(2, 0.5, snap)
        expected = FA._stick_to(
            snap.teammates[4].x,
            snap.teammates[4].z,
            lane.aim_x,
            lane.aim_z,
            False,
        )
        self.assertAlmostEqual(ticks[0]["lx"], expected[0], delta=1e-3)
        self.assertAlmostEqual(ticks[0]["ly"], expected[1], delta=1e-3)

        through = compiler.through_pass(2, 0.8, snap)
        # Attack is +X (left), so aiming ahead of target is toward -lx.
        self.assertLess(through[0]["lx"], 0.0)

    def test_shot_corner_aims_top_and_bottom(self):
        compiler = self.make_compiler()
        top = compiler.shoot("top", 0.8)
        bottom = compiler.shoot("bottom", 0.8)
        self.assertGreater(top[0]["ly"], 0.0)
        self.assertLess(bottom[0]["ly"], 0.0)
        self.assertLess(top[0]["lx"], 0.0)
        right = self.make_compiler("right")
        top_right = right.shoot("top", 0.8)
        self.assertGreater(top_right[0]["lx"], 0.0)
        self.assertGreater(top_right[0]["ly"], 0.0)

    def test_heading_relative_skills_rotate_with_attack_dir(self):
        left = self.make_compiler("left")
        right = self.make_compiler("right")
        left_ticks = left.ball_roll_right()
        right_ticks = right.ball_roll_right()
        self.assertTrue(all(t["lt"] == 1.0 for t in left_ticks[:-1]))
        self.assertEqual(left_ticks[-1]["lt"], 0.0)
        self.assertGreater(left_ticks[0]["ry"], 0.0)
        self.assertLess(left_ticks[0]["rx"], 0.0)
        self.assertLess(right_ticks[0]["ry"], 0.0)
        self.assertGreater(right_ticks[0]["rx"], 0.0)
        # Explicit tracked heading +Z (player running up screen).
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        players1 = base_players()
        set_player(players1, 0, 4, 20.0, 0.0, 1.0)
        tracker.update(sample(1, players=players1))
        players2 = base_players()
        set_player(players2, 0, 4, 20.0, 0.0, 1.4)
        snap = tracker.update(sample(2, players=players2))
        self.assertGreater(snap.teammates[4].hz, 0.4)
        skill = left.ball_roll_right(snap)
        self.assertGreater(skill[0]["rx"], 0.0)
        self.assertGreater(skill[0]["ry"], 0.0)
        # Ball roll left is opposite lateral direction from right.
        roll_left = left.ball_roll_left()
        roll_right = left.ball_roll_right()
        self.assertLess(roll_left[0]["ry"], roll_right[0]["ry"])

    def test_tackle_approach_and_pulse(self):
        compiler = self.make_compiler()
        snap = compiler.snapshot()
        # Active at (20,1), ball at (0,0.4,0) -> far, needs approach then X.
        ticks = compiler.standing_tackle(snap)
        self.assertTrue(any(t["buttons"] == "X" for t in ticks))
        self.assert_clean_release(ticks)
        # Close ball: pulse without approach.
        players = base_players()
        set_player(players, 0, 4, 1.0, 0.0, 0.0)
        snap2 = compiler.observe(sample(2, players=players, ball=(0.0, 0.4, 0.0)))
        ticks2 = compiler.standing_tackle(snap2)
        self.assertEqual(len(ticks2), 3)
        self.assertEqual(ticks2[0]["buttons"], "X")
        self.assertEqual(ticks2[1]["buttons"], "X")
        self.assertEqual(ticks2[2]["buttons"], "")


class WarmupPromptTests(unittest.TestCase):
    def test_prompt_contains_all_roles_actions_and_schema(self):
        players = {0: "GK", 1: "FIXO", 2: "LW", 3: "RW", 4: "PIVOT"}
        prompt = FA.build_agent_warmup_prompt(
            team=0,
            side="home",
            venue="Adidas Z5",
            attack_dir="left",
            players=players,
        )
        for role in FA.ROLES:
            self.assertIn(role, prompt)
        actions = [
            "move",
            "sprint",
            "street_control",
            "stand_on_ball",
            "short_pass",
            "through_pass",
            "lob_pass",
            "flair_pass",
            "give_and_go",
            "flick_up",
            "set_tactics",
            "shoot",
            "flair_shot",
            "ball_roll_left",
            "ball_roll_right",
            "stepover",
            "roulette",
            "elastico",
            "heel_flick",
            "jockey",
            "contain_press",
            "standing_tackle",
            "switch_defender",
            "rush_keeper",
        ]
        for action in actions:
            self.assertIn(action, prompt)
        self.assertIn("home", prompt)
        self.assertIn("Adidas Z5", prompt)
        self.assertIn("left (world +X)", prompt)
        self.assertIn("JSON", prompt)
        self.assertIn("lx = -dx / norm", prompt)
        self.assertIn("slot 0", prompt)
        self.assertIn("negative-Z wing", prompt)

    def test_prompt_accepts_snapshot_and_marks_unassigned(self):
        tracker = FA.TacticalTracker(team=0, attack_dir="right")
        snap = tracker.update(sample(1))
        prompt = FA.build_agent_warmup_prompt(
            team=0,
            side="away",
            venue="Test Pitch",
            attack_dir="right",
            players=snap,
        )
        self.assertIn("right (world -X)", prompt)
        self.assertIn("slot 0", prompt)
        self.assertIn("PIVOT", prompt)
        partial = FA.build_agent_warmup_prompt(
            team=1,
            side=0,
            venue="V",
            attack_dir="left",
            players={5: "GK"},
        )
        self.assertIn("unassigned", partial)


def entry_sample(seq, **changes):
    data = sample(
        seq,
        ball=(0.0, 0.4, 0.0),
        players=player_entry_players(),
        active=(4, 9),
    )
    if "ns" in changes:
        data["monotonic_ns"] = changes.pop("ns")
    data.update(changes)
    return data


class VerifierTests(unittest.TestCase):
    def test_pass_true_positive_and_counter_requirement(self):
        verifier = FA.ActionEffectVerifier(team=0, attack_dir="left")
        start = entry_sample(1, attempted=(1, 0), completed=(1, 0))
        record = verifier.record_from_sample("short_pass", start, target_slot=2)
        players = player_entry_players()
        follow = entry_sample(
            2,
            ball=(2.0, 0.4, 0.0),
            players=players,
            attempted=(2, 0),
            completed=(2, 0),
        )
        verifier.observe(follow)
        self.assertTrue(record.confirmed)
        summary = verifier.summary()
        self.assertEqual(summary["short_pass"]["fired"], 1)
        self.assertEqual(summary["short_pass"]["confirmed"], 1)
        self.assertEqual(summary["short_pass"]["rate"], 1.0)
        self.assertTrue(summary["short_pass"]["examples"])

        # Ball impulse but no attempted delta -> false positive rejected.
        verifier2 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        start2 = entry_sample(1, attempted=(1, 0), completed=(1, 0))
        rec2 = verifier2.record_from_sample("short_pass", start2, target_slot=2)
        verifier2.observe(
            entry_sample(2, ball=(2.0, 0.4, 0.0), attempted=(1, 0), completed=(1, 0))
        )
        self.assertFalse(rec2.confirmed)
        verifier2.finalize()
        self.assertEqual(verifier2.summary()["short_pass"]["confirmed"], 0)
        self.assertEqual(verifier2.summary()["short_pass"]["rate"], 0.0)

    def test_lob_pass_requires_height(self):
        verifier = FA.ActionEffectVerifier(team=0, attack_dir="left")
        start = entry_sample(1, attempted=(0, 0), completed=(0, 0))
        rec = verifier.record_from_sample("lob_pass", start, target_slot=2)
        verifier.observe(
            entry_sample(
                2,
                ball=(2.0, 4.0, 0.0),
                attempted=(1, 0),
                completed=(1, 0),
            )
        )
        self.assertTrue(rec.confirmed)
        self.assertIn("max_ball_y", rec.evidence)
        verifier2 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        start2 = entry_sample(1)
        rec2 = verifier2.record_from_sample("lob_pass", start2, target_slot=2)
        verifier2.observe(
            entry_sample(
                2,
                ball=(2.0, 1.0, 0.0),
                attempted=(1, 0),
                completed=(1, 0),
            )
        )
        self.assertFalse(rec2.confirmed)

    def test_shoot_goalward_speed_and_score_delta(self):
        verifier = FA.ActionEffectVerifier(team=0, attack_dir="left")
        start = entry_sample(1)
        rec = verifier.record_from_sample("shoot", start)
        verifier.observe(entry_sample(2, ball=(3.0, 0.4, 0.0)))
        self.assertTrue(rec.confirmed)
        self.assertIn("goalward_shot_speed", rec.evidence["reason"])
        # Wrong direction is rejected.
        verifier2 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec2 = verifier2.record_from_sample("shoot", entry_sample(1))
        verifier2.observe(entry_sample(2, ball=(-3.0, 0.4, 0.0)))
        self.assertFalse(rec2.confirmed)
        # Slow ball is rejected.
        verifier3 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec3 = verifier3.record_from_sample("flair_shot", entry_sample(1))
        verifier3.observe(entry_sample(2, ball=(0.4, 0.4, 0.0)))
        self.assertFalse(rec3.confirmed)
        # Score delta alone confirms.
        verifier4 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec4 = verifier4.record_from_sample("shoot", entry_sample(1, score=(0, 0)))
        verifier4.observe(entry_sample(2, score=(1, 0)))
        self.assertTrue(rec4.confirmed)
        self.assertEqual(rec4.evidence["reason"], "score_delta")

    def test_switch_defender_window(self):
        verifier = FA.ActionEffectVerifier(team=0, attack_dir="left")
        start = entry_sample(1, active=(4, 9), ns=1_000_000_000)
        rec = verifier.record_from_sample("switch_defender", start)
        verifier.observe(
            entry_sample(
                2,
                active=(2, 9),
                ns=1_200_000_000,
            )
        )
        self.assertTrue(rec.confirmed)
        self.assertEqual(rec.evidence["to_slot"], 2)

        verifier2 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        start2 = entry_sample(1, active=(4, 9), ns=1_000_000_000)
        rec2 = verifier2.record_from_sample("switch_defender", start2)
        verifier2.observe(
            entry_sample(2, active=(2, 9), ns=1_500_000_000)
        )
        self.assertFalse(rec2.confirmed)
        verifier2.finalize()
        self.assertEqual(verifier2.summary()["switch_defender"]["confirmed"], 0)

    def test_rush_keeper_movement_and_window(self):
        players = player_entry_players()
        set_player(players, 0, 0, -55.0, 0.0, 0.0)
        start = entry_sample(
            1,
            players=players,
            ball=(-30.0, 0.4, 0.0),
            active=(0, 9),
            ns=1_000_000_000,
        )
        verifier = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec = verifier.record_from_sample("rush_keeper", start)
        moved = player_entry_players()
        set_player(moved, 0, 0, -47.0, 0.0, 0.0)
        verifier.observe(
            entry_sample(
                2,
                players=moved,
                ball=(-30.0, 0.4, 0.0),
                active=(0, 9),
                ns=1_300_000_000,
            )
        )
        self.assertTrue(rec.confirmed)
        self.assertGreaterEqual(rec.evidence["toward_ft"], 4.0)

        # Lateral-only movement is not toward the ball.
        verifier2 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec2 = verifier2.record_from_sample("rush_keeper", start)
        sideways = player_entry_players()
        set_player(sideways, 0, 0, -55.0, 0.0, 9.0)
        verifier2.observe(
            entry_sample(
                2,
                players=sideways,
                ball=(-30.0, 0.4, 0.0),
                active=(0, 9),
                ns=1_300_000_000,
            )
        )
        self.assertFalse(rec2.confirmed)

        # Too late (>600ms) is rejected.
        verifier3 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec3 = verifier3.record_from_sample("rush_keeper", start)
        verifier3.observe(
            entry_sample(
                2,
                players=moved,
                ball=(-30.0, 0.4, 0.0),
                active=(0, 9),
                ns=1_800_000_000,
            )
        )
        self.assertFalse(rec3.confirmed)

    def test_flick_up_near_carrier(self):
        verifier = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec = verifier.record_from_sample("flick_up", entry_sample(1))
        verifier.observe(entry_sample(2, ball=(0.0, 3.0, 0.0)))
        self.assertTrue(rec.confirmed)
        # Low ball rejected.
        verifier2 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec2 = verifier2.record_from_sample("flick_up", entry_sample(1))
        verifier2.observe(entry_sample(2, ball=(0.0, 1.4, 0.0)))
        self.assertFalse(rec2.confirmed)
        # High ball far from carriers rejected.
        verifier3 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec3 = verifier3.record_from_sample("flick_up", entry_sample(1))
        verifier3.observe(entry_sample(2, ball=(35.0, 3.0, -25.0)))
        self.assertFalse(rec3.confirmed)

    def test_street_control_and_jockey_tight_positioning(self):
        verifier = FA.ActionEffectVerifier(team=0, attack_dir="left")
        start = entry_sample(1, ball=(0.2, 0.4, 0.0), active=(4, 9))
        rec = verifier.record_from_sample("street_control", start)
        verifier.observe(entry_sample(2, ball=(0.3, 0.4, 0.0), active=(4, 9)))
        verifier.observe(entry_sample(3, ball=(0.4, 0.4, 0.0), active=(4, 9)))
        self.assertTrue(rec.confirmed)
        self.assertEqual(rec.evidence["streak"], 2)

        verifier2 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec2 = verifier2.record_from_sample("street_control", start)
        far = player_entry_players()
        set_player(far, 0, 4, 15.0, 0.0, 15.0)
        verifier2.observe(entry_sample(2, players=far, ball=(0.3, 0.4, 0.0)))
        verifier2.observe(entry_sample(3, players=far, ball=(0.4, 0.4, 0.0)))
        self.assertFalse(rec2.confirmed)

        # Jockey: defender at -5 goal-side of ball at 0.
        j_players = player_entry_players()
        set_player(j_players, 0, 4, -5.0, 0.0, 0.0)
        j_start = entry_sample(
            1, players=j_players, ball=(0.0, 0.4, 0.0), active=(4, 9)
        )
        verifier3 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec3 = verifier3.record_from_sample("jockey", j_start)
        verifier3.observe(
            entry_sample(2, players=j_players, ball=(0.0, 0.4, 0.0), active=(4, 9))
        )
        verifier3.observe(
            entry_sample(3, players=j_players, ball=(0.0, 0.4, 0.0), active=(4, 9))
        )
        self.assertTrue(rec3.confirmed)
        # Same distance but ahead of the ball: not goal-side.
        ahead_players = player_entry_players()
        set_player(ahead_players, 0, 4, 6.0, 0.0, 0.0)
        ahead_start = entry_sample(
            1, players=ahead_players, ball=(0.0, 0.4, 0.0), active=(4, 9)
        )
        verifier4 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec4 = verifier4.record_from_sample("jockey", ahead_start)
        verifier4.observe(
            entry_sample(2, players=ahead_players, ball=(0.0, 0.4, 0.0))
        )
        verifier4.observe(
            entry_sample(3, players=ahead_players, ball=(0.0, 0.4, 0.0))
        )
        self.assertFalse(rec4.confirmed)

    def test_standing_tackle_close_and_possession_flip(self):
        close_players = player_entry_players()
        set_player(close_players, 0, 4, 1.5, 0.0, 0.0)
        start = entry_sample(
            1,
            players=close_players,
            ball=(0.0, 0.4, 0.0),
            active=(4, 9),
        )
        verifier = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec = verifier.record_from_sample("standing_tackle", start)
        verifier.observe(entry_sample(2, players=close_players, ball=(0.0, 0.4, 0.0)))
        self.assertTrue(rec.confirmed)
        self.assertEqual(rec.evidence["reason"], "defender_within_tackle_radius")

        # Far challenge with no flip is rejected.
        far_players = player_entry_players()
        set_player(far_players, 0, 4, 25.0, 0.0, 25.0)
        set_player(far_players, 1, 9, 0.0, 0.0, 5.0)
        far_start = entry_sample(
            1,
            players=far_players,
            ball=(0.0, 0.4, 0.0),
            active=(4, 9),
        )
        verifier2 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec2 = verifier2.record_from_sample("standing_tackle", far_start)
        verifier2.observe(entry_sample(2, players=far_players, ball=(0.0, 0.4, 0.0)))
        self.assertFalse(rec2.confirmed)

        # Possession flip confirms even when the recorded actor is far away.
        flip_start_players = player_entry_players()
        set_player(flip_start_players, 1, 9, 0.0, 0.0, 0.5)
        flip_start = entry_sample(
            1,
            players=flip_start_players,
            ball=(0.0, 0.4, 0.0),
            active=(1, 9),
        )
        verifier3 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec3 = verifier3.record_from_sample(
            "standing_tackle", flip_start, actor_slot=1
        )
        flip_next_players = player_entry_players()
        set_player(flip_next_players, 0, 4, 1.0, 0.0, 0.0)
        verifier3.observe(
            entry_sample(
                2,
                players=flip_next_players,
                ball=(0.0, 0.4, 0.0),
                active=(1, 9),
            )
        )
        self.assertTrue(rec3.confirmed)
        self.assertEqual(rec3.evidence["reason"], "possession_flipped")

    def test_skill_lateral_juke_marker_separation_and_retention(self):
        start_players = player_entry_players()
        # Marker 10 ft away so slight motion does not separate.
        set_player(start_players, 1, 9, 0.0, 0.0, 10.0)
        start = entry_sample(
            1,
            players=start_players,
            ball=(0.5, 0.4, 0.0),
            active=(4, 9),
        )
        verifier = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec = verifier.record_from_sample("skill_roulette", start)
        moved_players = [list(row) for row in start_players]
        set_player(moved_players, 0, 4, 0.0, 0.0, 3.5)
        verifier.observe(
            entry_sample(
                2,
                players=moved_players,
                ball=(0.5, 0.4, 0.0),
                active=(4, 9),
            )
        )
        self.assertTrue(rec.confirmed)
        self.assertGreaterEqual(rec.evidence["lateral_ft"], 2.5)

        # Small motion and no separation rejected.
        verifier2 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec2 = verifier2.record_from_sample("elastico", start)
        small_players = [list(row) for row in start_players]
        set_player(small_players, 0, 4, 0.0, 0.0, 0.4)
        verifier2.observe(
            entry_sample(
                2,
                players=small_players,
                ball=(0.5, 0.4, 0.0),
                active=(4, 9),
            )
        )
        self.assertFalse(rec2.confirmed)

        # Marker separation confirm.
        marker_start_players = player_entry_players()
        set_player(marker_start_players, 1, 9, 0.0, 0.0, 4.0)
        marker_start = entry_sample(
            1,
            players=marker_start_players,
            ball=(0.5, 0.4, 0.0),
            active=(4, 9),
        )
        verifier3 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec3 = verifier3.record_from_sample("skill_stepover", marker_start)
        marker_next = [list(row) for row in marker_start_players]
        set_player(marker_next, 1, 9, 0.0, 0.0, 8.0)
        verifier3.observe(
            entry_sample(
                2,
                players=marker_next,
                ball=(0.5, 0.4, 0.0),
                active=(4, 9),
            )
        )
        self.assertTrue(rec3.confirmed)
        self.assertGreaterEqual(rec3.evidence["marker_separation_ft"], 1.5)

        # Loss of ball retention rejected even with lateral movement.
        verifier4 = FA.ActionEffectVerifier(team=0, attack_dir="left")
        rec4 = verifier4.record_from_sample("ball_roll_left", start)
        lost_players = [list(row) for row in start_players]
        set_player(lost_players, 0, 4, 0.0, 0.0, 3.5)
        verifier4.observe(
            entry_sample(
                2,
                players=lost_players,
                ball=(0.5, 0.4, 35.0),
                active=(4, 9),
            )
        )
        self.assertFalse(rec4.confirmed)

    def test_summary_aggregates_and_examples(self):
        verifier = FA.ActionEffectVerifier(team=0, attack_dir="left")
        for seq in (1, 3):
            start = entry_sample(seq, attempted=(0, 0), completed=(0, 0))
            verifier.record_from_sample("short_pass", start, target_slot=2)
            verifier.observe(
                entry_sample(
                    seq + 1,
                    ball=(2.0, 0.4, 0.0),
                    attempted=(1, 0),
                    completed=(1, 0),
                )
            )
        verifier.record_from_sample("short_pass", entry_sample(5), target_slot=2)
        verifier.finalize()
        summary = verifier.summary()
        entry = summary["short_pass"]
        self.assertEqual(set(entry), {"fired", "confirmed", "rate", "examples"})
        self.assertEqual(entry["fired"], 3)
        self.assertEqual(entry["confirmed"], 2)
        self.assertAlmostEqual(entry["rate"], 2 / 3, places=3)
        self.assertEqual(len(entry["examples"]), 3)
        for example in entry["examples"]:
            self.assertIn("confirmed", example)
            self.assertIn("evidence", example)


class ReplaySanityTests(unittest.TestCase):
    REPLAY_PATH = (
        SCRIPTS.parent
        / "build/macos/logs/agent-play/20261218-080500-053d9d/pitch-positions.jsonl"
    )

    def test_offline_replay_tracker_latency_and_roles(self):
        if not self.REPLAY_PATH.is_file():
            self.skipTest("ignored replay pitch-positions.jsonl not present")
        tracker = FA.TacticalTracker(team=0, attack_dir="left")
        durations_ns = []
        samples = 0
        play_samples = 0
        complete_role_snapshots = 0
        with self.REPLAY_PATH.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                started = time.perf_counter_ns()
                snap = tracker.update(data)
                elapsed = time.perf_counter_ns() - started
                durations_ns.append(elapsed)
                samples += 1
                self.assertIn(snap.possession, ("ours", "theirs", "loose", "keeper_hold"))
                if snap.is_play:
                    play_samples += 1
                    if len(snap.teams[0]) == 5 and len(snap.teams[1]) == 5:
                        roles0 = {p.role for p in snap.teams[0].values()}
                        roles1 = {p.role for p in snap.teams[1].values()}
                        if roles0 == set(FA.ROLES) and roles1 == set(FA.ROLES):
                            complete_role_snapshots += 1
        self.assertGreater(samples, 10000)
        self.assertGreater(play_samples, 1000)
        self.assertGreater(complete_role_snapshots, 1000)
        mean_us = sum(durations_ns) / len(durations_ns) / 1000.0
        ordered = sorted(durations_ns)
        p99_us = ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))] / 1000.0
        max_us = ordered[-1] / 1000.0
        print(
            "replay tracker: samples={} mean={:.2f}us p99={:.2f}us max={:.2f}us".format(
                samples, mean_us, p99_us, max_us
            )
        )
        self.assertLess(mean_us, 100.0)
        # Final play states should compile semantic actions without error.
        compiler = FA.ActionCompiler(team=0, attack_dir="left", tracker=tracker)
        last_snapshot = tracker.last_snapshot
        if last_snapshot is not None and len(last_snapshot.teammates) >= 2:
            slot = next(
                s for s in last_snapshot.teammates if s != last_snapshot.carrier_slot
            )
            ticks = compiler.short_pass(slot, 0.6, last_snapshot)
            for tick in ticks:
                pad._validate_action_dict(tick, "test")
            shot_ticks = compiler.shoot("auto", 0.8, last_snapshot)
            for tick in shot_ticks:
                pad._validate_action_dict(tick, "test")


if __name__ == "__main__":
    unittest.main(verbosity=2)
