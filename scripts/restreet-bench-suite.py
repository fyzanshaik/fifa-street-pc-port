#!/usr/bin/env python3
"""Validate task directories or JSON specs, then run and grade isolated matches.

Each automated trial owns one native supervisor. Human tasks are check-only.
Use --json-out for a machine-readable suite summary.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import match_task as MT  # noqa: E402
from restreet_env import session as S  # noqa: E402

_START_READY_TIMEOUT = 45.0
_BOOT_WAIT_TIMEOUT = 30.0
_OBSERVE_TIMEOUT = 10.0
_VERIFY_TIMEOUT = 30.0
_STOP_SUBPROCESS_TIMEOUT = 20.0
_REAP_GRACE = 25.0


class _SuiteError(Exception):
    """Controlled failure with a stable stage code and a sanitized message."""

    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage
        self.message = message


def _sanitize(text: Any, max_chars: int = 300) -> str:
    if text is None:
        return ""
    text = " ".join(str(text).split())
    return text[:max_chars]


def _parse_json_line(line: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(line, str):
        return None
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _last_json_line(text: Any) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    for line in reversed(text.splitlines()):
        obj = _parse_json_line(line)
        if obj is not None:
            return obj
    return None


def _read_start_announce(
    proc: subprocess.Popen, timeout: float = _START_READY_TIMEOUT,
) -> Tuple[Optional[str], Optional[str]]:
    # The supervisor prints one JSON announcement. Bound the wait even on a
    # partial line. The reader exits at EOF when the supervisor is reaped.
    ready = Queue(maxsize=1)

    def read_announcement():
        try:
            for line in proc.stdout:
                obj = _parse_json_line(line)
                if obj is not None:
                    ready.put(obj)
                    return
        except (OSError, UnicodeError):
            pass
        ready.put({})

    threading.Thread(target=read_announcement, daemon=True).start()
    try:
        obj = ready.get(timeout=timeout)
    except Empty:
        return None, "session_start_timeout"
    if obj.get("ok") is not True or not obj.get("session_id"):
        return None, "session_start_failed: check app path, telemetry build and preflight"
    return obj["session_id"], None


def _reap(proc: subprocess.Popen, grace: float = _REAP_GRACE) -> int:
    try:
        return proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.terminate()
    try:
        return proc.wait(timeout=15.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.wait()


def _session_seconds(spec: MT.MatchTaskSpec) -> int:
    return min(890, max(180, int(spec.max_match_seconds + 240)))


def _build_start_cmd(spec: MT.MatchTaskSpec, args: argparse.Namespace,
                     session_seconds: int) -> List[str]:
    start_cmd = [
        sys.executable, str(HERE / "restreet.py"), "start",
        "--seconds", str(session_seconds),
        "--telemetry", "--perf-diag",  # verifier requires VulkanFrameCadence
        "--readback-resolve", args.readback_resolve,
    ]
    if args.app:
        start_cmd += ["--app", args.app]
    if spec.mode == "ai-vs-ai":
        start_cmd.append("--dual")
    if args.spin_sleep:
        start_cmd.append("--spin-sleep")
    if args.sync_timing:
        start_cmd.append("--sync-timing")
    return start_cmd


def _observe_once(session_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    try:
        completed = subprocess.run(
            [sys.executable, str(HERE / "restreet.py"), "observe",
             "--session", session_id, "--timeout", str(_OBSERVE_TIMEOUT)],
            capture_output=True, text=True, timeout=_OBSERVE_TIMEOUT + 15.0,
        )
    except subprocess.TimeoutExpired:
        return None, "observe_timeout"
    if completed.returncode != 0:
        return None, "observe_failed"
    obj = _last_json_line(completed.stdout)
    if obj is None:
        return None, "observe_no_json"
    return obj, None


def _wait_for_first_frame(session_id: str, timeout: float = _BOOT_WAIT_TIMEOUT) -> Optional[str]:
    """Wait for the first valid non-black guest frame; return None on success."""
    deadline = time.monotonic() + timeout
    last_error: Optional[str] = None
    while time.monotonic() < deadline:
        obj, error = _observe_once(session_id)
        if obj is not None and obj.get("ok") is True:
            if float(obj.get("capture_elapsed") or 0.0) >= 12.0:
                return None
        last_error = error if error is not None else last_error
        time.sleep(1.0)
    return last_error or "boot_timeout"


def _run_task(session_id: str, spec_path: Path, spec: MT.MatchTaskSpec,
              args: argparse.Namespace, session_seconds: int, result: Dict[str, Any]) -> None:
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
    try:
        completed = subprocess.run(
            run_cmd, capture_output=True, text=True,
            timeout=session_seconds + 30.0,
        )
    except subprocess.TimeoutExpired:
        raise _SuiteError("run", "match task runner exceeded its time budget")
    result["run_exit"] = completed.returncode
    payload = _last_json_line(completed.stdout) or {}
    if completed.returncode != 0 or payload.get("ok") is not True:
        detail = payload.get("error") or payload.get("exit_reason") \
            or ("exit " + str(completed.returncode))
        raise _SuiteError("run", "match task runner failed: " + _sanitize(detail))


def _stop_session(session_id: str) -> Tuple[bool, Optional[str]]:
    try:
        completed = subprocess.run(
            [sys.executable, str(HERE / "restreet.py"), "stop", "--session", session_id],
            capture_output=True, text=True, timeout=_STOP_SUBPROCESS_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, "stop_timeout"
    except OSError:
        return False, "stop_unavailable"
    payload = _last_json_line(completed.stdout) or {}
    ok = completed.returncode == 0 and payload.get("ok") is True
    if ok:
        return True, None
    return False, "stop_failed"


def _read_report(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _apply_verification(session_dir: Path, spec_path: Path, result: Dict[str, Any]) -> None:
    verify_cmd = [
        sys.executable, str(HERE / "verify-match-task.py"),
        "--session-dir", str(session_dir), "--reward-dir", str(session_dir),
        "--spec", str(spec_path),
    ]
    try:
        completed = subprocess.run(verify_cmd, capture_output=True, text=True,
                                   timeout=_VERIFY_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise _SuiteError("verify", "post-match verifier exceeded its time budget")
    result["verify_exit"] = completed.returncode
    verification = _read_report(session_dir / "verification.json")
    verdict = verification.get("verdict") or "FAIL"
    failures = verification.get("failures") or []
    result["reward"] = verification.get("reward")
    result["objective"] = verification.get("objective")
    result["failures"] = failures
    gs = verification.get("gameplay_scorecard") or {}
    result["score"] = gs.get("final_score")
    result["winner"] = gs.get("winner")
    result["active_seconds"] = gs.get("active_seconds")
    result["tier2"] = gs.get("tier2")
    if completed.returncode != 0 or verdict != "PASS":
        detail = "; ".join(str(f) for f in failures[:6]) or ("exit " + str(completed.returncode))
        raise _SuiteError("verify", "post-match verifier verdict " + verdict + ": " + _sanitize(detail))


def _start_clean(start_exit: Optional[int], result_json: Dict[str, Any]) -> bool:
    return bool(
        start_exit == 0
        and result_json.get("ok") is True
        and result_json.get("exit_code") == 0
        and result_json.get("forced_stop") is False
    )


def run_one_task(spec_path: Path, args: argparse.Namespace,
                 spec: MT.MatchTaskSpec) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "task_id": spec.task_id,
        "spec_path": str(spec_path),
        "ok": False,
        "verdict": "FAIL",
        "stage": "start",
    }
    session_seconds = _session_seconds(spec)
    session_id = None
    try:
        proc = subprocess.Popen(
            _build_start_cmd(spec, args, session_seconds),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        try:
            raw_id, start_error = _read_start_announce(proc)
            if raw_id is None:
                raise _SuiteError("session_start_failed", start_error)
            session_id = S.validate_session_id(raw_id)
            result["session_id"] = session_id
            session_dir = S.session_directory(session_id)
            result["stage"] = "boot"
            boot_error = _wait_for_first_frame(session_id)
            if boot_error:
                raise _SuiteError("boot_wait_failed", boot_error)
            result["stage"] = "run"
            _run_task(session_id, spec_path, spec, args, session_seconds, result)
        finally:
            try:
                if session_id is not None:
                    stop_ok, error = _stop_session(session_id)
                    if not stop_ok:
                        result["stop_error"] = error
            finally:
                result["start_exit"] = _reap(proc, grace=_REAP_GRACE if session_id else 0)

        if "stop_error" in result or not _start_clean(
                result["start_exit"], _read_report(session_dir / "result.json")):
            raise _SuiteError("stop", "supervisor or game did not exit cleanly")
        result["stage"] = "verify"
        _apply_verification(session_dir, spec_path, result)
        result.update(ok=True, verdict="PASS", stage="complete")
    except _SuiteError as exc:
        result["stage"] = exc.stage
        result["error"] = exc.message
    except (OSError, ValueError, S.SessionError, subprocess.SubprocessError) as exc:
        result["error"] = type(exc).__name__
    if not result["ok"]:
        result["reward"] = 0.0
    return result


def _summarize_spec(path: Path, spec: Optional[MT.MatchTaskSpec] = None,
                    error: Optional[str] = None) -> Dict[str, Any]:
    if spec is None:
        return {"task_id": None, "path": str(path), "ok": False, "error": error}
    return {
        "task_id": spec.task_id,
        "path": str(path),
        "mode": spec.mode,
        "match_type": spec.match_type,
        "home": spec.home_agent.kind,
        "away": spec.away_agent.kind,
        "seconds": spec.max_match_seconds,
        "ok": True,
    }


def _load_all(spec_paths: Sequence[Path]) -> Tuple[List[Tuple[Path, MT.MatchTaskSpec]],
                                                    List[Dict[str, Any]]]:
    loaded: List[Tuple[Path, MT.MatchTaskSpec]] = []
    problems: List[Dict[str, Any]] = []
    for path in spec_paths:
        try:
            spec = MT.load_task_spec(path)
        except (OSError, ValueError) as exc:
            problems.append({"path": str(path), "ok": False, "error": _sanitize(str(exc))})
            continue
        loaded.append((path, spec))
    return loaded, problems


_HUMAN_VS_AI_GUIDANCE = (
    "The suite cannot automate Home for human-vs-ai. Start a supervised "
    "--human-ai --telemetry --perf-diag session and run the Away controller "
    "at kickoff as described in docs/EVALUATION.md."
)


def check_only(spec_paths: Sequence[Path]) -> int:
    loaded, problems = _load_all(spec_paths)
    summaries: List[Dict[str, Any]] = []
    loaded_by_path: Dict[Path, MT.MatchTaskSpec] = dict(loaded)
    problem_by_path: Dict[Path, Dict[str, Any]] = {Path(p["path"]): p for p in problems}
    for path in spec_paths:
        if path in problem_by_path:
            summaries.append(problem_by_path[path])
        else:
            summaries.append(_summarize_spec(path, loaded_by_path.get(path)))
    ok = not problems
    print(json.dumps({"ok": ok, "check_only": True, "tasks": summaries}, indent=2))
    return 0 if ok else 1


def run_suite(args: argparse.Namespace, spec_paths: Sequence[Path]) -> int:
    loaded, problems = _load_all(spec_paths)
    if problems:
        print(json.dumps({
            "ok": False,
            "error": "refusing to run: invalid task spec(s) before launch",
            "problems": problems,
        }, indent=2))
        return 1

    human_specs = [(path, spec) for path, spec in loaded if spec.mode == "human-vs-ai"]
    if human_specs:
        print(json.dumps({
            "ok": False,
            "error": "refusing to run human-vs-ai specs automatically",
            "detail": _HUMAN_VS_AI_GUIDANCE,
            "tasks": [spec.task_id for _path, spec in human_specs],
        }, indent=2))
        return 2

    for path, spec in loaded:
        for side, agent in (("home", spec.home_agent), ("away", spec.away_agent)):
            key_file = getattr(args, side + "_api_key_file")
            if not MT.has_credentials(agent, key_file):
                print(json.dumps({"ok": False, "task_id": spec.task_id,
                                  "error": f"Missing credentials for {side}. Check --{side}-api-key-file."}))
                return 2

    results = [run_one_task(path, args, spec) for path, spec in loaded]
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


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("specs", nargs="+", help="One or more task directories or JSON files")
    parser.add_argument("--check-only", action="store_true",
                        help="Validate all task specs offline without launching the game")
    parser.add_argument("--app", default=None, help="Path to FIFA Street.app bundle")
    parser.add_argument("--readback-resolve", default="full", choices=("full", "some", "fast"))
    parser.add_argument("--spin-sleep", action="store_true")
    parser.add_argument("--perf-diag", action="store_true", help="Enabled automatically for grading")
    parser.add_argument("--sync-timing", action="store_true")
    parser.add_argument("--home-api-key-file", default=None)
    parser.add_argument("--away-api-key-file", default=None)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)

    spec_paths = [Path(p) for p in args.specs]
    if args.check_only:
        return check_only(spec_paths)
    return run_suite(args, spec_paths)


if __name__ == "__main__":
    sys.exit(main())
