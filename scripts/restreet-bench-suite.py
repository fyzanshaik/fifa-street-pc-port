#!/usr/bin/env python3
"""Harbor-style multi-match benchmark suite runner for ReStreet macOS.

Executes one or more MatchTaskSpec JSON files sequentially in fresh isolated
offline sessions:
  1. Launch `scripts/restreet.py start` (disposable saves/caches, telemetry,
     single or dual virtual pads matching spec.mode).
  2. Run `scripts/restreet-task.py run --provision` (zero-AI deterministic
     menu setup -> kickoff warm-up -> continuous match loop).
  3. Stop session gracefully and confirm clean child exit 0.
  4. Run `scripts/verify-match-task.py` on immutable session artifacts.
  5. Aggregate per-match scorecards into a single JSON + Markdown summary.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import match_task as MT  # noqa: E402


def _read_session_id_line(proc: subprocess.Popen, timeout_s: float = 40.0) -> Optional[str]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        line = proc.stdout.readline() if proc.stdout is not None else ""
        if not line:
            if proc.poll() is not None:
                return None
            time.sleep(0.1)
            continue
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
                if obj.get("ok") and obj.get("session_id"):
                    return str(obj["session_id"])
            except ValueError:
                pass
    return None


def run_one_task(spec_path: Path, args: argparse.Namespace) -> Dict[str, Any]:
    spec = MT.load_task_spec(spec_path)
    session_seconds = min(890, max(180, int(spec.max_match_seconds + 240)))

    start_cmd = [
        sys.executable, str(HERE / "restreet.py"), "start",
        "--seconds", str(session_seconds),
        "--telemetry",
        "--readback-resolve", args.readback_resolve,
    ]
    if args.app:
        start_cmd += ["--app", args.app]
    if spec.mode == "ai-vs-ai":
        start_cmd.append("--dual")
    if args.spin_sleep:
        start_cmd.append("--spin-sleep")
    if args.perf_diag:
        start_cmd.append("--perf-diag")
    if args.sync_timing:
        start_cmd.append("--sync-timing")

    proc = subprocess.Popen(
        start_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    session_id = _read_session_id_line(proc, timeout_s=45.0)
    if not session_id:
        proc.terminate()
        try:
            proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            proc.kill()
        return {
            "task_id": spec.task_id,
            "spec_path": str(spec_path),
            "ok": False,
            "verdict": "FAIL",
            "error": "session_start_failed",
        }

    session_dir = Path("build/macos/logs/agent-play") / session_id
    # Wait for first valid non-black guest frame (boot + XInput readiness) before provisioning.
    boot_deadline = time.monotonic() + 30.0
    while time.monotonic() < boot_deadline:
        obs_proc = subprocess.run(
            [sys.executable, str(HERE / "restreet.py"), "observe",
             "--session", session_id, "--timeout", "10"],
            capture_output=True, text=True, timeout=15,
        )
        try:
            obs_obj = json.loads(obs_proc.stdout.strip().splitlines()[-1])
        except Exception:
            obs_obj = {}
        if obs_obj.get("ok") and float(obs_obj.get("capture_elapsed") or 0.0) >= 12.0:
            break
        time.sleep(1.0)

    run_cmd = [
        sys.executable, str(HERE / "restreet-task.py"), "run",
        "--session", session_id,
        "--spec", str(spec_path),
        "--provision",
    ]
    if args.home_api_key_file and spec.home_agent.kind in ("decision2", "llm"):
        run_cmd += ["--home-api-key-file", args.home_api_key_file]
    if args.away_api_key_file and spec.away_agent.kind in ("decision2", "llm"):
        run_cmd += ["--away-api-key-file", args.away_api_key_file]

    run_proc = subprocess.run(
        run_cmd,
        capture_output=True,
        text=True,
        timeout=session_seconds + 30,
    )

    subprocess.run(
        [sys.executable, str(HERE / "restreet.py"), "stop", "--session", session_id],
        capture_output=True,
        text=True,
        timeout=20,
    )
    try:
        proc.wait(timeout=25.0)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait(timeout=10.0)

    verify_proc = subprocess.run(
        [
            sys.executable, str(HERE / "verify-match-task.py"),
            "--session-dir", str(session_dir),
            "--spec", str(spec_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    verification: Dict[str, Any] = {}
    ver_path = session_dir / "verification.json"
    if ver_path.is_file():
        try:
            verification = json.loads(ver_path.read_text(encoding="utf-8"))
        except ValueError:
            verification = {}

    gs = verification.get("gameplay_scorecard") or {}
    return {
        "task_id": spec.task_id,
        "spec_path": str(spec_path),
        "session_id": session_id,
        "run_exit": run_proc.returncode,
        "run_stderr_tail": (run_proc.stderr or "").strip()[-400:],
        "run_stdout_tail": (run_proc.stdout or "").strip()[-400:],
        "verify_exit": verify_proc.returncode,
        "verdict": verification.get("verdict", "FAIL"),
        "ok": verify_proc.returncode == 0 and verification.get("verdict") == "PASS",
        "score": gs.get("final_score"),
        "winner": gs.get("winner"),
        "active_seconds": gs.get("active_seconds"),
        "tier2": gs.get("tier2"),
        "failures": verification.get("failures", []),
    }


def validate_specs(spec_paths: List[Path]) -> List[Dict[str, Any]]:
    summaries = []
    for path in spec_paths:
        spec = MT.load_task_spec(path)
        summaries.append({
            "task_id": spec.task_id,
            "path": str(path),
            "mode": spec.mode,
            "match_type": spec.match_type,
            "home": spec.home_agent.kind,
            "away": spec.away_agent.kind,
            "seconds": spec.max_match_seconds,
            "ok": True,
        })
    return summaries


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("specs", nargs="+", help="One or more MatchTaskSpec JSON files")
    parser.add_argument("--check-only", action="store_true",
                        help="Validate all task specs offline without launching the game")
    parser.add_argument("--app", default=None, help="Path to FIFA Street.app bundle")
    parser.add_argument("--readback-resolve", default="full", choices=("full", "some", "fast"))
    parser.add_argument("--spin-sleep", action="store_true")
    parser.add_argument("--perf-diag", action="store_true")
    parser.add_argument("--sync-timing", action="store_true")
    parser.add_argument("--home-api-key-file", default=None)
    parser.add_argument("--away-api-key-file", default=None)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)

    spec_paths = [Path(p) for p in args.specs]
    if args.check_only:
        checked = validate_specs(spec_paths)
        print(json.dumps({"ok": True, "check_only": True, "tasks": checked}, indent=2))
        return 0

    results = []
    for sp in spec_paths:
        res = run_one_task(sp, args)
        results.append(res)
    summary = {
        "ok": all(r.get("ok") for r in results),
        "total": len(results),
        "passed": sum(1 for r in results if r.get("ok")),
        "results": results,
    }
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
