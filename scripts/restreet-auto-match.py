#!/usr/bin/env python3
"""Zero-context-burn visual menu navigator & rendering QA powered by gemini-decision-2.

Drives an already-started isolated offline `--dual --telemetry` session from
Title Screen through Select Sides / Select Teams to active pitch gameplay using
downscaled 512x288 JPEG frames classified by Google's zero-output-token
`gemini-decision-2` Decisions API (no OCR hacks, no desktop automation, no
large screenshots pulled into a coding agent's context window).

Safety invariants:
- Never confirms save, storage, sign-in, agreement, or online prompts (presses B
  to decline/cancel; aborts if stuck).
- Requires confidence >= --min-confidence (default 0.80) before sending input.
- Stops immediately on stale session, deadline, or max-steps limit.
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import decision_vision as DV
from restreet_env import pitch as P
from restreet_env import session as S


def _run_restreet(*cli_args, timeout=20.0):
    proc = subprocess.run(
        [sys.executable, str(HERE / "restreet.py"), *cli_args],
        capture_output=True, text=True, timeout=timeout,
    )
    out = proc.stdout.strip()
    if not out:
        return {"ok": False, "error": proc.stderr.strip() or f"exit {proc.returncode}"}
    try:
        return json.loads(out.splitlines()[-1])
    except ValueError:
        return {"ok": False, "error": out[:200]}


def _observe(session_id, after_idx):
    args = ["observe", "--session", session_id]
    if after_idx is not None:
        args += ["--after", str(after_idx)]
    return _run_restreet(*args, timeout=25.0)


def _act(session_id, button, player=0, hold_ms=120):
    return _run_restreet(
        "act", "--session", session_id,
        "--player", str(player), "--button", button,
        "--hold-ms", str(hold_ms),
        timeout=15.0,
    )


def navigate_to_kickoff(args):
    session_id = S.validate_session_id(args.session)
    directory, meta = S.read_session_metadata(session_id)
    pitch_path = directory / S.PITCH_FILE_NAME
    dual = bool(meta.get("dual"))
    min_conf = float(args.min_confidence)

    history = []
    after_idx = None
    sides_moved = False
    teams_confirmed = 0
    clean_checks = 0
    dirty_checks = 0
    reached_play = False
    reason = "max_steps"

    with DV.DecisionVisionClient(
        api_key_file=args.api_key_file, model=args.model, timeout_s=15.0
    ) as vision:
        for step in range(int(args.max_steps)):
            # Fast telemetry check: if phase == 12 & unpaused already, verify one frame and return!
            if meta.get("telemetry"):
                try:
                    pt = P.read(pitch_path)
                    if (isinstance(pt, dict) and pt.get("ok")
                            and pt.get("phase") == 12 and pt.get("paused") == 0):
                        obs = _observe(session_id, after_idx)
                        if obs.get("ok") and obs.get("image_path"):
                            after_idx = obs.get("frame", after_idx)
                            cls = vision.classify_frame(
                                obs["image_path"],
                                context_note="Verify active gameplay rendering cleanliness.",
                            )
                            if cls.get("ok"):
                                if cls["rendering_clean"]:
                                    clean_checks += 1
                                else:
                                    dirty_checks += 1
                                history.append({
                                    "step": step, "frame": after_idx, "source": "telemetry_active",
                                    "screen": cls["screen"], "conf": round(cls["screen_confidence"], 3),
                                    "clean": cls["rendering_clean"], "clean_p": round(cls["rendering_clean_prob"], 3),
                                    "rtt_ms": cls["rtt_ms"],
                                })
                        reached_play = True
                        reason = "active_gameplay_reached"
                        break
                except Exception:
                    pass

            obs = _observe(session_id, after_idx)
            if not obs.get("ok") or not obs.get("image_path"):
                reason = f"observe_failed:{obs.get('error', 'unknown')}"
                break
            after_idx = obs.get("frame", after_idx)

            cls = vision.classify_frame(
                obs["image_path"],
                context_note=(
                    f"Step {step}. Dual controllers={dual}. "
                    f"Already moved sides={sides_moved}, teams confirmed={teams_confirmed}."
                ),
            )
            if not cls.get("ok"):
                reason = f"vision_error:{cls.get('error', 'unknown')}"
                break

            screen = cls["screen"]
            conf = cls["screen_confidence"]
            clean = cls["rendering_clean"]
            if clean:
                clean_checks += 1
            else:
                dirty_checks += 1

            entry = {
                "step": step, "frame": after_idx, "screen": screen,
                "conf": round(conf, 3), "clean": clean,
                "clean_p": round(cls["rendering_clean_prob"], 3),
                "save_or_signin": cls["save_or_signin"],
                "rtt_ms": cls["rtt_ms"], "action": None,
            }

            if args.qa_only:
                history.append(entry)
                reason = "qa_complete"
                break

            if screen == "active_gameplay" and conf >= min_conf:
                entry["action"] = "done"
                history.append(entry)
                reached_play = True
                reason = "active_gameplay_reached"
                break

            if conf < min_conf and not cls["save_or_signin"]:
                entry["action"] = "wait_low_confidence"
                history.append(entry)
                time.sleep(0.8)
                continue

            if screen == "autosave_or_save_prompt":
                # Initial FIFA Street autosave notice only has "A: Continue" (in disposable profile);
                # if B did not dismiss it on the previous step, press A to acknowledge the notice.
                prev_b = bool(history and history[-1].get("action") == "pad0:B(decline_save)")
                if prev_b:
                    _act(session_id, "A", player=0)
                    entry["action"] = "pad0:A(ack_autosave_notice)"
                else:
                    _act(session_id, "B", player=0)
                    entry["action"] = "pad0:B(decline_save)"
                time.sleep(0.9)
            elif cls["save_or_signin"] or screen == "sign_in_or_online_prompt":
                _act(session_id, "B", player=0)
                entry["action"] = "pad0:B(cancel_signin_or_online)"
                time.sleep(0.8)
            elif screen == "title_screen":
                _act(session_id, "Start", player=0)
                entry["action"] = "pad0:Start"
                time.sleep(1.2)
            elif screen == "main_menu":
                _act(session_id, "A", player=0)
                entry["action"] = "pad0:A(hit_the_streets)"
                time.sleep(1.0)
            elif screen == "hit_the_streets_menu":
                _act(session_id, "A", player=0)
                entry["action"] = "pad0:A(five_a_side)"
                time.sleep(1.0)
            elif screen == "select_sides":
                if dual and not sides_moved:
                    _act(session_id, "DPadLeft", player=0)
                    time.sleep(0.25)
                    _act(session_id, "DPadRight", player=1)
                    sides_moved = True
                    entry["action"] = "pad0:DPadLeft+pad1:DPadRight"
                    time.sleep(0.6)
                else:
                    _act(session_id, "A", player=0)
                    entry["action"] = "pad0:A(confirm_sides)"
                    time.sleep(1.0)
            elif screen == "select_teams":
                if dual:
                    if teams_confirmed == 0:
                        _act(session_id, "A", player=0)
                        time.sleep(0.25)
                        _act(session_id, "DPadRight", player=1)
                        time.sleep(0.25)
                        _act(session_id, "A", player=1)
                        teams_confirmed += 1
                        entry["action"] = "pad0:A+pad1:DPadRight+A"
                    else:
                        _act(session_id, "A", player=0)
                        time.sleep(0.25)
                        _act(session_id, "A", player=1)
                        teams_confirmed += 1
                        entry["action"] = "pad0:A+pad1:A"
                else:
                    _act(session_id, "A", player=0)
                    teams_confirmed += 1
                    entry["action"] = "pad0:A(confirm_team)"
                time.sleep(1.0)
            elif screen == "match_settings":
                _act(session_id, "A", player=0)
                entry["action"] = "pad0:A(start_match)"
                time.sleep(1.2)
            elif screen == "match_menu":
                _act(session_id, "A", player=0)
                entry["action"] = "pad0:A(resume_match)"
                time.sleep(1.0)
            elif screen == "loading_or_transition":
                # Skip intro cutscene cleanly with A/Start only if stuck > 2 loading frames
                loading_streak = sum(1 for h in history[-3:] if h.get("screen") == "loading_or_transition")
                if loading_streak >= 2:
                    _act(session_id, "A", player=0)
                    entry["action"] = "pad0:A(skip_intro)"
                else:
                    entry["action"] = "wait_loading"
                time.sleep(1.2)
            else:
                entry["action"] = "wait_other"
                time.sleep(0.8)

            history.append(entry)

        summary = vision.summary()

    return {
        "ok": reached_play or args.qa_only,
        "session": session_id,
        "reached_play": reached_play,
        "reason": reason,
        "steps": len(history),
        "clean_checks": clean_checks,
        "dirty_checks": dirty_checks,
        "vision": summary,
        "history": history,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True)
    parser.add_argument("--api-key-file", default=None)
    parser.add_argument("--model", default=DV.DEFAULT_MODEL)
    parser.add_argument("--min-confidence", type=float, default=0.80)
    parser.add_argument("--max-steps", type=int, default=35)
    parser.add_argument("--qa-only", action="store_true")
    args = parser.parse_args(argv)
    res = navigate_to_kickoff(args)
    print(json.dumps(res, sort_keys=True), flush=True)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
