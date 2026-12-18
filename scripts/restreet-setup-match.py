#!/usr/bin/env python3
"""Deterministically provision an offline FIFA Street match in a live session.

Zero AI/API calls: drives the menu route with frame-verified button pulses and
waits for pitch telemetry to confirm the requested controller assignment.
"""

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import match_provisioner as MP


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True, help="running isolated session id")
    parser.add_argument("--mode", required=True, choices=MP.MODES,
                        help="ai-vs-ai (dual pads) or ai-vs-cpu (pad 0 only)")
    parser.add_argument("--match-type", choices=MP.MATCH_TYPES,
                        default="five-a-side",
                        help="five-a-side (3-minute halves) or custom-2min")
    parser.add_argument("--identical-teams", action=argparse.BooleanOptionalAction,
                        default=True,
                        help="both sides pick the default club (default: true)")
    parser.add_argument("--away-team-offset", type=int, default=0,
                        help="move the away club N places right for distinct kits")
    parser.add_argument("--kickoff", action="store_true", default=False,
                        help="nudge a phase-2 kickoff with one bounded A pulse")
    parser.add_argument("--start-screen", choices=MP.START_SCREENS,
                        default="boot", help="current game screen when starting")
    parser.add_argument("--dual", action="store_true", default=False,
                        help="require the session to expose two virtual pads")
    parser.add_argument("--max-steps", type=int, default=64)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--timeout-s", "--timeout", dest="timeout_s",
                        type=float, default=180.0)
    return parser


def _plain_error_report(args, error, detail=None):
    return {
        "ok": False,
        "session_id": args.session,
        "mode": args.mode,
        "match_type": args.match_type,
        "identical_teams": (bool(args.identical_teams)
                            and args.away_team_offset == 0),
        "steps": 0,
        "transitions": 0,
        "retries": 0,
        "elapsed_s": 0.0,
        "active_pads": None,
        "phase": None,
        "score": None,
        "clock": None,
        "home_attack": None,
        "kickoff_nudged": False,
        "release_all_ok": False,
        "error": error,
        "detail": detail,
    }


def main(argv=None):
    args = build_parser().parse_args(argv)
    driver = None
    report = {"ok": False, "error": None}
    try:
        config = MP.ProvisionConfig(
            mode=args.mode,
            match_type=args.match_type,
            identical_teams=args.identical_teams,
            away_team_offset=args.away_team_offset,
            kickoff=args.kickoff,
            start_screen=args.start_screen,
            require_dual=args.dual,
            max_steps=args.max_steps,
            max_retries=args.max_retries,
            timeout_s=args.timeout_s,
        )
        driver = MP.LiveSessionDriver(args.session)
        report = MP.provision_match(driver, config)
    except KeyboardInterrupt:
        report = _plain_error_report(args, "interrupted")
        if driver is not None:
            try:
                report["release_all_ok"] = (
                    driver.release_all().get("ok") is True)
            except Exception:
                pass
        print(json.dumps(report, sort_keys=True), flush=True)
        return 130
    except Exception as exc:
        report = _plain_error_report(
            args, "setup_error", str(exc) or type(exc).__name__)
    print(json.dumps(report, sort_keys=True), flush=True)
    return 0 if report.get("ok") is True else 1


if __name__ == "__main__":
    sys.exit(main())
