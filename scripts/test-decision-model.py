#!/usr/bin/env python3
"""Offline unit tests for the Gemini Decision Models adapter and benchmark."""

from __future__ import annotations

import base64
import copy
import io
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import decision_model as dm  # noqa: E402
import decision_model_bench as bench  # noqa: E402


def make_context(situation, home_attack="left"):
    snapshot, previous = bench._make_synthetic_snapshot(situation, home_attack, 9000)
    return dm.build_context(snapshot, 0, home_attack, history=previous)


def choice_answer(choice, confidence):
    return {"type": "choice", "choice": choice, "confidence": confidence}


def noul_answer(probability, confidence):
    return {"type": "noul", "noul": probability, "confidence": confidence}


class FakeResponse:
    def __init__(self, body, status=200):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self._body = body
        self.status = status

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


def api_success_response():
    return {
        "answers": {
            "has_control": {"type": "noul", "noul": 0.94, "confidence": 0.94},
            "action": {
                "type": "choice",
                "choice": "pass",
                "probabilities": {"pass": 0.81, "carry": 0.12, "shield": 0.07},
                "confidence": 0.81,
            },
            "pass_target": {
                "type": "choice",
                "choice": "slot_1",
                "probabilities": {"slot_1": 0.72, "slot_2": 0.28},
                "confidence": 0.72,
            },
            "if_closed": {
                "type": "choice",
                "choice": "shield",
                "probabilities": {"shield": 0.77, "carry": 0.15, "pass": 0.08},
                "confidence": 0.77,
            },
            "option_quality": {
                "type": "score",
                "score": 2.14,
                "legend": {
                    "0": dm.OPTION_QUALITY_CRITERIA[0],
                    "1": dm.OPTION_QUALITY_CRITERIA[1],
                    "2": dm.OPTION_QUALITY_CRITERIA[2],
                    "3": dm.OPTION_QUALITY_CRITERIA[3],
                },
                "probabilities": {"0": 0.01, "1": 0.12, "2": 0.59, "3": 0.28},
                "confidence": 0.69,
            },
        },
        "usage": {
            "total_input_tokens": 412,
            "input_tokens_by_modality": [{"modality": "text", "tokens": 412}],
            "total_output_tokens": 0,
            "total_tokens": 412,
        },
    }


class AttackAndContextTests(unittest.TestCase):
    def test_attack_x_mapping(self):
        self.assertEqual(dm.attack_x(0, "left"), 1.0)
        self.assertEqual(dm.attack_x(1, "left"), -1.0)
        self.assertEqual(dm.attack_x(0, "right"), -1.0)
        self.assertEqual(dm.attack_x(1, "right"), 1.0)
        with self.assertRaises(ValueError):
            dm.attack_x(2, "left")
        with self.assertRaises(ValueError):
            dm.attack_x(0, "up")

    def test_synthetic_situations_classified(self):
        expected_actions = {
            "kickoff": "carry",
            "open_attack": "carry",
            "pressured_carry": "pass",
            "shooting_zone": "shoot",
            "keeper_hold": "keeper_pass",
            "defending_tackle": "tackle",
            "chasing": "chase",
        }
        for situation in bench.ALL_SITUATIONS:
            context = make_context(situation)
            self.assertEqual(context["situation"], situation)
            self.assertGreaterEqual(len(context["legal_actions"]), 2)
            baseline = dm.baseline_decision(context)
            self.assertIn(baseline["action"], context["legal_actions"])
            self.assertEqual(baseline["action"], expected_actions[situation])
            self.assertEqual(context["window"]["samples"], 2)
            self.assertEqual(context["window"]["lookback_ms"], 40.0)
            self.assertEqual(context["window"]["velocity_source"], "history")
            self.assertAlmostEqual(context["ball"]["vel_fwd"], 4.0, places=1)
            self.assertGreater(context["ball"]["speed"], 3.0)

    def test_home_attack_right_keeps_attacking_frame_consistent(self):
        left = make_context("shooting_zone", "left")
        right = make_context("shooting_zone", "right")
        self.assertEqual(left["attacking_side"], "right")
        self.assertEqual(right["attacking_side"], "left")
        self.assertAlmostEqual(left["active"]["fwd"], right["active"]["fwd"], places=1)
        self.assertAlmostEqual(left["active"]["lat"], right["active"]["lat"], places=1)
        self.assertAlmostEqual(left["goal_distance"], right["goal_distance"], places=1)
        self.assertEqual(left["situation"], right["situation"])
        self.assertEqual(left["legal_actions"], right["legal_actions"])

    def test_carrying_and_pressure_flags(self):
        pressured = make_context("pressured_carry")
        self.assertTrue(pressured["carrying"])
        self.assertFalse(pressured["shot_ready"])
        self.assertLessEqual(pressured["active"]["nearest_def"], dm.DEFENDER_PRESSURE)
        self.assertIsNotNone(pressured["open_target"])

        shooting = make_context("shooting_zone")
        self.assertTrue(shooting["shot_ready"])
        self.assertIn("shoot", shooting["legal_actions"])
        self.assertLessEqual(shooting["goal_distance"], dm.SHOT_RANGE)

        keeper = make_context("keeper_hold")
        self.assertTrue(keeper["keeper_pose"])
        self.assertEqual(keeper["legal_actions"], ["keeper_pass", "hold"])

        defending = make_context("defending_tackle")
        self.assertTrue(defending["defending_close"])
        self.assertEqual(defending["legal_actions"], ["tackle", "contain"])

        chasing = make_context("chasing")
        self.assertFalse(chasing["carrying"])
        self.assertEqual(chasing["legal_actions"], ["chase", "contain"])

    def test_teammates_sorted_and_metrics_bounded(self):
        context = make_context("open_attack")
        distances = [mate["distance"] for mate in context["teammates"]]
        self.assertEqual(distances, sorted(distances))
        slots = [mate["slot"] for mate in context["teammates"]]
        self.assertNotIn(context["active"]["slot"], slots)
        for mate in context["teammates"]:
            self.assertGreaterEqual(mate["lane_openness"], 0.0)
            self.assertLessEqual(mate["lane_openness"], 1.0)
            self.assertGreaterEqual(mate["defender_clearance"], 0.0)
            self.assertIsInstance(mate["angle"], int)
            self.assertGreaterEqual(mate["angle"], -180)
            self.assertLessEqual(mate["angle"], 180)
        defender_distances = [item["distance"] for item in context["defenders"]]
        self.assertEqual(defender_distances, sorted(defender_distances))

    def test_lane_openness_and_clearance(self):
        snapshot = {
            "ok": True,
            "seq": 1,
            "monotonic_ns": 1000000000,
            "phase": 12,
            "paused": 0,
            "clock": 10,
            "play_ticks": 200,
            "score": [1, 2],
            "active": [4, 5],
            "handler": 4,
            "candidate_team": 0,
            "candidate_slot": 4,
            "ball": [10.0, 0.4, 0.0],
            "vector32": [0.0, 0.0, 0.0],
            "players": [
                [4, 0, 10.0, 0.0, 0.0],
                [1, 0, 20.0, 0.0, 0.0],
                [5, 1, 15.0, 0.0, 0.0],
                [6, 1, 15.0, 0.0, 12.0],
            ],
        }
        context = dm.build_context(snapshot, 0, "left")
        self.assertEqual(context["window"]["samples"], 1)
        self.assertEqual(context["window"]["velocity_source"], "vector32")
        self.assertEqual(context["score"]["us"], 1)
        self.assertEqual(context["score"]["opp"], 2)
        mate = context["teammates"][0]
        self.assertEqual(mate["slot"], 1)
        self.assertEqual(mate["defender_clearance"], 5.0)
        self.assertLess(mate["lane_openness"], 0.1)
        self.assertEqual(context["situation"], "open_attack")

    def test_active_fallback_and_invalid_input(self):
        snapshot, _ = bench._make_synthetic_snapshot("open_attack", "left", 9010)
        snapshot = copy.deepcopy(snapshot)
        snapshot["active"] = [-1, -1]
        context = dm.build_context(snapshot, 0, "left")
        self.assertIn(context["active"]["slot"], [0, 1, 2, 3, 4])
        with self.assertRaises(ValueError):
            dm.build_context(snapshot, 2, "left")
        broken = copy.deepcopy(snapshot)
        broken["players"] = []
        with self.assertRaises(ValueError):
            dm.build_context(broken, 0, "left")

    def test_history_expired_or_reordered_falls_back(self):
        snapshot, previous = bench._make_synthetic_snapshot("open_attack", "left", 9020)
        old_previous = copy.deepcopy(previous[0])
        old_previous["monotonic_ns"] -= 900_000_000
        context = dm.build_context(snapshot, 0, "left", history=[old_previous])
        self.assertEqual(context["window"]["samples"], 1)
        self.assertEqual(context["window"]["velocity_source"], "vector32")
        self.assertAlmostEqual(context["ball"]["vel_fwd"], 4.0, places=1)
        reordered = dm.build_context(
            snapshot, 0, "left", history=[previous[0], copy.deepcopy(previous[0])]
        )
        self.assertEqual(reordered["window"]["samples"], 2)
        self.assertEqual(reordered["window"]["velocity_source"], "history")


class FormatterTests(unittest.TestCase):
    def test_text_and_json_cover_required_tactical_fields(self):
        context = make_context("pressured_carry")
        text = dm.format_tactical_text(context)
        payload = json.loads(dm.format_compact_json(context))
        self.assertIsInstance(text, str)
        for token in (
            "score us",
            "clock",
            "attacks",
            "situation pressured_carry",
            "Ball:",
            "vel fwd",
            "window",
            "Active:",
            "Teammates(by dist):",
            "Defenders(nearest):",
            "Legal:",
            "open_target",
        ):
            self.assertIn(token, text)
        self.assertEqual(payload["situation"], "pressured_carry")
        self.assertEqual(payload["legal_actions"], context["legal_actions"])
        self.assertEqual(payload["active"]["slot"], context["active"]["slot"])
        self.assertEqual(payload["ball"]["fwd"], context["ball"]["fwd"])
        self.assertEqual(payload["ball"]["h"], context["ball"]["h"])
        self.assertEqual(len(payload["teammates"]), len(context["teammates"]))
        self.assertEqual(
            payload["teammates"][0]["defender_clearance"],
            context["teammates"][0]["defender_clearance"],
        )
        self.assertEqual(len(payload["defenders"]), 3)
        self.assertEqual(
            dm.tactical_features(context), json.loads(dm.format_compact_json(context))
        )

    def test_text_token_budget_and_determinism(self):
        for situation in bench.ALL_SITUATIONS:
            context = make_context(situation)
            text = dm.format_tactical_text(context)
            tokens = dm.estimate_text_tokens(text)
            self.assertGreaterEqual(tokens, 130, situation)
            self.assertLessEqual(tokens, 180, situation)
            self.assertEqual(text, dm.format_tactical_text(context))
            json_text = dm.format_compact_json(context)
            self.assertEqual(json_text, dm.format_compact_json(context))
            self.assertIsInstance(json.loads(json_text), dict)

    def test_ascii_pitch_header_and_grid(self):
        context = make_context("shooting_zone")
        text = dm.format_ascii_pitch(context)
        lines = text.splitlines()
        self.assertEqual(len(lines), 3 + 11)
        self.assertIn("score us", lines[0])
        self.assertIn("situation shooting_zone", lines[0])
        self.assertIn("ball fwd", lines[1])
        self.assertIn("pitch fwd -60..+60", lines[2])
        self.assertIn("legal ", lines[2])
        grid = lines[3:]
        self.assertTrue(all(len(row) == 25 for row in grid))
        joined = "".join(grid)
        self.assertTrue("A" in joined or "@" in joined)
        self.assertTrue("x" in joined or "t" in joined)
        self.assertTrue(any(ch in joined for ch in "o@*"))
        self.assertEqual(text, dm.format_ascii_pitch(context))

    def test_formatter_selection_and_invalid_name(self):
        context = make_context("open_attack")
        for name in dm.FORMAT_NAMES:
            payload = dm.build_input(name, context)
            self.assertIsInstance(payload, str)
        with self.assertRaises(ValueError):
            dm.build_input("unknown", context)

    def test_image_multimodal_hybrid_and_visual_only(self):
        context = make_context("open_attack")
        with tempfile.TemporaryDirectory(dir=str(HERE)) as tmp:
            png_path = Path(tmp) / "frame.png"
            jpeg_path = Path(tmp) / "frame.jpeg"
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"fake-png-body"
            jpeg_bytes = b"\xff\xd8\xff" + b"fake-jpeg-body"
            png_path.write_bytes(png_bytes)
            jpeg_path.write_bytes(jpeg_bytes)
            hybrid = dm.format_tactical_text(
                context, image_path=png_path, image_mode="hybrid"
            )
            self.assertIsInstance(hybrid, list)
            self.assertEqual(len(hybrid), 2)
            self.assertEqual(hybrid[0]["type"], "text")
            self.assertEqual(hybrid[1]["type"], "image")
            self.assertEqual(hybrid[1]["mime_type"], "image/png")
            self.assertEqual(hybrid[1]["resolution"], "low")
            self.assertEqual(base64.b64decode(hybrid[1]["data"]), png_bytes)
            visual = dm.format_compact_json(
                context, image_path=jpeg_path, image_mode="visual_only",
                image_resolution="high",
            )
            self.assertEqual(len(visual), 1)
            self.assertEqual(visual[0]["mime_type"], "image/jpeg")
            self.assertEqual(visual[0]["resolution"], "high")
            self.assertEqual(base64.b64decode(visual[0]["data"]), jpeg_bytes)
            self.assertGreater(
                dm.estimate_input_tokens(hybrid), dm.estimate_input_tokens(hybrid[0])
            )
            self.assertGreater(dm.input_text_chars(hybrid), 0)
            with self.assertRaises(ValueError):
                dm.encode_image_block(png_path, "huge")
            bad_path = Path(tmp) / "frame.gif"
            bad_path.write_bytes(b"GIF89a")
            with self.assertRaises(ValueError):
                dm.encode_image_block(bad_path)
            with self.assertRaises(ValueError):
                dm.format_ascii_pitch(
                    context, image_path=png_path, image_mode="invalid"
                )


class QuestionTests(unittest.TestCase):
    def test_question_schema_for_all_situations(self):
        for situation in bench.ALL_SITUATIONS:
            context = make_context(situation)
            questions = dm.build_questions(context)
            dm.validate_questions(questions)
            self.assertIn("has_control", questions)
            self.assertEqual(questions["has_control"]["type"], "noul")
            self.assertIn("true_description", questions["has_control"]["criteria"])
            self.assertIn("false_description", questions["has_control"]["criteria"])
            self.assertEqual(questions["action"]["type"], "choice")
            self.assertEqual(
                set(questions["action"]["criteria"]), set(context["legal_actions"])
            )
            self.assertEqual(questions["if_closed"]["type"], "choice")
            self.assertEqual(
                set(questions["if_closed"]["criteria"]), set(context["legal_actions"])
            )
            self.assertEqual(questions["option_quality"]["type"], "score")
            self.assertGreaterEqual(len(questions["option_quality"]["criteria"]), 2)
            self.assertTrue(
                all(level.strip() for level in questions["option_quality"]["criteria"])
            )
            self.assertTrue(
                all(
                    description.strip()
                    for description in questions["action"]["criteria"].values()
                )
            )
            has_pass_target = "pass_target" in questions
            self.assertEqual(
                has_pass_target, len(context["pass_candidates"]) >= 2
            )
            if has_pass_target:
                self.assertEqual(questions["pass_target"]["type"], "choice")
                expected = {
                    "slot_" + str(slot) for slot in context["pass_candidates"]
                }
                self.assertEqual(set(questions["pass_target"]["criteria"]), expected)
                for description in questions["pass_target"]["criteria"].values():
                    self.assertIn("lane=", description)

    def test_shooting_zone_has_single_pass_target_question_omitted(self):
        context = make_context("shooting_zone")
        self.assertEqual(len(context["pass_candidates"]), 1)
        questions = dm.build_questions(context)
        self.assertNotIn("pass_target", questions)
        self.assertIn("shoot", questions["action"]["criteria"])

    def test_validate_questions_rejects_invalid_shapes(self):
        context = make_context("open_attack")
        questions = dm.build_questions(context)
        bad_payloads = [
            {},
            {"bad key": {"type": "noul", "instructions": "x"}},
            {"x": {"type": "weird", "instructions": "x"}},
            {"x": {"type": "noul", "instructions": ""}},
            {
                "x": {
                    "type": "choice",
                    "instructions": "pick",
                    "criteria": {"one": "only"},
                }
            },
            {
                "x": {
                    "type": "score",
                    "instructions": "rate",
                    "criteria": ["only", "  "],
                }
            },
            {
                "x": {
                    "type": "noul",
                    "instructions": "check",
                    "criteria": {"true_description": 3},
                }
            },
        ]
        for payload in bad_payloads:
            with self.assertRaises(ValueError):
                dm.validate_questions(payload)
        self.assertIsNone(dm.validate_questions(questions))


class AssemblyTests(unittest.TestCase):
    def test_mock_decisions_assemble_exact_controller_keys(self):
        for situation in bench.ALL_SITUATIONS:
            context = make_context(situation)
            questions = dm.build_questions(context)
            answers = dm.mock_decision_answers(context, questions)
            controller = dm.assemble_controller_action(
                answers, context, "left", False
            )
            self.assertEqual(set(controller), {"lx", "ly", "buttons", "rt"})
            self.assertGreaterEqual(controller["lx"], -1.0)
            self.assertLessEqual(controller["lx"], 1.0)
            self.assertGreaterEqual(controller["ly"], -1.0)
            self.assertLessEqual(controller["ly"], 1.0)
            self.assertIn(controller["buttons"], ("", "A", "B", "X"))
            self.assertIn(controller["rt"], (0.0, dm.SPRINT_RT))
            again = dm.assemble_controller_action(answers, context, "left", False)
            self.assertEqual(controller, again)
            resolved = dm.resolve_decision(answers, context)
            self.assertEqual(resolved["action"], dm.baseline_decision(context)["action"])
            self.assertEqual(resolved["controller"], controller)

    def test_action_button_mapping_and_flip_z(self):
        shooting = make_context("shooting_zone")
        shoot_answers = {
            "action": choice_answer("shoot", 0.9),
            "if_closed": choice_answer("shield", 0.8),
            "has_control": noul_answer(0.9, 0.9),
        }
        normal = dm.assemble_controller_action(shoot_answers, shooting, "left", False)
        flipped = dm.assemble_controller_action(shoot_answers, shooting, "left", True)
        self.assertEqual(normal["buttons"], "B")
        self.assertEqual(normal["rt"], dm.SPRINT_RT)
        self.assertAlmostEqual(normal["lx"] * normal["lx"] + normal["ly"] * normal["ly"], 1.0)
        self.assertAlmostEqual(normal["ly"], -flipped["ly"])
        self.assertAlmostEqual(normal["lx"], flipped["lx"])
        self.assertNotEqual(normal["ly"], 0.0)

        pressured = make_context("pressured_carry")
        pass_answers = {
            "action": choice_answer("pass", 0.9),
            "pass_target": choice_answer("slot_1", 0.85),
            "if_closed": choice_answer("shield", 0.8),
            "has_control": noul_answer(0.9, 0.9),
        }
        passed = dm.assemble_controller_action(pass_answers, pressured, "left", False)
        self.assertEqual(passed["buttons"], "A")
        self.assertEqual(passed["rt"], dm.SPRINT_RT)
        resolved = dm.resolve_decision(pass_answers, pressured)
        self.assertEqual(resolved["target_slot"], 1)

        keeper = make_context("keeper_hold")
        keeper_answers = {
            "action": choice_answer("keeper_pass", 0.9),
            "pass_target": choice_answer("slot_4", 0.8),
            "if_closed": choice_answer("hold", 0.8),
        }
        keeper_action = dm.assemble_controller_action(
            keeper_answers, keeper, "left", False
        )
        self.assertEqual(keeper_action["buttons"], "A")
        self.assertEqual(keeper_action["rt"], 0.0)

        hold_answers = {
            "action": choice_answer("hold", 0.9),
            "if_closed": choice_answer("keeper_pass", 0.8),
        }
        self.assertEqual(
            dm.assemble_controller_action(hold_answers, keeper, "left", False),
            {"lx": 0.0, "ly": 0.0, "buttons": "", "rt": 0.0},
        )

        defending = make_context("defending_tackle")
        tackle = dm.assemble_controller_action(
            {
                "action": choice_answer("tackle", 0.9),
                "if_closed": choice_answer("contain", 0.8),
            },
            defending,
            "left",
            False,
        )
        self.assertEqual(tackle["buttons"], "X")
        self.assertEqual(tackle["rt"], 0.0)
        contain = dm.assemble_controller_action(
            {
                "action": choice_answer("contain", 0.9),
                "if_closed": choice_answer("tackle", 0.8),
            },
            defending,
            "left",
            False,
        )
        self.assertEqual(contain["buttons"], "")
        self.assertEqual(contain["rt"], 0.0)

        chasing = make_context("chasing")
        chase = dm.assemble_controller_action(
            {
                "action": choice_answer("chase", 0.9),
                "if_closed": choice_answer("contain", 0.8),
            },
            chasing,
            "left",
            False,
        )
        self.assertEqual(chase["buttons"], "")
        self.assertEqual(chase["rt"], dm.SPRINT_RT)

    def test_shield_moves_away_from_nearest_defender(self):
        context = make_context("pressured_carry")
        answers = {
            "action": choice_answer("shield", 0.9),
            "if_closed": choice_answer("carry", 0.8),
            "has_control": noul_answer(0.9, 0.9),
        }
        controller = dm.assemble_controller_action(answers, context, "left", False)
        self.assertEqual(controller["buttons"], "")
        self.assertEqual(controller["rt"], 0.0)
        self.assertAlmostEqual(
            controller["lx"] * controller["lx"] + controller["ly"] * controller["ly"],
            1.0,
        )
        nearest = context["defenders"][0]
        self.assertNotEqual(nearest["forward"], 0.0)

    def test_home_attack_right_and_mismatch(self):
        context = make_context("shooting_zone", "right")
        answers = {
            "action": choice_answer("shoot", 0.9),
            "if_closed": choice_answer("shield", 0.8),
            "has_control": noul_answer(0.9, 0.9),
        }
        right = dm.assemble_controller_action(answers, context, "right", False)
        left = dm.assemble_controller_action(answers, context, "right", False)
        self.assertEqual(right, left)
        self.assertEqual(right["buttons"], "B")
        with self.assertRaises(ValueError):
            dm.assemble_controller_action(answers, context, "left", False)

    def test_low_confidence_uses_if_closed_fallback(self):
        context = make_context("pressured_carry")
        answers = {
            "action": choice_answer("pass", 0.59),
            "pass_target": choice_answer("slot_1", 0.9),
            "if_closed": choice_answer("shield", 0.75),
            "has_control": noul_answer(0.9, 0.9),
        }
        resolved = dm.resolve_decision(answers, context)
        self.assertEqual(resolved["action"], "shield")
        self.assertEqual(resolved["action_source"], "if_closed")
        self.assertEqual(resolved["gate_reason"], "low_confidence")
        self.assertEqual(resolved["action_confidence"], 0.75)
        threshold_answers = dict(answers)
        threshold_answers["action"] = choice_answer("pass", 0.60)
        accepted = dm.resolve_decision(threshold_answers, context)
        self.assertEqual(accepted["action"], "pass")
        self.assertEqual(accepted["action_source"], "action")
        self.assertIsNone(accepted["gate_reason"])

    def test_low_confidence_fallback_defaults_when_if_closed_missing_or_same(self):
        context = make_context("pressured_carry")
        expected = dm.default_fallback_action(context, primary="pass")
        for if_closed in (
            None,
            choice_answer("pass", 0.95),
            choice_answer("shield", 0.2),
            choice_answer("shoot", 0.9),
        ):
            answers = {"action": choice_answer("pass", 0.3)}
            if if_closed is not None:
                answers["if_closed"] = if_closed
            resolved = dm.resolve_decision(answers, context)
            self.assertEqual(resolved["action"], expected)
            self.assertEqual(resolved["action_source"], "default_fallback")
            self.assertIn("low_confidence", resolved["gate_reason"])
            self.assertIn("default", resolved["gate_reason"])

    def test_invalid_action_uses_fallback(self):
        context = make_context("kickoff")
        answers = {
            "action": choice_answer("shoot", 0.95),
            "if_closed": choice_answer("pass", 0.8),
            "has_control": noul_answer(0.9, 0.9),
        }
        resolved = dm.resolve_decision(answers, context)
        self.assertEqual(resolved["action"], "pass")
        self.assertEqual(resolved["action_source"], "if_closed")
        self.assertEqual(resolved["gate_reason"], "invalid_action")

    def test_control_gate_rejects_control_action(self):
        context = make_context("shooting_zone")
        base = {
            "action": choice_answer("shoot", 0.9),
            "if_closed": choice_answer("shield", 0.8),
        }
        gated = dm.resolve_decision(
            dict(base, has_control=noul_answer(0.1, 0.9)), context
        )
        self.assertEqual(gated["action"], "shield")
        self.assertEqual(gated["action_source"], "if_closed")
        self.assertEqual(gated["gate_reason"], "control_gate")
        weak = dm.resolve_decision(
            dict(base, has_control=noul_answer(0.1, 0.5)), context
        )
        self.assertEqual(weak["action"], "shoot")
        confident_control = dm.resolve_decision(
            dict(base, has_control=noul_answer(0.8, 0.9)), context
        )
        self.assertEqual(confident_control["action"], "shoot")

    def test_marked_pass_target_uses_if_closed_fallback(self):
        context = make_context("pressured_carry")
        context = copy.deepcopy(context)
        target_slot = context["pass_candidates"][0]
        for mate in context["teammates"]:
            if mate["slot"] == target_slot:
                mate["defender_clearance"] = 1.2
                mate["lane_openness"] = 0.1
                break
        context["open_target"] = None
        answers = {
            "action": choice_answer("pass", 0.9),
            "pass_target": choice_answer("slot_" + str(target_slot), 0.9),
            "if_closed": choice_answer("shield", 0.8),
            "has_control": noul_answer(0.9, 0.9),
        }
        resolved = dm.resolve_decision(answers, context)
        self.assertEqual(resolved["action"], "shield")
        self.assertEqual(resolved["action_source"], "if_closed")
        self.assertEqual(resolved["gate_reason"], "if_closed_marked")
        controller = dm.assemble_controller_action(answers, context, "left", False)
        self.assertEqual(controller["buttons"], "")

    def test_pass_target_confidence_and_defaults(self):
        context = make_context("pressured_carry")
        answers = {
            "action": choice_answer("pass", 0.9),
            "if_closed": choice_answer("shield", 0.8),
            "has_control": noul_answer(0.9, 0.9),
        }
        resolved = dm.resolve_decision(answers, context)
        self.assertEqual(resolved["target_slot"], context["open_target"])
        low_conf = dict(
            answers,
            pass_target=choice_answer(
                "slot_" + str(context["pass_candidates"][-1]), 0.2
            ),
        )
        self.assertEqual(
            dm.resolve_decision(low_conf, context)["target_slot"],
            context["open_target"],
        )
        invalid = dict(answers, pass_target=choice_answer("slot_99", 0.9))
        self.assertEqual(
            dm.resolve_decision(invalid, context)["target_slot"],
            context["open_target"],
        )


class MockClientTests(unittest.TestCase):
    def test_default_mock_client_schema(self):
        client = dm.GoogleDecisionClient()
        self.assertEqual(client.mode, "mock")
        self.assertEqual(client.model, "gemini-decision-2")
        context = make_context("pressured_carry")
        questions = dm.build_questions(context)
        result = client.create_decision(
            input=dm.format_tactical_text(context),
            questions=questions,
            mock_context=context,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "mock")
        self.assertEqual(result["transport"], "mock")
        self.assertEqual(result["model"], "gemini-decision-2")
        self.assertEqual(result["http_status"], 200)
        self.assertIsNone(result["error"])
        self.assertGreaterEqual(result["rtt_ms"], 0.0)
        self.assertIsInstance(result["rtt_ms"], float)
        self.assertEqual(set(result["answers"]), set(questions))
        self.assertEqual(result["answers"]["action"]["choice"], "pass")
        for answer in result["answers"].values():
            self.assertIn(answer["type"], ("noul", "choice", "score"))
            self.assertGreaterEqual(answer["confidence"], 0.0)
            self.assertLessEqual(answer["confidence"], 1.0)
            if answer["type"] == "choice":
                self.assertAlmostEqual(sum(answer["probabilities"].values()), 1.0)
            if answer["type"] == "score":
                self.assertAlmostEqual(sum(answer["probabilities"].values()), 1.0)
                expected = sum(
                    float(key) * value
                    for key, value in answer["probabilities"].items()
                )
                self.assertAlmostEqual(answer["score"], expected)
                self.assertEqual(set(answer["legend"]), set(answer["probabilities"]))
        usage = result["usage"]
        self.assertGreater(usage["total_input_tokens"], 0)
        self.assertEqual(usage["total_output_tokens"], 0)
        self.assertEqual(usage["total_tokens"], usage["total_input_tokens"])
        self.assertEqual(result["usage_source"], "mock_estimate")

    def test_generic_mock_without_context_and_model_choice(self):
        client = dm.GoogleDecisionClient(model="gemini-decision-1")
        questions = {
            "check": {"type": "noul", "instructions": "Is it true?"},
            "pick": {
                "type": "choice",
                "instructions": "Pick one.",
                "criteria": {"alpha": "a", "beta": "b"},
            },
            "rate": {
                "type": "score",
                "instructions": "Rate it.",
                "criteria": ["low", "mid", "high"],
            },
        }
        result = client.create_decision(
            input="plain text", questions=questions
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["model"], "gemini-decision-1")
        self.assertEqual(set(result["answers"]), set(questions))
        self.assertAlmostEqual(
            sum(result["answers"]["pick"]["probabilities"].values()), 1.0
        )
        self.assertAlmostEqual(
            sum(result["answers"]["rate"]["probabilities"].values()), 1.0
        )
        override = client.create_decision(
            input="plain text",
            questions=questions,
            mock_answers={
                "check": {"type": "noul", "noul": 0.25, "confidence": 0.75}
            },
        )
        self.assertEqual(override["answers"]["check"]["noul"], 0.25)
        self.assertIn("pick", override["answers"])

    def test_mock_does_not_require_environment_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            client = dm.GoogleDecisionClient(mode="mock")
            result = client.create_decision(
                input="text",
                questions={
                    "q": {"type": "noul", "instructions": "yes?"},
                },
            )
            self.assertTrue(result["ok"])
        self.assertTrue(
            dm.GoogleDecisionClient(mode="mock").create_decision(
                input="text",
                questions={"q": {"type": "noul", "instructions": "yes?"}},
            )["ok"]
        )

    def test_client_validation_errors(self):
        with self.assertRaises(ValueError):
            dm.GoogleDecisionClient(mode="weird")
        with self.assertRaises(ValueError):
            dm.GoogleDecisionClient(model="gemini-text")
        with self.assertRaises(ValueError):
            dm.GoogleDecisionClient(transport="curl")
        with self.assertRaises(ValueError):
            dm.GoogleDecisionClient(timeout_s=0)
        client = dm.GoogleDecisionClient()
        questions = {"q": {"type": "noul", "instructions": "yes?"}}
        with self.assertRaises(ValueError):
            client.create_decision(input="", questions=questions)
        with self.assertRaises(ValueError):
            client.create_decision(input="x", questions={})
        with self.assertRaises(ValueError):
            client.create_decision(model="bad", input="x", questions=questions)


class RestClientTests(unittest.TestCase):
    def make_live_client(self, **kwargs):
        options = {
            "mode": "live",
            "transport": "rest",
            "api_key": "test-secret",
            "timeout_s": 2.5,
        }
        options.update(kwargs)
        return dm.GoogleDecisionClient(**options)

    def test_rest_request_shape_and_response_parsing(self):
        client = self.make_live_client()
        context = make_context("pressured_carry")
        questions = dm.build_questions(context)
        captured = {}
        response_payload = api_success_response()

        def fake_urlopen(request, timeout=None):
            captured["request"] = request
            captured["timeout"] = timeout
            return FakeResponse(response_payload, status=200)

        with mock.patch.object(dm.urllib.request, "urlopen", side_effect=fake_urlopen) as patched:
            result = client.create_decision(
                model="gemini-decision-1",
                input="compact input",
                questions=questions,
            )
        self.assertEqual(patched.call_count, 1)
        request = captured["request"]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(
            request.full_url,
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        )
        headers = {key.lower(): value for key, value in request.headers.items()}
        self.assertEqual(headers.get("x-goog-api-key"), "test-secret")
        self.assertEqual(headers.get("content-type"), "application/json")
        self.assertEqual(captured["timeout"], 2.5)
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["model"], "gemini-decision-1")
        self.assertEqual(body["input"], "compact input")
        self.assertEqual(body["questions"], questions)
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "live")
        self.assertEqual(result["transport"], "rest")
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(result["error"], None)
        self.assertGreaterEqual(result["rtt_ms"], 0.0)
        self.assertEqual(result["usage_source"], "api")
        self.assertEqual(result["usage"]["total_input_tokens"], 412)
        self.assertEqual(result["usage"]["total_output_tokens"], 0)
        self.assertEqual(result["answers"]["has_control"]["noul"], 0.94)
        self.assertEqual(result["answers"]["action"]["choice"], "pass")
        self.assertAlmostEqual(
            sum(result["answers"]["action"]["probabilities"].values()), 1.0
        )
        self.assertEqual(result["answers"]["option_quality"]["score"], 2.14)

    def test_rest_usage_fallback_and_attachment_input(self):
        client = self.make_live_client()
        questions = {"q": {"type": "noul", "instructions": "yes?"}}
        response_payload = {
            "answers": {"q": {"type": "noul", "noul": 0.0, "confidence": 1.0}}
        }

        def fake_urlopen(request, timeout=None):
            return FakeResponse(response_payload, status=200)

        with mock.patch.object(dm.urllib.request, "urlopen", side_effect=fake_urlopen):
            result = client.create_decision(
                input=[{"type": "text", "text": "hello"}], questions=questions
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["usage_source"], "estimated")
        self.assertGreater(result["usage"]["total_input_tokens"], 0)
        self.assertEqual(result["answers"]["q"]["noul"], 0.0)

    def test_rest_http_error_is_graceful_and_sanitized(self):
        client = self.make_live_client()
        questions = {"q": {"type": "noul", "instructions": "yes?"}}
        error_body = json.dumps(
            {"error": {"code": "rate_limited", "message": "Too many requests test-secret"}}
        ).encode("utf-8")

        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(
                request.full_url,
                429,
                "Too Many Requests",
                hdrs=None,
                fp=io.BytesIO(error_body),
            )

        with mock.patch.object(dm.urllib.request, "urlopen", side_effect=fake_urlopen) as patched:
            result = client.create_decision(input="x", questions=questions)
        self.assertEqual(patched.call_count, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["http_status"], 429)
        self.assertIn("HTTP 429", result["error"])
        self.assertIn("Too many requests", result["error"])
        self.assertNotIn("test-secret", result["error"])
        self.assertEqual(result["answers"], {})
        self.assertGreaterEqual(result["rtt_ms"], 0.0)

    def test_rest_network_failure_is_graceful(self):
        client = self.make_live_client()
        questions = {"q": {"type": "noul", "instructions": "yes?"}}

        def fake_urlopen(request, timeout=None):
            raise urllib.error.URLError("timed out test-secret")

        with mock.patch.object(dm.urllib.request, "urlopen", side_effect=fake_urlopen) as patched:
            result = client.create_decision(input="x", questions=questions)
        self.assertEqual(patched.call_count, 1)
        self.assertFalse(result["ok"])
        self.assertIsNone(result["http_status"])
        self.assertIn("request_failed", result["error"])
        self.assertNotIn("test-secret", result["error"])
        self.assertGreaterEqual(result["rtt_ms"], 0.0)

    def test_rest_invalid_json_and_invalid_answers(self):
        client = self.make_live_client()
        questions = {"q": {"type": "noul", "instructions": "yes?"}}
        with mock.patch.object(
            dm.urllib.request,
            "urlopen",
            return_value=FakeResponse("not-json", status=200),
        ):
            bad_json = client.create_decision(input="x", questions=questions)
        self.assertFalse(bad_json["ok"])
        self.assertEqual(bad_json["http_status"], 200)
        self.assertIn("invalid_json", bad_json["error"])

        wrong = {
            "answers": {"q": {"type": "noul", "noul": 2.0, "confidence": 1.0}}
        }
        with mock.patch.object(
            dm.urllib.request,
            "urlopen",
            return_value=FakeResponse(wrong, status=200),
        ):
            bad_answer = client.create_decision(input="x", questions=questions)
        self.assertFalse(bad_answer["ok"])
        self.assertIn("invalid_response", bad_answer["error"])

    def test_missing_key_in_live_does_not_call_network(self):
        client = dm.GoogleDecisionClient(mode="live", transport="rest", api_key=None)
        questions = {"q": {"type": "noul", "instructions": "yes?"}}
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(dm.urllib.request, "urlopen") as patched:
                result = client.create_decision(input="x", questions=questions)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "missing_api_key")
        self.assertIsNone(result["http_status"])
        self.assertEqual(patched.call_count, 0)

    def test_environment_key_precedence_only_in_live(self):
        questions = {"q": {"type": "noul", "instructions": "yes?"}}
        seen_keys = []

        def fake_urlopen(request, timeout=None):
            headers = {key.lower(): value for key, value in request.headers.items()}
            seen_keys.append(headers.get("x-goog-api-key"))
            return FakeResponse(api_success_response_for(questions), status=200)

        env = {"GEMINI_API_KEY": "gemini-key", "GOOGLE_API_KEY": "google-key"}
        with mock.patch.dict(os.environ, env, clear=True):
            client = self.make_live_client(api_key=None)
            with mock.patch.object(dm.urllib.request, "urlopen", side_effect=fake_urlopen):
                first = client.create_decision(input="x", questions=questions)
        self.assertTrue(first["ok"])
        self.assertEqual(seen_keys[-1], "gemini-key")

        env2 = {"GOOGLE_API_KEY": "google-key"}
        with mock.patch.dict(os.environ, env2, clear=True):
            client = self.make_live_client(api_key=None)
            with mock.patch.object(dm.urllib.request, "urlopen", side_effect=fake_urlopen):
                second = client.create_decision(input="x", questions=questions)
        self.assertTrue(second["ok"])
        self.assertEqual(seen_keys[-1], "google-key")

        with mock.patch.dict(os.environ, env2, clear=True):
            mock_client = dm.GoogleDecisionClient(mode="mock")
            mock_client.create_decision(input="x", questions=questions)
        # Mock mode never reads the key; no live request occurred.
        self.assertEqual(len(seen_keys), 2)


def api_success_response_for(questions):
    answers = {}
    for key, question in questions.items():
        if question["type"] == "noul":
            answers[key] = {"type": "noul", "noul": 0.9, "confidence": 0.9}
        elif question["type"] == "choice":
            criteria = question["criteria"]
            first = sorted(criteria)[0]
            probabilities = {first: 0.8}
            rest = [item for item in sorted(criteria) if item != first]
            for item in rest:
                probabilities[item] = 0.2 / len(rest)
            answers[key] = {
                "type": "choice",
                "choice": first,
                "probabilities": probabilities,
                "confidence": 0.8,
            }
        else:
            criteria = question["criteria"]
            probabilities = {str(index): 1.0 / len(criteria) for index in range(len(criteria))}
            probabilities[str(len(criteria) - 1)] += 1.0 - sum(probabilities.values())
            score = sum(float(k) * v for k, v in probabilities.items())
            answers[key] = {
                "type": "score",
                "score": score,
                "legend": {str(i): criteria[i] for i in range(len(criteria))},
                "probabilities": probabilities,
                "confidence": max(probabilities.values()),
            }
    return {
        "answers": answers,
        "usage": {
            "total_input_tokens": 120,
            "input_tokens_by_modality": [{"modality": "text", "tokens": 120}],
            "total_output_tokens": 0,
            "total_tokens": 120,
        },
    }


class FakeSdkDecisions:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


class FakeSdkClient:
    def __init__(self, response):
        self.decisions = FakeSdkDecisions(response)


class FakeSdkResponse:
    def __init__(self, payload):
        self.answers = payload["answers"]
        self.usage = payload["usage"]


class SdkClientTests(unittest.TestCase):
    def test_sdk_transport_and_plain_conversion(self):
        questions = {"q": {"type": "noul", "instructions": "yes?"}}
        payload = api_success_response_for(questions)
        sdk = FakeSdkClient(FakeSdkResponse(payload))
        client = dm.GoogleDecisionClient(
            mode="live",
            transport="sdk",
            api_key="test-secret",
            timeout_s=1.0,
            sdk_client=sdk,
        )
        result = client.create_decision(input="sdk input", questions=questions)
        self.assertTrue(result["ok"])
        self.assertEqual(result["transport"], "sdk")
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(result["model"], "gemini-decision-2")
        self.assertEqual(result["answers"]["q"]["noul"], 0.9)
        self.assertEqual(len(sdk.decisions.calls), 1)
        call = sdk.decisions.calls[0]
        self.assertEqual(call["model"], "gemini-decision-2")
        self.assertEqual(call["input"], "sdk input")
        self.assertEqual(call["questions"], questions)

    def test_sdk_auto_prefers_injected_client_and_captures_errors(self):
        questions = {"q": {"type": "noul", "instructions": "yes?"}}
        payload = api_success_response_for(questions)
        sdk = FakeSdkClient(FakeSdkResponse(payload))
        client = dm.GoogleDecisionClient(
            mode="live",
            transport="auto",
            api_key="test-secret",
            sdk_client=sdk,
        )
        result = client.create_decision(input="auto input", questions=questions)
        self.assertTrue(result["ok"])
        self.assertEqual(result["transport"], "sdk")

        class BrokenDecisions:
            def create(self, **kwargs):
                raise RuntimeError("sdk boom test-secret")

        broken_client = type("Broken", (), {})()
        broken_client.decisions = BrokenDecisions()
        broken = dm.GoogleDecisionClient(
            mode="live",
            transport="sdk",
            api_key="test-secret",
            sdk_client=broken_client,
        )
        failed = broken.create_decision(input="auto input", questions=questions)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["transport"], "sdk")
        self.assertIn("request_failed", failed["error"])
        self.assertNotIn("test-secret", failed["error"])
        self.assertGreaterEqual(failed["rtt_ms"], 0.0)


class BenchTests(unittest.TestCase):
    def test_select_evenly(self):
        self.assertEqual(bench._select_evenly([], 2), [])
        self.assertEqual(bench._select_evenly([1, 2, 3], 5), [1, 2, 3])
        self.assertEqual(bench._select_evenly([10, 20, 30, 40, 50], 3), [10, 30, 50])
        self.assertEqual(bench._select_evenly([1, 2, 3, 4], 1), [3])

    def test_synthetic_extraction_when_trace_missing(self):
        missing = HERE / "does-not-exist-trace.jsonl"
        scenarios = bench.extract_scenarios(
            missing, per_situation=1, home_attack="left"
        )
        self.assertEqual(len(scenarios), len(bench.ALL_SITUATIONS))
        self.assertTrue(all(item["source"] == "synthetic" for item in scenarios))
        self.assertEqual(
            {item["situation"] for item in scenarios}, set(bench.ALL_SITUATIONS)
        )
        for scenario in scenarios:
            context = scenario["context"]
            self.assertIn(dm.baseline_decision(context)["action"], context["legal_actions"])
            self.assertIsInstance(dm.build_questions(context), dict)

    def test_tiny_trace_extraction_uses_history_and_fills_missing(self):
        snapshot, _ = bench._make_synthetic_snapshot("open_attack", "left", 7001)
        snapshot = copy.deepcopy(snapshot)
        snapshot["seq"] = 1
        previous = copy.deepcopy(snapshot)
        previous["seq"] = 0
        previous["monotonic_ns"] = snapshot["monotonic_ns"] - 40_000_000
        previous["tick"] = snapshot["tick"] - 2
        previous["play_ticks"] = snapshot["play_ticks"] - 2
        previous["ball"][0] -= 4.0 * 0.04
        with tempfile.TemporaryDirectory(dir=str(HERE)) as tmp:
            trace_path = Path(tmp) / "tiny.jsonl"
            lines = [
                json.dumps({"ok": False, "error": "ignored"}),
                json.dumps({**previous, "phase": 1, "paused": 1}),
                json.dumps(previous),
                json.dumps(snapshot),
            ]
            trace_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            scenarios = bench.extract_scenarios(
                trace_path, per_situation=1, home_attack="left"
            )
        self.assertEqual(len(scenarios), len(bench.ALL_SITUATIONS))
        open_items = [item for item in scenarios if item["situation"] == "open_attack"]
        self.assertEqual(len(open_items), 1)
        self.assertEqual(open_items[0]["source"], "trace")
        self.assertEqual(open_items[0]["context"]["window"]["samples"], 2)
        self.assertEqual(open_items[0]["context"]["window"]["velocity_source"], "history")
        synthetic_situations = {
            item["situation"] for item in scenarios if item["source"] == "synthetic"
        }
        self.assertEqual(
            synthetic_situations, set(bench.ALL_SITUATIONS) - {"open_attack"}
        )

    def test_cost_and_token_estimators(self):
        self.assertEqual(dm.estimate_text_tokens(""), 0)
        self.assertEqual(dm.estimate_text_tokens("abcd"), 1)
        self.assertEqual(dm.estimate_text_tokens("abcde"), 2)
        payload = [{"type": "text", "text": "hello"}, {"type": "image", "data": "x"}]
        self.assertEqual(dm.input_text_chars(payload), 5)
        self.assertEqual(
            dm.estimate_input_tokens(payload),
            dm.estimate_text_tokens("hello") + dm.IMAGE_TOKEN_ESTIMATES["low"],
        )
        questions = {"q": {"type": "noul", "instructions": "yes?"}}
        self.assertGreater(dm.estimate_request_tokens(payload, questions), 0)
        cost = bench._cost_per_match_usd(1000)
        self.assertAlmostEqual(
            cost,
            1000 * dm.DECISIONS_PER_MATCH / 1e6 * 0.10,
            places=10,
        )

    def test_mock_benchmark_and_markdown(self):
        missing = HERE / "does-not-exist-trace.jsonl"
        results = bench.run_benchmark(
            trace_path=missing,
            mode="mock",
            per_situation=1,
            repeats=2,
        )
        self.assertEqual(results["schema"], bench.EXPERIMENT_SCHEMA)
        self.assertEqual(results["mode"], "mock")
        self.assertEqual(results["scenarios"]["total"], len(bench.ALL_SITUATIONS))
        self.assertEqual(results["overall"]["calls"], len(bench.ALL_SITUATIONS) * 3 * 2)
        self.assertEqual(results["overall"]["errors"], 0)
        for format_name in dm.FORMAT_NAMES:
            summary = results["summary"][format_name]
            self.assertEqual(summary["calls"], len(bench.ALL_SITUATIONS) * 2)
            self.assertEqual(summary["ok_calls"], summary["calls"])
            self.assertAlmostEqual(
                summary["baseline_agreement"]["action_rate"], 1.0
            )
            self.assertAlmostEqual(
                summary["baseline_agreement"]["exact_decision_rate"], 1.0
            )
            self.assertEqual(summary["gating"]["fallback_rate"], 0.0)
            self.assertGreater(summary["input_chars"]["mean"], 0)
            self.assertGreater(summary["input_est_tokens_per_call"], 0)
            self.assertGreater(summary["request_est_tokens_per_call"], 0)
            self.assertGreater(summary["estimated_cost_per_match_input_usd"], 0)
            self.assertIn("200", summary["http_statuses"])
            self.assertGreaterEqual(summary["local_overhead_us"]["format_mean"], 0)
            self.assertGreaterEqual(summary["local_overhead_us"]["assemble_mean"], 0)
        cross = results["overall"]["cross_format_consistency"]
        self.assertAlmostEqual(cross["rate"], 1.0)
        repeat = results["overall"]["repeat_consistency"]
        self.assertAlmostEqual(repeat["action_rate"], 1.0)
        self.assertAlmostEqual(repeat["controller_rate"], 1.0)
        text = bench.render_markdown(results)
        self.assertIn("## Format summary", text)
        self.assertIn("| tactical_text |", text)
        self.assertIn("| compact_json |", text)
        self.assertIn("| ascii_pitch |", text)
        self.assertIn("Cross-format action consistency", text)
        self.assertNotIn("## Live latency and HTTP status", text)
        serialized = json.dumps(results, sort_keys=True)
        self.assertIn("restreet-decision-bench-v1", serialized)
        results["mode"] = "live"
        live_text = bench.render_markdown(results)
        self.assertIn("## Live latency and HTTP status", live_text)

    def test_live_summary_tracks_http_and_errors(self):
        class FailingClient:
            def create_decision(self, **kwargs):
                return {
                    "ok": False,
                    "mode": "live",
                    "transport": "rest",
                    "model": kwargs.get("model"),
                    "answers": {},
                    "usage": {"total_input_tokens": 0},
                    "usage_source": "estimated",
                    "http_status": 500,
                    "rtt_ms": 12.5,
                    "error": "HTTP 500: server error",
                }

        missing = HERE / "does-not-exist-trace.jsonl"
        results = bench.run_benchmark(
            trace_path=missing,
            mode="live",
            per_situation=1,
            client=FailingClient(),
        )
        self.assertEqual(results["overall"]["errors"], results["overall"]["calls"])
        self.assertEqual(results["overall"]["http_statuses"], {"500": results["overall"]["calls"]})
        for format_name in dm.FORMAT_NAMES:
            summary = results["summary"][format_name]
            self.assertEqual(summary["ok_calls"], 0)
            self.assertEqual(summary["error_calls"], summary["calls"])
            self.assertEqual(summary["rtt_ms_ok"]["count"], 0)
            self.assertEqual(summary["rtt_ms_all"]["count"], summary["calls"])
            self.assertIn("HTTP 500: server error", summary["errors"])
            self.assertIsNone(summary["baseline_agreement"]["action_rate"])
        text = bench.render_markdown(results)
        self.assertIn("HTTP 500: server error", text)
        self.assertIn('{"500": 21}', text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
