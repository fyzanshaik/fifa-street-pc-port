#!/usr/bin/env python3
"""Deterministic offline tests for the zero-AI match provisioner and CLI."""

import contextlib
import importlib.util
import io
import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import match_provisioner as MP


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        if seconds and seconds > 0:
            self.now += float(seconds)


class MockFifaStreet:
    """Deterministic FIFA Street menu + telemetry state machine for unit tests."""

    def __init__(self, dual=True, start_screen="title", start_phase=12,
                 kicking_team=0, pad1_assignment_ignored=False,
                 ignore_screen=None, ignore_count=0, blank_observes=0,
                 has_autosave=True):
        self.dual = bool(dual)
        self.telemetry = True
        self.session_id = "mock-session"
        self.screen = start_screen
        self.start_phase = start_phase
        self.kicking_team = kicking_team
        self.pad1_assignment_ignored = pad1_assignment_ignored
        self.ignore_screen = ignore_screen
        self.ignore_count = ignore_count
        self.blank_observes = blank_observes
        self.has_autosave = has_autosave
        self.frame_index = 0
        self.seq = 0
        self.actions = []
        self.release_count = 0
        self.closed = False
        self.pad0_side = "left"
        self.pad1_side = "middle" if self.dual else None
        self.pad1_visual = self.pad1_side
        self.match_type_highlight = "5-a-side"
        self.clubs = ["Chicago Fire", "Chivas USA", "New York Red Bulls"]
        self.club_left_index = 0
        self.club_right_index = 0
        self.home_league = None
        self.away_league = None
        self.home_club = None
        self.away_club = None
        self.save_prompt_buttons = []
        self.saved_custom = False
        self.declined_save = False
        self.kickoff_nudges = []
        self.restart_prompt = False
        self.restart_pulses = 0
        self.pitch_mode = None
        self.phase = start_phase
        self.paused = 0
        self.clock = 1200
        self.score = [0, 0]
        self.pitch_players = []
        self.pitch_ball = [0.0, 0.0, 0.0]
        if start_screen == "halftime":
            self.pitch_mode = "match"
            self.paused = 1
            self.phase = 0
            self.clock = 1200
            self._build_players()
            self.seq = 1
        elif start_screen == "post_match":
            self.pitch_mode = "match"
            self.paused = 0
            self.phase = 0
            self.clock = 0
            self.score = [1, 0]
            self._build_players()
            self.seq = 1

    def _bump(self):
        self.seq += 1

    def _set_screen(self, name):
        self.screen = name
        self._bump()

    def _build_players(self):
        players = []
        for index in range(5):
            players.append([index, 0, -40.0 + index * 6.0, 0.0, -10.0 + index * 5.0])
        for index in range(5):
            players.append([5 + index, 1, 40.0 - index * 6.0, 0.0, -10.0 + index * 5.0])
        if self.kicking_team == 0:
            players[0][2] = -1.0
            players[0][4] = 0.0
            players[5][2] = 30.0
            players[5][4] = 10.0
        else:
            players[5][2] = 1.0
            players[5][4] = 0.0
            players[0][2] = -30.0
            players[0][4] = 10.0
        self.pitch_players = players
        self.pitch_ball = [0.0, 0.0, 0.0]

    def _active(self):
        active0 = 4 if self.pad0_side == "left" else -1
        active1 = 9 if (self.dual and self.pad1_side == "right") else -1
        return [active0, active1]

    def _frame_checksum(self):
        if self.screen == "match_type":
            return f"match_type:{self.match_type_highlight}"
        if self.screen == "select_sides":
            return f"select_sides:{self.pad0_side}:{self.pad1_visual}"
        if self.screen == "clubs_dual":
            return f"clubs_dual:{self.club_left_index}:{self.club_right_index}"
        if self.screen == "club_left":
            return f"club_left:{self.club_left_index}"
        if self.screen == "club_right":
            return f"club_right:{self.club_right_index}"
        if self.screen in ("match", "halftime", "post_match"):
            return (f"{self.screen}:{self.phase}:{self.paused}:{self.clock}:"
                    f"{self.score[0]}-{self.score[1]}:{self._active()}")
        return self.screen

    def _ignored(self, screen):
        if self.ignore_count > 0 and self.ignore_screen == screen:
            self.ignore_count -= 1
            return True
        return False

    def _start_match(self):
        self.screen = "match"
        self.restart_prompt = False
        self.pitch_mode = "match"
        self.phase = self.start_phase
        self.paused = 0
        self.clock = 1200
        self.score = [0, 0]
        self._build_players()
        self._bump()

    def observe(self, after=-1, timeout=3.0):
        if self.blank_observes > 0:
            self.blank_observes -= 1
            return {"ok": False, "error": "blank_output"}
        self.frame_index += 1
        return {
            "ok": True,
            "frame": self.frame_index,
            "checksum": self._frame_checksum(),
            "image_path": None,
        }

    def act(self, player, buttons, hold_ms=MP.DEFAULT_HOLD_MS):
        if player not in (0, 1):
            return {"ok": False, "error": "invalid player"}
        if player == 1 and not self.dual:
            return {"ok": False, "error": "player 1 requires a dual session"}
        screen = self.screen
        self.actions.append({
            "kind": "act", "player": player, "buttons": buttons,
            "hold_ms": hold_ms, "screen": screen,
        })
        if self._ignored(screen):
            return {"ok": True}
        if screen == "title":
            if player == 0 and buttons == "Start":
                self._set_screen("autosave" if self.has_autosave else "main_menu")
        elif screen == "autosave":
            if player == 0 and buttons == "A":
                self._set_screen("main_menu")
        elif screen == "main_menu":
            if player == 0 and buttons == "A":
                self._set_screen("match_type")
        elif screen == "match_type":
            if player == 0 and buttons == "DPadUp":
                self.match_type_highlight = "custom"
                self._bump()
            elif player == 0 and buttons == "DPadDown":
                self.match_type_highlight = "5-a-side"
                self._bump()
            elif player == 0 and buttons == "A":
                if self.match_type_highlight == "custom":
                    self._set_screen("slots")
                else:
                    self._set_screen("select_sides")
        elif screen == "slots":
            if player == 0 and buttons == "A":
                self._set_screen("custom_settings")
        elif screen == "custom_settings":
            if player == 0 and buttons == "A":
                self._set_screen("save_prompt")
        elif screen == "save_prompt":
            if player == 0:
                self.save_prompt_buttons.append((player, buttons))
                if buttons == "B":
                    self.declined_save = True
                    self._set_screen("select_sides")
                elif buttons == "A":
                    self.saved_custom = True
                    self._set_screen("select_sides")
        elif screen == "select_sides":
            if player == 1 and buttons == "DPadRight":
                self.pad1_visual = "right"
                if not self.pad1_assignment_ignored:
                    self.pad1_side = "right"
                self._bump()
            elif player == 1 and buttons == "DPadLeft":
                self.pad1_visual = "middle"
                if not self.pad1_assignment_ignored:
                    self.pad1_side = "middle"
                self._bump()
            elif player == 0 and buttons == "DPadLeft":
                self.pad0_side = None
                self._bump()
            elif player == 0 and buttons == "A":
                self._set_screen("leagues_dual" if self.dual else "league_left")
        elif screen == "clubs_dual":
            if player == 1 and buttons == "DPadRight":
                self.club_right_index = min(
                    len(self.clubs) - 1, self.club_right_index + 1)
                self._bump()
            elif player == 1 and buttons == "DPadLeft":
                self.club_right_index = max(0, self.club_right_index - 1)
                self._bump()
            elif player == 0 and buttons == "DPadRight":
                self.club_left_index = min(
                    len(self.clubs) - 1, self.club_left_index + 1)
                self._bump()
            elif player == 0 and buttons == "DPadLeft":
                self.club_left_index = max(0, self.club_left_index - 1)
                self._bump()
        elif screen == "league_left":
            if player == 0 and buttons == "A":
                self.home_league = "MLS"
                self._set_screen("club_left")
        elif screen == "club_left":
            if player == 0 and buttons == "A":
                self.home_club = self.clubs[self.club_left_index]
                self._set_screen("league_right")
        elif screen == "league_right":
            if player == 0 and buttons == "A":
                self.away_league = "MLS"
                self._set_screen("club_right")
        elif screen == "club_right":
            if player == 0 and buttons == "DPadRight":
                self.club_right_index = min(
                    len(self.clubs) - 1, self.club_right_index + 1)
                self._bump()
            elif player == 0 and buttons == "DPadLeft":
                self.club_right_index = max(0, self.club_right_index - 1)
                self._bump()
            elif player == 0 and buttons == "A":
                self.away_club = self.clubs[self.club_right_index]
                self._set_screen("tutorial")
        elif screen == "tutorial":
            if player == 0 and buttons == "A":
                self._set_screen("match_setup")
        elif screen == "match_setup":
            if player == 0 and buttons == "A":
                self._start_match()
        elif screen == "match":
            if self.phase == 2 and buttons == "A" and player == self.kicking_team:
                self.phase = 12
                self.kickoff_nudges.append((player, buttons, hold_ms))
                self._bump()
        elif screen == "halftime":
            if player == 0 and buttons == "A":
                self.paused = 0
                self.phase = 2
                self.clock = 1180
                self._set_screen("match")
        elif screen == "post_match":
            if player == 0 and buttons == "A":
                self.restart_pulses += 1
                if self.restart_prompt:
                    self.restart_prompt = False
                    self.score = [0, 0]
                    self.clock = 1200
                    self.phase = 2
                    self.paused = 0
                    self.pad0_side = "left"
                    self.pad1_side = "right" if self.dual else None
                    self.pad1_visual = self.pad1_side
                    self._set_screen("match")
                else:
                    self.restart_prompt = True
                    self._bump()
        return {"ok": True}

    def pair(self, first, second):
        if not self.dual:
            return {"ok": False, "error": "pair requires a dual session"}
        screen = self.screen
        self.actions.append({
            "kind": "pair", "first": dict(first), "second": dict(second),
            "screen": screen,
        })
        if self._ignored(screen):
            return {"ok": True, "first": {"ok": True}, "second": {"ok": True}}
        if screen == "leagues_dual":
            if first.get("buttons") == "A" and second.get("buttons") == "A":
                self.home_league = "MLS"
                self.away_league = "MLS"
                self._set_screen("clubs_dual")
        elif screen == "clubs_dual":
            if first.get("buttons") == "A" and second.get("buttons") == "A":
                self.home_club = self.clubs[self.club_left_index]
                self.away_club = self.clubs[self.club_right_index]
                self._set_screen("tutorial")
        return {"ok": True, "first": {"ok": True}, "second": {"ok": True}}

    def read_pitch(self, after=0):
        if self.pitch_mode != "match":
            return {"ok": False, "error": "no_sample", "seq": 0}
        if after >= self.seq:
            return {"ok": False, "error": "not_newer", "seq": self.seq}
        return {
            "ok": True,
            "seq": self.seq,
            "phase": self.phase,
            "paused": self.paused,
            "clock": self.clock,
            "score": list(self.score),
            "active": self._active(),
            "attempted": [0, 0],
            "completed": [0, 0],
            "players": [list(row) for row in self.pitch_players],
            "ball": list(self.pitch_ball),
        }

    def release_all(self):
        self.release_count += 1
        return {"ok": True}

    def close(self):
        self.closed = True


def run_match(driver, **config_kwargs):
    clock = FakeClock()
    config = MP.ProvisionConfig(**config_kwargs)
    report = MP.provision_match(
        driver, config, clock=clock.monotonic, sleep=clock.sleep)
    return report, clock


def _png_chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data +
            struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def write_png(path, width, height, rgb):
    row_bytes = width * 3
    rows = b"".join(
        b"\x00" + rgb[y * row_bytes:(y + 1) * row_bytes]
        for y in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n"
           + _png_chunk(b"IHDR", header)
           + _png_chunk(b"IDAT", zlib.compress(rows, 1))
           + _png_chunk(b"IEND", b""))
    path.write_bytes(png)


def make_rgb(width, height, center_white=False):
    out = bytearray()
    for y in range(height):
        for x in range(width):
            if center_white and 8 <= x < 24 and 4 <= y < 14:
                out.extend((255, 255, 255))
            else:
                out.extend(((x * 4) % 256, (y * 8) % 256, 40))
    return bytes(out)


class ProvisionerTests(unittest.TestCase):
    def test_ai_vs_ai_five_a_side_identical_teams(self):
        driver = MockFifaStreet(dual=True)
        report, _clock = run_match(
            driver, mode="ai-vs-ai", match_type="five-a-side")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["mode"], "ai-vs-ai")
        self.assertEqual(report["match_type"], "five-a-side")
        self.assertTrue(report["identical_teams"])
        self.assertEqual(report["active_pads"], [4, 9])
        self.assertIn(report["phase"], (2, 12))
        self.assertEqual(report["score"], [0, 0])
        self.assertEqual(report["clock"], 1200)
        self.assertEqual(report["home_attack"], "left")
        self.assertIsNone(report["error"])
        self.assertGreater(report["transitions"], 5)
        self.assertGreaterEqual(report["steps"], report["transitions"])
        self.assertEqual(driver.pad0_side, "left")
        self.assertEqual(driver.pad1_side, "right")
        self.assertEqual(driver.home_league, "MLS")
        self.assertEqual(driver.away_league, "MLS")
        self.assertEqual(driver.home_club, "Chicago Fire")
        self.assertEqual(driver.away_club, "Chicago Fire")
        self.assertFalse(driver.saved_custom)
        self.assertEqual(driver.release_count, 1)
        self.assertTrue(driver.closed)
        for key in (
            "ok", "mode", "match_type", "identical_teams", "steps",
            "transitions", "elapsed_s", "active_pads", "phase", "score",
            "clock", "home_attack", "error",
        ):
            self.assertIn(key, report)
        pairs = [action for action in driver.actions if action["kind"] == "pair"]
        self.assertEqual(len(pairs), 2)
        self.assertTrue(any(
            action.get("kind") == "act"
            and action.get("player") == 1
            and action.get("buttons") == "DPadRight"
            and action.get("screen") == "select_sides"
            for action in driver.actions
        ))

    def test_ai_vs_ai_custom_2min_declines_save_custom_match(self):
        driver = MockFifaStreet(dual=True)
        report, _clock = run_match(
            driver, mode="ai-vs-ai", match_type="custom-2min")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["match_type"], "custom-2min")
        self.assertEqual(report["active_pads"], [4, 9])
        self.assertTrue(driver.declined_save)
        self.assertFalse(driver.saved_custom)
        self.assertEqual(driver.save_prompt_buttons, [(0, "B")])
        screens = [action["screen"] for action in driver.actions]
        self.assertIn("slots", screens)
        self.assertIn("custom_settings", screens)
        self.assertIn("save_prompt", screens)
        for action in driver.actions:
            if action["screen"] == "save_prompt":
                self.assertEqual(action["buttons"], "B")

    def test_ai_vs_cpu_five_a_side_leaves_pad1_untouched(self):
        driver = MockFifaStreet(dual=False)
        report, _clock = run_match(
            driver, mode="ai-vs-cpu", match_type="five-a-side")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["active_pads"], [4, -1])
        self.assertTrue(report["identical_teams"])
        self.assertEqual(driver.home_club, "Chicago Fire")
        self.assertEqual(driver.away_club, "Chicago Fire")
        self.assertIsNone(driver.pad1_side)
        self.assertFalse(any(
            action.get("player") == 1 or action.get("kind") == "pair"
            for action in driver.actions
        ))
        self.assertEqual(driver.release_count, 1)
        self.assertTrue(driver.closed)

    def test_ai_vs_ai_missing_pad1_assignment_fails_loudly(self):
        driver = MockFifaStreet(dual=True, pad1_assignment_ignored=True)
        report, _clock = run_match(
            driver, mode="ai-vs-ai", match_type="five-a-side")
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "dual_side_not_assigned")
        self.assertEqual(report["active_pads"], [4, -1])
        self.assertEqual(report["phase"], 12)
        self.assertEqual(driver.release_count, 1)
        self.assertTrue(driver.closed)

    def test_frame_unchanged_retries_until_transition(self):
        driver = MockFifaStreet(
            dual=True, ignore_screen="main_menu", ignore_count=2)
        report, _clock = run_match(
            driver, mode="ai-vs-ai", max_retries=2)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["retries"], 2)
        main_actions = [
            action for action in driver.actions
            if action["screen"] == "main_menu"
        ]
        self.assertEqual(len(main_actions), 3)

    def test_frame_unchanged_respects_max_retries(self):
        driver = MockFifaStreet(
            dual=True, ignore_screen="main_menu", ignore_count=5)
        report, _clock = run_match(
            driver, mode="ai-vs-ai", max_retries=1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "transition_timeout")
        self.assertEqual(report["detail"], "hit_the_streets")
        main_actions = [
            action for action in driver.actions
            if action["screen"] == "main_menu"
        ]
        self.assertEqual(len(main_actions), 2)
        self.assertEqual(driver.release_count, 1)

    def test_max_steps_bound_releases_pads(self):
        driver = MockFifaStreet(dual=True)
        report, _clock = run_match(
            driver, mode="ai-vs-ai", max_steps=3)
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "max_steps_exceeded")
        self.assertEqual(report["steps"], 3)
        self.assertEqual(driver.release_count, 1)
        self.assertTrue(driver.closed)

    def test_timeout_bound_without_frames(self):
        driver = MockFifaStreet(dual=True, blank_observes=1000)
        report, _clock = run_match(
            driver, mode="ai-vs-ai", timeout_s=1.0)
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "no_frame")
        self.assertLessEqual(report["elapsed_s"], 1.2)
        self.assertEqual(driver.release_count, 1)

    def test_kickoff_phase2_nudged_once_on_kicking_pad(self):
        driver = MockFifaStreet(
            dual=True, start_phase=2, kicking_team=1)
        report, _clock = run_match(
            driver, mode="ai-vs-ai", kickoff=True)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["phase"], 12)
        self.assertTrue(report["kickoff_nudged"])
        self.assertEqual(
            driver.kickoff_nudges,
            [(1, "A", MP.KICKOFF_HOLD_MS)],
        )

    def test_phase2_without_kickoff_flag_is_ready(self):
        driver = MockFifaStreet(
            dual=True, start_phase=2, kicking_team=0)
        report, _clock = run_match(
            driver, mode="ai-vs-ai", kickoff=False)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["phase"], 2)
        self.assertEqual(driver.kickoff_nudges, [])
        self.assertFalse(report["kickoff_nudged"])

    def test_away_team_offset_distinct_kit_dual(self):
        driver = MockFifaStreet(dual=True)
        report, _clock = run_match(
            driver, mode="ai-vs-ai", away_team_offset=1)
        self.assertTrue(report["ok"], report)
        self.assertFalse(report["identical_teams"])
        self.assertEqual(driver.home_club, "Chicago Fire")
        self.assertEqual(driver.away_club, "Chivas USA")

    def test_away_team_offset_distinct_kit_single_pad(self):
        driver = MockFifaStreet(dual=False)
        report, _clock = run_match(
            driver, mode="ai-vs-cpu", away_team_offset=1)
        self.assertTrue(report["ok"], report)
        self.assertFalse(report["identical_teams"])
        self.assertEqual(driver.home_club, "Chicago Fire")
        self.assertEqual(driver.away_club, "Chivas USA")
        self.assertEqual(report["active_pads"], [4, -1])

    def test_start_screen_autosave_skips_title_start(self):
        driver = MockFifaStreet(dual=True, start_screen="autosave")
        report, _clock = run_match(
            driver, mode="ai-vs-ai", start_screen="autosave")
        self.assertTrue(report["ok"], report)
        self.assertEqual(driver.actions[0]["screen"], "autosave")
        self.assertFalse(any(
            action.get("buttons") == "Start"
            for action in driver.actions
        ))

    def test_ai_vs_ai_requires_dual_session(self):
        driver = MockFifaStreet(dual=False)
        report, _clock = run_match(driver, mode="ai-vs-ai")
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "dual_session_required")
        self.assertEqual(driver.actions, [])
        self.assertEqual(driver.release_count, 1)


class FrameSignatureTests(unittest.TestCase):
    def test_png_decode_and_coarse_grid_perceptual_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "observation.png"
            width, height = 32, 18
            first_rgb = make_rgb(width, height)
            write_png(path, width, height, first_rgb)
            decoded = MP.decode_png_rgb(path.read_bytes())
            self.assertEqual(decoded, (width, height, first_rgb))
            first = MP.frame_signature({
                "ok": True, "checksum": "abc123", "image_path": str(path)})
            self.assertTrue(first["ok"])
            self.assertEqual(first["checksum"], "abc123")
            self.assertIsNotNone(first["grid_hash"])
            self.assertIsNotNone(first["roi_hash"])
            second_rgb = make_rgb(width, height, center_white=True)
            write_png(path, width, height, second_rgb)
            second = MP.frame_signature({
                "ok": True, "checksum": "abc123", "image_path": str(path)})
            self.assertNotEqual(first["grid_hash"], second["grid_hash"])
            self.assertNotEqual(first["roi_hash"], second["roi_hash"])
            self.assertNotEqual(first["signature"], second["signature"])
            fallback = MP.frame_signature({"ok": True, "checksum": "abc123"})
            self.assertTrue(fallback["ok"])
            self.assertIsNone(fallback["grid_hash"])
            self.assertEqual(fallback["signature"], "abc123")
            self.assertFalse(MP.frame_signature({"ok": False})["ok"])


class HelperTests(unittest.TestCase):
    def test_resume_halftime_sends_bounded_a_and_verifies_resume(self):
        driver = MockFifaStreet(dual=True, start_screen="halftime")
        clock = FakeClock()
        result = MP.resume_halftime(
            driver, Path("/nonexistent/pitch.bin"), timeout_s=5.0,
            clock=clock.monotonic, sleep=clock.sleep)
        self.assertTrue(result["ok"], result)
        self.assertIn(result["phase"], (2, 12))
        self.assertEqual(driver.paused, 0)
        self.assertEqual(driver.phase, 2)
        self.assertEqual(driver.clock, 1180)
        self.assertEqual(result["score"], [0, 0])
        self.assertEqual(driver.actions[-1]["player"], 0)
        self.assertEqual(driver.actions[-1]["buttons"], "A")
        self.assertEqual(driver.screen, "match")

    def test_resume_halftime_times_out_when_resume_ignored(self):
        driver = MockFifaStreet(
            dual=True, start_screen="halftime",
            ignore_screen="halftime", ignore_count=5)
        clock = FakeClock()
        result = MP.resume_halftime(
            driver, Path("/nonexistent/pitch.bin"), timeout_s=1.0,
            clock=clock.monotonic, sleep=clock.sleep)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "halftime_resume_timeout")

    def test_restart_match_confirms_and_verifies_reset(self):
        driver = MockFifaStreet(dual=True, start_screen="post_match")
        clock = FakeClock()
        result = MP.restart_match(
            driver, Path("/nonexistent/pitch.bin"), timeout_s=10.0,
            confirm_delay_s=1.0, clock=clock.monotonic, sleep=clock.sleep)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["pulses"], 2)
        self.assertEqual(result["score"], [0, 0])
        self.assertEqual(result["clock"], 1200)
        self.assertIn(result["phase"], (2, 12))
        self.assertEqual(driver.screen, "match")
        self.assertEqual(driver.score, [0, 0])
        self.assertEqual(driver.restart_pulses, 2)

    def test_restart_match_times_out_when_ignored(self):
        driver = MockFifaStreet(
            dual=True, start_screen="post_match",
            ignore_screen="post_match", ignore_count=5)
        clock = FakeClock()
        result = MP.restart_match(
            driver, Path("/nonexistent/pitch.bin"), timeout_s=1.5,
            confirm_delay_s=0.5, clock=clock.monotonic, sleep=clock.sleep)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "restart_timeout")


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "restreet_setup_match", SCRIPTS / "restreet-setup-match.py")
        cls.subject = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.subject)

    def test_parser_defaults_and_flags(self):
        parser = self.subject.build_parser()
        args = parser.parse_args(["--session", "sid", "--mode", "ai-vs-ai"])
        self.assertEqual(args.match_type, "five-a-side")
        self.assertTrue(args.identical_teams)
        self.assertEqual(args.away_team_offset, 0)
        self.assertFalse(args.kickoff)
        self.assertEqual(args.start_screen, "boot")
        self.assertEqual(args.max_steps, 64)
        args = parser.parse_args([
            "--session", "sid", "--mode", "ai-vs-ai",
            "--match-type", "custom-2min", "--no-identical-teams",
            "--away-team-offset", "1", "--kickoff", "--start-screen", "title",
            "--max-steps", "12", "--max-retries", "2", "--timeout-s", "30",
        ])
        self.assertFalse(args.identical_teams)
        self.assertEqual(args.match_type, "custom-2min")
        self.assertEqual(args.away_team_offset, 1)
        self.assertTrue(args.kickoff)
        self.assertEqual(args.start_screen, "title")
        self.assertEqual(args.max_steps, 12)
        self.assertEqual(args.max_retries, 2)
        self.assertEqual(args.timeout_s, 30.0)

    def test_main_emits_single_line_json_report(self):
        fake_report = {
            "ok": True, "mode": "ai-vs-ai", "match_type": "five-a-side",
            "identical_teams": True, "steps": 1, "transitions": 1,
            "elapsed_s": 0.0, "active_pads": [4, 9], "phase": 12,
            "score": [0, 0], "clock": 1200, "home_attack": "left",
            "error": None,
        }
        driver = MockFifaStreet(dual=True)
        captured = {}

        def fake_provision(actual_driver, config, **kwargs):
            captured["driver"] = actual_driver
            captured["config"] = config
            return fake_report

        out = io.StringIO()
        with patch.object(
                self.subject.MP, "LiveSessionDriver", return_value=driver
        ) as ctor, patch.object(
                self.subject.MP, "provision_match", side_effect=fake_provision):
            with contextlib.redirect_stdout(out):
                code = self.subject.main(
                    ["--session", "sid", "--mode", "ai-vs-ai"])
        self.assertEqual(code, 0)
        ctor.assert_called_once_with("sid")
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0]), fake_report)
        self.assertEqual(captured["config"].mode, "ai-vs-ai")

    def test_main_failure_exit_code(self):
        driver = MockFifaStreet(dual=True)
        out = io.StringIO()
        with patch.object(
                self.subject.MP, "LiveSessionDriver", return_value=driver), \
                patch.object(
                    self.subject.MP, "provision_match",
                    return_value={"ok": False, "error": "dual_side_not_assigned"}):
            with contextlib.redirect_stdout(out):
                code = self.subject.main(
                    ["--session", "sid", "--mode", "ai-vs-ai"])
        self.assertEqual(code, 1)
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["error"], "dual_side_not_assigned")


if __name__ == "__main__":
    unittest.main(verbosity=2)
