#!/usr/bin/env python3
"""Offline stationary-on-ball tempo proxy from pitch telemetry samples."""
import argparse
import json
import math
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from restreet_env import pitch

PLAY_PHASE = 12
NEAR_BALL_FEET = 4.0
STATIONARY_SPEED_FPS = 1.0
MAX_GAP_NS = 150_000_000
SLOT_COUNT = pitch.SLOT_COUNT
REQUIRED = (
    "seq", "monotonic_ns", "rejected", "tick", "play_ticks", "phase", "paused",
    "score", "active", "candidate_team", "candidate_slot", "ball", "players",
)
PROXY_NOTE = (
    "Possession proxy only: selected player near ball with matching candidate. "
    "Not true possession or player intent; stationary spells are not inherently bad."
)


class InputError(Exception):
    pass


def _is_int(value):
    return type(value) is int


def _is_num(value):
    return type(value) in (int, float) and math.isfinite(value)


def _int_pair(value, minimum):
    return (isinstance(value, (list, tuple)) and len(value) == 2
            and all(_is_int(v) and v >= minimum for v in value))


def _parse_sample(raw):
    if not isinstance(raw, dict) or any(key not in raw for key in REQUIRED):
        return None
    if "ok" in raw and raw["ok"] is not True:
        return None
    if not (_is_int(raw["seq"]) and raw["seq"] >= 0
            and _is_int(raw["monotonic_ns"]) and raw["monotonic_ns"] >= 0
            and _is_int(raw["rejected"]) and raw["rejected"] >= 0
            and _is_int(raw["tick"]) and raw["tick"] >= 0
            and _is_int(raw["play_ticks"]) and _is_int(raw["phase"])
            and _is_int(raw["paused"]) and raw["paused"] in (0, 1)
            and _int_pair(raw["score"], 0) and _int_pair(raw["active"], -1)):
        return None
    ball = raw["ball"]
    if (not isinstance(ball, (list, tuple)) or len(ball) != 3
            or not all(_is_num(v) for v in ball)):
        return None
    team_candidate, slot_candidate = raw["candidate_team"], raw["candidate_slot"]
    if not (_is_int(team_candidate) and _is_int(slot_candidate)):
        return None
    if team_candidate == -1 and slot_candidate == -1:
        candidate = None
    elif team_candidate in (0, 1) and slot_candidate >= 0:
        candidate = (team_candidate, slot_candidate)
    else:
        return None
    raw_players = raw["players"]
    if not isinstance(raw_players, (list, tuple)):
        return None
    players = {}
    for row in raw_players:
        if not isinstance(row, (list, tuple)) or len(row) != 5:
            return None
        slot, team, x, y, z = row
        if not (_is_int(slot) and slot >= 0 and _is_int(team) and team in (0, 1)
                and all(_is_num(v) for v in (x, y, z))):
            return None
        if (team, slot) in players:
            return None
        players[(team, slot)] = (float(x), float(z))
    return {
        "seq": raw["seq"], "monotonic_ns": raw["monotonic_ns"],
        "rejected": raw["rejected"], "tick": raw["tick"],
        "play_ticks": raw["play_ticks"], "phase": raw["phase"],
        "paused": raw["paused"], "score": tuple(raw["score"]),
        "active": tuple(raw["active"]), "candidate": candidate,
        "ball": (float(ball[0]), float(ball[2])), "players": players,
    }


def _eligible(sample, team):
    if sample["paused"] != 0 or sample["phase"] != PLAY_PHASE:
        return None
    slot = sample["active"][team]
    if slot < 0:
        return None
    position = sample["players"].get((team, slot))
    if position is None or sample["candidate"] != (team, slot):
        return None
    if math.hypot(position[0] - sample["ball"][0],
                  position[1] - sample["ball"][1]) > NEAR_BALL_FEET:
        return None
    return slot


def _continuous(prev, cur, dt_ns, prev_slot, cur_slot):
    if cur_slot != prev_slot:
        return False
    if cur["seq"] != prev["seq"] + 1:
        return False
    if dt_ns <= 0 or dt_ns > MAX_GAP_NS:
        return False
    if cur["rejected"] != prev["rejected"]:
        return False
    if prev["paused"] != 0 or cur["paused"] != 0:
        return False
    if prev["phase"] != PLAY_PHASE or cur["phase"] != PLAY_PHASE:
        return False
    if cur["tick"] < prev["tick"] or cur["play_ticks"] < prev["play_ticks"]:
        return False
    if cur["score"] != prev["score"]:
        return False
    return True


def _round6(value):
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0 else rounded


def analyze(samples, team):
    if not _is_int(team) or team not in (0, 1):
        raise InputError("bad_team")
    try:
        records = list(samples)
    except TypeError as exc:
        raise InputError("invalid_samples") from exc

    total = valid = invalid = 0
    analyzable_ns = stationary_ns = longest_ns = 0
    stationary_episodes = proxy_episodes = 0
    prev = prev_slot = None
    in_proxy = in_stationary = False
    episode_ns = 0

    for raw in records:
        total += 1
        cur = _parse_sample(raw)
        if cur is None:
            invalid += 1
            prev = prev_slot = None
            in_proxy = in_stationary = False
            episode_ns = 0
            continue
        valid += 1
        slot = _eligible(cur, team)
        if slot is None:
            prev, prev_slot = cur, None
            in_proxy = in_stationary = False
            episode_ns = 0
            continue

        dt_ns = cur["monotonic_ns"] - prev["monotonic_ns"] if prev else 0
        if (prev is not None and prev_slot is not None
                and _continuous(prev, cur, dt_ns, prev_slot, slot)):
            if not in_proxy:
                proxy_episodes += 1
                in_proxy = True
            analyzable_ns += dt_ns
            dt_s = dt_ns / 1e9
            prev_pos = prev["players"][(team, slot)]
            cur_pos = cur["players"][(team, slot)]
            player_speed = math.hypot(cur_pos[0] - prev_pos[0],
                                      cur_pos[1] - prev_pos[1]) / dt_s
            ball_speed = math.hypot(cur["ball"][0] - prev["ball"][0],
                                    cur["ball"][1] - prev["ball"][1]) / dt_s
            if player_speed <= STATIONARY_SPEED_FPS and ball_speed <= STATIONARY_SPEED_FPS:
                if not in_stationary:
                    stationary_episodes += 1
                    in_stationary = True
                    episode_ns = 0
                stationary_ns += dt_ns
                episode_ns += dt_ns
                longest_ns = max(longest_ns, episode_ns)
            else:
                in_stationary = False
                episode_ns = 0
        else:
            in_proxy = in_stationary = False
            episode_ns = 0
        prev, prev_slot = cur, slot

    insufficient = analyzable_ns <= 0
    result = {
        "ok": True,
        "team": team,
        "samples": total,
        "valid_samples": valid,
        "invalid_samples": invalid,
        "analyzable_seconds": _round6(analyzable_ns / 1e9),
        "stationary_seconds": _round6(stationary_ns / 1e9),
        "stationary_fraction": (None if insufficient
                                else _round6(stationary_ns / analyzable_ns)),
        "longest_stationary_seconds": (None if insufficient
                                       else _round6(longest_ns / 1e9)),
        "stationary_episodes": stationary_episodes,
        "proxy_episodes": proxy_episodes,
        "insufficient": insufficient,
        "near_ball_feet": NEAR_BALL_FEET,
        "stationary_speed_feet_per_s": STATIONARY_SPEED_FPS,
        "max_gap_ms": MAX_GAP_NS / 1e6,
        "proxy_note": PROXY_NOTE,
    }
    if insufficient:
        if total == 0:
            result["reason"] = "no_samples"
        elif valid == 0:
            result["reason"] = "no_valid_samples"
        else:
            result["reason"] = "no_analyzable_intervals"
    return result


def read_ring(path):
    try:
        fd = pitch._open_regular(path)
    except FileNotFoundError as exc:
        raise InputError("missing_ring") from exc
    except ValueError as exc:
        raise InputError("invalid_ring") from exc
    except (OSError, TypeError) as exc:
        raise InputError("unreadable_ring") from exc
    try:
        try:
            latest_seq, _ = pitch._read_header(fd)
        except ValueError as exc:
            raise InputError("invalid_ring") from exc
        except OSError as exc:
            raise InputError("unreadable_ring") from exc
    finally:
        os.close(fd)
    if latest_seq == 0:
        return []
    first = max(1, latest_seq - SLOT_COUNT + 1)
    try:
        return pitch.history(path, first, latest_seq)
    except (ValueError, OSError, TypeError) as exc:
        raise InputError("unavailable_ring") from exc


def load_samples(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError as exc:
        raise InputError("missing_samples") from exc
    except (OSError, UnicodeError) as exc:
        raise InputError("unreadable_samples") from exc
    stripped = text.strip()
    if not stripped:
        return []
    try:
        payload = json.loads(stripped)
    except ValueError:
        samples = []
        for line in stripped.splitlines():
            if not line.strip():
                continue
            try:
                samples.append(json.loads(line))
            except ValueError as exc:
                raise InputError("invalid_samples_json") from exc
        return samples
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        return [payload]
    raise InputError("invalid_samples_format")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="restreet-tempo.py",
        description="Offline stationary-on-ball tempo proxy from pitch telemetry.",
    )
    parser.add_argument("--team", type=int, choices=(0, 1), required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--ring", metavar="PATH")
    source.add_argument("--samples", metavar="PATH")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        samples = read_ring(args.ring) if args.ring is not None else load_samples(args.samples)
    except InputError as exc:
        print(json.dumps({"ok": False, "error": str(exc)},
                         sort_keys=True, separators=(",", ":"), allow_nan=False))
        return 1
    report = analyze(samples, args.team)
    print(json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
