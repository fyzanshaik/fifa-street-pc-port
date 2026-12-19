#!/usr/bin/env python3
"""Offline unit tests for scripts/restreet-bench-suite.py.

Pure stdlib. Mocks ``subprocess.Popen`` and ``subprocess.run`` with test-double
processes and never launches the game or touches real session directories.
Covers the suite lifecycle fixes: bounded readiness read, stderr
handling, graceful stop + reap on every error/timeout path, refusal of false PASS,
sanitized (non-raw) error surfaces, validate-all-before-launch, and explicit
rejection of live human-vs-ai runs.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

try:
    from unittest import mock
except ImportError:  # pragma: no cover - Python 3.9
    import mock  # type: ignore

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import match_task as MT  # noqa: E402


def _load_bench():
    spec = importlib.util.spec_from_file_location(
        "restreet_bench_suite_test", SCRIPTS / "restreet-bench-suite.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load restreet-bench-suite.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BENCH = _load_bench()

SID = "20260101-000000-aaaaab"
ANNOUNCE_LINE = json.dumps({"ok": True, "session_id": SID})


def ai_spec(task_id="bench-ai"):
    return {
        "task_id": task_id,
        "mode": "ai-vs-ai",
        "match_type": "five-a-side",
        "identical_teams": True,
        "max_match_seconds": 180.0,
        "hz": 20.0,
        "home_agent": {"kind": "predictive"},
        "away_agent": {"kind": "predictive"},
    }


def human_spec(task_id="bench-human"):
    return {
        "task_id": task_id,
        "mode": "human-vs-ai",
        "match_type": "five-a-side",
        "identical_teams": True,
        "max_match_seconds": 540.0,
        "full_match": True,
        "hz": 20.0,
        "home_agent": {"kind": "human"},
        "away_agent": {"kind": "predictive"},
    }


def args_namespace(**overrides):
    values = {
        "app": None,
        "readback_resolve": "full",
        "spin_sleep": False,
        "perf_diag": False,
        "sync_timing": False,
        "home_api_key_file": None,
        "away_api_key_file": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class FakeProc:
    def __init__(self, stdout=(), stderr=(), returncode=0, running=True):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self._running = running
        self.terminated = False
        self.killed = False
        self.waited = 0

    def poll(self):
        return None if self._running else self.returncode

    def wait(self, timeout=None):
        self.waited += 1
        self._running = False
        return self.returncode

    def terminate(self):
        self.terminated = True
        self._running = False

    def kill(self):
        self.killed = True
        self._running = False


class SubprocessStub:
    KEY_OBSERVE = ("restreet.py", "observe")
    KEY_RUN = ("restreet-task.py", "run")
    KEY_STOP = ("restreet.py", "stop")
    KEY_VERIFY = ("verify-match-task.py", "")

    def __init__(self):
        self.results = {}
        self.timeouts = set()
        self.calls = []

    def set(self, key, returncode, stdout="", stderr=""):
        self.results[key] = (returncode, stdout, stderr)

    def timeout(self, key):
        self.timeouts.add(key)

    def run(self, argv, *a, **k):
        script = Path(argv[1]).name
        sub = ""
        if len(argv) > 2 and not str(argv[2]).startswith("--"):
            sub = argv[2]
        key = (script, sub)
        self.calls.append(key)
        if key in self.timeouts:
            raise subprocess.TimeoutExpired(" ".join(str(x) for x in argv), 1.0)
        if key in self.results:
            rc, stdout, stderr = self.results[key]
            return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr=stderr)
        raise AssertionError("unexpected subprocess call: " + str(argv))


class PopenStub:
    def __init__(self, proc):
        self.proc = proc
        self.calls = []

    def __call__(self, argv, *a, **k):
        self.calls.append((argv, k))
        return self.proc


def _observe_ready():
    return (0, json.dumps({"ok": True, "capture_elapsed": 20.0}), "")


def _stop_ok():
    return (0, json.dumps({"ok": True}), "")


def _run_ok():
    return (0, json.dumps({"ok": True, "session_id": SID, "commands": 10}), "")


class BenchSuiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _write_spec(self, data, name="task.json"):
        path = self.tmp_path / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _capture_main(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = BENCH.main(argv)
        return rc, buf.getvalue()

    def test_check_only_valid(self):
        path = self._write_spec(ai_spec())
        rc, out = self._capture_main([str(path), "--check-only"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["tasks"][0]["task_id"], "bench-ai")
        self.assertEqual(data["tasks"][0]["mode"], "ai-vs-ai")

    def test_check_only_reports_invalid(self):
        path = self.tmp_path / "bad.json"
        path.write_text("{ not json", encoding="utf-8")
        rc, out = self._capture_main([str(path), "--check-only"])
        self.assertNotEqual(rc, 0)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertEqual(len(data["tasks"]), 1)
        self.assertFalse(data["tasks"][0]["ok"])
        self.assertIn("error", data["tasks"][0])

    def test_check_only_validates_human_spec_without_launch(self):
        path = self._write_spec(human_spec())
        with mock.patch.object(subprocess, "Popen") as popen:
            rc, out = self._capture_main([str(path), "--check-only"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["tasks"][0]["mode"], "human-vs-ai")
        popen.assert_not_called()

    def test_live_human_vs_ai_rejected_before_launch(self):
        path = self._write_spec(human_spec())
        with mock.patch.object(subprocess, "Popen") as popen:
            rc, out = self._capture_main([str(path)])
        self.assertEqual(rc, 2)
        self.assertIn("human-vs-ai", out)
        self.assertIn("cannot", out)
        popen.assert_not_called()

    def test_invalid_spec_aborts_before_any_launch(self):
        good = self._write_spec(ai_spec(), name="good.json")
        bad = self.tmp_path / "bad.json"
        bad.write_text("{ not json", encoding="utf-8")
        with mock.patch.object(subprocess, "Popen") as popen:
            rc, out = self._capture_main([str(good), str(bad)])
        self.assertEqual(rc, 1)
        self.assertIn("invalid", out)
        popen.assert_not_called()

    def test_missing_key_stops_entire_batch_before_launch(self):
        first = self._write_spec(ai_spec())
        second = ai_spec("requires-model")
        second["home_agent"] = {"kind": "decision2"}
        last = self._write_spec(second, "model.json")
        with mock.patch.object(subprocess, "Popen") as popen:
            rc, out = self._capture_main([str(first), str(last), "--home-api-key-file",
                                          str(self.tmp_path / "missing-private-file")])
        self.assertEqual(rc, 2)
        self.assertNotIn("missing-private-file", out)
        popen.assert_not_called()

    def test_readiness_read_is_bounded(self):
        stop = [False]
        proc = FakeProc(stdout=self._garbage_lines(stop), stderr=(), running=True)
        started = time.monotonic()
        sid, error = BENCH._read_start_announce(proc, timeout=0.3)
        elapsed = time.monotonic() - started
        stop[0] = True
        self.assertIsNone(sid)
        self.assertEqual(error, "session_start_timeout")
        self.assertLess(elapsed, 5.0)

    def _garbage_lines(self, stop):
        index = 0
        while not stop[0]:
            index += 1
            yield "garbage-%d\n" % index
            time.sleep(0.01)

    def _patched(self, sub_stub, popen_stub, session_dir):
        return mock.patch.object(
            BENCH.S, "session_directory", return_value=session_dir,
        )

    def _run_one(self, sub_stub, popen_stub, spec_path, spec, session_dir):
        patcher = self._patched(sub_stub, popen_stub, session_dir)
        with patcher, \
                mock.patch.object(subprocess, "run", sub_stub.run), \
                mock.patch.object(subprocess, "Popen", popen_stub):
            return BENCH.run_one_task(spec_path, args_namespace(), spec)

    def test_run_failure_refuses_pass_and_stops_reaps(self):
        sub_stub = SubprocessStub()
        sub_stub.set(SubprocessStub.KEY_OBSERVE, *_observe_ready())
        sub_stub.set(SubprocessStub.KEY_RUN, 1,
                     json.dumps({"ok": False, "error": "release_failed"}))
        sub_stub.set(SubprocessStub.KEY_STOP, *_stop_ok())
        proc = FakeProc(stdout=[ANNOUNCE_LINE], stderr=(), running=True)
        popen_stub = PopenStub(proc)
        session_dir = self.tmp_path / "session"
        session_dir.mkdir()
        spec_path = self._write_spec(ai_spec())
        spec = MT.MatchTaskSpec.from_dict(ai_spec())

        result = self._run_one(sub_stub, popen_stub, spec_path, spec, session_dir)

        self.assertFalse(result["ok"])
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(result["stage"], "run")
        self.assertIn("release_failed", result["error"])
        self.assertEqual(result["run_exit"], 1)
        self.assertNotIn("run_stderr_tail", result)
        self.assertNotIn("run_stdout_tail", result)
        self.assertIn(SubprocessStub.KEY_STOP, sub_stub.calls)
        self.assertNotIn(SubprocessStub.KEY_VERIFY, sub_stub.calls)
        self.assertGreaterEqual(proc.waited, 1)

    def test_run_timeout_still_stops_and_reaps(self):
        sub_stub = SubprocessStub()
        sub_stub.set(SubprocessStub.KEY_OBSERVE, *_observe_ready())
        sub_stub.timeout(SubprocessStub.KEY_RUN)
        sub_stub.set(SubprocessStub.KEY_STOP, *_stop_ok())
        proc = FakeProc(stdout=[ANNOUNCE_LINE], stderr=(), running=True)
        popen_stub = PopenStub(proc)
        session_dir = self.tmp_path / "session"
        session_dir.mkdir()
        spec_path = self._write_spec(ai_spec())
        spec = MT.MatchTaskSpec.from_dict(ai_spec())

        result = self._run_one(sub_stub, popen_stub, spec_path, spec, session_dir)

        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "run")
        self.assertIn("time budget", result["error"])
        self.assertIn(SubprocessStub.KEY_STOP, sub_stub.calls)
        self.assertGreaterEqual(proc.waited, 1)

    def test_boot_failure_still_stops_and_reaps(self):
        sub_stub = SubprocessStub()
        sub_stub.set(SubprocessStub.KEY_STOP, *_stop_ok())
        proc = FakeProc(stdout=[ANNOUNCE_LINE], stderr=(), running=True)
        popen_stub = PopenStub(proc)
        session_dir = self.tmp_path / "session"
        session_dir.mkdir()
        spec_path = self._write_spec(ai_spec())
        spec = MT.MatchTaskSpec.from_dict(ai_spec())

        with mock.patch.object(BENCH, "_wait_for_first_frame", return_value="boot_timeout"):
            result = self._run_one(sub_stub, popen_stub, spec_path, spec, session_dir)

        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "boot_wait_failed")
        self.assertIn(SubprocessStub.KEY_STOP, sub_stub.calls)
        self.assertGreaterEqual(proc.waited, 1)

    def test_start_exit_before_announce_still_reaps(self):
        sub_stub = SubprocessStub()
        proc = FakeProc(stdout=[], stderr=["boom\n"], running=False, returncode=1)
        popen_stub = PopenStub(proc)
        session_dir = self.tmp_path / "session"
        session_dir.mkdir()
        spec_path = self._write_spec(ai_spec())
        spec = MT.MatchTaskSpec.from_dict(ai_spec())

        result = self._run_one(sub_stub, popen_stub, spec_path, spec, session_dir)

        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "session_start_failed")
        self.assertNotIn("boom", str(result))
        self.assertGreaterEqual(proc.waited, 1)

    def test_verify_failure_refuses_pass(self):
        sub_stub = SubprocessStub()
        sub_stub.set(SubprocessStub.KEY_OBSERVE, *_observe_ready())
        sub_stub.set(SubprocessStub.KEY_RUN, *_run_ok())
        sub_stub.set(SubprocessStub.KEY_STOP, *_stop_ok())
        sub_stub.set(SubprocessStub.KEY_VERIFY, 1, "", "")
        proc = FakeProc(stdout=[ANNOUNCE_LINE], stderr=(), running=True)
        popen_stub = PopenStub(proc)
        session_dir = self.tmp_path / "session"
        session_dir.mkdir()
        (session_dir / "result.json").write_text(json.dumps(
            {"ok": True, "exit_code": 0, "forced_stop": False}), encoding="utf-8")
        (session_dir / "verification.json").write_text(json.dumps(
            {"verdict": "FAIL", "failures": ["clean_exit"]}), encoding="utf-8")
        spec_path = self._write_spec(ai_spec())
        spec = MT.MatchTaskSpec.from_dict(ai_spec())

        result = self._run_one(sub_stub, popen_stub, spec_path, spec, session_dir)

        self.assertFalse(result["ok"])
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(result["stage"], "verify")
        self.assertEqual(result["verify_exit"], 1)
        self.assertEqual(result["failures"], ["clean_exit"])

    def test_unclean_start_child_refuses_pass(self):
        sub_stub = SubprocessStub()
        sub_stub.set(SubprocessStub.KEY_OBSERVE, *_observe_ready())
        sub_stub.set(SubprocessStub.KEY_RUN, *_run_ok())
        sub_stub.set(SubprocessStub.KEY_STOP, *_stop_ok())
        sub_stub.set(SubprocessStub.KEY_VERIFY, 0, "", "")
        proc = FakeProc(stdout=[ANNOUNCE_LINE], stderr=(), running=True, returncode=1)
        popen_stub = PopenStub(proc)
        session_dir = self.tmp_path / "session"
        session_dir.mkdir()
        (session_dir / "verification.json").write_text(json.dumps(
            {"verdict": "PASS", "failures": []}), encoding="utf-8")
        (session_dir / "result.json").write_text(json.dumps(
            {"exit_code": 1, "forced_stop": True}), encoding="utf-8")
        spec_path = self._write_spec(ai_spec())
        spec = MT.MatchTaskSpec.from_dict(ai_spec())

        result = self._run_one(sub_stub, popen_stub, spec_path, spec, session_dir)

        self.assertFalse(result["ok"])
        self.assertEqual(result["start_exit"], 1)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(result["reward"], 0)

    def test_full_pass_path(self):
        sub_stub = SubprocessStub()
        sub_stub.set(SubprocessStub.KEY_OBSERVE, *_observe_ready())
        sub_stub.set(SubprocessStub.KEY_RUN, *_run_ok())
        sub_stub.set(SubprocessStub.KEY_STOP, *_stop_ok())
        sub_stub.set(SubprocessStub.KEY_VERIFY, 0, "", "")
        proc = FakeProc(stdout=[ANNOUNCE_LINE], stderr=(), running=True)
        popen_stub = PopenStub(proc)
        session_dir = self.tmp_path / "session"
        session_dir.mkdir()
        (session_dir / "verification.json").write_text(json.dumps({
            "verdict": "PASS",
            "reward": 1,
            "failures": [],
            "gameplay_scorecard": {
                "final_score": {"home": 2, "away": 1},
                "winner": "home",
                "active_seconds": 120.5,
                "tier2": {"calls": 0},
            },
        }), encoding="utf-8")
        (session_dir / "result.json").write_text(json.dumps(
            {"ok": True, "exit_code": 0, "forced_stop": False}), encoding="utf-8")
        spec_path = self._write_spec(ai_spec())
        spec = MT.MatchTaskSpec.from_dict(ai_spec())

        result = self._run_one(sub_stub, popen_stub, spec_path, spec, session_dir)

        self.assertIn("--perf-diag", popen_stub.calls[0][0])
        self.assertEqual(result["reward"], 1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["verify_exit"], 0)
        self.assertEqual(result["start_exit"], 0)
        self.assertNotIn("error", result)
        self.assertEqual(result["score"], {"home": 2, "away": 1})

    def test_errors_are_sanitized_and_bounded(self):
        loud = "x" * 5000
        self.assertEqual(BENCH._sanitize(loud, 300), "x" * 300)
        self.assertEqual(BENCH._sanitize("a\nb\rc   d"), "a b c d")


if __name__ == "__main__":
    unittest.main(verbosity=2)
