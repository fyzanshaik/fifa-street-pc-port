"""Check one pass against continuous game publications and driver evidence."""
import math

MAX_WINDOW_NS = 5_000_000_000
MAX_PRE_NS = 1_000_000_000
NEAR_BALL, MIN_BALL_MOVE = 6.0, 3.0
MALFORMED = (None, "malformed_sample")
_REQUIRED = (
    "ok", "seq", "monotonic_ns", "rejected", "tick", "play_ticks", "phase", "paused",
    "clock", "tick_fraction", "score", "attempted", "completed", "active", "handler",
    "candidate_team", "candidate_slot", "ball", "vector32", "players",
)


def _int(value, minimum=None):
    return type(value) is int and (minimum is None or value >= minimum)


def _num(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _ints(value, minimum):
    return (isinstance(value, (list, tuple)) and len(value) == 2
            and all(_int(v, minimum) for v in value))


def _nums(value):
    return (isinstance(value, (list, tuple)) and len(value) == 3
            and all(_num(v) for v in value))


def _parse_sample(raw):
    if not isinstance(raw, dict) or any(key not in raw for key in _REQUIRED): return MALFORMED
    if raw["ok"] is not True: return None, ("sample_not_ok" if raw["ok"] is False else "malformed_sample")
    paused = raw["paused"]
    if not _int(paused) or paused not in (0, 1): return MALFORMED
    if paused: return None, "paused"
    if not (
        _int(raw["seq"], 0) and _int(raw["monotonic_ns"], 0)
        and _int(raw["rejected"], 0) and _int(raw["tick"], 0)
        and _int(raw["play_ticks"]) and _int(raw["phase"]) and _int(raw["clock"])
        and _num(raw["tick_fraction"]) and _int(raw["handler"])
        and _ints(raw["score"], 0) and _ints(raw["attempted"], 0)
        and _ints(raw["completed"], 0) and _ints(raw["active"], -1)
        and _nums(raw["ball"]) and _nums(raw["vector32"])
    ): return MALFORMED
    if any(raw["completed"][i] > raw["attempted"][i] for i in (0, 1)):
        return None, "completed_exceeds_attempted"
    team_candidate, slot_candidate = raw["candidate_team"], raw["candidate_slot"]
    if not (_int(team_candidate) and _int(slot_candidate)): return MALFORMED
    if team_candidate == -1 and slot_candidate == -1: candidate = None
    elif team_candidate in (0, 1) and slot_candidate >= 0: candidate = (team_candidate, slot_candidate)
    else: return MALFORMED
    if not isinstance(raw["players"], (list, tuple)): return MALFORMED
    players = {}
    for row in raw["players"]:
        if not isinstance(row, (list, tuple)) or len(row) != 5: return MALFORMED
        slot, team, x, y, z = row
        if not (_int(slot, 0) and _int(team) and team in (0, 1)
                and all(_num(v) for v in (x, y, z)) and (team, slot) not in players):
            return MALFORMED
        players[(team, slot)] = (float(x), float(y), float(z))
    return {
        "seq": raw["seq"], "monotonic_ns": raw["monotonic_ns"], "tick": raw["tick"],
        "rejected": raw["rejected"], "play_ticks": raw["play_ticks"], "candidate": candidate,
        "score": list(raw["score"]), "attempted": list(raw["attempted"]),
        "completed": list(raw["completed"]), "active": list(raw["active"]),
        "ball": tuple(float(v) for v in raw["ball"]), "players": players,
    }, None


def _continuity(prev, cur):
    if cur["seq"] != prev["seq"] + 1: return "seq_reset" if cur["seq"] <= prev["seq"] else "seq_gap"
    if cur["monotonic_ns"] <= prev["monotonic_ns"]: return "time_not_increasing"
    if cur["rejected"] != prev["rejected"]: return "rejected_changed"
    if cur["tick"] < prev["tick"]: return "reset_tick"
    if any(cur[k][i] < prev[k][i] for k in ("attempted", "completed") for i in (0, 1)):
        return "reset_counters"
    # The active clock resets at period boundaries.
    if cur["play_ticks"] < prev["play_ticks"]: return "play_clock_reset"
    if cur["score"] != prev["score"]: return "score_changed"
    return None


def _check_anchor(anchor, team, sent_ns):
    if sent_ns - anchor["monotonic_ns"] > MAX_PRE_NS: return "pre_stale"
    slot = anchor["active"][team]
    if slot < 0: return "no_active"
    position = anchor["players"].get((team, slot))
    if position is None: return "active_not_on_team"
    if math.dist(position, anchor["ball"]) > NEAR_BALL: return "actor_far_from_ball"
    return None


def _done(out, reason, ok=False):
    out["ok"], out["reason"] = ok, reason
    return out


def evaluate(samples, *, team, sent_ns, press_packet, release_packet):
    """Evaluate trajectory and mandatory press/release driver packet evidence."""
    return _evaluate(samples, team=team, sent_ns=sent_ns,
                     packets=(press_packet, release_packet))


def evaluate_trajectory(samples, *, team, sent_ns):
    """Evaluate telemetry-only trajectory evidence without claiming packet reads."""
    return _evaluate(samples, team=team, sent_ns=sent_ns, packets=None)


def _evaluate(samples, *, team, sent_ns, packets):
    out = {
        "ok": False, "reason": "invalid", "samples": 0, "actor": None, "receiver": None,
        "pre_delay_ns": None, "elapsed_ns": None, "attempted_delta": None,
        "completed_delta": None, "ball_move": None, "candidate_delay_ns": None,
        "completion_delay_ns": None,
    }
    if not _int(team) or team not in (0, 1): return _done(out, "bad_team")
    if not _int(sent_ns, 0): return _done(out, "bad_sent_ns")
    if packets is not None:
        press_packet, release_packet = packets
        if (not all(_int(v, 0) for v in (press_packet, release_packet))
                or release_packet <= press_packet): return _done(out, "bad_packets")
    if not isinstance(samples, (list, tuple)): return _done(out, "bad_samples")
    if not samples: return _done(out, "no_samples")
    prev = anchor = actor = None
    post_seen = anchor_checked = False
    max_move, switched_to, completed_ns = 0.0, None, None
    candidate_ns, attempted_delta, completed_delta = {}, 0, 0
    receiver = None

    for consumed, raw in enumerate(samples, 1):
        out["samples"] = consumed
        cur, error = _parse_sample(raw)
        if error: return _done(out, error)
        prior_candidate = prev["candidate"] if prev is not None else cur["candidate"]
        if prev is not None:
            error = _continuity(prev, cur)
            if error: return _done(out, error)
        prev = cur
        if cur["monotonic_ns"] <= sent_ns:
            anchor = cur
            continue
        post_seen = True
        if anchor is None:
            out["elapsed_ns"] = cur["monotonic_ns"] - sent_ns
            return _done(out, "no_pre_sample")
        if not anchor_checked:
            anchor_checked = True
            error = _check_anchor(anchor, team, sent_ns)
            if error: return _done(out, error)
            actor = anchor["active"][team]
            out["actor"], out["pre_delay_ns"] = actor, sent_ns - anchor["monotonic_ns"]
        elapsed = cur["monotonic_ns"] - sent_ns
        out["elapsed_ns"] = elapsed
        if elapsed > MAX_WINDOW_NS: return _done(out, "timeout")
        other = 1 - team
        attempted_delta = cur["attempted"][team] - anchor["attempted"][team]
        completed_delta = cur["completed"][team] - anchor["completed"][team]
        out["attempted_delta"], out["completed_delta"] = attempted_delta, completed_delta
        if (cur["attempted"][other] != anchor["attempted"][other]
                or cur["completed"][other] != anchor["completed"][other]):
            return _done(out, "other_team_counter")
        if attempted_delta > 1: return _done(out, "multiple_attempts")
        if completed_delta > 1: return _done(out, "multiple_completions")
        if completed_delta > attempted_delta: return _done(out, "completion_before_attempt")
        if completed_delta == 1 and completed_ns is None: completed_ns = cur["monotonic_ns"]
        max_move = max(max_move, math.dist(anchor["ball"], cur["ball"]))
        out["ball_move"] = round(max_move, 3)

        candidate = cur["candidate"]
        if candidate != prior_candidate:
            if candidate is None:
                receiver = None
            else:
                candidate_team, candidate_slot = candidate
                if candidate_team != team: return _done(out, "opponent_candidate")
                if candidate_slot == actor:
                    receiver = None
                else:
                    if (team, candidate_slot) not in cur["players"]:
                        return _done(out, "candidate_player_missing")
                    if prior_candidate in (None, (team, actor)):
                        receiver = candidate_slot
                        candidate_ns.setdefault(receiver, cur["monotonic_ns"])
                        out["receiver"] = receiver
                        out["candidate_delay_ns"] = candidate_ns[receiver] - sent_ns
                    else:
                        receiver = None
        elif candidate is None or candidate != (team, receiver):
            receiver = None

        active_slot = cur["active"][team]
        if active_slot >= 0:
            if (team, active_slot) not in cur["players"]:
                return _done(out, "active_not_on_team")
            if active_slot != actor:
                if switched_to is None: switched_to = active_slot
                elif switched_to != active_slot: return _done(out, "active_switch_confound")
        if receiver is not None and completed_ns is not None:
            out["completion_delay_ns"] = completed_ns - candidate_ns[receiver]
        if (attempted_delta == 1 and completed_delta == 1 and max_move >= MIN_BALL_MOVE
                and receiver is not None and active_slot == receiver and switched_to == receiver):
            distance = math.dist(cur["ball"], cur["players"][(team, receiver)])
            out["receiver_distance"] = round(distance, 3)
            if distance <= NEAR_BALL:
                return _done(out, "ok", True)

    if anchor is None: return _done(out, "no_pre_sample")
    if not post_seen: return _done(out, "no_post_sample")
    if attempted_delta != 1: return _done(out, "no_attempt")
    if completed_delta != 1: return _done(out, "no_completion")
    if max_move < MIN_BALL_MOVE: return _done(out, "no_ball_move")
    if out["receiver"] is None: return _done(out, "no_receiver_candidate")
    return _done(out, "receiver_too_far" if "receiver_distance" in out else "no_active_switch")
