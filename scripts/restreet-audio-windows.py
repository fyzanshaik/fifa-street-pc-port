#!/usr/bin/env python3
"""Active audio-window counter deltas from a ReStreet session directory.

Reads pitch-stream.jsonl, live-samples.jsonl and runtime.jsonl only. Outputs
compact path-free JSON. Malformed, reset, missing or unaligned inputs fail
closed. Counters do not measure physical speaker output.
"""
import argparse
import bisect
import calendar
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ACTIVE_PHASE, MAX_HOLE_NS = 12, 250_000_000
MAX_WINDOW_US, MAX_OFFSET_SPREAD_NS = 1_500_000, 50_000_000
WALL_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d{1,9}))?(Z|\+00:00)$")
METRICS = {
    "window_submit_gap_max_us": ("submit", max, 0.001, "max_window_submit_gap_ms"),
    "window_callback_gap_max_us": ("callback", max, 0.001, "max_window_callback_gap_ms"),
    "window_callback_max_us": ("execution", max, 0.001, "max_callback_duration_ms"),
    "window_queue_min": ("queue", min, 1.0, "min_window_queue"),
}
STATE_FIELDS = (
    ("lifetime_silence_blocks", "silence"),
    ("reports", "reports"), ("valid_windows", "valid"),
    ("active_silence_blocks", "active_silence"),
    ("active_put_failures", "active_put"),
    ("excluded_silence_blocks", "excluded_silence"),
    ("startup_silence_blocks", "startup_silence"),
    ("unclassified_silence_blocks", "unclassified_silence"),
)


class InputError(Exception):
    pass


def _int(value, minimum=0):
    return type(value) is int and minimum <= value < (1 << 64)


def _r3(value):
    result = round(float(value), 3)
    return 0.0 if result == 0 else result


def _wall_ns(text):
    match = WALL_RE.fullmatch(text) if isinstance(text, str) else None
    if not match:
        raise InputError("malformed_live_samples")
    y, mo, d, h, mi, s, frac, _zone = match.groups()
    try:
        datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), tzinfo=timezone.utc)
    except ValueError as exc:
        raise InputError("malformed_live_samples") from exc
    sec = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(s), 0, 0, 0))
    return sec * 1_000_000_000 + (int(frac.ljust(9, "0")) if frac else 0)


def _records(path, missing, bad):
    try:
        if not path.is_file():
            raise InputError(missing)
        with path.open("r", encoding="utf-8") as handle:
            for raw in handle:
                if raw.strip():
                    try:
                        row = json.loads(raw)
                    except (ValueError, RecursionError) as exc:
                        raise InputError(bad) from exc
                    if not isinstance(row, dict):
                        raise InputError(bad)
                    yield row
    except InputError:
        raise
    except (OSError, UnicodeError) as exc:
        raise InputError(bad) from exc


def load_alignment(path):
    offsets, prev_mono, prev_wall = [], None, None
    for row in _records(path, "missing_live_samples", "malformed_live_samples"):
        wall, mono = _wall_ns(row.get("wall_utc")), row.get("mono_ns")
        if not _int(mono):
            raise InputError("malformed_live_samples")
        if prev_mono is not None and (mono <= prev_mono or wall < prev_wall):
            raise InputError("clock_jump")
        offsets.append(wall - mono)
        prev_mono, prev_wall = mono, wall
    if len(offsets) < 2:
        raise InputError("alignment_uncertain")
    offsets.sort()
    middle = len(offsets) // 2
    median = (offsets[middle] if len(offsets) % 2
              else (offsets[middle - 1] + offsets[middle]) // 2)
    spread = offsets[-1] - offsets[0]
    if spread > MAX_OFFSET_SPREAD_NS:
        raise InputError("alignment_uncertain")
    return median, spread, len(offsets)


def _pitch_row(row):
    seq = row.get("seq")
    mono = row.get("mono_ns") if "mono_ns" in row else row.get("monotonic_ns")
    rej = row.get("rej") if "rej" in row else row.get("rejected")
    tick, phase = row.get("tick"), row.get("phase")
    paused, score = row.get("paused"), row.get("score")
    good_score = isinstance(score, (list, tuple)) and len(score) == 2 and all(
        _int(v) for v in score)
    if (not _int(seq) or not _int(mono) or not _int(rej) or not _int(tick)
            or not _int(phase) or not _int(paused) or paused > 1 or not good_score):
        raise InputError("malformed_pitch_stream")
    return seq, mono, rej, tick, phase, paused, tuple(score)


def load_runs(path, offset_ns):
    runs, current, prev = [], None, None
    rows_seen = publications = intervals = 0
    for row in _records(path, "missing_pitch_stream", "malformed_pitch_stream"):
        rows_seen += 1
        cur = _pitch_row(row)
        seq, mono, rej, tick, phase, paused, score = cur
        if prev and mono < prev[1]:
            raise InputError("pitch_clock_reset")
        if phase == ACTIVE_PHASE and paused == 0:
            publications += 1
            joined = False
            if current is not None and prev is not None:
                pseq, pmono, prej, ptick, _, _, pscore = prev
                joined = (seq == pseq + 1 and rej == prej and mono > pmono
                          and mono - pmono <= MAX_HOLE_NS
                          and tick >= ptick and score == pscore)
            if joined:
                current["end"] = mono
                intervals += 1
            else:
                if current is not None:
                    runs.append(current)
                current = {"start": mono, "end": mono}
        elif current is not None:
            runs.append(current)
            current = None
        prev = cur
    if rows_seen == 0:
        raise InputError("empty_pitch_stream")
    if current is not None:
        runs.append(current)
    wall_runs = sorted(({"start": run["start"] + offset_ns,
                         "end": run["end"] + offset_ns} for run in runs),
                       key=lambda run: run["start"])
    starts = [run["start"] for run in wall_runs]
    total_ns = sum(run["end"] - run["start"] for run in wall_runs)
    return wall_runs, starts, publications, intervals, total_ns


def _run_at(runs, starts, when):
    index = bisect.bisect_right(starts, when) - 1
    if index < 0 or when > runs[index]["end"]:
        return None
    if index > 0 and when <= runs[index - 1]["end"]:
        return None
    return index


def _new_state():
    return {
        "elapsed": 0, "silence": 0, "put": 0, "wall": None, "report": False,
        "reports": 0, "valid": 0, "active_silence": 0, "active_put": 0,
        "excluded_silence": 0, "startup_silence": 0,
        "unclassified_silence": 0, "submit": None, "callback": None,
        "queue": None, "execution": None, "missing": set(),
    }


def _audio_windows(root, runs, starts, first_start):
    header, streams = None, {}
    for row in _records(root / "runtime.jsonl", "missing_runtime", "malformed_runtime"):
        kind = row.get("type")
        if header is None:
            if (kind != "session" or not _int(row.get("version")) or row["version"] != 1
                    or not _int(row.get("steady_anchor_us"))
                    or not _int(row.get("unix_anchor_us"), 1)):
                raise InputError("malformed_runtime_session")
            header = row["unix_anchor_us"]
            continue
        if kind == "session":
            raise InputError("multiple_runtime_sessions")
        if not isinstance(kind, str):
            raise InputError("malformed_runtime")
        if kind != "audio":
            continue
        sid, elapsed = row.get("id"), row.get("elapsed_us")
        silence, put = row.get("silence_blocks"), row.get("put_failures")
        closed = row.get("closed", 0)
        if not _int(closed) or closed > 1:
            raise InputError("malformed_runtime_audio")
        if (not _int(sid) or not _int(elapsed) or not _int(silence)
                or not _int(put)):
            raise InputError("malformed_runtime_audio")
        present = {key: row[key] for key in METRICS if key in row}
        if not all(_int(value) for value in present.values()):
            raise InputError("malformed_runtime_audio")
        if sid not in streams:
            streams[sid] = _new_state()
        state = streams[sid]
        if ((state["report"] and elapsed <= state["elapsed"])
                or silence < state["silence"] or put < state["put"]
                or (state.get("closed") and not closed)):
            raise InputError("runtime_reset")
        dt_us, d_silence, d_put = (elapsed - state["elapsed"],
                                   silence - state["silence"], put - state["put"])
        current_wall = (header + elapsed) * 1000
        valid = False
        # The reporter retains closed drivers until shutdown. Include the
        # final delta at close, then ignore repeated snapshots of that probe.
        if state["report"] and not state.get("closed") and 0 < dt_us <= MAX_WINDOW_US:
            first = _run_at(runs, starts, state["wall"])
            last = _run_at(runs, starts, current_wall)
            valid = first is not None and first == last
        if valid:
            state["valid"] += 1
            state["active_silence"] += d_silence
            state["active_put"] += d_put
            # Keep one interval so the aggregate maxima cannot be mistaken
            # for gaps that coincided with the largest observed dropout.
            if d_silence > state.get("worst", {}).get("silence_blocks", 0):
                worst = {"start_us": state["elapsed"], "end_us": elapsed,
                         "silence_blocks": d_silence, "put_failures": d_put}
                for key, (_, _, scale, name) in METRICS.items():
                    value = present.get(key)
                    worst[name] = value if value is None or scale == 1 else _r3(value * scale)
                state["worst"] = worst
            for key, (short, reducer, _scale, _name) in METRICS.items():
                if key in present:
                    old = state[short]
                    state[short] = (present[key] if old is None
                                    else reducer(old, present[key]))
                else:
                    state["missing"].add(key)
        else:
            state["excluded_silence"] += d_silence
            if first_start is not None and current_wall <= first_start:
                state["startup_silence"] += d_silence
            else:
                state["unclassified_silence"] += d_silence
        state.update({"reports": state["reports"] + 1, "elapsed": elapsed,
                      "silence": silence, "put": put, "wall": current_wall,
                      "report": True, "closed": closed})
    if header is None:
        raise InputError("missing_runtime")
    if not streams:
        raise InputError("missing_audio_records")
    return streams


def analyze(session_dir):
    root = Path(session_dir)
    if not root.is_dir():
        raise InputError("missing_session_dir")
    offset_ns, spread_ns, pairs = load_alignment(root / "live-samples.jsonl")
    runs, starts, pubs, intervals, total_ns = load_runs(
        root / "pitch-stream.jsonl", offset_ns)
    streams = _audio_windows(root, runs, starts, runs[0]["start"] if runs else None)
    states = [streams[sid] for sid in sorted(streams)]
    out_streams = {}
    for sid in sorted(streams):
        state = streams[sid]
        item = {name: state[key] for name, key in STATE_FIELDS}
        item["worst_silence_window"] = state.get("worst")
        for key, (short, _reducer, scale, name) in METRICS.items():
            item[name] = (None if state["valid"] == 0 or key in state["missing"]
                          else state[short] if scale == 1.0
                          else _r3(state[short] * scale))
        out_streams[str(sid)] = item
    total_valid = sum(state["valid"] for state in states)
    totals = {name: sum(state[key] for state in states)
              for name, key in STATE_FIELDS}
    totals["streams"] = len(states)
    for _, (_, reducer, _, name) in METRICS.items():
        values = [s[name] for s in out_streams.values() if s["valid_windows"]]
        totals[name] = reducer(values) if values and None not in values else None
    report = {
        "ok": total_valid > 0,
        "physical_sound_measured": False,
        "alignment": {"valid": True, "paired_samples": pairs,
                      "offset_spread_ms": _r3(spread_ns / 1_000_000.0)},
        "active": {"runs": len(runs), "publications": pubs,
                   "intervals": intervals, "duration_s": _r3(total_ns / 1e9)},
        "streams": out_streams,
        "totals": totals,
    }
    if total_valid == 0:
        report["error"] = "no_valid_windows"
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="restreet-audio-windows.py")
    parser.add_argument("--session-dir", required=True)
    args = parser.parse_args(argv)
    try:
        report = analyze(args.session_dir)
    except InputError as exc:
        report = {"ok": False, "error": str(exc)}
    print(json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
