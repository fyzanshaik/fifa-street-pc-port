#!/usr/bin/env python3
"""Offline unit tests for the Harbor-style match task harness, engine and verifier.

Pure stdlib; launches no game process and uses only synthetic fixtures and
local loopback HTTP mock servers for decision2 / OpenAI-compatible protocols.
"""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from restreet_env import match_task as MT  # noqa: E402
from restreet_env import decision_model as dm  # noqa: E402
from restreet_env import session as S  # noqa: E402


def _load_script(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load " + filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RESTREET_TASK = _load_script("restreet_task_test", "restreet-task.py")
VERIFIER = _load_script("verify_match_task_test", "verify-match-task.py")

BASE_MONO_NS = 1_500_000_000_000


def make_sample(
    seq: int,
    *,
    ball=(10.0, 0.4, 2.0),
    active=(4, 9),
    candidate_team=0,
    candidate_slot=4,
    handler=4,
    score=(0, 0),
    attempted=(0, 0),
    completed=(0, 0),
    phase=12,
    paused=0,
    age_ms=12.0,
    mono_ns=None,
    clock=None,
    team0_positions=None,
    team1_positions=None,
):
    if team0_positions is None:
        team0_positions = {
            0: (-55.0, 0.0, 0.0),
            1: (20.0, 0.0, 8.0),
            2: (18.0, 0.0, -6.0),
            3: (5.0, 0.0, 0.0),
            4: (10.0, 0.0, 2.0),
        }
    if team1_positions is None:
        team1_positions = {
            5: (55.0, 0.0, 0.0),
            6: (25.0, 0.0, 5.0),
            7: (30.0, 0.0, -4.0),
            8: (15.0, 0.0, 12.0),
            9: (40.0, 0.0, 0.0),
        }
    players = []
    for slot, pos in sorted(team0_positions.items()):
        players.append([slot, 0, float(pos[0]), float(pos[1]), float(pos[2])])
    for slot, pos in sorted(team1_positions.items()):
        players.append([slot, 1, float(pos[0]), float(pos[1]), float(pos[2])])
    return {
        "ok": True,
        "seq": seq,
        "monotonic_ns": int(mono_ns) if mono_ns is not None else BASE_MONO_NS + seq * 50_000_000,
        "age_ms": float(age_ms),
        "rejected": 0,
        "tick": seq * 3,
        "play_ticks": seq * 3,
        "phase": phase,
        "paused": paused,
        "clock": int(seq if clock is None else clock),
        "tick_fraction": 0.0,
        "score": [int(score[0]), int(score[1])],
        "attempted": [int(attempted[0]), int(attempted[1])],
        "completed": [int(completed[0]), int(completed[1])],
        "active": [int(active[0]), int(active[1])],
        "handler": int(handler),
        "candidate_team": int(candidate_team),
        "candidate_slot": int(candidate_slot),
        "ball": [float(ball[0]), float(ball[1]), float(ball[2])],
        "vector32": [0.0, 0.0, 0.0],
        "players": players,
    }


class _MockServerState:
    def __init__(self, delay_s: float = 0.30):
        self.delay_s = delay_s
        self.lock = threading.Lock()
        self.requests = []
        self.active = {}
        self.max_active = {}
        self.paths = {}

    def begin(self, path: str):
        with self.lock:
            current = self.active.get(path, 0) + 1
            self.active[path] = current
            self.max_active[path] = max(self.max_active.get(path, 0), current)

    def end(self, path: str):
        with self.lock:
            self.active[path] = max(0, self.active.get(path, 1) - 1)


class _MockServer:
    """Loopback keepalive HTTP server for Decisions + Chat Completions mocks."""

    def __init__(self, delay_s: float = 0.30):
        self.state = _MockServerState(delay_s)
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                path = self.path
                with state.lock:
                    state.paths[path] = state.paths.get(path, 0) + 1
                    state.requests.append({
                        "path": path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    })
                state.begin(path)
                try:
                    if state.delay_s > 0:
                        time.sleep(state.delay_s)
                    if path.endswith("/decisions"):
                        payload = _decision2_mock_response(body)
                    elif path.endswith("/chat/completions"):
                        payload = _llm_mock_response(body)
                    else:
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    encoded = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                finally:
                    state.end(path)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:" + str(self.port)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1.0)


def _decision2_mock_response(body):
    questions = body.get("questions", {})
    primary_opts = list(questions.get("primary_intent", {}).get("criteria", {}).keys())
    chosen = "short_pass" if "short_pass" in primary_opts else (primary_opts[0] if primary_opts else "carry")
    fallback_opts = list(questions.get("if_closed", {}).get("criteria", {}).keys())
    fallback = "shield" if "shield" in fallback_opts else (fallback_opts[0] if fallback_opts else chosen)
    target_opts = list(questions.get("pass_target", {}).get("criteria", {}).keys())
    target_choice = "best"
    for option in target_opts:
        if option.startswith("slot_"):
            target_choice = option
            break
    return {
        "answers": {
            "has_control": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "primary_intent": {
                "type": "choice", "choice": chosen, "confidence": 0.94,
                "probabilities": {k: (0.94 if k == chosen else 0.06 / max(1, len(primary_opts) - 1))
                                  for k in primary_opts},
            },
            "pass_target": {
                "type": "choice", "choice": target_choice, "confidence": 0.91,
                "probabilities": {k: (0.91 if k == target_choice else 0.09 / max(1, len(target_opts) - 1))
                                  for k in target_opts},
            },
            "if_closed": {
                "type": "choice", "choice": fallback, "confidence": 0.82,
                "probabilities": {k: (0.82 if k == fallback else 0.18 / max(1, len(fallback_opts) - 1))
                                  for k in fallback_opts},
            },
            "risk_score": {"type": "score", "score": 0.8, "confidence": 0.8,
                           "probabilities": {"0": 0.2, "1": 0.1, "2": 0.1, "3": 0.6}},
        },
        "usage": {"total_input_tokens": 520, "total_output_tokens": 0},
    }


def _llm_mock_response(body):
    user_content = ""
    messages = body.get("messages")
    if isinstance(messages, list) and len(messages) >= 2:
        user_content = str(messages[-1].get("content", ""))
    target_slot = None
    marker = "PASS_TARGETS:"
    if marker in user_content:
        tail = user_content.split(marker, 1)[1].splitlines()[0].strip()
        first = tail.split(",")[0].strip() if tail else ""
        try:
            target_slot = int(first)
        except ValueError:
            target_slot = None
    content = json.dumps({
        "intent": "short_pass",
        "target_slot": target_slot,
        "corner": "center",
        "skill": None,
        "if_closed": "shield",
        "ttl_ms": 800,
    })
    return {
        "id": "mock-chat-1",
        "model": body.get("model", "mock-llm"),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 420, "completion_tokens": 28, "total_tokens": 448},
    }


class TestSpecifications(unittest.TestCase):
    def test_match_task_spec_roundtrip_and_file_io(self):
        spec = MT.MatchTaskSpec(
            task_id="unit-task",
            mode="ai-vs-ai",
            match_type="custom-2min",
            identical_teams=False,
            max_match_seconds=180.0,
            hz=15.0,
            home_agent=MT.AgentSpec(
                kind="decision2", model="gemini-decision-2", temperature=0.1,
                ttl_ms=500, trigger_mode="hybrid", artificial_latency_ms=25.0,
                input_usd_per_million=0.12, output_usd_per_million=0.02,
            ),
            away_agent=MT.AgentSpec(kind="llm", model="deepseek-chat",
                                    api_base="https://example.invalid/v1",
                                    api_key_file="/tmp/fake-key", ttl_ms=700,
                                    trigger_mode="event"),
            verification=MT.VerificationSpec(
                require_clean_exit=True, require_both_pads_active=True,
                min_active_seconds=2.5, min_commands=50,
                max_decision_gap_ms=180.0, min_verified_primitives=4,
            ),
        )
        spec.validate()
        text = spec.to_json()
        restored = MT.MatchTaskSpec.from_json(text)
        self.assertEqual(restored.to_dict(), spec.to_dict())
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "task.json"
            MT.save_task_spec(spec, path)
            loaded = MT.load_task_spec(path)
            self.assertEqual(loaded.to_dict(), spec.to_dict())
            self.assertEqual(loaded.to_dict()["verification"]["min_commands"], 50)

    def test_json_validation_does_not_coerce_strings_or_fractional_counts(self):
        for fields in ({"full_match": "false"}, {"identical_teams": 1},
                       {"verification": {"min_commands": 2.9}},
                       {"home_agent": {"ttl_ms": "500"}}):
            with self.assertRaises(ValueError):
                MT.MatchTaskSpec.from_dict(fields)

    def test_environment_keys_are_scoped_to_the_provider(self):
        from unittest.mock import patch
        spec = MT.AgentSpec(kind="llm")
        with patch.dict(os.environ, {"OPENCODE_API_KEY": "opencode", "DEEPSEEK_API_KEY": "deepseek"},
                        clear=True):
            for url, expected in (("https://api.deepseek.com/", "deepseek"),
                                  ("https://opencode.ai/", "opencode"),
                                  ("https://unknown.invalid/", None),
                                  ("http://api.deepseek.com/", None)):
                self.assertEqual(MT._resolve_api_key(spec, MT.PersistentHTTPClient(url)), expected)
            spec.api_key_file = "/nonexistent/missing-key"
            self.assertIsNone(MT._resolve_api_key(spec, MT.PersistentHTTPClient("https://opencode.ai/")))

    def test_task_directory_preserves_pricing_and_settings(self):
        parser = RESTREET_TASK.build_parser()
        tasks = SCRIPTS.parent / "tasks"
        for task in sorted(tasks.glob("*/task.toml")):
            expected = MT.load_task_spec(task.parent / "environment/match.json")
            args = parser.parse_args(["run", "--session", "fake", "--spec", str(task.parent)])
            self.assertEqual(RESTREET_TASK.build_spec_from_args(args), expected)
            if sys.version_info >= (3, 11):
                import tomllib
                manifest = tomllib.loads(task.read_text())
                self.assertEqual(manifest["task"]["name"], "fifa-street-eval/" + expected.task_id)
                self.assertEqual(manifest["agent"]["timeout_sec"], expected.max_match_seconds)
                self.assertEqual(manifest["metadata"]["mode"], expected.mode)

    def test_spec_validation_rejects_bad_values(self):
        with self.assertRaises(ValueError):
            MT.MatchTaskSpec(mode="solo").validate()
        with self.assertRaises(ValueError):
            MT.MatchTaskSpec(match_type="11-a-side").validate()
        with self.assertRaises(ValueError):
            MT.MatchTaskSpec(hz=2.0).validate()
        with self.assertRaises(ValueError):
            MT.MatchTaskSpec(max_match_seconds=1000.0).validate()
        with self.assertRaises(ValueError):
            MT.MatchTaskSpec(
                mode="ai-vs-cpu",
                away_agent=MT.AgentSpec(kind="predictive"),
            ).validate()
        with self.assertRaises(ValueError):
            MT.MatchTaskSpec(
                mode="ai-vs-ai",
                away_agent=MT.AgentSpec(kind="cpu"),
            ).validate()
        with self.assertRaises(ValueError):
            MT.MatchTaskSpec(home_agent=MT.AgentSpec(kind="cpu")).validate()
        with self.assertRaises(ValueError):
            MT.MatchTaskSpec.from_dict({"unexpected": True})
        with self.assertRaises(ValueError):
            MT.AgentSpec.from_dict({"kind": "predictive", "extra": 1})

    def test_agent_and_verification_spec_validation(self):
        for kind in ("predictive", "rule", "decision2", "llm", "control_showcase", "cpu"):
            MT.AgentSpec(kind=kind).validate()
        for bad in (
            {"kind": "unknown"},
            {"kind": "llm", "model": ""},
            {"kind": "llm", "ttl_ms": 50},
            {"kind": "llm", "ttl_ms": 3001},
            {"kind": "llm", "ttl_ms": True},
            {"kind": "llm", "fallback_mode": "chaos"},
            {"kind": "llm", "temperature": 3.0},
            {"kind": "llm", "temperature": float("nan")},
            {"kind": "llm", "artificial_latency_ms": -1.0},
            {"kind": "llm", "trigger_mode": "random"},
            {"kind": "llm", "api_base": "   "},
            {"kind": "llm", "input_usd_per_million": -0.1},
        ):
            with self.assertRaises(ValueError, msg=str(bad)):
                MT.AgentSpec(**bad).validate()
        self.assertEqual(
            MT.AgentSpec.from_dict({"kind": "llm", "ttl_ms": 600}).ttl_ms, 600
        )
        self.assertEqual(
            MT.AgentSpec.from_dict({"kind": "llm", "ttl_ms": 3000}).ttl_ms, 3000
        )
        self.assertEqual(
            MT.AgentSpec.from_dict({"kind": "llm"}).fallback_mode, "predictive"
        )
        minimal = MT.AgentSpec.from_dict({"kind": "llm", "fallback_mode": "minimal"})
        self.assertEqual(minimal.fallback_mode, "minimal")
        self.assertEqual(minimal.to_dict()["fallback_mode"], "minimal")
        with self.assertRaises(ValueError):
            MT.VerificationSpec(min_commands=-1).validate()
        with self.assertRaises(ValueError):
            MT.VerificationSpec(max_decision_gap_ms=0).validate()
        with self.assertRaises(ValueError):
            MT.VerificationSpec(min_active_seconds=float("inf")).validate()

    def test_human_vs_ai_spec_and_human_agent_noop(self):
        self.assertIn("human", MT.VALID_AGENT_KINDS)
        self.assertIn("human-vs-ai", MT.VALID_MODES)
        MT.AgentSpec(kind="human").validate()
        for away_kind in ("decision2", "llm", "predictive", "rule", "control_showcase"):
            spec = MT.MatchTaskSpec(
                task_id="human-ai",
                mode="human-vs-ai",
                home_agent=MT.AgentSpec(kind="human"),
                away_agent=MT.AgentSpec(kind=away_kind),
            )
            spec.validate()
            restored = MT.MatchTaskSpec.from_json(spec.to_json())
            self.assertEqual(restored.to_dict(), spec.to_dict())
            self.assertEqual(restored.mode, "human-vs-ai")
        for bad_home, bad_away in (
            ("predictive", "predictive"),
            ("human", "cpu"),
            ("human", "human"),
            ("cpu", "predictive"),
        ):
            with self.assertRaises(ValueError, msg=(bad_home, bad_away)):
                MT.MatchTaskSpec(
                    mode="human-vs-ai",
                    home_agent=MT.AgentSpec(kind=bad_home),
                    away_agent=MT.AgentSpec(kind=bad_away),
                ).validate()
        with self.assertRaises(ValueError):
            MT.MatchTaskSpec(
                mode="ai-vs-ai",
                home_agent=MT.AgentSpec(kind="human"),
                away_agent=MT.AgentSpec(kind="predictive"),
            ).validate()
        agent = MT.TwoTierAgent(0, MT.AgentSpec(kind="human"))
        try:
            result = agent.step(make_sample(1), home_attack="left")
            self.assertEqual(result["action"], MT.neutral_action())
            self.assertEqual(result["primitive"], "hold")
            self.assertEqual(result["intent_source"], "human")
            self.assertFalse(result["intent_active"])
            self.assertEqual(agent.summary()["kind"], "human")
        finally:
            agent.close()

    def test_full_match_spec_roundtrip_and_cli_flag(self):
        spec = MT.MatchTaskSpec(task_id="full-match", full_match=True)
        spec.validate()
        restored = MT.MatchTaskSpec.from_json(spec.to_json())
        self.assertTrue(restored.full_match)
        self.assertFalse(MT.MatchTaskSpec().full_match)
        self.assertFalse(
            MT.MatchTaskSpec.from_dict(MT.MatchTaskSpec().to_dict()).full_match
        )
        parser = RESTREET_TASK.build_parser()
        args = parser.parse_args(["run", "--session", "abc", "--full-match"])
        built = RESTREET_TASK.build_spec_from_args(args)
        self.assertTrue(built.full_match)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "full.json"
            MT.save_task_spec(spec, path)
            args_file = parser.parse_args(
                ["run", "--session", "abc", "--spec", str(path)]
            )
            loaded = RESTREET_TASK.build_spec_from_args(args_file)
            self.assertTrue(loaded.full_match)


class TestWarmupAndCatalog(unittest.TestCase):
    def setUp(self):
        MT.clear_warmup_cache()
        MT.reset_action_catalog_cache()

    def test_warmup_prompt_content_and_cache(self):
        spec = MT.MatchTaskSpec(task_id="warmup-test", hz=20.0)
        prompt, cached_first = MT.get_warmup_prompt(spec, side="home", home_attack="left")
        self.assertFalse(cached_first)
        self.assertEqual(MT.warmup_build_count(), 1)
        prompt2, cached_second = MT.get_warmup_prompt(spec, side="home", home_attack="left")
        self.assertTrue(cached_second)
        self.assertEqual(MT.warmup_build_count(), 1)
        self.assertEqual(prompt, prompt2)
        for word in ("short_pass", "through_pass", "lob_pass", "flair_pass",
                     "give_and_go", "shoot", "flair_shot", "flick_up",
                     "skill_ball_roll", "skill_roulette", "jockey", "contain",
                     "standing_tackle", "switch_defender", "rush_keeper",
                     "tactics", "street_control", "sprint"):
            self.assertIn(word, prompt)
        for role in ("GK", "FIXO", "LW", "RW", "PIVOT"):
            self.assertIn(role + ":", prompt)
        for term in ("X=+60", "|Z|=40", '"intent"', '"if_closed"', '"ttl_ms"'):
            self.assertIn(term, prompt)
        away_prompt, cached_away = MT.get_warmup_prompt(spec, side="away", home_attack="left")
        self.assertFalse(cached_away)
        self.assertIn("side: away", away_prompt)
        self.assertEqual(MT.warmup_build_count(), 2)

    def test_agent_warmup_is_idempotent_and_uses_cache(self):
        spec = MT.MatchTaskSpec(task_id="agent-warmup")
        agent = MT.TwoTierAgent(0, spec.home_agent, task=spec, side="home")
        try:
            first = agent.warm_up("left")
            self.assertTrue(first["built"])
            self.assertFalse(first["cached"])
            self.assertGreater(first["prompt_chars"], 1000)
            self.assertGreaterEqual(MT.warmup_build_count(), 1)
            builds = MT.warmup_build_count()
            second = agent.warm_up("left")
            self.assertTrue(second["built"])
            self.assertEqual(second["cached"], first["cached"])
            self.assertEqual(MT.warmup_build_count(), builds)
            other = MT.TwoTierAgent(0, spec.home_agent, task=spec, side="home")
            try:
                info = other.warm_up("left")
                self.assertTrue(info["cached"])
                self.assertEqual(MT.warmup_build_count(), builds)
            finally:
                other.close()
        finally:
            agent.close()

    def test_catalog_lazily_merges_w1_module(self):
        fake = types.ModuleType("restreet_env.football_actions")
        fake.ACTION_CATALOG = [{"name": "w1_custom_skill", "family": "skill",
                                "buttons": "LB,B", "description": "W1 custom entry"}]
        previous = sys.modules.get("restreet_env.football_actions")
        sys.modules["restreet_env.football_actions"] = fake
        MT.reset_action_catalog_cache()
        try:
            catalog = MT.get_action_catalog()
            names = {item["name"] for item in catalog}
            self.assertIn("short_pass", names)
            self.assertIn("w1_custom_skill", names)
            self.assertIn("restreet_env.football_actions", MT.action_catalog_source())
            prompt, _ = MT.get_warmup_prompt(MT.MatchTaskSpec(), "home", "left")
            self.assertIn("w1_custom_skill", prompt)
        finally:
            if previous is None:
                sys.modules.pop("restreet_env.football_actions", None)
            else:
                sys.modules["restreet_env.football_actions"] = previous
            MT.reset_action_catalog_cache()

    def test_warmup_and_user_prompts_mandate_batched_steps_schema(self):
        self.assertEqual(MT.LLM_MAX_TOKENS, 220)
        spec = MT.MatchTaskSpec(task_id="batched-schema", mode="ai-vs-ai")
        prompt = MT.build_warmup_prompt(spec, side="home", home_attack="left")
        self.assertIn("MANDATORY OUTPUT SCHEMA", prompt)
        self.assertIn('{"ttl_ms":2200,"steps":[', prompt)
        self.assertIn('"until":"ball_released"', prompt)
        self.assertIn('"cancel_on":["turnover","stoppage","score_changed"]', prompt)
        self.assertIn("Offensive 2-step example", prompt)
        self.assertIn("Defensive 2-step example", prompt)
        self.assertIn("switch_defender", prompt)
        self.assertIn("standing_tackle", prompt)
        self.assertIn("if_closed", prompt)
        user_prompt, _ctx, error = MT.build_llm_user_prompt(make_sample(1), 0, "left")
        self.assertIsNone(error)
        self.assertIn("ALWAYS output a 2-to-3 step conditional micro-plan", user_prompt)
        self.assertIn('"steps":[', user_prompt)
        self.assertIn("no markdown fences", user_prompt)
        messages = MT._build_llm_messages(prompt, user_prompt)
        self.assertEqual(messages["max_tokens"], 220)
        self.assertIn(
            "ALWAYS a 2-3 step conditional micro-plan",
            messages["messages"][1]["content"],
        )


class TestLocalPoliciesAndActions(unittest.TestCase):
    def setUp(self):
        MT.clear_warmup_cache()
        MT.reset_action_catalog_cache()

    def test_quick_state_and_stream_action_validation(self):
        sample = make_sample(1)
        state, reason = MT.quick_state(sample, 0, "left")
        self.assertIsNone(reason)
        self.assertTrue(state["carrying"])
        self.assertEqual(state["situation"], "open_attack")
        self.assertIn(1, state["pass_slots"])
        self.assertIn("short_pass", MT.legal_intents_fast(state))
        action = MT.action_to_control("short_pass", state, "left", False, target_slot=1)
        self.assertEqual(action["buttons"], "A")
        self.assertLess(action["lx"], 0.0)
        payload = MT.make_stream_payload_action(action, MT.STREAM_TTL_MS)
        self.assertEqual(payload["hold_ms"], MT.STREAM_TTL_MS)
        with self.assertRaises(ValueError):
            MT.normalize_action({"lx": 0.0, "ly": 0.0, "buttons": "Start"})
        with self.assertRaises(ValueError):
            MT.normalize_action({"lx": 2.0, "ly": 0.0, "buttons": ""})
        with self.assertRaises(ValueError):
            MT.normalize_action({"lx": 0.0, "ly": 0.0, "buttons": "", "rt": 1.5})
        self.assertTrue(MT.check_stream_response({
            "ok": True, "first": {"ack_packet": 1, "packet": 1, "ttl_ms": 350},
            "second": {"ack_packet": 2, "packet": 2, "ttl_ms": 350},
        }))
        self.assertFalse(MT.check_stream_response({
            "ok": True, "first": {"ack_packet": 1, "packet": 1, "ttl_ms": 350},
            "second": {"ack_packet": 2, "packet": 2, "ttl_ms": 300},
        }))

    def test_kickoff_inference_and_daemon_loader(self):
        h1 = make_sample(1, ball=(0.5, 0.4, 0.2))
        self.assertTrue(MT.is_kickoff_formation(h1))
        self.assertEqual(MT.infer_home_attack_from_kickoff(h1), "left")
        team0 = {i: ((15.0 + i * 5.0), 0.0, (i - 2) * 4.0) for i in range(5)}
        team1 = {5 + i: (-(15.0 + i * 5.0), 0.0, (i - 2) * 4.0) for i in range(5)}
        h2 = make_sample(2, ball=(-0.5, 0.4, -0.2), team0_positions=team0, team1_positions=team1)
        self.assertEqual(MT.infer_home_attack_from_kickoff(h2), "right")
        daemon = MT.load_restreet_daemon()
        self.assertTrue(hasattr(daemon, "PersistentControlClient"))
        self.assertTrue(hasattr(daemon, "run_daemon"))

    def test_predictive_and_rule_agents_emit_valid_actions(self):
        task = MT.MatchTaskSpec(task_id="local-policies")
        predictive = MT.TwoTierAgent(0, MT.AgentSpec(kind="predictive"), task=task, side="home")
        rule = MT.TwoTierAgent(0, MT.AgentSpec(kind="rule"), task=task, side="home")
        try:
            predictive.warm_up("left")
            rule.warm_up("left")
            for seq in range(1, 6):
                sample = make_sample(seq, ball=(10.0, 0.4, 2.0))
                for agent in (predictive, rule):
                    result = agent.step(sample, home_attack="left", flip_z=False)
                    MT.normalize_action(result["action"])
                    MT.make_stream_payload_action(result["action"], MT.STREAM_TTL_MS)
                    self.assertIn("primitive", result)
                    self.assertIn(result["intent_source"], ("reflex_predictive", "reflex_rule"))
                    self.assertLess(result["step_ms"], 50.0)
            self.assertGreater(predictive.tick_index, 0)
            summary = rule.summary()
            self.assertEqual(summary["kind"], "rule")
            self.assertGreater(summary["tier1"]["ticks"], 0)
        finally:
            predictive.close()
            rule.close()

    def test_control_showcase_exercises_all_required_primitives(self):
        task = MT.MatchTaskSpec(task_id="showcase", hz=20.0)
        agent = MT.TwoTierAgent(0, MT.AgentSpec(kind="control_showcase"), task=task, side="home")
        try:
            agent.warm_up("left")
            seen = []
            buttons_seen = set()
            saw_lt = saw_rt = saw_rx = saw_ry = False
            total_ticks = MT.SHOWCASE_CYCLE_TICKS * 2 + 5
            for seq in range(1, total_ticks + 1):
                result = agent.step(make_sample(seq), home_attack="left", flip_z=False)
                action = result["action"]
                MT.normalize_action(action)
                MT.make_stream_payload_action(action, MT.STREAM_TTL_MS)
                seen.append(result["primitive"])
                buttons_seen.update(t for t in action["buttons"].split(",") if t)
                saw_lt = saw_lt or action["lt"] > 0
                saw_rt = saw_rt or action["rt"] > 0
                saw_rx = saw_rx or action["rx"] != 0
                saw_ry = saw_ry or action["ry"] != 0
            for primitive in MT.REQUIRED_PRIMITIVES:
                if primitive.startswith("skill_"):
                    continue
                self.assertIn(primitive, seen, primitive)
            self.assertIn("skill_ball_roll", seen)
            self.assertIn("skill_roulette", seen)
            for button in ("A", "B", "X", "Y", "LB", "RB", "DPadUp", "DPadRight",
                           "DPadDown", "DPadLeft"):
                self.assertIn(button, buttons_seen)
            self.assertTrue(saw_lt and saw_rt and saw_rx and saw_ry)
            summary = agent.summary()
            self.assertEqual(summary["kind"], "control_showcase")
            self.assertEqual(summary["tier1"]["ticks"], total_ticks)
        finally:
            agent.close()


class TestTwoTierAsyncEngine(unittest.TestCase):
    def _model_task(self, base_url: str, key_file: str, ttl_ms: int = 900,
                    home_kind: str = "decision2", away_kind: str = "llm",
                    artificial_latency_ms: float = 0.0):
        home = MT.AgentSpec(
            kind=home_kind, model="gemini-decision-2", api_key_file=key_file,
            api_base=base_url + "/v1beta/decisions", ttl_ms=ttl_ms,
            trigger_mode="periodic", artificial_latency_ms=artificial_latency_ms,
        )
        away = MT.AgentSpec(
            kind=away_kind, model="mock-llm", api_key_file=key_file,
            api_base=base_url + "/v1", ttl_ms=ttl_ms,
            trigger_mode="periodic", temperature=0.1,
            artificial_latency_ms=artificial_latency_ms,
        )
        return MT.MatchTaskSpec(
            task_id="mock-models", mode="ai-vs-ai", match_type="five-a-side",
            max_match_seconds=60.0, hz=20.0,
            home_agent=home, away_agent=away,
            verification=MT.VerificationSpec(
                min_active_seconds=1.0, min_commands=5,
                max_decision_gap_ms=500.0, min_verified_primitives=0,
            ),
        )

    def test_nonblocking_tier2_under_300ms_latency_for_decision2_and_llm(self):
        with tempfile.TemporaryDirectory() as td:
            key_file = Path(td) / "key.txt"
            key_file.write_text("test-key\n", encoding="utf-8")
            with _MockServer(delay_s=0.30) as server:
                task = self._model_task(server.base_url, str(key_file), ttl_ms=900)
                home = MT.TwoTierAgent(0, task.home_agent, task=task, side="home")
                away = MT.TwoTierAgent(1, task.away_agent, task=task, side="away")
                try:
                    home.warm_up("left")
                    away.warm_up("left")
                    max_step_ms = 0.0
                    events = []
                    home.trace = away.trace = events.append
                    saw_tier2 = {"home": False, "away": False}
                    start = time.monotonic()
                    seq = 1
                    while time.monotonic() - start < 0.95:
                        home_sample = make_sample(seq, ball=(10.0, 0.4, 2.0))
                        away_team1 = {
                            5: (55.0, 0.0, 0.0), 6: (28.0, 0.0, 5.0),
                            7: (30.0, 0.0, -5.0), 8: (25.0, 0.0, 10.0),
                            9: (40.0, 0.0, 0.0),
                        }
                        away_sample = make_sample(
                            seq, ball=(40.0, 0.4, 0.0), active=(4, 9),
                            candidate_team=1, candidate_slot=9, handler=9,
                            team1_positions=away_team1,
                        )
                        for side, agent, sample in (
                            ("home", home, home_sample),
                            ("away", away, away_sample),
                        ):
                            result = agent.step(sample, home_attack="left", flip_z=False)
                            MT.normalize_action(result["action"])
                            max_step_ms = max(max_step_ms, result["step_ms"])
                            if result["intent_source"].startswith("tier2_"):
                                saw_tier2[side] = True
                                self.assertTrue(any(
                                    e["side"] == side and e["request_id"] == result["request_id"]
                                    and e.get("status") == "accepted" for e in events))
                                self.assertNotIn("test-key", json.dumps(events))
                                self.assertEqual(result["primitive"], "short_pass")
                        seq += 1
                        time.sleep(0.02)
                    self.assertLess(max_step_ms, 50.0, "Tier 2 RTT blocked Tier 1")
                    self.assertTrue(saw_tier2["home"], "decision2 intent never applied")
                    self.assertTrue(saw_tier2["away"], "llm intent never applied")
                    home_summary = home.summary()["tier2"]
                    away_summary = away.summary()["tier2"]
                    for name, summary in (("home", home_summary), ("away", away_summary)):
                        self.assertGreaterEqual(summary["calls"], 1, name)
                        self.assertGreaterEqual(summary["responses"], 1, name)
                        self.assertGreaterEqual(summary["accepted"], 1, name)
                        self.assertGreaterEqual(summary["rtt_p95_ms"], 250.0, name)
                        self.assertGreater(summary["accept_rate"], 0.0, name)
                        self.assertGreaterEqual(summary["input_tokens"], 1, name)
                        self.assertGreater(summary["estimated_cost_usd"], 0.0, name)
                    self.assertGreater(home_summary["estimated_cost_usd"], 0.0)
                    with server.state.lock:
                        requests = list(server.state.requests)
                        max_active = dict(server.state.max_active)
                    decision_reqs = [r for r in requests if r["path"].endswith("/decisions")]
                    llm_reqs = [r for r in requests if r["path"].endswith("/chat/completions")]
                    self.assertGreaterEqual(len(decision_reqs), 1)
                    self.assertGreaterEqual(len(llm_reqs), 1)
                    self.assertEqual(max_active.get("/v1beta/decisions"), 1)
                    self.assertEqual(max_active.get("/v1/chat/completions"), 1)
                    first_d = decision_reqs[0]
                    self.assertEqual(first_d["headers"].get("x-goog-api-key"), "test-key")
                    self.assertEqual(first_d["body"]["model"], "gemini-decision-2")
                    q = first_d["body"]["questions"]
                    self.assertEqual(set(q), {"has_control", "primary_intent",
                                              "pass_target", "if_closed", "risk_score"})
                    self.assertIn("F1 ", first_d["body"]["input"])
                    self.assertIn("\nF4 ", first_d["body"]["input"])
                    self.assertIn("short_pass", q["primary_intent"]["criteria"])
                    first_l = llm_reqs[0]
                    self.assertEqual(first_l["headers"].get("authorization"), "Bearer test-key")
                    self.assertIn("WARM-UP SYSTEM PROMPT",
                                  first_l["body"]["messages"][0]["content"])
                    self.assertIn("short_pass",
                                  first_l["body"]["messages"][0]["content"])
                    self.assertIn("LEGAL_INTENTS",
                                  first_l["body"]["messages"][1]["content"])
                    self.assertEqual(first_l["body"]["temperature"], 0.1)
                    # Persistent keepalive: repeated requests reused connections.
                    for agent in (home, away):
                        client = agent._decision2_client or agent._llm_client
                        self.assertIsNotNone(client)
                        self.assertGreaterEqual(client.http.requests, 1)
                        self.assertGreaterEqual(client.http.connections, 1)
                        self.assertLessEqual(client.http.connections, client.http.requests)
                finally:
                    home.close()
                    away.close()

    def test_artificial_latency_is_injected_without_blocking_tier1(self):
        key_file = None
        with tempfile.TemporaryDirectory() as td:
            key_file = Path(td) / "key.txt"
            key_file.write_text("test-key\n", encoding="utf-8")
            with _MockServer(delay_s=0.0) as server:
                task = self._model_task(server.base_url, str(key_file), ttl_ms=1200,
                                        home_kind="llm", away_kind="llm",
                                        artificial_latency_ms=140.0)
                agent = MT.TwoTierAgent(0, task.home_agent, task=task, side="home")
                try:
                    agent.warm_up("left")
                    start = time.monotonic()
                    seq = 1
                    max_step_ms = 0.0
                    while time.monotonic() - start < 0.45:
                        result = agent.step(make_sample(seq), home_attack="left")
                        max_step_ms = max(max_step_ms, result["step_ms"])
                        seq += 1
                        time.sleep(0.01)
                    self.assertLess(max_step_ms, 50.0)
                    summary = agent.summary()["tier2"]
                    self.assertGreaterEqual(summary["rtt_p50_ms"], 130.0)
                    self.assertEqual(summary["artificial_latency_ms"], 140.0)
                finally:
                    agent.close()

    def test_pending_coalescing_one_in_flight(self):
        gate = threading.Event()
        started = threading.Event()
        records = {"requests": [], "active": 0, "max_active": 0}

        def executor(request):
            with threading.Lock():
                records["requests"].append((request.request_id, request.seq))
            records["active"] += 1
            records["max_active"] = max(records["max_active"], records["active"])
            started.set()
            gate.wait(timeout=2.0)
            records["active"] -= 1
            return {
                "ok": True, "request_id": request.request_id, "timed_out": False,
                "rtt_ms": 12.0,
                "decision": {
                    "intent": "short_pass", "target_slot": 1, "corner": None,
                    "skill": None, "if_closed": "shield", "ttl_ms": 400,
                    "confidence": 0.9, "source": "decision2",
                },
                "input_tokens": 100, "output_tokens": 0, "cost_usd": 0.00001,
            }

        task = MT.MatchTaskSpec(
            task_id="coalesce", mode="ai-vs-ai",
            home_agent=MT.AgentSpec(kind="decision2", ttl_ms=200, trigger_mode="periodic"),
            away_agent=MT.AgentSpec(kind="predictive"),
        )
        agent = MT.TwoTierAgent(0, task.home_agent, task=task, side="home",
                                tier2_executor=executor)
        try:
            agent.warm_up("left")
            events = []
            agent.trace = events.append
            base = 100.0
            agent.step(make_sample(1), home_attack="left", now_mono=base)
            self.assertTrue(started.wait(timeout=1.0))
            # While request 1 is in flight, overwrite the size-1 pending slot twice.
            agent.step(make_sample(2), home_attack="left", now_mono=base + 0.25)
            time.sleep(0.06)
            agent.step(make_sample(3), home_attack="left", now_mono=base + 0.50)
            time.sleep(0.06)
            agent.step(make_sample(4), home_attack="left", now_mono=base + 0.75)
            time.sleep(0.05)
            summary_mid = agent.summary()["tier2"]
            self.assertEqual(summary_mid["pending_coalesced"], 2)
            self.assertGreaterEqual(summary_mid["submitted"], 4)
            self.assertEqual(records["max_active"], 1)
            gate.set()
            deadline = time.monotonic() + 1.0
            accepted = False
            while time.monotonic() < deadline:
                result = agent.step(make_sample(5), home_attack="left",
                                    now_mono=base + 0.80)
                if result["intent_source"].startswith("tier2_"):
                    accepted = True
                    break
                time.sleep(0.02)
            summary = agent.summary()["tier2"]
            self.assertEqual(summary["pending_coalesced"], 2)
            self.assertEqual(summary["calls"], 2)
            self.assertEqual(records["max_active"], 1)
            # Either the latest pending intent was accepted or expired, but never overlapped.
            self.assertGreaterEqual(summary["responses"], 1)
            self.assertTrue(accepted or summary["accepted"] >= 0)
        finally:
            gate.set()
            agent.close()

        requested = [e["request_id"] for e in events if e["event"] == "model_request"]
        resolved = [e["request_id"] for e in events if e["event"] == "model_result"]
        self.assertCountEqual(requested, resolved)
        self.assertEqual([e["request_id"] for e in events if e.get("status") == "coalesced"], [2, 3])
        self.assertFalse(agent._request_meta)

    def test_rtt_circuit_breaker_sheds_and_tier1_stays_fast(self):
        calls = {"count": 0}

        def timeout_executor(request):
            calls["count"] += 1
            return {
                "ok": False, "request_id": request.request_id, "timed_out": False,
                "error_code": "timeout", "error": "timeout", "rtt_ms": 850.0,
                "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
            }

        task = MT.MatchTaskSpec(
            task_id="breaker", mode="ai-vs-ai",
            home_agent=MT.AgentSpec(kind="decision2", ttl_ms=300, trigger_mode="event"),
            away_agent=MT.AgentSpec(kind="predictive"),
        )
        agent = MT.TwoTierAgent(0, task.home_agent, task=task, side="home",
                                tier2_executor=timeout_executor)
        try:
            agent.warm_up("left")
            now = 200.0
            max_step_ms = 0.0
            for seq in range(1, 70):
                result = agent.step(make_sample(seq), home_attack="left", now_mono=now)
                max_step_ms = max(max_step_ms, result["step_ms"])
                MT.normalize_action(result["action"])
                self.assertTrue(result["intent_source"].startswith("reflex_")
                                or result["intent_source"] == "reflex")
                now += 0.08
                time.sleep(0.005)
                if agent.summary()["tier2"]["breaker"]["state"] == "OPEN_BREAKER" and seq > 25:
                    break
            time.sleep(0.05)
            # Drain/poll a few more ticks so breaker state is definitely visible.
            for _ in range(5):
                agent.step(make_sample(100), home_attack="left", now_mono=now)
                now += 0.08
                time.sleep(0.005)
            summary = agent.summary()["tier2"]
            self.assertEqual(summary["breaker"]["state"], "OPEN_BREAKER")
            self.assertGreaterEqual(summary["breaker"]["shed"], 1)
            self.assertGreaterEqual(summary["breaker"]["shed_reasons"].get("breaker_open", 0), 1)
            self.assertEqual(summary["calls"], calls["count"])
            self.assertLessEqual(calls["count"], 4)
            self.assertLess(max_step_ms, 30.0)
        finally:
            agent.close()

    def test_model_response_strict_validation(self):
        spec = MT.AgentSpec(kind="llm", ttl_ms=700)
        decision = MT.parse_llm_content(
            '```json\n{"intent":"through_pass","target_slot":"slot_2",'
            '"corner":"left","skill":"skill_roulette","if_closed":"shield","ttl_ms":500}\n```',
            spec,
        )
        self.assertEqual(decision.intent, "through_pass")
        self.assertEqual(decision.target_slot, 2)
        self.assertEqual(decision.corner, "left")
        self.assertEqual(decision.skill, "skill_roulette")
        self.assertEqual(decision.ttl_ms, 500)
        for bad in (
            "not json",
            '{"intent":"dance","if_closed":"shield"}',
            '{"intent":"short_pass","if_closed":"unknown"}',
            '{"intent":"short_pass","if_closed":"shield","unexpected":1}',
            '{"intent":"short_pass","if_closed":"shield","ttl_ms":20}',
            '{"intent":"short_pass","if_closed":"shield","corner":"diagonal"}',
            '{"intent":"short_pass","if_closed":"shield","target_slot":-1}',
            '{"intent":"short_pass","if_closed":"shield","skill":"nope"}',
        ):
            with self.assertRaises(ValueError, msg=bad):
                MT.parse_llm_content(bad, spec)
        body = _decision2_mock_response({
            "questions": {
                "primary_intent": {"criteria": {"short_pass": "p", "carry": "c"}},
                "pass_target": {"criteria": {"slot_1": "mate 1", "best": "best"}},
                "if_closed": {"criteria": {"shield": "s", "carry": "c"}},
            }
        })
        d2 = MT.parse_decision2_body(body, MT.AgentSpec(kind="decision2", ttl_ms=450))
        self.assertEqual(d2.intent, "short_pass")
        self.assertEqual(d2.target_slot, 1)
        self.assertEqual(d2.if_closed, "shield")
        self.assertAlmostEqual(d2.has_control, 0.95)
        with self.assertRaises(ValueError):
            MT.parse_decision2_body({}, spec)
        with self.assertRaises(ValueError):
            MT.parse_decision2_body({"answers": {"primary_intent": {"choice": "jump"}}}, spec)

    def test_summary_preserves_tier2_metrics_after_close(self):
        def executor(request):
            return {
                "ok": True, "request_id": request.request_id, "timed_out": False,
                "rtt_ms": 15.0,
                "decision": {
                    "intent": "short_pass", "target_slot": 1, "corner": None,
                    "skill": None, "if_closed": "shield", "ttl_ms": 500,
                    "confidence": 0.9, "source": "decision2",
                },
                "input_tokens": 120, "output_tokens": 0, "cost_usd": 0.000012,
            }

        task = MT.MatchTaskSpec(
            task_id="close-summary", mode="ai-vs-ai",
            home_agent=MT.AgentSpec(kind="decision2", ttl_ms=500, trigger_mode="periodic"),
            away_agent=MT.AgentSpec(kind="predictive"),
        )
        agent = MT.TwoTierAgent(0, task.home_agent, task=task, side="home",
                                tier2_executor=executor)
        agent.warm_up("left")
        now = 400.0
        for seq in range(1, 25):
            agent.step(make_sample(seq), home_attack="left", now_mono=now)
            now += 0.05
            time.sleep(0.01)
        before = agent.summary()["tier2"]
        agent.close()
        after = agent.summary()["tier2"]
        self.assertGreaterEqual(before["calls"], 1)
        self.assertEqual(after["calls"], before["calls"])
        self.assertEqual(after["submitted"], before["submitted"])
        self.assertEqual(after["responses"], before["responses"])
        self.assertEqual(after["accepted"], before["accepted"])
        self.assertGreater(after["estimated_cost_usd"], 0.0)

    def test_low_has_control_reply_is_rejected_as_no_control(self):
        def executor(request):
            return {
                "ok": True, "request_id": request.request_id, "timed_out": False,
                "rtt_ms": 10.0,
                "decision": {
                    "intent": "short_pass", "target_slot": 1, "corner": None,
                    "skill": None, "if_closed": "shield", "ttl_ms": 400,
                    "confidence": 0.8, "has_control": 0.10, "source": "decision2",
                },
                "input_tokens": 50, "output_tokens": 0, "cost_usd": 0.000005,
            }

        task = MT.MatchTaskSpec(
            task_id="no-control", mode="ai-vs-ai",
            home_agent=MT.AgentSpec(kind="decision2", ttl_ms=500, trigger_mode="periodic"),
            away_agent=MT.AgentSpec(kind="predictive"),
        )
        agent = MT.TwoTierAgent(0, task.home_agent, task=task, side="home",
                                tier2_executor=executor)
        try:
            agent.warm_up("left")
            now = 300.0
            for seq in range(1, 30):
                result = agent.step(make_sample(seq), home_attack="left", now_mono=now)
                now += 0.06
                time.sleep(0.01)
            summary = agent.summary()["tier2"]
            self.assertEqual(summary["accepted"], 0)
            self.assertGreaterEqual(summary["drop_reasons"].get("no_control", 0), 1)
            self.assertGreaterEqual(summary["rejected"], 1)
        finally:
            agent.close()


class TestFallbackPlansAndMemory(unittest.TestCase):
    @staticmethod
    def _decision_executor(decision: dict):
        def executor(request):
            return {
                "ok": True, "request_id": request.request_id, "timed_out": False,
                "rtt_ms": 5.0, "decision": copy.deepcopy(decision),
                "input_tokens": 10, "output_tokens": 5, "cost_usd": 0.000001,
            }
        return executor

    @staticmethod
    def _pass_positions():
        team0 = {
            0: (-55.0, 0.0, 0.0),
            1: (20.0, 0.0, 8.0),
            2: (18.0, 0.0, -6.0),
            3: (20.0, 0.0, 0.0),
            4: (10.0, 0.0, 2.0),
        }
        team1 = {
            5: (55.0, 0.0, 0.0),
            6: (32.0, 0.0, 12.0),
            7: (35.0, 0.0, -10.0),
            8: (45.0, 0.0, 15.0),
            9: (48.0, 0.0, 2.0),
        }
        return team0, team1

    def _carrying_sample(self, seq: int, **kwargs):
        team0, team1 = self._pass_positions()
        team0 = dict(team0)
        team0[4] = (10.0, 0.0, 2.0)
        team1 = dict(team1)
        return make_sample(
            seq, ball=(10.0, 0.4, 2.0), active=(4, 9),
            candidate_team=0, candidate_slot=4, handler=4,
            team0_positions=team0, team1_positions=team1, **kwargs,
        )

    def _run_until_plan_action(self, agent, sample_factory, *, limit=20):
        now = 100.0
        seq = 1
        for _ in range(limit):
            result = agent.step(sample_factory(seq), home_attack="left", now_mono=now)
            seq += 1
            now += 0.05
            if result["intent_source"].startswith("tier2_"):
                return result, now, seq
            time.sleep(0.01)
        self.fail("plan action never executed")

    def test_fallback_mode_minimal_never_fires_autonomous_buttons_or_skills(self):
        spec = MT.AgentSpec(kind="predictive", fallback_mode="minimal")
        task = MT.MatchTaskSpec(task_id="minimal-fallback", home_agent=spec)
        agent = MT.TwoTierAgent(0, spec, task=task, side="home")
        try:
            agent.warm_up("left")
            samples = [
                make_sample(1),
                make_sample(2, ball=(20.0, 0.4, 8.0)),
                make_sample(3, active=(4, 9), candidate_team=1,
                            candidate_slot=9, handler=9, ball=(40.0, 0.4, 0.0)),
                make_sample(4, ball=(11.0, 0.4, 2.5)),
            ]
            for sample in samples:
                result = agent.step(sample, home_attack="left")
                action = result["action"]
                self.assertEqual(action["buttons"], "")
                self.assertEqual(action["lt"], 0.0)
                self.assertEqual(action["rx"], 0.0)
                self.assertEqual(action["ry"], 0.0)
                self.assertEqual(action["rt"], 0.45)
                self.assertEqual(result["primitive"], "movement")
                self.assertFalse(result["intent_active"])
            action = result["action"]
            self.assertTrue(action["lx"] != 0.0 or action["ly"] != 0.0)
            summary = agent.summary()
            self.assertEqual(summary["kind"], "predictive")
            self.assertEqual(summary["fallback_mode"], "minimal")
            self.assertEqual(summary["tier1"]["ticks"], len(samples))
            self.assertEqual(summary["tier1"]["fallback_ticks"], len(samples))
            self.assertEqual(summary["tier1"]["model_controlled_ticks"], 0)
            self.assertEqual(summary["tier1"]["model_controlled_pct"], 0.0)
        finally:
            agent.close()

    def test_plan_parsing_validation_and_prompt_format(self):
        spec = MT.AgentSpec(kind="llm", ttl_ms=3000)
        plan_text = json.dumps({
            "ttl_ms": 2200,
            "steps": [
                {"intent": "give_and_go", "target_slot": 3,
                 "until": "ball_released", "max_ticks": 6},
                {"intent": "ball_roll_right", "until": "done", "max_ticks": 6},
                {"intent": "shoot", "corner": "top", "if": "shot_open",
                 "else": {"intent": "short_pass", "target_slot": 4}},
            ],
            "cancel_on": ["turnover", "stoppage", "score_changed"],
        })
        decision = MT.parse_llm_content(plan_text, spec)
        self.assertEqual(decision.ttl_ms, 2200)
        self.assertEqual(len(decision.steps), 3)
        self.assertEqual(decision.intent, "give_and_go")
        self.assertEqual(decision.steps[1].intent, "skill_ball_roll")
        self.assertEqual(decision.steps[2].corner, "center")
        self.assertEqual(decision.steps[2].if_cond, "shot_open")
        self.assertEqual(decision.steps[2].else_step.intent, "short_pass")
        self.assertEqual(decision.steps[2].else_step.target_slot, 4)
        self.assertEqual(decision.cancel_on, ["turnover", "stoppage", "score_changed"])
        restored = MT.ModelDecision.from_dict(decision.to_dict())
        self.assertEqual(restored.to_dict(), decision.to_dict())
        clamped = MT.parse_llm_content(json.dumps({
            "steps": [{"intent": "carry", "max_ticks": 99},
                      {"intent": "carry", "max_ticks": -5}],
        }), spec)
        self.assertEqual(clamped.steps[0].max_ticks, MT.MAX_PLAN_STEP_TICKS)
        self.assertEqual(clamped.steps[1].max_ticks, 1)
        self.assertEqual(clamped.cancel_on, list(MT.VALID_PLAN_CANCEL))
        bad_plans = [
            {"steps": []},
            {"steps": [{"intent": "carry"}] * 5},
            {"steps": [{"intent": "dance"}]},
            {"steps": [{"intent": "carry", "until": "forever"}]},
            {"steps": [{"intent": "carry", "if": "unknown"}]},
            {"steps": [{"intent": "carry", "max_ticks": True}]},
            {"steps": [{"intent": "carry", "unknown": 1}]},
            {"steps": [{"intent": "carry",
                        "else": {"intent": "carry", "else": {"intent": "shoot"}}}]},
            {"steps": [{"intent": "carry"}], "cancel_on": ["weather"]},
            {"steps": [{"intent": "carry"}], "ttl_ms": 4000},
            {"steps": [{"intent": "carry"}], "unexpected": 1},
        ]
        for bad in bad_plans:
            with self.assertRaises(ValueError, msg=str(bad)):
                MT.parse_llm_content(json.dumps(bad), spec)
        messages = MT._build_llm_messages("sys", "user")
        self.assertEqual(messages["max_tokens"], 220)
        self.assertIn("no markdown fences", messages["messages"][1]["content"])
        prompt = MT.build_warmup_prompt(
            MT.MatchTaskSpec(task_id="plan-prompt"), side="home", home_attack="left"
        )
        for token in ('"intent"', '"if_closed"', '"ttl_ms"', '"steps"',
                      '"until"', '"cancel_on"', '"else"', "Micro-plan"):
            self.assertIn(token, prompt)
        user_prompt, _context, error = MT.build_llm_user_prompt(
            make_sample(1), 0, "left"
        )
        self.assertIsNone(error)
        self.assertIn('"steps"', user_prompt)
        self.assertIn("no markdown fences", user_prompt)

    def test_multistep_plan_executes_across_teammate_actor_switch(self):
        decision = MT.ModelDecision(
            intent="give_and_go", target_slot=3, if_closed="shield",
            ttl_ms=2200, source="llm",
            steps=[
                MT.PlanStep(intent="give_and_go", target_slot=3,
                            until="ball_released", max_ticks=6),
                MT.PlanStep(intent="shoot", until="done", max_ticks=1),
            ],
            cancel_on=["turnover", "stoppage", "score_changed"],
        ).to_dict()
        spec = MT.AgentSpec(kind="llm", model="mock-llm", ttl_ms=2200,
                            trigger_mode="periodic")
        task = MT.MatchTaskSpec(task_id="multi-step", home_agent=spec)
        agent = MT.TwoTierAgent(0, spec, task=task, side="home",
                                tier2_executor=self._decision_executor(decision))
        try:
            agent.warm_up("left")
            first, now, seq = self._run_until_plan_action(
                agent, lambda n: self._carrying_sample(n)
            )
            self.assertEqual(first["primitive"], "give_and_go")
            self.assertTrue(first["intent_source"].startswith("tier2_"))
            self.assertTrue(first["intent_active"])
            team0, team1 = self._pass_positions()
            shot_team0 = dict(team0)
            shot_team0[3] = (40.0, 0.0, 0.0)
            shot_team1 = {
                5: (55.0, 0.0, 0.0), 6: (50.0, 0.0, 5.0),
                7: (50.0, 0.0, -5.0), 8: (30.0, 0.0, 12.0),
                9: (45.0, 0.0, 0.0),
            }
            switched = make_sample(
                seq, ball=(40.0, 0.4, 0.0), active=(3, 9),
                candidate_team=0, candidate_slot=3, handler=3,
                team0_positions=shot_team0, team1_positions=shot_team1,
            )
            second = agent.step(switched, home_attack="left", now_mono=now + 0.05)
            self.assertEqual(second["primitive"], "shoot")
            self.assertTrue(second["intent_source"].startswith("tier2_"))
            self.assertTrue(second["intent_active"])
            self.assertEqual(second["action"]["buttons"], "B")
            summary = agent.summary()
            self.assertGreaterEqual(summary["tier2"]["plans_accepted"], 1)
            self.assertGreaterEqual(summary["tier2"]["plan_steps_executed"], 2)
            self.assertEqual(summary["tier1"]["model_controlled_ticks"], 2)
            self.assertTrue(any("plan done" in e for e in agent.memory.snapshot()))
        finally:
            agent.close()

    def test_plan_conditional_else_branch_executes(self):
        decision = MT.ModelDecision(
            intent="shoot", corner="center", if_closed="shield", ttl_ms=2000,
            source="llm",
            steps=[
                MT.PlanStep(
                    intent="shoot", corner="center", if_cond="shot_open",
                    else_step=MT.PlanStep(intent="short_pass", target_slot=1),
                    until="ball_released", max_ticks=3,
                ),
            ],
            cancel_on=list(MT.VALID_PLAN_CANCEL),
        ).to_dict()
        spec = MT.AgentSpec(kind="llm", model="mock-llm", ttl_ms=2000,
                            trigger_mode="periodic")
        task = MT.MatchTaskSpec(task_id="else-branch", home_agent=spec)
        agent = MT.TwoTierAgent(0, spec, task=task, side="home",
                                tier2_executor=self._decision_executor(decision))
        try:
            agent.warm_up("left")
            result, _now, _seq = self._run_until_plan_action(
                agent, lambda n: self._carrying_sample(n)
            )
            self.assertEqual(result["primitive"], "short_pass")
            self.assertEqual(result["action"]["buttons"], "A")
            self.assertTrue(result["intent_active"])
            summary = agent.summary()["tier2"]
            self.assertEqual(summary["plan_branches_taken"], 1)
            self.assertGreaterEqual(summary["plan_steps_executed"], 1)
        finally:
            agent.close()

    def test_plan_cancel_on_turnover(self):
        decision = MT.ModelDecision(
            intent="give_and_go", target_slot=3, if_closed="shield",
            ttl_ms=2200, source="llm",
            steps=[
                MT.PlanStep(intent="give_and_go", target_slot=3,
                            until="done", max_ticks=10),
                MT.PlanStep(intent="shoot", until="done", max_ticks=1),
            ],
            cancel_on=["turnover"],
        ).to_dict()
        spec = MT.AgentSpec(kind="llm", model="mock-llm", ttl_ms=2200,
                            trigger_mode="periodic")
        task = MT.MatchTaskSpec(task_id="cancel-turnover", home_agent=spec)
        agent = MT.TwoTierAgent(0, spec, task=task, side="home",
                                tier2_executor=self._decision_executor(decision))
        try:
            agent.warm_up("left")
            first, now, seq = self._run_until_plan_action(
                agent, lambda n: self._carrying_sample(n)
            )
            self.assertEqual(first["primitive"], "give_and_go")
            team0, team1 = self._pass_positions()
            turnover = make_sample(
                seq, ball=(40.0, 0.4, 0.0), active=(4, 9),
                candidate_team=1, candidate_slot=9, handler=9,
                team0_positions=team0, team1_positions=team1,
            )
            after = agent.step(turnover, home_attack="left", now_mono=now + 0.05)
            self.assertFalse(after["intent_active"])
            self.assertNotIn("tier2_", after["intent_source"])
            summary = agent.summary()["tier2"]
            self.assertGreaterEqual(summary["active_invalidated"], 1)
            self.assertGreaterEqual(summary["invalidation_reasons"].get("turnover", 0), 1)
            self.assertTrue(any("plan cancel turnover" in e
                                for e in agent.memory.snapshot()))
        finally:
            agent.close()

    def test_model_controlled_pct_tracks_tier2_vs_fallback(self):
        decision = MT.ModelDecision(
            intent="short_pass", target_slot=1, if_closed="shield",
            ttl_ms=500, source="llm",
        ).to_dict()
        spec = MT.AgentSpec(kind="llm", model="mock-llm", ttl_ms=500,
                            trigger_mode="periodic")
        task = MT.MatchTaskSpec(task_id="model-pct", home_agent=spec)
        agent = MT.TwoTierAgent(0, spec, task=task, side="home",
                                tier2_executor=self._decision_executor(decision))
        try:
            agent.warm_up("left")
            now = 500.0
            observed_model = 0
            observed_fallback = 0
            for seq in range(1, 31):
                result = agent.step(self._carrying_sample(seq),
                                    home_attack="left", now_mono=now)
                if result["intent_active"]:
                    observed_model += 1
                else:
                    observed_fallback += 1
                now += 0.05
                time.sleep(0.005)
            summary = agent.summary()["tier1"]
            self.assertEqual(summary["ticks"], 30)
            self.assertEqual(summary["model_controlled_ticks"], observed_model)
            self.assertEqual(summary["fallback_ticks"], observed_fallback)
            self.assertGreater(observed_model, 0)
            self.assertGreater(observed_fallback, 0)
            self.assertEqual(
                summary["model_controlled_pct"],
                round(100.0 * observed_model / 30, 2),
            )
        finally:
            agent.close()

    def test_tactical_memory_bounded_and_injected_into_prompts(self):
        memory = MT.TacticalMemory()
        for index in range(8):
            memory.record("event " + str(index) + " " + ("x" * 80))
        self.assertEqual(len(memory), 5)
        self.assertEqual(len(memory.events), 5)
        self.assertEqual(memory.snapshot()[0].split()[1], "3")
        formatted = memory.format()
        self.assertTrue(formatted.startswith("MEMORY:"))
        self.assertLessEqual(len(formatted), 320)
        self.assertLessEqual(len(formatted.encode("utf-8")), 320)
        memory.clear()
        memory.record("pass tried +1")
        memory.record("plan done 2 steps")
        sample = make_sample(1)
        llm_prompt, _context, error = MT.build_llm_user_prompt(
            sample, 0, "left", memory=memory.format()
        )
        self.assertIsNone(error)
        self.assertIn("MEMORY:", llm_prompt)
        self.assertIn("pass tried +1", llm_prompt)
        decision_input, _context, error = MT.build_decision2_input(
            sample, 0, "left", memory=memory.format()
        )
        self.assertIsNone(error)
        self.assertIn("MEMORY:", decision_input)
        self.assertIn("plan done 2 steps", decision_input)

        captured = {"llm": [], "decision2": []}

        class FakeLLMClient:
            def chat(self, system_prompt, user_prompt):
                captured["llm"].append(user_prompt)
                return {
                    "ok": True, "timed_out": False, "rtt_ms": 1.0,
                    "content": json.dumps({
                        "intent": "short_pass", "target_slot": 1,
                        "corner": None, "skill": None,
                        "if_closed": "shield", "ttl_ms": 500,
                    }),
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }

            def close(self):
                return None

        class FakeDecision2Client:
            def create(self, input_text, questions):
                captured["decision2"].append(input_text)
                return {
                    "ok": True, "timed_out": False, "rtt_ms": 1.0,
                    "body": _decision2_mock_response({"questions": questions}),
                    "usage": {"total_input_tokens": 10},
                }

            def close(self):
                return None

        for kind, fake, key in (
            ("llm", FakeLLMClient(), "llm"),
            ("decision2", FakeDecision2Client(), "decision2"),
        ):
            spec = MT.AgentSpec(kind=kind, model="mock", ttl_ms=500,
                                trigger_mode="periodic")
            task = MT.MatchTaskSpec(task_id="memory-inject-" + kind,
                                    home_agent=spec)
            agent = MT.TwoTierAgent(0, spec, task=task, side="home")
            try:
                if agent._llm_client is not None:
                    agent._llm_client.close()
                    agent._llm_client = fake
                if agent._decision2_client is not None:
                    agent._decision2_client.close()
                    agent._decision2_client = fake
                agent.warm_up("left")
                agent.memory.record("pass tried +1")
                base = 700.0
                for seq in range(1, 12):
                    agent.step(self._carrying_sample(seq),
                               home_attack="left", now_mono=base + seq * 0.05)
                    if captured[key]:
                        break
                    time.sleep(0.01)
                self.assertTrue(captured[key], key)
                self.assertIn("MEMORY:", captured[key][0])
                self.assertIn("pass tried +1", captured[key][0])
                for _ in range(12):
                    agent.memory.record("noise " + ("z" * 100))
                self.assertLessEqual(len(agent.memory), 5)
                self.assertLessEqual(len(agent.memory.format()), 320)
            finally:
                agent.close()


class TestProvisioningAndCLI(unittest.TestCase):
    def test_run_command_end_to_end_with_fake_transport(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            session_dir = Path(td) / "session"
            session_dir.mkdir()
            spec = MT.MatchTaskSpec(
                task_id="runner-e2e", mode="ai-vs-ai", match_type="five-a-side",
                max_match_seconds=30.0, hz=30.0,
                home_agent=MT.AgentSpec(kind="control_showcase"),
                away_agent=MT.AgentSpec(kind="predictive"),
                verification=MT.VerificationSpec(
                    min_active_seconds=0.5, min_commands=5,
                    max_decision_gap_ms=1000.0, min_verified_primitives=0,
                ),
            )
            spec_path = Path(td) / "task.json"
            MT.save_task_spec(spec, spec_path)
            meta = {
                "state": "running", "dual": True, "telemetry": True,
                "deadline_mono": time.monotonic() + 60.0,
                "action_deadline_mono": time.monotonic() + 55.0,
                "deadline_unix": time.time() + 60.0,
                "action_deadline_unix": time.time() + 55.0,
            }
            samples = [make_sample(seq) for seq in range(1, 60)]
            transport = {"payloads": [], "releases": 0, "status_calls": 0}

            class FakeDaemon:
                class PersistentControlClient:
                    def __init__(self, socket_path, timeout=3.0):
                        self.socket_path = socket_path
                        self.timeout = timeout
                        self.persistent_ok = True
                        self.connects = 1
                        self.fallbacks = 0

                    def request(self, payload, timeout=None):
                        cmd = payload.get("cmd")
                        if cmd == "status":
                            transport["status_calls"] += 1
                            return {"ok": True, "running": True}
                        if cmd == "stream_pair":
                            transport["payloads"].append(payload)
                            ttl = payload.get("ttl_ms", 350)
                            return {
                                "ok": True,
                                "first": {"ack_packet": 1, "packet": 1, "ttl_ms": ttl},
                                "second": {"ack_packet": 2, "packet": 2, "ttl_ms": ttl},
                            }
                        if cmd == "release_all":
                            transport["releases"] += 1
                            return {"ok": True}
                        return {"ok": False, "error": "unexpected"}

                    def close(self):
                        return None

                @staticmethod
                def is_kickoff_formation(_sample):
                    return False

                @staticmethod
                def infer_home_attack_from_kickoff(_sample):
                    return "left"

            read_state = {"calls": 0}

            def fake_read(path, after=0):
                read_state["calls"] += 1
                index = min(read_state["calls"] - 1, len(samples) - 1)
                return samples[index]

            live_calls = {"count": 0}

            def fake_require_live(meta_arg, hold_ms=None):
                live_calls["count"] += 1
                if live_calls["count"] > 25:
                    raise S.SessionError("session deadline expired")
                return 10.0

            import restreet_env.session as S_module
            parser = RESTREET_TASK.build_parser()
            args = parser.parse_args([
                "run", "--session", "fake-session", "--spec", str(spec_path),
            ])
            stdout = io.StringIO()
            with mock.patch.object(RESTREET_TASK.S, "control_socket_path",
                                   return_value=(session_dir, meta, "/tmp/fake.sock")), \
                    mock.patch.object(RESTREET_TASK.S, "require_live_metadata",
                                      side_effect=fake_require_live), \
                    mock.patch.object(RESTREET_TASK.P, "read", side_effect=fake_read), \
                    mock.patch.object(RESTREET_TASK.MT, "load_restreet_daemon",
                                      return_value=FakeDaemon), \
                    contextlib.redirect_stdout(stdout):
                # Make sure the patched session module object is the one imported.
                self.assertIs(RESTREET_TASK.S, S_module)
                status = RESTREET_TASK.run_task(args)
            self.assertEqual(status, 0, stdout.getvalue())
            emitted = json.loads(stdout.getvalue().strip().splitlines()[-1])
            self.assertTrue(emitted["ok"])
            self.assertGreaterEqual(transport["releases"], 1)
            self.assertGreaterEqual(len(transport["payloads"]), 5)
            for payload in transport["payloads"]:
                self.assertEqual(payload["cmd"], "stream_pair")
                self.assertIn("first", payload)
                self.assertIn("second", payload)
                self.assertEqual(payload["first"]["hold_ms"], MT.STREAM_TTL_MS)
                self.assertEqual(payload["second"]["hold_ms"], MT.STREAM_TTL_MS)
            summary = json.loads((session_dir / "task-run.json").read_text(encoding="utf-8"))
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["task_id"], "runner-e2e")
            self.assertTrue(summary["release_all_ok"])
            self.assertGreaterEqual(summary["releases_sent"], 1)
            self.assertGreaterEqual(summary["commands"], 5)
            self.assertEqual(summary["ipc_mode"], "persistent")
            self.assertTrue((session_dir / "action-effects.jsonl").is_file())
            self.assertTrue((session_dir / "task-events.jsonl").is_file())
            self.assertTrue((session_dir / "pitch-positions.jsonl").is_file())
            effects = [json.loads(line) for line in
                       (session_dir / "action-effects.jsonl").read_text(
                           encoding="utf-8").splitlines() if line.strip()]
            self.assertGreaterEqual(len(effects), 5)
            self.assertTrue(all("action" in row for row in effects))
            events = [json.loads(line) for line in
                      (session_dir / "task-events.jsonl").read_text(
                          encoding="utf-8").splitlines() if line.strip()]
            event_names = [row.get("event") for row in events]
            self.assertIn("start", event_names)
            self.assertIn("segment_start", event_names)
            self.assertIn("warmup", event_names)
            self.assertIn("loop_end", event_names)
            # Feed the produced artifacts through the standalone verifier.
            (session_dir / "result.json").write_text(json.dumps({
                "ok": True, "session_id": "fake-session", "exit_code": 0,
                "forced_stop": False, "stop_reason": "stop", "elapsed_seconds": 10.0,
            }), encoding="utf-8")
            (session_dir / "session.json").write_text(json.dumps({
                "session_id": "fake-session", "state": "exited", "dual": True,
                "telemetry": True, "preset": "normal", "seconds": 60.0,
            }), encoding="utf-8")
            (session_dir / "game.log").write_text(
                "[2026-12-19 10:00:00.000] [info] [core] [t1] "
                "VulkanPresentTiming: calls=100 timeouts=0\n"
                "[2026-12-19 10:00:05.000] [info] [core] [t1] "
                "VulkanFrameCadence: seconds=5.000 presents=280 repeated=10 skipped=0 "
                "new_frame_ms median=16.8 p95=17.9 max=25.0\n",
                encoding="utf-8",
            )
            report = VERIFIER.verify_session(session_dir)
            self.assertEqual(report["verdict"], "PASS", report.get("failures"))
            self.assertGreaterEqual(
                report["control_scorecard"]["primitives"]["short_pass"]["fired"], 1
            )

    def test_provisioning_adapter_lazy_dispatch_and_unavailable(self):
        calls = []

        fake = types.ModuleType("restreet_env.match_provisioner")

        def provision_match(session_id, task, mode=None):
            calls.append((session_id, task.task_id, mode))
            return {"ok": True, "steps": 3}

        fake.provision_match = provision_match
        previous = sys.modules.get("restreet_env.match_provisioner")
        sys.modules["restreet_env.match_provisioner"] = fake
        try:
            spec = MT.MatchTaskSpec(task_id="prov-task")
            result = MT.provision_match_task("session-1", spec, meta={"dual": True})
            self.assertTrue(result["ok"])
            self.assertEqual(calls, [("session-1", "prov-task", "ai-vs-ai")])
        finally:
            if previous is None:
                sys.modules.pop("restreet_env.match_provisioner", None)
            else:
                sys.modules["restreet_env.match_provisioner"] = previous
        from unittest import mock
        with mock.patch.object(MT.importlib, "import_module",
                               side_effect=ImportError("not yet")):
            with self.assertRaises(MT.ProvisioningUnavailable):
                MT.provision_match_task("session-1", MT.MatchTaskSpec())

    def test_provisioning_adapter_uses_w2_driver_config_contract(self):
        calls = []
        closed = {"count": 0}

        class LiveSessionDriver:
            def __init__(self, session_id):
                self.session_id = session_id
                calls.append(("driver", session_id))

            def close(self):
                closed["count"] += 1

        class ProvisionConfig:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                calls.append(("config", kwargs))

        def provision_match(driver, config):
            calls.append(("provision", driver.session_id, config.kwargs))
            return {"ok": True, "ready": True, "steps_sent": 7}

        fake = types.ModuleType("restreet_env.match_provisioner")
        fake.LiveSessionDriver = LiveSessionDriver
        fake.ProvisionConfig = ProvisionConfig
        fake.provision_match = provision_match
        previous = sys.modules.get("restreet_env.match_provisioner")
        sys.modules["restreet_env.match_provisioner"] = fake
        try:
            spec = MT.MatchTaskSpec(task_id="w2-task", mode="ai-vs-cpu",
                                    match_type="custom-2min", identical_teams=False,
                                    away_agent=MT.AgentSpec(kind="cpu"))
            result = MT.provision_match_task("session-w2", spec)
            self.assertEqual(result, {"ok": True, "ready": True, "steps_sent": 7})
            self.assertEqual(closed["count"], 1)
            provision_call = [c for c in calls if c[0] == "provision"][0]
            self.assertEqual(provision_call[1], "session-w2")
            self.assertEqual(provision_call[2], {
                "mode": "ai-vs-cpu", "match_type": "custom-2min",
                "identical_teams": False, "require_dual": False,
                "kickoff": True, "timeout_s": 110.0,
            })
        finally:
            if previous is None:
                sys.modules.pop("restreet_env.match_provisioner", None)
            else:
                sys.modules["restreet_env.match_provisioner"] = previous

    def test_cli_build_spec_from_args(self):
        parser = RESTREET_TASK.build_parser()
        args = parser.parse_args([
            "run", "--session", "abc", "--home", "control_showcase",
            "--away", "predictive", "--mode", "ai-vs-ai", "--seconds", "60",
            "--hz", "15", "--artificial-latency-ms", "25",
        ])
        spec = RESTREET_TASK.build_spec_from_args(args)
        self.assertEqual(spec.mode, "ai-vs-ai")
        self.assertEqual(spec.home_agent.kind, "control_showcase")
        self.assertEqual(spec.away_agent.kind, "predictive")
        self.assertEqual(spec.max_match_seconds, 60.0)
        self.assertEqual(spec.hz, 15.0)
        self.assertEqual(spec.home_agent.artificial_latency_ms, 25.0)
        self.assertEqual(spec.away_agent.artificial_latency_ms, 25.0)
        args_cpu = parser.parse_args([
            "run", "--session", "abc", "--mode", "ai-vs-cpu", "--seconds", "30",
        ])
        spec_cpu = RESTREET_TASK.build_spec_from_args(args_cpu)
        self.assertEqual(spec_cpu.away_agent.kind, "cpu")
        args_bad = parser.parse_args([
            "run", "--session", "abc", "--mode", "ai-vs-cpu", "--away", "predictive",
        ])
        with self.assertRaises(ValueError):
            RESTREET_TASK.build_spec_from_args(args_bad)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "task.json"
            MT.save_task_spec(spec, path)
            args_file = parser.parse_args(["run", "--session", "abc", "--spec", str(path)])
            loaded = RESTREET_TASK.build_spec_from_args(args_file)
            self.assertEqual(loaded.to_dict(), spec.to_dict())
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            status = RESTREET_TASK.main(["run", "--session", "does-not-exist-xyz",
                                         "--seconds", "30"])
        self.assertEqual(status, 1)
        payload = json.loads(stdout.getvalue().strip())
        self.assertFalse(payload["ok"])

    def test_cli_fallback_mode_flags_and_spec_preservation(self):
        parser = RESTREET_TASK.build_parser()
        args = parser.parse_args([
            "run", "--session", "abc",
            "--home-fallback-mode", "minimal",
            "--away-fallback-mode", "predictive",
        ])
        spec = RESTREET_TASK.build_spec_from_args(args)
        self.assertEqual(spec.home_agent.fallback_mode, "minimal")
        self.assertEqual(spec.away_agent.fallback_mode, "predictive")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "task.json"
            saved = MT.MatchTaskSpec(
                task_id="fallback-spec",
                home_agent=MT.AgentSpec(kind="llm", fallback_mode="minimal"),
                away_agent=MT.AgentSpec(kind="llm", fallback_mode="minimal"),
            )
            MT.save_task_spec(saved, path)
            args_file = parser.parse_args(["run", "--session", "abc",
                                           "--spec", str(path)])
            loaded = RESTREET_TASK.build_spec_from_args(args_file)
            self.assertEqual(loaded.home_agent.fallback_mode, "minimal")
            self.assertEqual(loaded.away_agent.fallback_mode, "minimal")
            args_override = parser.parse_args([
                "run", "--session", "abc", "--spec", str(path),
                "--away-fallback-mode", "predictive",
            ])
            overridden = RESTREET_TASK.build_spec_from_args(args_override)
            self.assertEqual(overridden.home_agent.fallback_mode, "minimal")
            self.assertEqual(overridden.away_agent.fallback_mode, "predictive")

    def test_human_vs_ai_runner_streams_only_away_pad_one(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            session_dir = Path(td) / "session"
            session_dir.mkdir()
            spec = MT.MatchTaskSpec(
                task_id="human-vs-ai-run", mode="human-vs-ai",
                max_match_seconds=30.0, hz=20.0,
                home_agent=MT.AgentSpec(kind="human"),
                away_agent=MT.AgentSpec(kind="predictive"),
                verification=MT.VerificationSpec(
                    min_active_seconds=0.5, min_commands=5,
                    max_decision_gap_ms=1000.0, min_verified_primitives=0,
                ),
            )
            spec_path = Path(td) / "task.json"
            MT.save_task_spec(spec, spec_path)
            meta = {
                "state": "running", "dual": False, "telemetry": True,
                "human_ai": True,
                "deadline_mono": time.monotonic() + 60.0,
                "action_deadline_mono": time.monotonic() + 55.0,
                "deadline_unix": time.time() + 60.0,
                "action_deadline_unix": time.time() + 55.0,
            }
            samples = [
                make_sample(
                    seq, phase=12 if seq % 5 else 3, paused=0, clock=100 + seq
                )
                for seq in range(1, 60)
            ]
            transport = {"streams": [], "acts": [], "releases": 0}

            class FakeDaemon:
                class PersistentControlClient:
                    def __init__(self, socket_path, timeout=3.0):
                        self.persistent_ok = True
                        self.connects = 1
                        self.fallbacks = 0

                    def request(self, payload, timeout=None):
                        cmd = payload.get("cmd")
                        if cmd == "status":
                            return {"ok": True, "running": True}
                        if cmd == "stream_one":
                            transport["streams"].append(payload)
                            return {
                                "ok": True, "player": payload.get("player"),
                                "ttl_ms": payload.get("ttl_ms"),
                                "packet": 7, "ack_packet": 7,
                            }
                        if cmd == "act":
                            transport["acts"].append(payload)
                            return {"ok": True}
                        if cmd == "release_all":
                            transport["releases"] += 1
                            return {"ok": True}
                        return {"ok": False, "error": "unexpected"}

                    def close(self):
                        return None

                @staticmethod
                def is_kickoff_formation(_sample):
                    return False

                @staticmethod
                def infer_home_attack_from_kickoff(_sample):
                    return "left"

            read_state = {"calls": 0}

            def fake_read(path, after=0):
                read_state["calls"] += 1
                index = min(read_state["calls"] - 1, len(samples) - 1)
                return samples[index]

            live_calls = {"count": 0}

            def fake_require_live(meta_arg, hold_ms=None):
                live_calls["count"] += 1
                if live_calls["count"] > 40:
                    raise S.SessionError("session deadline expired")
                return 10.0

            parser = RESTREET_TASK.build_parser()
            args = parser.parse_args([
                "run", "--session", "fake-human", "--spec", str(spec_path),
            ])
            stdout = io.StringIO()
            with mock.patch.object(RESTREET_TASK.S, "control_socket_path",
                                   return_value=(session_dir, meta, "/tmp/fake-human.sock")), \
                    mock.patch.object(RESTREET_TASK.S, "require_live_metadata",
                                      side_effect=fake_require_live), \
                    mock.patch.object(RESTREET_TASK.P, "read", side_effect=fake_read), \
                    mock.patch.object(RESTREET_TASK.MT, "load_restreet_daemon",
                                      return_value=FakeDaemon), \
                    contextlib.redirect_stdout(stdout):
                status = RESTREET_TASK.run_task(args)
            self.assertEqual(status, 0, stdout.getvalue())
            self.assertGreaterEqual(len(transport["streams"]), 5)
            for payload in transport["streams"]:
                self.assertEqual(payload["cmd"], "stream_one")
                self.assertEqual(payload["player"], 1)
                self.assertEqual(payload["ttl_ms"], MT.STREAM_TTL_MS)
                self.assertIn("action", payload)
                self.assertEqual(payload["action"]["hold_ms"], MT.STREAM_TTL_MS)
            self.assertEqual(transport["acts"], [])
            self.assertGreaterEqual(transport["releases"], 1)
            summary = json.loads((session_dir / "task-run.json").read_text())
            self.assertEqual(summary["mode"], "human-vs-ai")
            self.assertGreaterEqual(summary["commands"], 5)
            self.assertTrue(summary["release_all_ok"])
            bad_meta = dict(meta)
            bad_meta.pop("human_ai")
            with mock.patch.object(RESTREET_TASK.S, "control_socket_path",
                                   return_value=(session_dir, bad_meta, "/tmp/fake-human.sock")):
                with self.assertRaises(S.SessionError):
                    RESTREET_TASK.run_task(args)

    def test_full_match_halftime_nudge_and_full_time_exit(self):
        from unittest import mock

        class FakeTime:
            def __init__(self):
                self.now = 1000.0

            def monotonic(self):
                return self.now

            def time(self):
                return 1800000000.0 + (self.now - 1000.0)

            def sleep(self, seconds):
                self.now += max(float(seconds), 0.001)

        fake_time = FakeTime()
        with tempfile.TemporaryDirectory() as td:
            session_dir = Path(td) / "session"
            session_dir.mkdir()
            meta = {
                "state": "running", "dual": True, "telemetry": True,
                "deadline_mono": 5000.0, "action_deadline_mono": 4900.0,
                "deadline_unix": 1900000000.0, "action_deadline_unix": 1900000000.0,
            }
            transport = {"streams": [], "acts": [], "releases": 0}

            class FakeDaemon:
                class PersistentControlClient:
                    def __init__(self, socket_path, timeout=3.0):
                        self.persistent_ok = True
                        self.connects = 1
                        self.fallbacks = 0

                    def request(self, payload, timeout=None):
                        cmd = payload.get("cmd")
                        if cmd == "status":
                            return {"ok": True, "running": True}
                        if cmd == "stream_pair":
                            transport["streams"].append(payload)
                            ttl = payload.get("ttl_ms", 350)
                            return {
                                "ok": True,
                                "first": {"ack_packet": 1, "packet": 1, "ttl_ms": ttl},
                                "second": {"ack_packet": 2, "packet": 2, "ttl_ms": ttl},
                            }
                        if cmd == "act":
                            transport["acts"].append(payload)
                            return {"ok": True}
                        if cmd == "release_all":
                            transport["releases"] += 1
                            return {"ok": True}
                        return {"ok": False, "error": "unexpected"}

                    def close(self):
                        return None

                @staticmethod
                def is_kickoff_formation(_sample):
                    return False

                @staticmethod
                def infer_home_attack_from_kickoff(_sample):
                    return "left"

            read_state = {"calls": 0}

            def fake_read(path, after=0):
                read_state["calls"] += 1
                seq = read_state["calls"]
                elapsed = fake_time.now - 1000.0
                if elapsed < 2.0:
                    clock = 1180 + min(19, int(elapsed * 10))
                    return make_sample(seq, phase=12, active=(4, 9), clock=clock)
                if elapsed < 14.0:
                    return make_sample(seq, phase=3, active=(4, 9), clock=1195)
                if elapsed < 17.5:
                    clock = 2385 if elapsed >= 17.0 else 1201
                    return make_sample(seq, phase=12, active=(4, 9), clock=clock)
                return make_sample(seq, phase=3, active=(4, 9), clock=2385)

            def fake_require_live(meta_arg, hold_ms=None):
                return 4000.0

            parser = RESTREET_TASK.build_parser()
            args = parser.parse_args([
                "run", "--session", "fake-full",
                "--mode", "ai-vs-ai", "--home", "predictive",
                "--away", "predictive", "--seconds", "900",
                "--hz", "20", "--home-attack", "left", "--full-match",
            ])
            stdout = io.StringIO()
            with mock.patch.object(RESTREET_TASK, "time", fake_time), \
                    mock.patch.object(RESTREET_TASK.S, "control_socket_path",
                                      return_value=(session_dir, meta, "/tmp/fake-full.sock")), \
                    mock.patch.object(RESTREET_TASK.S, "require_live_metadata",
                                      side_effect=fake_require_live), \
                    mock.patch.object(RESTREET_TASK.P, "read", side_effect=fake_read), \
                    mock.patch.object(RESTREET_TASK.MT, "load_restreet_daemon",
                                      return_value=FakeDaemon), \
                    contextlib.redirect_stdout(stdout):
                status = RESTREET_TASK.run_task(args)
            self.assertEqual(status, 0, stdout.getvalue())
            summary = json.loads((session_dir / "task-run.json").read_text())
            self.assertEqual(summary["exit_reason"], "full_time")
            self.assertTrue(summary["full_match"])
            self.assertTrue(summary["halftime_resumed"])
            self.assertTrue(summary["saw_second_half_active"])
            self.assertGreaterEqual(summary["halftime_resume_attempts"], 1)
            self.assertLessEqual(summary["halftime_resume_attempts"], 3)
            self.assertLess(summary["elapsed_s"], 30.0)
            nudges = [p for p in transport["acts"]
                      if p.get("player") == 0 and p.get("buttons") == "A"]
            self.assertGreaterEqual(len(nudges), 1)
            events = [
                json.loads(line)
                for line in (session_dir / "task-events.jsonl")
                .read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            event_names = [row.get("event") for row in events]
            self.assertIn("halftime_resume_nudge", event_names)
            self.assertIn("halftime_resumed", event_names)
            self.assertIn("full_time", event_names)
            self.assertEqual(event_names.count("halftime_resume_nudge"), len(nudges))


def _build_pass_fixture(root: Path, *, result_overrides=None, task_overrides=None,
                        pitch_mutator=None, effects_rows_override=None,
                        game_log_text=None, verification_overrides=None):
    root.mkdir(parents=True, exist_ok=True)
    spec_dict = MT.MatchTaskSpec(
        task_id="synthetic-pass-task", mode="ai-vs-ai", match_type="five-a-side",
        home_agent=MT.AgentSpec(kind="control_showcase"),
        away_agent=MT.AgentSpec(kind="llm", model="mock-llm", ttl_ms=500),
        verification=MT.VerificationSpec(
            require_clean_exit=True, require_both_pads_active=True,
            min_active_seconds=3.0, min_commands=60,
            max_decision_gap_ms=200.0, min_verified_primitives=10,
        ),
    ).to_dict()
    if verification_overrides:
        spec_dict["verification"].update(verification_overrides)

    base_t0 = {0: (-55.0, 0.0, 0.0), 1: (20.0, 0.0, 8.0), 2: (18.0, 0.0, -6.0),
               3: (5.0, 0.0, 0.0), 4: (10.0, 0.0, 2.0)}
    base_t1 = {5: (55.0, 0.0, 0.0), 6: (25.0, 0.0, 5.0), 7: (30.0, 0.0, -4.0),
               8: (15.0, 0.0, 12.0), 9: (40.0, 0.0, 0.0)}
    rows = []
    for seq in range(1, 121):
        mono_ns = BASE_MONO_NS + (seq - 1) * 50_000_000
        if seq < 36:
            active0 = 4
        elif seq < 44:
            active0 = 3
        elif seq < 68:
            active0 = 0
        else:
            active0 = 4
        if seq < 30:
            score = (0, 0)
        else:
            score = (1, 0)
        attempted0 = 0
        completed0 = 0
        if seq >= 6:
            attempted0 = 1
        if seq >= 9:
            completed0 = 1
        if seq >= 14:
            attempted0 = 2
        if seq >= 20:
            attempted0 = 3
        if 60 <= seq < 66:
            candidate_team = 1
            candidate_slot = 6
        else:
            candidate_team = 0
            candidate_slot = active0
        team0 = {slot: list(pos) for slot, pos in base_t0.items()}
        if 73 <= seq <= 80:
            dz = min(2.0, (seq - 72) * 0.5)
            team0[4][2] += dz
        if seq >= 85:
            for slot in team0:
                team0[slot][0] += 2.0
        team0 = {slot: tuple(pos) for slot, pos in team0.items()}
        team1 = {slot: tuple(pos) for slot, pos in base_t1.items()}
        if seq < 44:
            ball = (10.0, 0.4, 2.0)
        elif seq <= 50:
            ball = (-55.0, 0.4, 0.0)
        elif seq <= 56:
            ball = (-53.8, 0.4, 0.6)
        elif seq <= 57:
            ball = (-53.8, 2.5, 0.6)
        elif seq < 68:
            ball = (-53.8, 3.2, 0.6)
        elif seq <= 72:
            ball = (10.0, 0.4, 2.0)
        elif seq <= 80:
            dz = min(2.0, (seq - 72) * 0.5)
            ball = (10.0, 0.4, 2.0 + dz)
        else:
            ball = (10.0, 0.4, 4.0)
        row = make_sample(
            seq, ball=ball, active=(active0, 9),
            candidate_team=candidate_team, candidate_slot=candidate_slot,
            handler=4, score=score, attempted=(attempted0, 0),
            completed=(completed0, 0), mono_ns=mono_ns,
            team0_positions=team0, team1_positions=team1,
        )
        rows.append(row)
    if pitch_mutator is not None:
        rows = pitch_mutator(rows)

    pitch_text = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    (root / "pitch-positions.jsonl").write_text(pitch_text, encoding="utf-8")

    fire_specs = [
        (4, "short_pass"), (12, "through_pass"), (18, "lob_pass"),
        (24, "shoot"), (34, "switch_defender"), (42, "rush_keeper"),
        (50, "street_control"), (56, "flick_up"), (64, "standing_tackle"),
        (72, "skill_ball_roll"), (84, "tactics"),
    ]
    if effects_rows_override is not None:
        effects_rows = effects_rows_override
    else:
        effects_rows = []
        for index, (seq, action) in enumerate(fire_specs, start=1):
            effects_rows.append({
                "command_index": index,
                "team": 0,
                "side": "home",
                "action": action,
                "intent_source": "showcase",
                "intent_active": False,
                "buttons": "A" if action == "short_pass" else "",
                "seq": seq,
                "sample_mono_ns": BASE_MONO_NS + (seq - 1) * 50_000_000,
                "t_mono_ms": index * 50.0,
                "wall_unix": 1800000000.0 + index,
                "active_slot": 4,
                "situation": "open_attack",
            })
        effects_rows.append({
            "team": 1, "side": "away", "command_index": 12, "action": "movement",
            "intent_active": True, "intent_source": "tier2_llm", "seq": 86,
        })
    (root / "action-effects.jsonl").write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in effects_rows),
        encoding="utf-8",
    )

    result = {
        "ok": True, "session_id": "synthetic-pass", "preset": "normal",
        "exit_code": 0, "forced_stop": False, "stop_reason": "stop",
        "elapsed_seconds": 30.0,
    }
    if result_overrides:
        result.update(result_overrides)
    (root / "result.json").write_text(json.dumps(result, sort_keys=True), encoding="utf-8")

    session = {
        "session_id": "synthetic-pass", "state": "exited", "dual": True,
        "telemetry": True, "preset": "normal", "seconds": 60.0,
    }
    (root / "session.json").write_text(json.dumps(session, sort_keys=True), encoding="utf-8")

    task_run = {
        "schema_version": 1,
        "ok": True,
        "task_id": "synthetic-pass-task",
        "session_id": "synthetic-pass",
        "mode": "ai-vs-ai",
        "match_type": "five-a-side",
        "task_spec": spec_dict,
        "commands": 120,
        "releases_sent": 2,
        "release_all_ok": True,
        "active_segments": 2,
        "halftime_swaps": 1,
        "home_attack_final": "left",
        "ipc_mode": "persistent",
        "ipc_p50_ms": 0.5,
        "ipc_p95_ms": 0.9,
        "ipc_max_ms": 1.2,
        "ipc_connects": 1,
        "ipc_fallbacks": 0,
        "decision_gap_p50_ms": 50.0,
        "decision_gap_p95_ms": 55.0,
        "decision_gap_max_ms": 60.0,
        "decision_gap_count": 110,
        "score_final": [1, 0],
        "clock_final": 120,
        "seq_final": 120,
        "agents": {
            "home": {
                "kind": "control_showcase", "team": 0, "side": "home",
                "tier2": {
                    "enabled": False, "calls": 0, "responses": 0, "accepted": 0,
                    "rejected": 0, "stale_dropped": 0, "if_closed_used": 0,
                    "rtt_p50_ms": 0.0, "rtt_p95_ms": 0.0, "input_tokens": 0,
                    "output_tokens": 0, "estimated_cost_usd": 0.0,
                    "breaker": {"state": "NOMINAL", "shed": 0},
                },
            },
            "away": {
                "kind": "llm", "team": 1, "side": "away",
                "tier2": {
                    "enabled": True, "calls": 10, "responses": 10, "accepted": 8,
                    "rejected": 2, "stale_dropped": 1, "if_closed_used": 1,
                    "rtt_p50_ms": 120.0, "rtt_p95_ms": 310.0,
                    "input_tokens": 4000, "output_tokens": 300,
                    "estimated_cost_usd": 0.00141,
                    "breaker": {"state": "NOMINAL", "shed": 1},
                },
            },
        },
    }
    if task_overrides:
        for key, value in task_overrides.items():
            if isinstance(value, dict) and isinstance(task_run.get(key), dict):
                task_run[key].update(value)
            else:
                task_run[key] = value
    (root / "task-run.json").write_text(
        json.dumps(task_run, sort_keys=True), encoding="utf-8"
    )

    if game_log_text is None:
        game_log_text = (
            "[2026-12-19 10:00:00.000] [info] [core] [t1] "
            "VulkanPresentTiming: calls=254 timeouts=0 CPU ms avg/max 1.0/2.0\n"
            "[2026-12-19 10:00:05.000] [info] [core] [t1] "
            "VulkanFrameCadence: seconds=5.000 presents=280 repeated=10 skipped=0 "
            "new_frame_ms median=16.8 p95=17.9 max=25.0\n"
            "[2026-12-19 10:00:10.000] [info] [core] [t1] "
            "VulkanFrameCadence: seconds=5.000 presents=290 repeated=12 skipped=0 "
            "new_frame_ms median=16.7 p95=18.2 max=31.0\n"
        )
    (root / "game.log").write_text(game_log_text, encoding="utf-8")
    (root / "live-samples.jsonl").write_text(
        json.dumps({"proc": {"pid": 1, "cpu_pct": 110.0, "rss_kib": 400000},
                    "frame_meta": "frame=10 result=ok nonblack=1/1 new_frame=yes"}) + "\n",
        encoding="utf-8",
    )
    return root


class TestVerifier(unittest.TestCase):
    def test_trace_checks_outcomes_and_side_scoped_action_ids(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "task-events.jsonl"
            agents = {"home": {"tier2": {"submitted": 1, "accepted": 1}},
                      "away": {"tier2": {"submitted": 1, "accepted": 0}}}
            events = []
            for side, status in (("home", "accepted"), ("away", "rejected")):
                events.append({"event": "model_request", "side": side, "request_id": 1})
                events.append({"event": "model_result", "side": side, "request_id": 1,
                               "status": status})
            path.write_text("".join(json.dumps(e) + "\n" for e in events))
            effect = {"side": "home", "request_id": 1, "intent_active": True}
            self.assertTrue(VERIFIER._check_model_trace(path, [effect], agents))
            self.assertFalse(VERIFIER._check_model_trace(path, [dict(effect, side="away")], agents))
            path.write_text("".join(json.dumps(e) + "\n" for e in events[:-1]))
            self.assertFalse(VERIFIER._check_model_trace(path, [effect], agents))

    def test_reject_invalid_trial_evidence(self):
        for overrides, failure in [
            ({"session_id": "other"}, "trial_identity"),
            ({"ok": False}, "runner_ok"),
            ({"agents": {"away": {}}}, "away_model_participation"),
        ]:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as td:
                root = _build_pass_fixture(Path(td), task_overrides=overrides)
                report = VERIFIER.verify_session(root)
                self.assertIn(failure, report["failures"])
                self.assertEqual(report["reward"], 0.0)

    def test_pauses_missing_score_and_bad_json_cannot_pass(self):
        with tempfile.TemporaryDirectory() as td:
            root = _build_pass_fixture(Path(td), pitch_mutator=lambda rows: [
                dict(row, paused=int(3 < row["seq"] < 118), score=None) for row in rows])
            with (root / "action-effects.jsonl").open("a") as out:
                out.write("{bad json\n")
            report = VERIFIER.verify_session(root)
            self.assertTrue({"artifacts_complete", "observed_score", "active_seconds"}
                            .issubset(report["failures"]))
            self.assertIsNone(report["gameplay_scorecard"]["winner"])

    def test_task_verifier_writes_reward_outside_session_and_resets_on_failure(self):
        task = SCRIPTS.parent / "tasks" / "ai-vs-ai-controls-showcase"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "session"
            output = Path(td) / "verifier"
            spec = MT.load_task_spec(task)
            _build_pass_fixture(root, task_overrides={
                "task_id": spec.task_id, "task_spec": spec.to_dict(), "commands": 220,
            }, pitch_mutator=lambda rows: [
                dict(row, monotonic_ns=BASE_MONO_NS + row["seq"] * 275_000_000) for row in rows])
            def grade():
                return subprocess.run([str(task / "tests/test.sh")], capture_output=True,
                                      env=dict(os.environ, SESSION_DIR=str(root),
                                               VERIFIER_DIR=str(output)), text=True)
            first = grade()
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertEqual(float((output / "reward.txt").read_text()), 1)
            self.assertFalse((root / "verification.json").exists())
            (root / "result.json").unlink()
            self.assertEqual(grade().returncode, 1)
            self.assertEqual(float((output / "reward.txt").read_text()), 0)

    def test_full_match_and_explicit_spec_are_enforced(self):
        with tempfile.TemporaryDirectory() as td:
            root = _build_pass_fixture(Path(td))
            path = root / "task-run.json"
            run = json.loads(path.read_text())
            run["task_spec"]["full_match"] = True
            path.write_text(json.dumps(run))
            self.assertIn("full_time", VERIFIER.verify_session(root)["failures"])
            run["task_spec"]["home_agent"]["kind"] = "rule"
            report = VERIFIER.verify_session(root, spec=run["task_spec"])
            self.assertIn("trial_identity", report["failures"])

    def test_pass_fixture_verifies_and_writes_deterministic_json(self):
        with tempfile.TemporaryDirectory() as td:
            root = _build_pass_fixture(Path(td) / "session")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                exit_code = VERIFIER.main(["--session-dir", str(root)])
            self.assertEqual(exit_code, 0, stdout.getvalue())
            report_path = root / "verification.json"
            self.assertTrue(report_path.is_file())
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["verdict"], "PASS", report.get("failures"))
            self.assertEqual(report["failures"], [])
            self.assertEqual(report["task_id"], "synthetic-pass-task")
            self.assertEqual(report["mode"], "ai-vs-ai")
            for check in report["checks"]:
                self.assertTrue(check["ok"], check)
            scorecard = report["gameplay_scorecard"]
            self.assertEqual(scorecard["final_score"], {"home": 1, "away": 0})
            self.assertEqual(scorecard["winner"], "home")
            self.assertEqual(scorecard["halves_played"], 2)
            self.assertGreaterEqual(scorecard["active_seconds"], 3.0)
            self.assertEqual(scorecard["passes"]["home"]["attempted"], 3)
            self.assertEqual(scorecard["passes"]["home"]["completed"], 1)
            self.assertAlmostEqual(scorecard["passes"]["home"]["completion_pct"], 33.33, places=2)
            self.assertGreaterEqual(scorecard["possession_pct"]["home"], 0.0)
            self.assertEqual(scorecard["shots"]["fired"]["home"], 1)
            self.assertEqual(scorecard["shots"]["confirmed"]["home"], 1)
            self.assertEqual(scorecard["tackles"]["confirmed"]["home"], 1)
            self.assertEqual(scorecard["tier2"]["calls"], 10)
            self.assertEqual(scorecard["tier2"]["responses"], 10)
            self.assertEqual(scorecard["tier2"]["accepted"], 8)
            self.assertGreaterEqual(scorecard["tier2"]["rtt_p95_ms"], 300.0)
            self.assertAlmostEqual(scorecard["tier2"]["estimated_cost_usd"], 0.00141, places=6)
            self.assertEqual(scorecard["ipc"]["p50_ms"], 0.5)
            self.assertEqual(scorecard["decision_cadence"]["max_ms"], 60.0)
            control = report["control_scorecard"]
            for key in VERIFIER.REQUIRED_SCORECARD_PRIMITIVES:
                entry = control["primitives"][key]
                self.assertEqual(entry["fired"], 1, key)
                self.assertEqual(entry["confirmed"], 1, key)
                self.assertEqual(entry["confirmed_rate"], 1.0, key)
                self.assertGreater(len(entry["evidence"]), 0, key)
            self.assertEqual(control["primitives"]["tactics"]["confirmed"], 1)
            self.assertEqual(control["primitives_confirmed"], 10)
            env = report["environment"]
            self.assertTrue(env["game_log"]["cadence_windows"] >= 1)
            self.assertTrue(env["live_samples"]["present"])
            self.assertEqual(env["missed_releases"], 0)
            # Deterministic output bytes on repeat verification.
            first_bytes = report_path.read_bytes()
            with contextlib.redirect_stdout(io.StringIO()):
                exit_again = VERIFIER.main(["--session-dir", str(root)])
            self.assertEqual(exit_again, 0)
            self.assertEqual(report_path.read_bytes(), first_bytes)

    def test_fail_forced_stop_and_missing_pad_and_few_commands(self):
        cases = [
            ("forced", {"result_overrides": {"forced_stop": True, "exit_code": 137}},
             "clean_exit"),
            ("exit", {"result_overrides": {"exit_code": 1}}, "clean_exit"),
            ("pad1", {"pitch_mutator": lambda rows: [
                {**row, "active": [row["active"][0], -1]} for row in rows
            ]}, "pads_active_and_isolated"),
            ("commands", {"task_overrides": {"commands": 3}}, "min_commands"),
            ("cadence", {"task_overrides": {"decision_gap_max_ms": 500.0}},
             "decision_cadence"),
            ("gamelog", {"game_log_text": "no frame instrumentation\n"},
             "game_log_health"),
            ("releases", {"task_overrides": {"release_all_ok": False}},
             "zero_missed_releases"),
            ("session", {"session_overrides": {"state": "running"}},
             "session_exited"),
        ]
        for name, kwargs, expected_failure in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as td:
                root = Path(td) / "session"
                session_overrides = kwargs.pop("session_overrides", None)
                _build_pass_fixture(root, **kwargs)
                if session_overrides:
                    session_path = root / "session.json"
                    session = json.loads(session_path.read_text(encoding="utf-8"))
                    session.update(session_overrides)
                    session_path.write_text(json.dumps(session), encoding="utf-8")
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    code = VERIFIER.main(["--session-dir", str(root)])
                self.assertEqual(code, 1, name)
                report = json.loads((root / "verification.json").read_text(encoding="utf-8"))
                self.assertEqual(report["verdict"], "FAIL", name)
                self.assertIn(expected_failure, report["failures"], name)

    def test_unconfirmed_primitive_reduces_scorecard_and_fails_threshold(self):
        def mutate(rows):
            mutated = []
            for row in rows:
                row = copy.deepcopy(row)
                row["attempted"] = [0, 0]
                row["completed"] = [0, 0]
                row["score"] = [0, 0]
                row["candidate_team"] = 0
                row["active"] = [4, 9]
                # Freeze ball and players to baseline coordinates.
                row["ball"] = [10.0, 0.4, 2.0]
                for player in row["players"]:
                    if player[1] == 0 and player[0] == 4:
                        player[2], player[4] = 10.0, 2.0
                    if player[1] == 0 and player[0] == 0:
                        player[2], player[4] = -55.0, 0.0
                mutated.append(row)
            return mutated

        with tempfile.TemporaryDirectory() as td:
            root = _build_pass_fixture(Path(td) / "session", pitch_mutator=mutate)
            with contextlib.redirect_stdout(io.StringIO()):
                code = VERIFIER.main(["--session-dir", str(root)])
            self.assertEqual(code, 1)
            report = json.loads((root / "verification.json").read_text(encoding="utf-8"))
            self.assertIn("min_verified_primitives", report["failures"])
            primitives = report["control_scorecard"]["primitives"]
            self.assertEqual(primitives["short_pass"]["fired"], 1)
            self.assertEqual(primitives["short_pass"]["confirmed"], 0)
            self.assertEqual(primitives["short_pass"]["confirmed_rate"], 0.0)
            self.assertEqual(report["control_scorecard"]["primitives_confirmed"], 0)

    def test_ai_vs_cpu_single_pad_verification_passes_without_pad1(self):
        with tempfile.TemporaryDirectory() as td:
            root = _build_pass_fixture(Path(td) / "session")
            session_path = root / "session.json"
            session = json.loads(session_path.read_text(encoding="utf-8"))
            session["dual"] = False
            session_path.write_text(json.dumps(session), encoding="utf-8")
            task_run_path = root / "task-run.json"
            task_run = json.loads(task_run_path.read_text(encoding="utf-8"))
            task_run["mode"] = "ai-vs-cpu"
            task_run["task_spec"]["mode"] = "ai-vs-cpu"
            task_run["task_spec"]["away_agent"] = {"kind": "cpu"}
            task_run_path.write_text(json.dumps(task_run), encoding="utf-8")
            pitch_path = root / "pitch-positions.jsonl"
            rows = [json.loads(line) for line in pitch_path.read_text(encoding="utf-8").splitlines()]
            for row in rows:
                row["active"] = [row["active"][0], -1]
            pitch_path.write_text(
                "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                code = VERIFIER.main(["--session-dir", str(root)])
            self.assertEqual(code, 0)
            report = json.loads((root / "verification.json").read_text(encoding="utf-8"))
            self.assertEqual(report["verdict"], "PASS")
            self.assertEqual(report["mode"], "ai-vs-cpu")
            pads_check = next(c for c in report["checks"]
                              if c["id"] == "pads_active_and_isolated")
            self.assertTrue(pads_check["ok"])
            self.assertTrue(pads_check["metrics"]["pad_isolation_ok"])
            self.assertFalse(pads_check["metrics"]["away_active_seen"])

    def test_human_vs_ai_verification_pass_and_fail(self):
        actions = (
            "short_pass", "through_pass", "lob_pass", "shoot",
            "switch_defender", "rush_keeper", "street_control", "flick_up",
            "standing_tackle", "skill_ball_roll", "tactics", "short_pass",
        )

        def build_fixture(root, *, human_ai=True, away_active=True):
            effects = []
            for index, action in enumerate(actions, start=1):
                effects.append({
                    "command_index": index, "team": 1, "side": "away",
                    "action": action, "intent_source": "llm",
                    "intent_active": True, "buttons": "", "seq": 4,
                    "sample_mono_ns": BASE_MONO_NS + 3 * 50_000_000,
                    "t_mono_ms": index * 50.0,
                    "wall_unix": 1800000000.0 + index,
                    "active_slot": 9, "situation": "open_attack",
                })
            kwargs = {
                "effects_rows_override": effects,
                "verification_overrides": {"min_verified_primitives": 0},
            }
            if not away_active:
                kwargs["pitch_mutator"] = lambda rows: [
                    {**row, "active": [row["active"][0], -1]} for row in rows
                ]
            _build_pass_fixture(root, **kwargs)
            session_path = root / "session.json"
            session = json.loads(session_path.read_text(encoding="utf-8"))
            session["dual"] = False
            session["human_ai"] = bool(human_ai)
            session_path.write_text(json.dumps(session), encoding="utf-8")
            task_path = root / "task-run.json"
            task = json.loads(task_path.read_text(encoding="utf-8"))
            task["mode"] = "human-vs-ai"
            task["task_spec"]["mode"] = "human-vs-ai"
            task["task_spec"]["home_agent"] = {"kind": "human"}
            task["task_spec"]["away_agent"] = {"kind": "predictive"}
            task["agents"]["home"]["kind"] = "human"
            task["agents"]["away"]["kind"] = "predictive"
            task_path.write_text(json.dumps(task, sort_keys=True), encoding="utf-8")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "pass"
            build_fixture(root)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = VERIFIER.main(["--session-dir", str(root)])
            self.assertEqual(code, 0, stdout.getvalue())
            report = json.loads((root / "verification.json").read_text(encoding="utf-8"))
            self.assertEqual(report["verdict"], "PASS", report.get("failures"))
            self.assertEqual(report["mode"], "human-vs-ai")
            pads_check = next(
                c for c in report["checks"] if c["id"] == "pads_active_and_isolated"
            )
            self.assertTrue(pads_check["ok"])
            self.assertTrue(pads_check["metrics"]["session_human_ai"])
            self.assertTrue(pads_check["metrics"]["home_active_seen"])
            self.assertTrue(pads_check["metrics"]["away_active_seen"])
            scorecard = report["gameplay_scorecard"]
            self.assertEqual(scorecard["commands_by_side"]["away"], len(actions))
            self.assertEqual(
                scorecard["tier2"]["per_agent"]["away"]["kind"], "predictive"
            )
            primitives = report["control_scorecard"]["primitives"]
            self.assertGreater(primitives["shoot"]["fired_by_team"]["away"], 0)
            self.assertGreater(primitives["short_pass"]["fired_by_team"]["away"], 0)

        for name, kwargs in (
            ("no-human-ai", {"human_ai": False}),
            ("no-away-active", {"away_active": False}),
        ):
            with self.subTest(case=name), tempfile.TemporaryDirectory() as td:
                root = Path(td) / "fail"
                build_fixture(root, **kwargs)
                with contextlib.redirect_stdout(io.StringIO()):
                    code = VERIFIER.main(["--session-dir", str(root)])
                self.assertEqual(code, 1, name)
                report = json.loads(
                    (root / "verification.json").read_text(encoding="utf-8")
                )
                self.assertEqual(report["verdict"], "FAIL")
                self.assertIn("pads_active_and_isolated", report["failures"])

    def test_verify_cli_subcommand_and_explicit_spec(self):
        with tempfile.TemporaryDirectory() as td:
            root = _build_pass_fixture(Path(td) / "session")
            spec_path = Path(td) / "spec.json"
            spec_path.write_text(
                json.dumps(json.loads((root / "task-run.json").read_text())["task_spec"]),
                encoding="utf-8",
            )
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = RESTREET_TASK.main([
                    "verify", "--session-dir", str(root), "--spec", str(spec_path),
                    "--output", str(Path(td) / "out-verification.json"),
                ])
            self.assertEqual(code, 0, stdout.getvalue())
            payload = json.loads(stdout.getvalue().strip())
            self.assertEqual(payload["verdict"], "PASS")
            self.assertTrue((Path(td) / "out-verification.json").is_file())
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "verify-match-task.py"),
                 "--session-dir", str(root)],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout.splitlines()[-1])["verdict"], "PASS")


class TestControlAndBreakerFixes(unittest.TestCase):
    def test_charge_release_edge_prevents_stuck_shoot_and_clears_sprint_rt(self):
        spec = MT.AgentSpec(kind="predictive")
        agent = MT.TwoTierAgent(0, spec, side="home")
        try:
            agent.warm_up("left")
            team0 = {
                0: (-55.0, 0.0, 0.0), 1: (-20.0, 0.0, -8.0),
                2: (-5.0, 0.0, 10.0), 3: (20.0, 0.0, -6.0),
                4: (42.0, 0.0, 1.0),
            }
            team1 = {
                5: (58.0, 0.0, 1.5), 6: (10.0, 0.0, 12.0),
                7: (12.0, 0.0, -12.0), 8: (-5.0, 0.0, 8.0),
                9: (-10.0, 0.0, -8.0),
            }
            buttons_seen = []
            rts_seen = []
            for i in range(1, 9):
                sample = make_sample(
                    i, ball=(42.5, 0.4, 1.0), active=(4, 5),
                    candidate_team=0, candidate_slot=4, handler=-1,
                    team0_positions=team0, team1_positions=team1,
                )
                out = agent.step(sample, home_attack="left", now_mono=10.0 + i * 0.05)
                self.assertEqual(out["primitive"], "shoot")
                buttons_seen.append(out["action"]["buttons"])
                rts_seen.append(out["action"]["rt"])
            # 3 charge ticks of B, then explicit release + cooldown, then fresh charge.
            self.assertEqual(buttons_seen[:4], ["B", "B", "B", ""])
            self.assertIn("", buttons_seen[3:6])
            self.assertTrue(all(rt == 0.0 for rt in rts_seen))
        finally:
            agent.close()

    def test_llm_breaker_calibration_stays_nominal_at_850ms_rtt(self):
        llm_agent = MT.TwoTierAgent(
            1, MT.AgentSpec(kind="llm", model="deepseek-v4.1-flash-fast"), side="away"
        )
        d2_agent = MT.TwoTierAgent(
            1, MT.AgentSpec(kind="decision2", model="gemini-decision-2"), side="away"
        )
        try:
            for i in range(12):
                llm_agent._breaker.record(850.0, now_s=float(i) * 1.5, timed_out=False)
                d2_agent._breaker.record(380.0, now_s=float(i) * 1.0, timed_out=False)
            self.assertEqual(llm_agent._breaker.state, MT.RTTCircuitBreaker.STATE_NOMINAL)
            self.assertEqual(d2_agent._breaker.state, MT.RTTCircuitBreaker.STATE_NOMINAL)
            # True multi-second outage still opens the LLM breaker safely.
            for i in range(12, 20):
                llm_agent._breaker.record(5000.0, now_s=float(i) * 1.5, timed_out=True)
            self.assertEqual(llm_agent._breaker.state, MT.RTTCircuitBreaker.STATE_OPEN)
        finally:
            llm_agent.close()
            d2_agent.close()

    def test_lateral_support_pass_targets_unlocked_and_forward_sorted_first(self):
        team0 = {
            0: (-55.0, 0.0, 0.0),
            1: (12.0, 0.0, -10.0),  # 4 ft behind carrier (lateral/support)
            2: (22.0, 0.0, 8.0),    # 6 ft ahead of carrier (forward)
            3: (-25.0, 0.0, -15.0),
            4: (16.0, 0.0, 0.0),    # carrier
        }
        team1 = {
            5: (55.0, 0.0, 0.0), 6: (45.0, 0.0, 14.0),
            7: (45.0, 0.0, -14.0), 8: (-30.0, 0.0, 12.0),
            9: (-30.0, 0.0, -12.0),
        }
        sample = make_sample(
            1, ball=(16.5, 0.4, 0.0), active=(4, 6),
            candidate_team=0, candidate_slot=4,
            team0_positions=team0, team1_positions=team1,
        )
        state, err = MT.quick_state(sample, 0, "left")
        self.assertIsNone(err)
        self.assertIn(2, state["pass_slots"])
        self.assertIn(1, state["pass_slots"])
        # Forward option (slot 2) prioritized ahead of lateral/support (slot 1).
        self.assertEqual(state["pass_slots"][0], 2)

    def test_decision2_shooting_and_pressured_questions_prioritize_finish_and_pass(self):
        team0 = {
            0: (-55.0, 0.0, 0.0), 1: (30.0, 0.0, -10.0),
            2: (36.0, 0.0, 12.0), 3: (20.0, 0.0, 0.0),
            4: (42.0, 0.0, 0.0),
        }
        team1 = {
            5: (58.0, 0.0, 0.5), 6: (25.0, 0.0, 15.0),
            7: (25.0, 0.0, -15.0), 8: (0.0, 0.0, 8.0),
            9: (-10.0, 0.0, -8.0),
        }
        sample = make_sample(
            1, ball=(42.5, 0.4, 0.0), active=(4, 5),
            candidate_team=0, candidate_slot=4,
            team0_positions=team0, team1_positions=team1,
        )
        ctx = MT.build_context_for_request(sample, 0, "left")
        self.assertIsNotNone(ctx)
        qs = MT.build_decision2_questions(ctx)
        keys = list(qs["primary_intent"]["criteria"].keys())
        self.assertEqual(keys[0], "shoot")
        self.assertLessEqual(len(keys), 7)
        self.assertIn("shooting range", qs["primary_intent"]["instructions"].lower())

    def test_plan_condition_aliases_normalize_and_reject_unknown(self):
        step_shot = MT._parse_plan_step({
            "intent": "shoot", "if": "shot_ready", "until": "done", "max_ticks": 4,
        })
        self.assertEqual(step_shot.if_cond, "shot_open")
        step_press = MT._parse_plan_step({
            "intent": "short_pass", "if": "pressured", "until": "ball_released",
        })
        self.assertEqual(step_press.if_cond, "under_pressure")
        with self.assertRaisesRegex(ValueError, "invalid_condition"):
            MT._parse_plan_step({"intent": "carry", "if": "banana_mode"})

    def test_skill_move_emits_lt_and_heading_relative_right_stick_arc(self):
        team0 = {
            0: (-55.0, 0.0, 0.0), 1: (-20.0, 0.0, -8.0),
            2: (5.0, 0.0, 10.0), 3: (20.0, 0.0, -6.0),
            4: (10.0, 0.0, 0.0),
        }
        team1 = {
            5: (55.0, 0.0, 0.0), 6: (18.0, 0.0, 0.0),
            7: (12.0, 0.0, -12.0), 8: (-5.0, 0.0, 8.0),
            9: (-10.0, 0.0, -8.0),
        }
        sample = make_sample(
            1, ball=(10.5, 0.4, 0.0), active=(4, 6),
            candidate_team=0, candidate_slot=4,
            team0_positions=team0, team1_positions=team1,
        )
        state, err = MT.quick_state(sample, 0, "left")
        self.assertIsNone(err)
        roll_act = MT.action_to_control("skill_ball_roll", state, "left", step_index=0)
        self.assertEqual(roll_act["lt"], 1.0)
        self.assertNotEqual((roll_act["rx"], roll_act["ry"]), (0.0, 0.0))
        roulette_ticks = [
            MT.action_to_control("skill_roulette", state, "left", step_index=i)
            for i in range(len(MT.SKILL_ROULETTE_ARC))
        ]
        self.assertTrue(all(t["lt"] == 1.0 for t in roulette_ticks))
        self.assertGreaterEqual(len({(t["rx"], t["ry"]) for t in roulette_ticks}), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
