#!/usr/bin/env python3
"""Offline unit tests for restreet-daemon.py (A1+A4) and decision_vision.py."""
import importlib.util
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import decision_vision as DV
from restreet_env import predictive_control as PC
from restreet_env import session as S

_SPEC = importlib.util.spec_from_file_location("restreet_daemon", HERE / "restreet-daemon.py")
DAEMON = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(DAEMON)


def _sample(seq, home_x_sign=1.0, phase=12, paused=0, clock=300, ball=(0.0, 0.4, 0.0)):
    players = []
    for i in range(5):
        players.append([i, 0, home_x_sign * (15.0 + i * 5.0), 0.0, (i - 2) * 4.0])
    for i in range(5):
        players.append([5 + i, 1, -home_x_sign * (15.0 + i * 5.0), 0.0, (i - 2) * 4.0])
    return {
        "ok": True, "seq": seq, "monotonic_ns": 1_000_000_000 + seq * 33_333_333,
        "age_ms": 12.0, "rejected": 0, "tick": seq * 2, "play_ticks": seq * 2,
        "phase": phase, "paused": paused, "clock": clock, "tick_fraction": 0.0,
        "score": [0, 0], "attempted": [0, 0], "completed": [0, 0],
        "active": [1, 6], "handler": -1, "candidate_team": 0, "candidate_slot": 1,
        "ball": list(ball), "vector32": [0.0, 0.0, 0.0], "players": players,
    }


class TestDaemonAndVision(unittest.TestCase):
    def test_kickoff_inference_and_halftime_swap(self):
        h1 = _sample(1, home_x_sign=1.0, ball=(0.5, 0.4, 0.2))
        self.assertTrue(DAEMON.is_kickoff_formation(h1))
        self.assertEqual(DAEMON.infer_home_attack_from_kickoff(h1), "right")

        h2 = _sample(2, home_x_sign=-1.0, ball=(-0.5, 0.4, -0.2))
        self.assertTrue(DAEMON.is_kickoff_formation(h2))
        self.assertEqual(DAEMON.infer_home_attack_from_kickoff(h2), "left")

        non_kickoff = _sample(3, home_x_sign=1.0, ball=(25.0, 0.4, 10.0))
        self.assertFalse(DAEMON.is_kickoff_formation(non_kickoff))

    def test_persistent_keepalive_socket_with_real_control_endpoint(self):
        seen = []

        def dispatch(req):
            seen.append(req.get("cmd"))
            return {"ok": True, "cmd": req.get("cmd"), "count": len(seen)}

        with tempfile.TemporaryDirectory() as td:
            sock_path = Path(td) / "ctrl.sock"
            ep = S.ControlEndpoint(sock_path, dispatch)
            ep.start()
            try:
                client = DAEMON.PersistentControlClient(sock_path, timeout=2.0)
                for i in range(10):
                    r = client.request({"cmd": "status", "i": i})
                    self.assertTrue(r["ok"])
                    self.assertEqual(r["count"], i + 1)
                self.assertTrue(client.persistent_ok)
                self.assertEqual(client.connects, 1)
                self.assertEqual(client.fallbacks, 0)
                client.close()
                # Also verify legacy one-shot send_control_request still works!
                r2 = S.send_control_request(sock_path, {"cmd": "status"}, timeout=2.0)
                self.assertTrue(r2["ok"])
                self.assertEqual(r2["count"], 11)
            finally:
                ep.close()

    def test_predictive_controller_produces_valid_stream_actions(self):
        ctrl = PC.PredictiveController()
        for seq in range(1, 6):
            s = _sample(seq, home_x_sign=1.0, ball=(18.0 - seq * 2.0, 0.4, 1.0))
            a0 = ctrl.choose_action(0, s, "right", False, seq)
            a1 = ctrl.choose_action(1, s, "right", False, seq)
            for a in (a0, a1):
                self.assertIn("lx", a)
                self.assertIn("ly", a)
                self.assertIn("buttons", a)
                self.assertIn("rt", a)
                self.assertGreaterEqual(a["lx"], -1.0)
                self.assertLessEqual(a["lx"], 1.0)

    def test_decision_vision_mock_classification_and_safety(self):
        def mock_decide(inp, qs):
            self.assertIn("screen_state", qs)
            self.assertIn("rendering_clean", qs)
            self.assertIn("save_or_signin_present", qs)
            return {
                "answers": {
                    "screen_state": {"choice": "active_gameplay", "confidence": 0.96, "type": "choice"},
                    "rendering_clean": {"noul": 0.98, "confidence": 0.98, "type": "noul"},
                    "save_or_signin_present": {"noul": 0.01, "confidence": 0.99, "type": "noul"},
                },
                "usage": {"total_input_tokens": 1280, "total_output_tokens": 0},
            }

        with tempfile.TemporaryDirectory() as td:
            # Create a tiny valid PPM so sips can convert it to JPEG
            ppm = Path(td) / "tiny.ppm"
            ppm.write_bytes(b"P6\n16 16\n255\n" + bytes([40, 120, 40] * 256))
            with DV.DecisionVisionClient(mock_fn=mock_decide) as client:
                out = client.classify_frame(ppm, context_note="unit test")
                self.assertTrue(out["ok"])
                self.assertEqual(out["screen"], "active_gameplay")
                self.assertGreaterEqual(out["screen_confidence"], 0.95)
                self.assertTrue(out["rendering_clean"])
                self.assertFalse(out["save_or_signin"])
                self.assertGreater(out["jpeg_bytes"], 100)
                summary = client.summary()
                self.assertEqual(summary["calls"], 1)
                self.assertEqual(summary["total_input_tokens"], 1280)


if __name__ == "__main__":
    unittest.main(verbosity=2)
