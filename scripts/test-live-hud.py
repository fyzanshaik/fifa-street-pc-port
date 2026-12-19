#!/usr/bin/env python3
"""Offline tests for scripts/restreet-live-hud.py.

Pure stdlib; launches no game process and uses only synthetic fixtures under
temporary directories. Serves local loopback HTTP only.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import pitch as P  # noqa: E402


def _load_script(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load " + filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HUD = _load_script("restreet_live_hud_test", "restreet-live-hud.py")

DEFAULT_PLAYERS = [
    [0, 0, -58.0, 0.0, 0.0],
    [1, 0, -30.0, 0.0, 12.0],
    [2, 0, -20.0, 0.0, -10.0],
    [3, 0, 5.0, 0.0, 8.0],
    [4, 0, 12.0, 0.0, -2.0],
    [5, 1, 58.0, 0.0, 0.0],
    [6, 1, 30.0, 0.0, -12.0],
    [7, 1, 20.0, 0.0, 10.0],
    [8, 1, 5.0, 0.0, -8.0],
    [9, 1, 18.0, 0.0, 3.0],
]


def make_sample(seq: int, **overrides):
    sample = {
        "ok": True,
        "seq": seq,
        "monotonic_ns": 1_500_000_000_000 + seq * 50_000_000,
        "age_ms": 12.0,
        "rejected": 0,
        "tick": seq * 3,
        "play_ticks": seq * 3,
        "phase": 12,
        "paused": 0,
        "clock": seq * 10,
        "tick_fraction": 0.0,
        "score": [0, 0],
        "attempted": [0, 0],
        "completed": [0, 0],
        "active": [4, 9],
        "handler": 4,
        "candidate_team": 0,
        "candidate_slot": 4,
        "ball": [0.0, 0.0, 0.0],
        "vector32": [0.0, 0.0, 0.0],
        "players": [list(player) for player in DEFAULT_PLAYERS],
    }
    sample.update(overrides)
    return sample


def make_effect(side: str = "home", seq: int = 1, **overrides):
    team = 0 if side == "home" else 1
    record = {
        "command_index": seq,
        "team": team,
        "side": side,
        "action": "carry",
        "intent_source": "reflex",
        "intent_active": False,
        "buttons": "",
        "lx": 0.0,
        "ly": 0.0,
        "rx": 0.0,
        "ry": 0.0,
        "lt": 0.0,
        "rt": 0.0,
        "seq": seq,
        "sample_mono_ns": 1_500_000_000_000 + seq * 50_000_000,
        "t_mono_ms": float(seq * 100),
        "wall_unix": 1_800_000_000.0 + seq,
        "active_slot": 4 if side == "home" else 9,
        "situation": "chasing",
        "attempted": [0, 0],
        "completed": [0, 0],
        "score": [0, 0],
        "candidate_team": team,
        "ticks_since_tier1": 0.1,
    }
    record.update(overrides)
    return record


def _write_json(path: Path, payload):
    path.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, records):
    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")


def _append_jsonl(path: Path, record):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")


def write_session(
    root: Path,
    session_id: str,
    *,
    meta=None,
    samples=None,
    effects=None,
    events=None,
    task_run=None,
    started_unix=None,
) -> Path:
    directory = Path(root) / session_id
    directory.mkdir(parents=True, exist_ok=True)
    metadata = {
        "session_id": session_id,
        "state": "running",
        "dual": True,
        "telemetry": True,
        "seconds": 420.0,
    }
    if started_unix is not None:
        metadata["started_unix"] = started_unix
    if meta:
        metadata.update(meta)
    _write_json(directory / "session.json", metadata)
    if samples is not None:
        _write_jsonl(directory / "pitch-positions.jsonl", samples)
    if effects is not None:
        _write_jsonl(directory / "action-effects.jsonl", effects)
    if events is not None:
        _write_jsonl(directory / "task-events.jsonl", events)
    if task_run is not None:
        _write_json(directory / "task-run.json", task_run)
    return directory


def write_ring(path: Path, sample, monotonic_ns: int) -> None:
    players = sample.get("players") or []
    score = sample.get("score") or [0, 0]
    attempted = sample.get("attempted") or [0, 0]
    completed = sample.get("completed") or [0, 0]
    active = sample.get("active") or [-1, -1]
    ball = sample.get("ball") or [0.0, 0.0, 0.0]
    vector32 = sample.get("vector32") or [0.0, 0.0, 0.0]
    raw = P.SAMPLE_STRUCT.pack(
        int(sample.get("tick", 1)),
        int(sample.get("play_ticks", 1)),
        int(sample.get("phase", 12)),
        int(sample.get("paused", 0)),
        int(sample.get("clock", 0)),
        float(sample.get("tick_fraction", 0.0)),
        int(score[0]), int(score[1]),
        int(attempted[0]), int(attempted[1]),
        int(completed[0]), int(completed[1]),
        int(active[0]), int(active[1]),
        int(sample.get("handler", -1)),
        int(sample.get("candidate_team", -1)),
        int(sample.get("candidate_slot", -1)),
        *[float(value) for value in ball],
        *[float(value) for value in vector32],
        len(players),
    )
    for player in players:
        raw += P.PLAYER_STRUCT.pack(
            int(player[0]), int(player[1]),
            float(player[2]), float(player[3]), float(player[4]),
        )
    if len(raw) > P.SAMPLE_SIZE:
        raise AssertionError("sample overflow")
    raw += b"\x00" * (P.SAMPLE_SIZE - len(raw))
    seq = int(sample["seq"])
    data = bytearray(P.FILE_SIZE)
    struct.pack_into("<8sQQ", data, 0, P.MAGIC, seq, 0)
    offset = P.HEADER_SIZE + (seq % P.SLOT_COUNT) * P.SLOT_SIZE
    struct.pack_into("<QQ", data, offset, seq, int(monotonic_ns))
    data[offset + 16:offset + 16 + len(raw)] = raw
    path.write_bytes(bytes(data))


@contextlib.contextmanager
def running_server(tailer):
    server = HUD.make_server(tailer, port=0)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield server, server.server_address[1]
    finally:
        server.stop_event.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def http_get(port: int, path: str, timeout: float = 3.0):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        body = response.read()
        return response.status, response.getheader("Content-Type", ""), body
    finally:
        connection.close()


RICH_EVENTS = [
    {"event": "start", "mode": "ai-vs-ai", "task_id": "fixture-task", "session_id": "20261219-010000-aaaaaa", "t_mono_ms": 0.1},
    {"event": "kickoff_inferred", "home_attack": "right", "seq": 10, "t_mono_ms": 0.2},
    {"event": "segment_start", "segment": 1, "home_attack": "right", "seq": 10, "clock": 100, "score": [0, 0], "t_mono_ms": 0.3},
    {"event": "warmup", "side": "home", "kind": "decision2", "cached": False, "build_ms": 4.2, "t_mono_ms": 1.0},
    {"event": "warmup", "side": "away", "kind": "llm", "cached": False, "build_ms": 0.0, "t_mono_ms": 1.1},
    {"event": "score_change", "seq": 14, "clock": 122, "score": [1, 0], "t_mono_ms": 800.0},
    {"event": "kickoff_nudge", "pad": 0, "seq": 14, "ok": True, "t_mono_ms": 810.0},
    {"event": "tier2_decision", "side": "away", "source": "llm", "intent": "chase", "accepted": True, "rtt_ms": 690.0, "seq": 10, "t_mono_ms": 700.0},
    {"event": "halftime_swap", "home_attack": "left", "seq": 12, "t_mono_ms": 900.0},
    {"event": "progress", "seq": 12, "clock": 110, "score": [0, 0], "commands": 10, "segments": 1, "home_attack": "right", "t_mono_ms": 500.0},
]


def make_rich_session(root: Path, session_id: str = "20261219-010000-aaaaaa", **kwargs) -> Path:
    samples = kwargs.pop("samples", None)
    if samples is None:
        samples = [
            make_sample(10, clock=100, score=[0, 0], attempted=[1, 0], completed=[0, 0],
                        active=[4, 9], handler=4, candidate_team=0,
                        ball=[1.5, 0.5, 2.0]),
            make_sample(12, clock=110, score=[0, 0], attempted=[2, 0], completed=[1, 0],
                        active=[2, 9], handler=2, candidate_team=0,
                        ball=[5.0, 0.2, 1.0]),
            make_sample(14, clock=122, score=[1, 0], attempted=[2, 1], completed=[1, 0],
                        active=[4, 9], handler=4, candidate_team=0,
                        ball=[0.0, 0.0, 0.0]),
        ]
    effects = kwargs.pop("effects", None)
    if effects is None:
        effects = [
            make_effect("home", 10, action="carry", intent_source="reflex",
                        intent_active=False, lx=0.9, ly=-0.3, rt=0.85,
                        situation="open_attack", active_slot=4),
            make_effect("away", 10, action="chase", intent_source="tier2_llm",
                        intent_active=True, lx=-0.9, ly=0.1, rt=0.85,
                        situation="chasing", active_slot=9),
            make_effect("home", 12, action="short_pass", intent_source="tier2_decision2",
                        intent_active=True, buttons="A", lx=0.5, ly=0.4,
                        lt=0.2, rt=0.3, situation="pressured_carry", active_slot=4),
            make_effect("away", 14, action="shoot", intent_source="reflex",
                        intent_active=False, buttons="B", lx=-0.8, ly=-0.1,
                        lt=0.0, rt=0.85, situation="shooting_zone", active_slot=9),
        ]
    events = kwargs.pop("events", None)
    if events is None:
        events = [dict(event) for event in RICH_EVENTS]
    return write_session(
        root, session_id, samples=samples, effects=effects, events=events, **kwargs
    )


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_discover_latest_session_picks_newest_and_ignores_non_sessions(self):
        self.assertIsNone(HUD.discover_latest_session(self.root / "missing"))
        self.assertIsNone(HUD.discover_latest_session(self.root))
        old = make_rich_session(self.root, "20261219-010000-aaaaaa", started_unix=1797620000.0)
        newer = make_rich_session(self.root, "20261219-020000-bbbbbb", started_unix=1797623600.0)
        # A session-like directory without any session artifacts is ignored.
        (self.root / "keyboard-x1dtcpnj").mkdir()
        (self.root / "keyboard-x1dtcpnj" / "game.log").write_text("noise\n", encoding="utf-8")
        (self.root / "start.lock").write_text("lock", encoding="utf-8")
        self.assertEqual(HUD.discover_latest_session(self.root).resolve(), newer.resolve())
        self.assertNotEqual(old.resolve(), newer.resolve())

        arbitrary_a = write_session(self.root, "alpha", samples=[make_sample(1)])
        time.sleep(0.01)
        arbitrary_b = write_session(self.root, "beta", samples=[make_sample(2)])
        self.assertEqual(HUD.discover_latest_session(self.root).resolve(), arbitrary_b.resolve())
        self.assertNotEqual(arbitrary_a.resolve(), arbitrary_b.resolve())

    def test_resolve_session_directory_accepts_id_and_path_and_rejects_bad_id(self):
        directory = make_rich_session(self.root, "20261219-010000-aaaaaa")
        self.assertEqual(
            HUD.resolve_session_directory(self.root, "20261219-010000-aaaaaa").resolve(),
            (self.root / "20261219-010000-aaaaaa").resolve(),
        )
        self.assertEqual(
            HUD.resolve_session_directory(self.root, str(directory)).resolve(),
            directory.resolve(),
        )
        with self.assertRaises(ValueError):
            HUD.resolve_session_directory(self.root, "../escape")
        with self.assertRaises(ValueError):
            HUD.resolve_session_directory(self.root, "")


class TailerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session_id = "20261219-010000-aaaaaa"

    def test_reads_all_session_files_and_exposes_pads_and_stats(self):
        make_rich_session(self.root, self.session_id)
        tailer = HUD.SessionTailer(sessions_root=self.root, session=self.session_id)
        snapshot = tailer.snapshot()
        self.assertEqual(snapshot["session_id"], self.session_id)
        self.assertFalse(snapshot["auto_follow"])
        self.assertFalse(snapshot["replay"])
        self.assertIsNone(snapshot["replay_hz"])
        self.assertFalse(snapshot["replay_done"])

        pitch = snapshot["pitch"]
        self.assertIsInstance(pitch, dict)
        self.assertEqual(pitch["seq"], 14)
        self.assertEqual(pitch["source"], "jsonl")
        self.assertEqual(pitch["clock"], 122)
        self.assertEqual(pitch["score"], [1, 0])
        self.assertEqual(pitch["phase"], 12)
        self.assertEqual(pitch["paused"], 0)
        self.assertEqual(pitch["active"], [4, 9])
        self.assertEqual(pitch["attempted"], [2, 1])
        self.assertEqual(pitch["completed"], [1, 0])
        self.assertEqual(pitch["ball"], [0.0, 0.0, 0.0])
        self.assertEqual(len(pitch["players"]), 10)

        home = snapshot["home_pad"]
        self.assertTrue(home["has_data"])
        self.assertEqual(home["side"], "home")
        self.assertEqual(home["team"], 0)
        self.assertEqual(home["action"], "short_pass")
        self.assertEqual(home["intent_source"], "tier2_decision2")
        self.assertTrue(home["intent_active"])
        self.assertEqual(home["source_class"], "tier2")
        self.assertEqual(home["buttons"], "A")
        for key, expected in (("lx", 0.5), ("ly", 0.4), ("rx", 0.0), ("ry", 0.0),
                              ("lt", 0.2), ("rt", 0.3)):
            self.assertAlmostEqual(home[key], expected)
        self.assertEqual(home["situation"], "pressured_carry")
        self.assertEqual(home["active_slot"], 4)
        self.assertEqual(home["clock"], 110)
        self.assertIn("plan_step", home)

        away = snapshot["away_pad"]
        self.assertTrue(away["has_data"])
        self.assertEqual(away["side"], "away")
        self.assertEqual(away["team"], 1)
        self.assertEqual(away["action"], "shoot")
        self.assertEqual(away["intent_source"], "reflex")
        self.assertFalse(away["intent_active"])
        self.assertEqual(away["source_class"], "reflex")
        self.assertEqual(away["buttons"], "B")
        self.assertAlmostEqual(away["lx"], -0.8)
        self.assertAlmostEqual(away["ly"], -0.1)
        self.assertAlmostEqual(away["rt"], 0.85)
        self.assertEqual(away["clock"], 122)
        self.assertEqual(away["situation"], "shooting_zone")

        actions = snapshot["recent_actions"]
        self.assertEqual(len(actions), 4)
        self.assertEqual([a["action"] for a in actions],
                         ["carry", "chase", "short_pass", "shoot"])
        self.assertEqual([a["clock"] for a in actions], [100, 100, 110, 122])
        self.assertEqual([a["source_class"] for a in actions],
                         ["reflex", "tier2", "tier2", "reflex"])
        self.assertEqual(actions[-1]["action"], "shoot")
        for action in actions:
            self.assertIn("plan_step", action)

        events = snapshot["recent_events"]
        self.assertEqual(len(events), len(RICH_EVENTS))
        self.assertEqual(events[0]["event"], "start")
        self.assertEqual(events[-1]["event"], "progress")
        self.assertIn("score_change", [event["event"] for event in events])

        stats = snapshot["stats"]
        self.assertEqual(stats["score"], [1, 0])
        self.assertEqual(stats["clock"], 122)
        self.assertEqual(stats["passes"], {
            "home": {"completed": 1, "attempted": 2},
            "away": {"completed": 0, "attempted": 1},
        })
        self.assertEqual(stats["possession"]["home"], 100.0)
        self.assertEqual(stats["possession"]["away"], 0.0)
        self.assertEqual(stats["possession"]["samples"], 3)
        self.assertTrue(stats["possession"]["estimated"])
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["tier2"], 1)
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["reflex"], 1)
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["total"], 2)
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["model_controlled_pct"], 50.0)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["tier2"], 1)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["reflex"], 1)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["total"], 2)
        self.assertEqual(stats["mode"], "ai-vs-ai")
        self.assertEqual(stats["active_mode"], "AI vs AI")
        self.assertEqual(stats["phase"], 12)
        self.assertFalse(stats["paused"])
        self.assertTrue(stats["active"])
        self.assertEqual(stats["status"], "active")
        self.assertEqual(stats["total_actions"], 4)
        self.assertEqual(stats["attempted"], [2, 1])
        self.assertEqual(stats["completed"], [1, 0])

        session = snapshot["session"]
        self.assertEqual(session["state"], "running")
        self.assertEqual(session["mode"], "ai-vs-ai")
        self.assertEqual(session["active_mode"], "AI vs AI")
        self.assertTrue(session["dual"])
        self.assertTrue(session["telemetry"])
        self.assertIsNone(snapshot["task_run"])

    def test_auto_follow_discovers_and_switches_sessions(self):
        make_rich_session(self.root, "20261219-010000-aaaaaa", started_unix=1797620000.0)
        tailer = HUD.SessionTailer(sessions_root=self.root)
        first = tailer.snapshot()
        self.assertEqual(first["session_id"], "20261219-010000-aaaaaa")
        self.assertTrue(first["auto_follow"])
        self.assertEqual(first["pitch"]["seq"], 14)
        self.assertEqual(first["home_pad"]["action"], "short_pass")

        make_rich_session(
            self.root,
            "20261219-020000-bbbbbb",
            started_unix=1797623600.0,
            samples=[make_sample(99, clock=777, score=[2, 1], active=[3, 8],
                                 ball=[-3.0, 0.5, 4.0])],
            effects=[make_effect("home", 99, action="standing_tackle",
                                 intent_source="showcase", cards="", buttons="X",
                                 lx=-0.3, ly=0.7, situation="defending_tackle")],
            events=[{"event": "start", "mode": "human-vs-ai", "t_mono_ms": 0.1}],
        )
        second = tailer.snapshot()
        self.assertEqual(second["session_id"], "20261219-020000-bbbbbb")
        self.assertEqual(second["stats"]["active_mode"], "Human vs AI")
        self.assertEqual(second["pitch"]["seq"], 99)
        self.assertEqual(second["pitch"]["clock"], 777)
        self.assertEqual(second["pitch"]["score"], [2, 1])
        self.assertEqual(second["home_pad"]["action"], "standing_tackle")
        self.assertEqual(second["home_pad"]["source_class"], "showcase")
        self.assertEqual(second["away_pad"]["has_data"], False)
        self.assertEqual(second["away_pad"]["buttons"], "")
        self.assertAlmostEqual(second["away_pad"]["lx"], 0.0)
        self.assertEqual(len(second["recent_actions"]), 1)
        self.assertEqual(len(second["recent_events"]), 1)

    def test_pinned_session_does_not_switch_on_newer_session(self):
        make_rich_session(self.root, "20261219-010000-aaaaaa", started_unix=1797620000.0)
        tailer = HUD.SessionTailer(sessions_root=self.root, session="20261219-010000-aaaaaa")
        self.assertEqual(tailer.snapshot()["session_id"], "20261219-010000-aaaaaa")
        make_rich_session(self.root, "20261219-030000-cccccc", started_unix=1797630000.0)
        snapshot = tailer.snapshot()
        self.assertEqual(snapshot["session_id"], "20261219-010000-aaaaaa")
        self.assertFalse(snapshot["auto_follow"])

    def test_live_tailer_follows_appended_lines_and_complete_partial(self):
        directory = make_rich_session(self.root, self.session_id)
        tailer = HUD.SessionTailer(sessions_root=self.root, session=self.session_id)
        before = tailer.snapshot()
        self.assertEqual(before["pitch"]["seq"], 14)
        self.assertEqual(before["home_pad"]["action"], "short_pass")
        self.assertEqual(len(before["recent_actions"]), 4)

        _append_jsonl(directory / "pitch-positions.jsonl",
                      make_sample(16, clock=140, score=[1, 1], attempted=[3, 2],
                                  completed=[2, 1], active=[2, 8], handler=8,
                                  candidate_team=1, ball=[-8.0, 0.8, 3.0]))
        _append_jsonl(directory / "action-effects.jsonl",
                      make_effect("home", 16, action="standing_tackle",
                                  intent_source="tier2_decision2", intent_active=True,
                                  buttons="X", lx=-0.4, ly=0.6, lt=0.1, rt=0.9,
                                  situation="defending_tackle", active_slot=2))
        _append_jsonl(directory / "task-events.jsonl",
                      {"event": "score_change", "seq": 16, "clock": 140,
                       "score": [1, 1], "t_mono_ms": 1200.0})
        after = tailer.snapshot()
        self.assertEqual(after["pitch"]["seq"], 16)
        self.assertEqual(after["pitch"]["clock"], 140)
        self.assertEqual(after["pitch"]["score"], [1, 1])
        self.assertEqual(after["pitch"]["attempted"], [3, 2])
        self.assertEqual(after["pitch"]["completed"], [2, 1])
        self.assertEqual(after["stats"]["passes"], {
            "home": {"completed": 2, "attempted": 3},
            "away": {"completed": 1, "attempted": 2},
        })
        self.assertEqual(after["home_pad"]["action"], "standing_tackle")
        self.assertEqual(after["home_pad"]["buttons"], "X")
        self.assertAlmostEqual(after["home_pad"]["lx"], -0.4)
        self.assertAlmostEqual(after["home_pad"]["ly"], 0.6)
        self.assertEqual(after["home_pad"]["clock"], 140)
        self.assertEqual(after["home_pad"]["source_class"], "tier2")
        self.assertEqual(after["recent_actions"][-1]["seq"], 16)
        self.assertEqual(after["recent_events"][-1]["event"], "score_change")
        self.assertEqual(after["stats"]["tier2_vs_reflex"]["home"]["tier2"], 2)

        # A half-written line is held until the terminating newline arrives.
        next_effect = make_effect("away", 18, action="shoot", buttons="B",
                                  intent_source="reflex", lx=-0.6, ly=0.2,
                                  situation="shooting_zone")
        encoded = json.dumps(next_effect, sort_keys=True, separators=(",", ":")).encode("utf-8")
        with open(directory / "action-effects.jsonl", "ab") as handle:
            handle.write(encoded[:24])
        partial = tailer.snapshot()
        self.assertEqual(len(partial["recent_actions"]), 5)
        self.assertEqual(partial["away_pad"]["action"], "shoot")
        with open(directory / "action-effects.jsonl", "ab") as handle:
            handle.write(encoded[24:] + b"\n")
        completed = tailer.snapshot()
        self.assertEqual(len(completed["recent_actions"]), 6)
        self.assertEqual(completed["recent_actions"][-1]["seq"], 18)
        self.assertEqual(completed["recent_actions"][-1]["action"], "shoot")
        self.assertEqual(completed["recent_actions"][-1]["buttons"], "B")
        self.assertEqual(completed["recent_actions"][-1]["situation"], "shooting_zone")
        self.assertEqual(completed["stats"]["total_actions"], 6)

    def test_ring_fresh_sample_preferred_and_stale_ring_falls_back_to_jsonl(self):
        directory = make_rich_session(self.root, self.session_id)
        ring_path = directory / "pitch.bin"
        fresh = make_sample(500, clock=555, score=[2, 1], attempted=[4, 3],
                            completed=[2, 2], active=[3, 8], handler=3,
                            candidate_team=0, ball=[7.0, 1.0, -4.0])
        write_ring(ring_path, fresh, time.clock_gettime_ns(time.CLOCK_MONOTONIC))
        tailer = HUD.SessionTailer(sessions_root=self.root, session=self.session_id)
        snapshot = tailer.snapshot()
        self.assertEqual(snapshot["pitch"]["seq"], 500)
        self.assertEqual(snapshot["pitch"]["source"], "ring")
        self.assertEqual(snapshot["pitch"]["clock"], 555)
        self.assertEqual(snapshot["pitch"]["score"], [2, 1])
        self.assertEqual(snapshot["pitch"]["active"], [3, 8])

        # A stale ring must be rejected and the JSONL tail used instead.
        write_ring(ring_path, fresh, time.clock_gettime_ns(time.CLOCK_MONOTONIC) - 5_000_000_000)
        fallback = tailer.snapshot()
        self.assertEqual(fallback["pitch"]["source"], "jsonl")
        self.assertEqual(fallback["pitch"]["seq"], 14)
        self.assertEqual(fallback["pitch"]["clock"], 122)
        self.assertEqual(fallback["pitch"]["score"], [1, 0])

        # A legacy pitch.ring filename is also supported.
        ring_path.unlink()
        legacy = directory / "pitch.ring"
        write_ring(legacy, fresh, time.clock_gettime_ns(time.CLOCK_MONOTONIC))
        legacy_snapshot = tailer.snapshot()
        self.assertEqual(legacy_snapshot["pitch"]["seq"], 500)
        self.assertEqual(legacy_snapshot["pitch"]["source"], "ring")

    def test_mode_inference_from_meta_events_and_task_run(self):
        cases = [
            ("case-meta-dual", {"meta": {"dual": True}, "events": []},
             "ai-vs-ai", "AI vs AI"),
            ("case-meta-single", {"meta": {"dual": False}, "events": []},
             "ai-vs-cpu", "AI vs CPU"),
            ("case-human-ai", {"meta": {"dual": True, "human_ai": True}, "events": []},
             "human-vs-ai", "Human vs AI"),
            ("case-meta-mode", {"meta": {"mode": "human_ai"}, "events": []},
             "human-vs-ai", "Human vs AI"),
            ("case-start-mode", {
                "meta": {"dual": True},
                "events": [{"event": "start", "mode": "human-vs-ai", "t_mono_ms": 0.1}],
            }, "human-vs-ai", "Human vs AI"),
            ("case-task-run", {
                "meta": {"dual": True},
                "events": [{"event": "start", "mode": "ai-vs-ai", "t_mono_ms": 0.1}],
                "task_run": {"mode": "ai-vs-cpu", "ok": True, "commands": 5},
            }, "ai-vs-cpu", "AI vs CPU"),
        ]
        for session_id, options, expected_mode, expected_label in cases:
            with self.subTest(session_id=session_id):
                write_session(
                    self.root,
                    session_id,
                    meta=options["meta"],
                    samples=[make_sample(1, clock=5)],
                    effects=[],
                    events=options["events"],
                    task_run=options.get("task_run"),
                )
                tailer = HUD.SessionTailer(sessions_root=self.root, session=session_id)
                snapshot = tailer.snapshot()
                self.assertEqual(snapshot["stats"]["mode"], expected_mode)
                self.assertEqual(snapshot["stats"]["active_mode"], expected_label)
                self.assertEqual(snapshot["session"]["mode"], expected_mode)
                if options.get("task_run"):
                    self.assertEqual(snapshot["task_run"]["mode"], "ai-vs-cpu")
                    self.assertEqual(snapshot["task_run"]["commands"], 5)

    def test_final_tick_coverage_is_separate_from_action_changes(self):
        write_session(self.root, self.session_id, samples=[make_sample(1)],
                      effects=[make_effect("home", 1, intent_active=True, intent_source="tier2_llm")],
                      task_run={"agents": {"home": {"tier1": {"model_controlled_pct": 14.29}}}})
        snapshot = HUD.SessionTailer(self.root, session=self.session_id).snapshot()
        stats = snapshot["stats"]["tier2_vs_reflex"]
        self.assertEqual(stats["home"]["coverage_basis"], "ticks")
        self.assertEqual(stats["home"]["tier2_pct"], 100.0)
        self.assertEqual(stats["home"]["model_controlled_pct"], 14.29)
        self.assertEqual(stats["away"]["coverage_basis"], "action_changes")

    def test_plan_step_and_intent_source_classification(self):
        effects = [
            make_effect("home", 1, action="carry", intent_source="reflex_predictive",
                        intent_active=False),
            make_effect("away", 1, action="carry", intent_source="if_closed",
                        intent_active=True),
            make_effect("home", 2, action="ball_roll_right", intent_source="showcase",
                        intent_active=False, lx=0.5, ly=-0.8, lt=1.0,
                        plan_step={"step": 2, "of": 4, "intent": "ball_roll_right"}),
            make_effect("away", 2, action="short_pass", intent_source="human",
                        intent_active=False, buttons="A"),
        ]
        write_session(
            self.root, self.session_id,
            samples=[make_sample(2, clock=22)],
            effects=effects,
            events=[{"event": "start", "mode": "human-vs-ai", "t_mono_ms": 0.1}],
        )
        snapshot = HUD.SessionTailer(self.root, session=self.session_id).snapshot()
        actions = snapshot["recent_actions"]
        self.assertEqual([a["source_class"] for a in actions],
                         ["reflex", "tier2", "showcase", "human"])
        self.assertEqual(actions[2]["plan_step"],
                         {"step": 2, "of": 4, "intent": "ball_roll_right"})
        home = snapshot["home_pad"]
        self.assertEqual(home["action"], "ball_roll_right")
        self.assertEqual(home["source_class"], "showcase")
        self.assertEqual(home["plan_step"],
                         {"step": 2, "of": 4, "intent": "ball_roll_right"})
        away = snapshot["away_pad"]
        self.assertEqual(away["action"], "short_pass")
        self.assertEqual(away["source_class"], "human")
        self.assertEqual(away["buttons"], "A")
        stats = snapshot["stats"]
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["tier2"], 0)
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["reflex"], 1)
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["showcase"], 1)
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["total"], 2)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["tier2"], 1)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["human"], 1)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["total"], 2)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["model_controlled_pct"], 100.0)

    def test_replay_mode_advances_completed_session(self):
        samples = [
            make_sample(10, clock=100, score=[0, 0], active=[4, 9]),
            make_sample(11, clock=110, score=[0, 0], active=[2, 9]),
            make_sample(12, clock=120, score=[1, 0], active=[4, 8]),
        ]
        effects = [
            make_effect("home", 10, action="carry", intent_source="reflex"),
            make_effect("away", 11, action="chase", intent_source="tier2_llm",
                        intent_active=True),
            make_effect("home", 12, action="shoot", intent_source="tier2_decision2",
                        intent_active=True, buttons="B"),
        ]
        events = [
            {"event": "start", "mode": "ai-vs-ai", "t_mono_ms": 0.1},
            {"event": "score_change", "seq": 12, "clock": 120, "score": [1, 0],
             "t_mono_ms": 900.0},
            {"event": "loop_end", "reason": "time_budget", "commands": 3,
             "elapsed_s": 20.0, "t_mono_ms": 20000.0},
        ]
        write_session(self.root, self.session_id, samples=samples,
                      effects=effects, events=events,
                      task_run={"mode": "ai-vs-ai", "ok": True, "commands": 3})
        tailer = HUD.SessionTailer(
            sessions_root=self.root, session=self.session_id, replay_hz=10000
        )
        first = tailer.snapshot()
        self.assertTrue(first["replay"])
        self.assertEqual(first["replay_hz"], 10000.0)
        self.assertFalse(first["replay_done"])
        self.assertEqual(first["pitch"]["seq"], 10)
        self.assertEqual(first["pitch"]["source"], "replay")
        self.assertEqual(len(first["recent_actions"]), 1)

        time.sleep(0.05)
        final = tailer.snapshot()
        self.assertTrue(final["replay"])
        self.assertTrue(final["replay_done"])
        self.assertEqual(final["pitch"]["seq"], 12)
        self.assertEqual(final["pitch"]["clock"], 120)
        self.assertEqual(final["pitch"]["score"], [1, 0])
        self.assertEqual(final["home_pad"]["action"], "shoot")
        self.assertEqual(final["home_pad"]["buttons"], "B")
        self.assertEqual(final["away_pad"]["action"], "chase")
        self.assertEqual(len(final["recent_actions"]), 3)
        self.assertEqual(final["recent_events"][-1]["event"], "loop_end")
        self.assertEqual([e["event"] for e in final["recent_events"]],
                         ["start", "score_change", "loop_end"])
        self.assertEqual(final["recent_events"][1]["score"], [1, 0])
        self.assertEqual(final["stats"]["total_actions"], 3)

    def test_read_only_tailer_leaves_session_files_unchanged(self):
        directory = make_rich_session(self.root, self.session_id)
        before_files = sorted(path.name for path in directory.iterdir())
        before = {}
        for path in directory.iterdir():
            if path.is_file():
                info = path.stat()
                before[path.name] = (
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                    info.st_mtime_ns,
                )
        tailer = HUD.SessionTailer(sessions_root=self.root, session=self.session_id)
        with running_server(tailer) as (_server, port):
            status, _content_type, body = http_get(port, "/api/state")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["session_id"], self.session_id)
        after_files = sorted(path.name for path in directory.iterdir())
        self.assertEqual(before_files, after_files)
        for path in directory.iterdir():
            if path.is_file():
                info = path.stat()
                self.assertEqual(
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                    before[path.name][0],
                )
                self.assertEqual(info.st_mtime_ns, before[path.name][1])
        # Snapshot again to prove the tailer state stayed readable.
        self.assertEqual(tailer.snapshot()["pitch"]["seq"], 14)

    def test_empty_sessions_root_yields_waiting_snapshot(self):
        tailer = HUD.SessionTailer(sessions_root=self.root)
        snapshot = tailer.snapshot()
        self.assertIsNone(snapshot["session_id"])
        self.assertTrue(snapshot["auto_follow"])
        self.assertIsNone(snapshot["pitch"])
        self.assertFalse(snapshot["replay"])
        for key in ("home_pad", "away_pad"):
            pad = snapshot[key]
            self.assertFalse(pad["has_data"])
            self.assertEqual(pad["buttons"], "")
            self.assertEqual(pad["action"], None)
            for axis in ("lx", "ly", "rx", "ry", "lt", "rt"):
                self.assertEqual(pad[axis], 0.0)
        self.assertEqual(snapshot["recent_actions"], [])
        self.assertEqual(snapshot["recent_events"], [])
        stats = snapshot["stats"]
        self.assertEqual(stats["score"], [0, 0])
        self.assertIsNone(stats["clock"])
        self.assertEqual(stats["passes"], {
            "home": {"completed": 0, "attempted": 0},
            "away": {"completed": 0, "attempted": 0},
        })
        self.assertEqual(stats["possession"]["home"], 50.0)
        self.assertEqual(stats["possession"]["away"], 50.0)
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["total"], 0)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["total"], 0)
        self.assertEqual(stats["active_mode"], "Unknown")
        self.assertFalse(stats["active"])
        self.assertTrue(stats["paused"])


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session_id = "20261219-010000-aaaaaa"

    def test_root_serves_dashboard_html_with_canvas_controllers_and_sse(self):
        make_rich_session(self.root, self.session_id)
        tailer = HUD.SessionTailer(sessions_root=self.root, session=self.session_id)
        with running_server(tailer) as (server, port):
            self.assertEqual(server.server_address[0], "127.0.0.1")
            status, content_type, body = http_get(port, "/")
            self.assertEqual(status, 200)
            self.assertIn("text/html", content_type)
            html = body.decode("utf-8")
            self.assertTrue(html.startswith("<!DOCTYPE html>"))
            for snippet in (
                '<canvas id="pitch-canvas">',
                "new EventSource('/api/stream')",
                "/api/stream",
                "/api/state",
                'class="controller"',
                'id="pad-home"',
                'id="pad-away"',
                'id="stick-l-home"',
                'id="stick-r-home"',
                'id="stick-l-away"',
                'id="stick-r-away"',
                'id="fill-lt-home"',
                'id="fill-rt-home"',
                'id="fill-lt-away"',
                'id="fill-rt-away"',
                "btn-a-home",
                "btn-b-home",
                "btn-x-home",
                "btn-y-home",
                "btn-lb-home",
                "btn-rb-home",
                "dpad-home",
                "dpad-away",
                "Street Control / Jockey",
                "Sprint",
                "Tier-2 AI Only",
                "Model-controlled ticks",
                "Model share of action changes",
                "AI Decision / Tool-Call Feed",
                "Tactical Pitch Radar",
                "TIER-2 AI",
                "REFLEX",
                "SHOWCASE",
                "HUMAN",
                'data-filter="all"',
                'data-filter="home"',
                'data-filter="away"',
                'data-filter="tier2"',
            ):
                self.assertTrue(snippet in html, "missing HTML snippet: " + snippet)
            # No external dependencies or scripts are loaded.
            self.assertNotIn("http://", html)
            self.assertNotIn("https://", html)

            status, content_type, body = http_get(port, "/nope")
            self.assertEqual(status, 404)
            self.assertIn("application/json", content_type)
            self.assertEqual(json.loads(body), {"ok": False, "error": "not_found"})

            with self.assertRaises(ValueError):
                HUD.make_server(tailer, port=0, host="0.0.0.0")

    def test_api_state_returns_snapshot_with_both_pads_and_truncated_feeds(self):
        samples = [
            make_sample(seq, clock=seq * 10, active=[4, 9],
                        score=[1, 0] if seq == 40 else [0, 0])
            for seq in range(1, 41)
        ]
        effects = []
        for seq in range(1, 41):
            side = "home" if seq % 2 == 1 else "away"
            source = "tier2_decision2" if (seq % 5 == 0 or seq == 39) else "reflex"
            buttons = "A" if seq == 39 else ("B" if seq == 40 else "")
            effects.append(make_effect(
                side, seq,
                action="short_pass" if side == "home" else "shoot",
                intent_source=source,
                intent_active=source.startswith("tier2"),
                buttons=buttons,
                lx=0.75 if seq == 39 else -0.5,
                ly=-0.25 if seq == 39 else 0.25,
                rx=0.1 if seq == 39 else 0.0,
                ry=-0.1 if seq == 39 else 0.0,
                lt=0.85 if seq == 39 else 0.0,
                rt=0.5 if seq == 39 else 0.85,
                situation="pressured_carry",
                plan_step={"step": 1, "of": 2} if seq == 39 else None,
            ))
        events = [
            {"event": "start", "mode": "ai-vs-ai", "t_mono_ms": 0.1},
        ] + [
            {"event": "progress", "seq": seq, "clock": seq * 10,
             "score": [0, 0], "commands": seq, "t_mono_ms": seq * 100.0}
            for seq in range(1, 35)
        ] + [
            {"event": "score_change", "seq": 40, "clock": 400,
             "score": [1, 0], "t_mono_ms": 4000.0},
        ]
        write_session(self.root, self.session_id, samples=samples,
                      effects=effects, events=events)
        tailer = HUD.SessionTailer(sessions_root=self.root, session=self.session_id)
        with running_server(tailer) as (_server, port):
            status, content_type, body = http_get(port, "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        snapshot = json.loads(body)
        for key in ("session_id", "pitch", "home_pad", "away_pad",
                    "recent_actions", "recent_events", "stats"):
            self.assertIn(key, snapshot)
        self.assertEqual(snapshot["session_id"], self.session_id)
        self.assertEqual(snapshot["pitch"]["seq"], 40)
        self.assertEqual(len(snapshot["recent_actions"]), 30)
        self.assertEqual(snapshot["recent_actions"][0]["seq"], 11)
        self.assertEqual(snapshot["recent_actions"][-1]["seq"], 40)
        self.assertEqual(len(snapshot["recent_events"]), 25)
        self.assertEqual(snapshot["recent_events"][-1]["event"], "score_change")
        home = snapshot["home_pad"]
        self.assertEqual(home["action"], "short_pass")
        self.assertEqual(home["buttons"], "A")
        self.assertEqual(home["intent_source"], "tier2_decision2")
        self.assertEqual(home["source_class"], "tier2")
        for key, expected in (("lx", 0.75), ("ly", -0.25), ("rx", 0.1),
                              ("ry", -0.1), ("lt", 0.85), ("rt", 0.5)):
            self.assertAlmostEqual(home[key], expected)
        self.assertEqual(home["plan_step"], {"step": 1, "of": 2})
        self.assertEqual(home["clock"], 390)
        away = snapshot["away_pad"]
        self.assertEqual(away["action"], "shoot")
        self.assertEqual(away["buttons"], "B")
        self.assertAlmostEqual(away["lx"], -0.5)
        self.assertAlmostEqual(away["rt"], 0.85)
        self.assertEqual(away["clock"], 400)
        stats = snapshot["stats"]
        for key in ("score", "clock", "passes", "possession", "tier2_vs_reflex",
                    "active_mode", "mode"):
            self.assertIn(key, stats)
        self.assertEqual(stats["score"], [1, 0])
        self.assertEqual(stats["clock"], 400)
        self.assertEqual(stats["active_mode"], "AI vs AI")
        self.assertEqual(stats["total_actions"], 40)
        # 9 of 40 effects are tier2 (every fifth plus seq 39), 31 reflex.
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["tier2"], 5)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["tier2"], 4)
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["total"], 20)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["total"], 20)
        self.assertEqual(stats["tier2_vs_reflex"]["home"]["model_controlled_pct"], 25.0)
        self.assertEqual(stats["tier2_vs_reflex"]["away"]["model_controlled_pct"], 20.0)

    def test_api_stream_sends_sse_frame_and_closes_cleanly(self):
        make_rich_session(self.root, self.session_id)
        tailer = HUD.SessionTailer(sessions_root=self.root, session=self.session_id)
        with running_server(tailer) as (server, port):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            try:
                connection.request("GET", "/api/stream")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn("text/event-stream", response.getheader("Content-Type", ""))
                data_line = None
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    raw = response.fp.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8")
                    if line.startswith("data: "):
                        data_line = line[6:].strip()
                        terminator = response.fp.readline()
                        self.assertIn(terminator, (b"\n", b"\r\n"))
                        break
                self.assertIsNotNone(data_line)
                payload = json.loads(data_line)
                for key in ("session_id", "pitch", "home_pad", "away_pad",
                            "recent_actions", "recent_events", "stats"):
                    self.assertIn(key, payload)
                self.assertEqual(payload["session_id"], self.session_id)
                self.assertEqual(payload["pitch"]["seq"], 14)
                self.assertEqual(payload["home_pad"]["action"], "short_pass")
                self.assertEqual(payload["away_pad"]["buttons"], "B")
                self.assertIn("tier2_vs_reflex", payload["stats"])

                # Stopping the server must end the open stream promptly and cleanly.
                started = time.monotonic()
                server.stop_event.set()
                remaining = response.read()
                self.assertIsInstance(remaining, bytes)
                self.assertLess(time.monotonic() - started, 2.5)
                response.close()
            finally:
                connection.close()

    def test_cli_argument_validation_and_defaults(self):
        parsed = HUD.build_parser().parse_args([])
        self.assertEqual(parsed.port, 8765)
        self.assertIsNone(parsed.session)
        self.assertIsNone(parsed.replay_hz)
        self.assertEqual(Path(parsed.sessions_root), HUD.DEFAULT_SESSIONS_ROOT)
        self.assertEqual(HUD.DEFAULT_PORT, 8765)
        self.assertEqual(HUD.STREAM_INTERVAL_S, 0.08)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(HUD.main(["--port", "70000"]), 2)
        self.assertIn("port", stderr.getvalue())

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(HUD.main(["--replay-hz", "0"]), 2)
        self.assertIn("--replay-hz", stderr.getvalue())

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(HUD.main(["--session", "../escape"]), 2)
        self.assertIn("invalid session id", stderr.getvalue())

        with self.assertRaises(ValueError):
            HUD.SessionTailer(sessions_root=self.root, replay_hz=0)
        with self.assertRaises(ValueError):
            HUD.SessionTailer(sessions_root=self.root, replay_hz=float("nan"))
        with self.assertRaises(ValueError):
            HUD.make_server(object(), port=0, host="192.168.1.1")


if __name__ == "__main__":
    unittest.main()
