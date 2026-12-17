#!/usr/bin/env python3
"""Synthetic offline tests for scripts/restreet-pass.py; no game or real data."""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import session as S

_PASS_PATH = SCRIPTS / "restreet-pass.py"
_spec = importlib.util.spec_from_file_location("restreet_pass_test_subject", str(_PASS_PATH))
subject = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = subject
_spec.loader.exec_module(subject)

BASE_NS = 100_000_000_000
SESSION_ID = "pass-probe"


class FakeClock:
    def __init__(self):
        self.reset()

    def reset(self):
        self.now = 100.0
        self.ns = BASE_NS
        self.sleeps = []

    def monotonic(self):
        return self.now

    def monotonic_ns(self):
        return self.ns

    def advance(self, seconds):
        self.now += seconds
        self.ns += int(round(seconds * 1_000_000_000))


class FakePitch:
    def __init__(self, reads, history_result=None, history_error=None):
        self.reads = list(reads)
        self.history_result = history_result
        self.history_error = history_error
        self.read_calls = []
        self.history_calls = []

    def read(self, path, after=0):
        self.read_calls.append((path, after))
        item = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item()
        return item

    def history(self, path, first, last):
        self.history_calls.append((path, first, last))
        if self.history_error is not None:
            raise self.history_error
        if callable(self.history_result):
            return self.history_result(first, last)
        return self.history_result


class FakePassEvidence:
    def __init__(self, result=None):
        self.result = result or {"ok": True, "reason": "ok", "samples": 11}
        self.calls = []

    def evaluate(self, samples, **kwargs):
        self.calls.append((samples, kwargs))
        return dict(self.result)


def make_sample(**overrides):
    players = []
    for team in (0, 1):
        for slot in range(5):
            if team == 0 and slot == 0:
                x, y, z = 0.5, 0.0, 0.0
            elif team == 1 and slot == 0:
                x, y, z = -0.5, 0.0, 0.0
            else:
                x, y, z = 10.0 + slot, 10.0, 0.0
            players.append([slot, team, x, y, z])
    sample = {
        "ok": True, "seq": 10, "monotonic_ns": BASE_NS, "age_ms": 10.0,
        "rejected": 0, "tick": 100, "play_ticks": 1, "phase": 2, "paused": 0,
        "clock": 48, "tick_fraction": 12.5, "score": [0, 0],
        "attempted": [0, 0], "completed": [0, 0], "active": [0, 0],
        "handler": 0, "candidate_team": -1, "candidate_slot": -1,
        "ball": [0.0, 0.0, 0.0], "vector32": [0.0, 0.0, 0.0],
        "players": players,
    }
    sample.update(overrides)
    return sample


def with_player(sample, team, slot, x, y, z):
    for row in sample["players"]:
        if row[0] == slot and row[1] == team:
            row[2], row[3], row[4] = x, y, z
            return sample
    raise AssertionError("player not found")


def touch_mtime(path):
    info = os.stat(path)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))


class PassProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="restreet-pass-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.logs = self.root / "logs"
        self.directory = self.logs / SESSION_ID
        self.frames = self.directory / "frames"
        self.frames.mkdir(parents=True)
        self._write_session()
        self._write_frame(4)
        self.clock = FakeClock()
        self.addCleanup(patch.stopall)
        patch.object(S, "LOGS_DIR", self.logs).start()
        patch.object(subject, "monotonic", side_effect=self.clock.monotonic).start()
        patch.object(subject, "monotonic_ns", side_effect=self.clock.monotonic_ns).start()

    def _write_session(self, state="running", deadline=60.0):
        meta = {
            "session_id": SESSION_ID, "state": state, "preset": "normal",
            "telemetry": True,
            "seconds": 600, "deadline_unix": S.wall_time() + deadline,
            "action_deadline_unix": S.wall_time() + max(0.0, deadline - S.STOP_GRACE_SECONDS),
            "control_socket": str(self.root / "ctl.sock"),
        }
        (self.directory / "session.json").write_text(
            json.dumps(meta), encoding="utf-8")

    def _write_frame(self, frame):
        (self.frames / "latest-frame.txt").write_text(
            "frame={} elapsed=1.000s\n".format(frame), encoding="ascii")
        (self.frames / "latest.ppm").write_bytes(b"P6\n1 1\n255\n\x00\x00\x00")

    def _run(self, **options):
        opts = {
            "team": 0, "lx": 0.2, "ly": -0.3, "hold_ms": 200,
            "confirmed": True, "after_frame": 4, "before_frame": 4,
            "history_result": None, "history_error": None,
            "evaluation": None, "act_hook": None, "sleep_hook": None,
            "act_response": None, "act_error": None, "status_error": None,
            "pause_result": None, "pause_error": None, "resume_result": None,
            "lock_error": None, "overlap": 1, "ack_text": None,
            "via_main": False, "argv": None, "reads": None, "preaction": None,
            "final_sample": None,
        }
        opts.update(options)
        self.clock.reset()
        self._write_session()
        self._write_frame(opts["after_frame"])
        for name in ("pause.request", "pause.ack"):
            try:
                (self.frames / name).unlink()
            except FileNotFoundError:
                pass
        try:
            (self.directory / S.CAPTURE_PAUSE_STATE).unlink()
        except FileNotFoundError:
            pass

        pre = opts["preaction"] or make_sample(seq=10, monotonic_ns=BASE_NS)
        final = opts["final_sample"] or make_sample(
            seq=pre.get("seq", 10) + 10, monotonic_ns=BASE_NS + 4_000_000_000,
            rejected=pre.get("rejected", 0))
        reads = opts["reads"] if opts["reads"] is not None else [pre, final]
        if len(reads) == 2:
            reads.insert(1, dict(reads[0], monotonic_ns=BASE_NS + 60_000_000))
            reads[0] = dict(reads[0], seq=9)
        if opts["history_result"] is None and opts["history_error"] is None:
            history_result = (
                lambda first, last: [
                    {"seq": seq, "rejected": pre.get("rejected", 0)}
                    for seq in range(first, last + 1)
                ])
        else:
            history_result = opts["history_result"]
        fake_pitch = FakePitch(reads, history_result, opts["history_error"])
        fake_evaluate = FakePassEvidence(opts["evaluation"])
        records = {
            "events": [], "send_calls": [], "lock_calls": [],
            "pause_calls": [], "resume_calls": [], "releases": [],
            "sleeps": [],
        }

        def do_send(socket_path, payload, timeout=3.0):
            records["send_calls"].append((socket_path, dict(payload), timeout))
            command = payload.get("cmd")
            records["events"].append(command)
            if command == "status":
                if opts["status_error"] is not None:
                    raise opts["status_error"]
                return {
                    "ok": True, "running": True, "state": "running",
                    "actions": records["actions"], "pad_ready": True,
                }
            if command == "act":
                records["actions"] += opts["overlap"]
                if opts["act_hook"] is not None:
                    opts["act_hook"]()
                if opts["act_error"] is not None:
                    raise opts["act_error"]
                if opts["act_response"] is not None:
                    return dict(opts["act_response"])
                return {
                    "ok": True, "driver_read": {"press": True, "release": True},
                    "press_packet": 101, "release_packet": 102,
                    "slot_1_rejected": True, "hold_elapsed_ms": 200.0,
                }
            raise AssertionError("unexpected control command")

        def do_pause(session_id, timeout=5.0):
            records["pause_calls"].append((session_id, timeout))
            records["events"].append("pause")
            if opts["pause_error"] is not None:
                raise opts["pause_error"]
            if opts["pause_result"] is not None:
                return dict(opts["pause_result"])
            after, before = opts["after_frame"], opts["before_frame"]
            (self.frames / "pause.request").write_bytes(b"pause\n")
            ack = opts["ack_text"]
            if ack is None:
                ack = "paused next_frame={}\n".format(after + 1)
            (self.frames / "pause.ack").write_text(ack, encoding="ascii")
            (self.directory / S.CAPTURE_PAUSE_STATE).write_text(
                json.dumps({"before_frame": before, "frame": after, "paused": True}),
                encoding="utf-8")
            return {
                "ok": True, "session_id": session_id, "paused": True,
                "before_frame": before, "after_frame": after,
            }

        def do_resume(session_id, timeout=5.0):
            records["resume_calls"].append((session_id, timeout))
            records["events"].append("resume")
            if opts["resume_result"] is not None:
                return dict(opts["resume_result"])
            for name in ("pause.request", "pause.ack"):
                try:
                    (self.frames / name).unlink()
                except FileNotFoundError:
                    pass
            try:
                (self.directory / S.CAPTURE_PAUSE_STATE).unlink()
            except FileNotFoundError:
                pass
            return {
                "ok": True, "session_id": session_id, "paused": False,
                "before_frame": opts["after_frame"],
                "after_frame": opts["after_frame"] + 1,
            }

        def do_lock(directory, deadline):
            records["lock_calls"].append((directory, deadline))
            records["events"].append("lock")
            if opts["lock_error"] is not None:
                raise opts["lock_error"]
            return 99

        def do_unlock(fd):
            records["releases"].append(fd)
            records["events"].append("unlock")

        def fake_sleep(seconds):
            records["sleeps"].append(seconds)
            if opts["sleep_hook"] is not None and seconds > 1:
                opts["sleep_hook"]()
            self.clock.advance(seconds)

        records["actions"] = 7
        self._records = records
        patches = [
            patch.object(S, "capture_pause", side_effect=do_pause),
            patch.object(S, "capture_resume", side_effect=do_resume),
            patch.object(S, "_acquire_capture_lock", side_effect=do_lock),
            patch.object(S, "_release_capture_lock", side_effect=do_unlock),
            patch.object(S, "send_control_request", side_effect=do_send),
            patch.object(subject, "sleep", side_effect=fake_sleep),
            patch.object(subject, "_peer_modules", return_value=(fake_pitch, fake_evaluate)),
        ]
        stack = contextlib.ExitStack()
        try:
            for item in patches:
                stack.enter_context(item)
            argv = opts["argv"]
            if argv is None:
                argv = [
                    "--session", SESSION_ID, "--team", str(opts["team"]),
                    "--lx", str(opts["lx"]), "--ly", str(opts["ly"]),
                    "--hold-ms", str(opts["hold_ms"]),
                ]
                if opts["confirmed"]:
                    argv.append("--confirmed-kickoff")
            if opts["via_main"]:
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    code = subject.main(argv)
                payload = json.loads(stdout.getvalue().strip())
                records.update(
                    fake_pitch=fake_pitch, fake_evaluate=fake_evaluate,
                    code=code, payload=payload)
                return payload, records
            args = subject.build_parser().parse_args(argv)
            outcome = subject.run_probe(args)
            records.update(fake_pitch=fake_pitch, fake_evaluate=fake_evaluate)
            return outcome, records
        finally:
            stack.close()

    def test_success_proves_capture_action_and_evaluation(self):
        outcome, records = self._run()
        self.assertTrue(outcome["ok"], outcome.get("error"))
        self.assertNotIn("error", outcome)
        self.assertTrue(outcome["capture_suspended"])
        self.assertTrue(outcome["capture_resumed"])
        self.assertTrue(outcome["evaluation_ok"])
        self.assertEqual(outcome["evaluation"],
                         {"ok": True, "reason": "ok", "samples": 11})
        self.assertEqual(outcome["team"], 0)
        self.assertEqual((outcome["lx"], outcome["ly"], outcome["hold_ms"]),
                         (0.2, -0.3, 200))
        self.assertTrue(outcome["confirmed_kickoff"])
        self.assertEqual(outcome["before_frame"], 4)
        self.assertEqual(outcome["paused_frame"], 4)
        self.assertEqual(outcome["pause_ack_next_frame"], 5)
        self.assertEqual(outcome["resume_before_frame"], 4)
        self.assertEqual(outcome["resume_after_frame"], 5)
        self.assertEqual(outcome["baseline_seq"], 10)
        self.assertEqual(outcome["latest_seq"], 20)
        self.assertEqual((outcome["history_seq_first"], outcome["history_seq_last"]), (10, 20))
        self.assertEqual(outcome["sample_count"], 11)
        self.assertEqual(outcome["press_packet"], 101)
        self.assertEqual(outcome["release_packet"], 102)
        self.assertEqual(outcome["driver_read"], {"press": True, "release": True})
        self.assertEqual(outcome["actions_before"], 7)
        self.assertEqual(outcome["actions_after"], 8)
        for key in ("pause_ack_monotonic_ns", "preaction_monotonic_ns",
                    "sent_ns", "action_done_monotonic_ns", "final_monotonic_ns"):
            self.assertIsInstance(outcome[key], int)
        self.assertLessEqual(outcome["pause_ack_monotonic_ns"],
                             outcome["preaction_monotonic_ns"])
        self.assertLessEqual(outcome["preaction_monotonic_ns"], outcome["sent_ns"])

        self.assertIn("pause", records["events"])
        self.assertIn("lock", records["events"])
        self.assertLess(records["events"].index("pause"), records["events"].index("lock"))
        self.assertLess(records["events"].index("unlock"), records["events"].index("resume"))
        self.assertEqual(records["releases"], [99])
        self.assertEqual(records["sleeps"], [0.06, 3.0])
        self.assertEqual(len(records["pause_calls"]), 1)
        self.assertEqual(len(records["resume_calls"]), 1)
        act_calls = [call for call in records["send_calls"] if call[1]["cmd"] == "act"]
        self.assertEqual(len(act_calls), 1)
        _, payload, timeout = act_calls[0]
        self.assertEqual(payload, {
            "cmd": "act", "buttons": "A", "hold_ms": 200,
            "lx": 0.2, "ly": -0.3,
            "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0,
        })
        self.assertGreaterEqual(timeout, 10.2)
        samples, kwargs = records["fake_evaluate"].calls[0]
        self.assertEqual([item["seq"] for item in samples], list(range(10, 21)))
        self.assertEqual(kwargs, {
            "team": 0, "sent_ns": outcome["sent_ns"],
            "press_packet": 101, "release_packet": 102,
        })
        self.assertEqual(records["fake_pitch"].history_calls,
                         [(self.directory / "pitch.bin", 10, 20)])
        self.assertTrue(all(call[1] == 0 for call in records["fake_pitch"].read_calls))

    def test_cli_main_success_json_and_exit_zero(self):
        payload, records = self._run(via_main=True)
        self.assertEqual(records["code"], 0)
        self.assertEqual(payload, {**payload, "ok": True})
        self.assertNotIn("error", payload)

    def test_requires_single_pad_telemetry(self):
        path = self.directory / "session.json"
        base = json.loads(path.read_text())
        for changes in ({"dual": True}, {"telemetry": False}):
            path.write_text(json.dumps({**base, **changes}))
            with patch.object(self, "_write_session"):
                outcome, records = self._run()
            self.assertFalse(outcome["ok"])
            self.assertIn("single-pad telemetry", outcome["error"])
            self.assertEqual(records["pause_calls"], [])
            self.assertEqual(records["send_calls"], [])

    def test_missing_confirmed_kickoff_refuses_without_pause(self):
        outcome, records = self._run(confirmed=False)
        self.assertFalse(outcome["ok"])
        self.assertIn("confirmed-kickoff", outcome["error"])
        self.assertEqual(records["pause_calls"], [])
        self.assertEqual(records["send_calls"], [])
        code_payload, code_records = self._run(
            via_main=True,
            argv=[
                "--session", SESSION_ID, "--team", "0", "--lx", "0.2", "--ly", "-0.3",
            ])
        self.assertEqual(code_records["code"], 1)
        self.assertFalse(code_payload["ok"])

    def test_rejects_invalid_action_stale_session_and_pause_failure(self):
        for options, needle in [
            ({"lx": float("nan")}, "lx"),
            ({"ly": 1.5}, "ly"),
            ({"hold_ms": 39}, "hold_ms"),
        ]:
            with self.subTest(options=options):
                outcome, records = self._run(**options)
                self.assertFalse(outcome["ok"])
                self.assertIn(needle, outcome["error"])
                self.assertEqual(records["pause_calls"], [])
        stale_meta = {
            "session_id": SESSION_ID, "state": "exited",
            "deadline_unix": S.wall_time() + 60,
            "action_deadline_unix": S.wall_time() + 60,
        }
        with patch.object(S, "read_session_metadata",
                          return_value=(self.directory, stale_meta)), \
             patch.object(S, "capture_pause",
                          side_effect=AssertionError("pause must not run")):
            outcome = subject.run_probe(subject.build_parser().parse_args([
                "--session", SESSION_ID, "--team", "0",
                "--lx", "0.2", "--ly", "-0.3", "--confirmed-kickoff"]))
        self.assertFalse(outcome["ok"])
        self.assertIn("not running", outcome["error"])
        expired_meta = {
            "session_id": SESSION_ID, "state": "running",
            "deadline_unix": S.wall_time() - 1,
            "action_deadline_unix": S.wall_time() - 1,
        }
        with patch.object(S, "read_session_metadata",
                          return_value=(self.directory, expired_meta)), \
             patch.object(S, "capture_pause",
                          side_effect=AssertionError("pause must not run")):
            outcome = subject.run_probe(subject.build_parser().parse_args([
                "--session", SESSION_ID, "--team", "0",
                "--lx", "0.2", "--ly", "-0.3", "--confirmed-kickoff"]))
        self.assertFalse(outcome["ok"])
        self.assertIn("deadline", outcome["error"])
        outcome, records = self._run(
            pause_result={"ok": False, "paused": False, "error": "pause ack timeout"})
        self.assertFalse(outcome["ok"])
        self.assertIn("pause ack timeout", outcome["error"])
        self.assertEqual(records["resume_calls"], [])
        self.assertEqual(records["events"], ["pause"])

    def test_preaction_telemetry_types_and_kickoff_guards(self):
        mutations = {
            "paused-int": {"paused": 1},
            "phase-string": {"phase": "kickoff"},
            "play_ticks-string": {"play_ticks": "1"},
            "clock-string": {"clock": "0:48"},
            "ball-off-center-x": {"ball": [2.1, 0.0, 0.0]},
            "ball-off-center-y": {"ball": [0.0, -2.1, 0.0]},
            "ball-off-center-radial": {"ball": [1.5, 1.5, 0.0]},
            "in-play": {"phase": 12},
            "stale-age": {"age_ms": 301.0},
            "far-active-xy": {"active": [1, 0]},
            "opponent-candidate": {"candidate_team": 1, "candidate_slot": 0},
            "stale-candidate-slot": {"candidate_team": 0, "candidate_slot": 9},
            "malformed-candidate": {"candidate_team": 0, "candidate_slot": -1},
            "missing-field": {"handler": None},
            "bad-age": {"age_ms": -1.0},
        }
        for name, changes in mutations.items():
            with self.subTest(name=name):
                sample = make_sample(**changes)
                outcome, records = self._run(reads=[sample])
                self.assertFalse(outcome["ok"])
                self.assertIn("telemetry unavailable", outcome["error"])
                self.assertEqual(records["send_calls"], [])
                self.assertEqual(len(records["resume_calls"]), 1)
                self.assertGreaterEqual(sum(records["sleeps"]), 1.45)

    def test_launcher_guard_uses_3d_feet_and_five_a_side(self):
        far3d = make_sample()
        with_player(far3d, 0, 0, 0.0, 0.0, 2.1)
        outcome, records = self._run(reads=[far3d])
        self.assertFalse(outcome["ok"])
        self.assertIn("telemetry unavailable", outcome["error"])
        self.assertEqual(records["send_calls"], [])
        near3d = make_sample()
        with_player(near3d, 0, 0, 0.0, 0.0, 1.9)
        outcome, _ = self._run(reads=[near3d, make_sample(
            seq=20, monotonic_ns=BASE_NS + 4_000_000_000)],
            final_sample=make_sample(seq=20, monotonic_ns=BASE_NS + 4_000_000_000))
        self.assertTrue(outcome["ok"], outcome.get("error"))

        short = make_sample()
        short["players"] = [row for row in short["players"] if row[1] == 0]
        short["players"].append([5, 0, 50.0, 50.0, 0.0])
        uneven = make_sample()
        uneven["players"] = [row for row in uneven["players"] if not (row[1] == 1 and row[0] == 4)]
        for sample in (short, uneven):
            outcome, records = self._run(reads=[sample])
            self.assertFalse(outcome["ok"])
            self.assertIn("five a side", outcome["error"])
            self.assertEqual(records["send_calls"], [])

    def test_wait_timeout_is_bounded_without_action(self):
        sample = make_sample(monotonic_ns=1)
        outcome, records = self._run(reads=[sample])
        self.assertFalse(outcome["ok"])
        self.assertIn("telemetry unavailable", outcome["error"])
        self.assertIn("older than baseline", outcome["error"])
        self.assertEqual(records["send_calls"], [])
        self.assertAlmostEqual(sum(records["sleeps"]), 1.5, delta=0.1)
        self.assertEqual(len(records["resume_calls"]), 1)

    def test_capture_guard_rejects_ack_request_state_frame_and_image_changes(self):
        outcome, records = self._run(ack_text="paused next_frame=99\n")
        self.assertFalse(outcome["ok"])
        self.assertIn("ack content mismatch", outcome["error"])
        self.assertEqual(records["send_calls"], [])
        self.assertEqual(len(records["resume_calls"]), 1)

        def mutate(name):
            def hook():
                path = {
                    "ack": self.frames / "pause.ack",
                    "request": self.frames / "pause.request",
                    "state": self.directory / S.CAPTURE_PAUSE_STATE,
                    "frame-file": self.frames / "latest-frame.txt",
                    "image": self.frames / "latest.ppm",
                }[name]
                if name == "request":
                    path.write_bytes(b"wrong\n")
                elif name == "state":
                    path.write_text(json.dumps(
                        {"before_frame": 4, "frame": 5, "paused": True}))
                elif name == "ack":
                    touch_mtime(path)
                elif name == "frame-file":
                    touch_mtime(path)
                else:
                    path.write_bytes(b"P6\n1 1\n255\n\x01\x01\x01")
            return hook

        for name, needle in [
            ("ack", "ack identity changed"),
            ("request", "request changed"),
            ("state", "state changed"),
            ("frame-file", "latest-frame.txt changed"),
            ("image", "latest.ppm changed"),
        ]:
            with self.subTest(name=name):
                outcome, records = self._run(act_hook=mutate(name))
                self.assertFalse(outcome["ok"])
                self.assertIn(needle, outcome["error"])
                self.assertFalse(outcome["capture_suspended"])
                self.assertEqual(len(records["resume_calls"]), 1)

        outcome, records = self._run(sleep_hook=mutate("ack"))
        self.assertFalse(outcome["ok"])
        self.assertIn("ack identity changed", outcome["error"])
        self.assertFalse(outcome["capture_suspended"])
        self.assertEqual(len(records["resume_calls"]), 1)

    def test_status_actions_must_increment_by_exactly_one(self):
        for overlap in (0, 2):
            with self.subTest(overlap=overlap):
                outcome, records = self._run(overlap=overlap)
                self.assertFalse(outcome["ok"])
                self.assertIn("action count changed", outcome["error"])
                self.assertEqual(len(records["resume_calls"]), 1)
                status_calls = [
                    call for call in records["send_calls"] if call[1]["cmd"] == "status"]
                self.assertEqual(len(status_calls), 2)
        outcome, records = self._run(status_error=S.SessionError("status failed"))
        self.assertFalse(outcome["ok"])
        self.assertIn("status failed", outcome["error"])
        self.assertEqual(len(records["resume_calls"]), 1)
        self.assertNotIn("act", records["events"])

    def test_history_rejection_driver_and_evaluation_failures(self):
        outcome, records = self._run(history_error=ValueError("missing span"))
        self.assertFalse(outcome["ok"])
        self.assertIn("history unavailable", outcome["error"])
        self.assertEqual(records["fake_evaluate"].calls, [])
        self.assertEqual(len(records["resume_calls"]), 1)

        outcome, records = self._run(final_sample=make_sample(
            seq=20, monotonic_ns=BASE_NS + 4_000_000_000, rejected=1))
        self.assertFalse(outcome["ok"])
        self.assertIn("rejection count increased", outcome["error"])
        self.assertEqual(records["fake_evaluate"].calls, [])

        def bad_history(first, last):
            return [{"seq": seq, "rejected": 1} for seq in range(first, last + 1)]

        outcome, records = self._run(history_result=bad_history)
        self.assertFalse(outcome["ok"])
        self.assertIn("rejection count increased", outcome["error"])
        self.assertEqual(records["fake_evaluate"].calls, [])

        for response, needle in [
            ({"ok": False, "error": "timed out"}, "action failed"),
            ({"ok": True, "driver_read": {"press": False, "release": True},
              "press_packet": 101, "release_packet": 102}, "driver read"),
            ({"ok": True, "driver_read": {"press": True, "release": True},
              "press_packet": 102, "release_packet": 102}, "driver packet"),
        ]:
            with self.subTest(response=response):
                outcome, records = self._run(act_response=response)
                self.assertFalse(outcome["ok"])
                self.assertIn(needle, outcome["error"])
                self.assertEqual(records["fake_evaluate"].calls, [])
                self.assertEqual(len(records["resume_calls"]), 1)

        outcome, records = self._run(
            evaluation={"ok": False, "reason": "no_completion", "samples": 11})
        self.assertFalse(outcome["ok"])
        self.assertFalse(outcome["evaluation_ok"])
        self.assertTrue(outcome["capture_suspended"])
        self.assertTrue(outcome["capture_resumed"])
        self.assertEqual(outcome["evaluation"]["reason"], "no_completion")
        self.assertIn("no_completion", outcome["error"])
        self.assertEqual(len(records["resume_calls"]), 1)

    def test_resume_and_lock_failures_fail_honestly(self):
        resume_fail = {
            "ok": False, "paused": True, "error": "resume ack drop timeout",
            "before_frame": 4, "after_frame": 4,
        }
        outcome, records = self._run(resume_result=resume_fail)
        self.assertFalse(outcome["ok"])
        self.assertTrue(outcome["capture_suspended"])
        self.assertFalse(outcome["capture_resumed"])
        self.assertIn("resume", outcome["error"])
        self.assertEqual(outcome["resume"], resume_fail)
        self.assertEqual(len(records["resume_calls"]), 1)

        resume_no_frame = {
            "ok": True, "paused": False, "before_frame": 4, "after_frame": 4,
        }
        outcome, _ = self._run(resume_result=resume_no_frame)
        self.assertFalse(outcome["ok"])
        self.assertFalse(outcome["capture_resumed"])

        outcome, records = self._run(lock_error=S.SessionError("capture busy"))
        self.assertFalse(outcome["ok"])
        self.assertIn("capture busy", outcome["error"])
        self.assertFalse(outcome["capture_suspended"])
        self.assertEqual(records["releases"], [])
        self.assertEqual(len(records["resume_calls"]), 1)
        self.assertNotIn("act", records["events"])

        opens = []
        real_open = os.open

        def tracking_open(path, flags, *args, **kwargs):
            opens.append(os.fspath(path))
            return real_open(path, flags, *args, **kwargs)

        with patch.object(subject.os, "open", side_effect=tracking_open):
            outcome, _ = self._run()
        self.assertTrue(outcome["ok"], outcome.get("error"))
        self.assertNotIn(str(self.frames / "latest.ppm"), opens)


if __name__ == "__main__":
    unittest.main(verbosity=2)
