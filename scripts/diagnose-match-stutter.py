#!/usr/bin/env python3
"""Offline match-stutter analyzer for ReStreet macOS logs and traces.

Reads existing game/console logs, runtime diagnostics JSONL, pitch JSONL,
live-samples JSONL and guest-perf CSV. It never launches the game, never reads
capture images or user profiles, and separates five diagnostic axes instead of
conflating simulation, presentation, capture, audio and scheduling signals.
"""

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys

SCHEMA_VERSION = 1
ACTIVE_PHASE = 12

FENCE_WAIT_REASONS = {
    0: "Other",
    1: "Resolve",
    2: "Memexport",
    3: "FrameReuse",
    4: "ResourceReuse",
    5: "Occlusion",
    6: "OutputDescriptors",
    7: "IntermediateImage",
    8: "PaintPipeline",
    9: "AcquireImage",
}

AUDIO_COUNTERS = (
    "submitted", "consumed", "silence_blocks", "silent_pcm_blocks",
    "nonzero_repeated_lag1", "nonzero_repeated_lag4", "pcm_samples",
    "pcm_nonfinite_samples", "pcm_out_of_range_samples", "callbacks",
)
AUDIO_LATCHED_COUNTERS = (
    "submit_gap_max_us", "callback_gap_max_us", "callback_max_us",
    "queue_depth", "queue_max", "device_frames", "device_rate",
)
AUDIO_REQUIRED_FIELDS = AUDIO_COUNTERS + AUDIO_LATCHED_COUNTERS
THREAD_FIELDS = ("submitted", "consumed", "silence_blocks", "silent_pcm_blocks",
                 "nonzero_repeated_lag1", "nonzero_repeated_lag4",
                 "pcm_samples", "pcm_nonfinite_samples",
                 "pcm_out_of_range_samples")

LOG_TS_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\]")
FRAME_CADENCE_RE = re.compile(
    r"VulkanFrameCadence: seconds=([\d.]+) presents=(\d+) repeated=(\d+) "
    r"skipped=(\d+) new_frame_ms median=([\d.]+) p95=([\d.]+) max=([\d.]+)")
PRESENT_TIMING_RE = re.compile(
    r"VulkanPresentTiming: calls=(\d+) timeouts=(\d+)")
SWAPCHAIN_RE = re.compile(
    r"Created (\d+) swapchain images with size \((\d+), (\d+)\)")
CAL_DEBUG_RE = re.compile(
    r"(?<![A-Za-z0-9])(CAL46|CAL24|CAL8|CALU|CAL2)(?![A-Za-z0-9])")
RESOLVE_WAIT_RE = re.compile(
    r"Vulkan resolve wait: key=([0-9A-Fa-f]{16}) calls=(\d+) wait=([\d.]+)ms")
THERMAL_STATE_VALUES = ("nominal", "fair", "serious", "critical")
HOST_HEALTH_VM_COUNTERS = (
    "compressions", "decompressions", "swapins", "swapouts", "pageouts",
)
PRI_RE = re.compile(r"^(\d+)")
PATH_TOKEN_RE = re.compile(
    r"(?:/Users/|/home/|/private/|/var/folders/|/Volumes/|/tmp/)"
    r"[^\s\"'<>()\[\],;]*")


def _round(value, digits=3):
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return value
    if not math.isfinite(value):
        return None
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0 else rounded


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    index = int((len(ordered) - 1) * fraction)
    return ordered[index]


def _numeric_stats(values):
    clean = [float(v) for v in values
             if isinstance(v, (int, float)) and not isinstance(v, bool)
             and math.isfinite(v)]
    if not clean:
        return {"count": 0, "min": None, "median": None, "mean": None, "max": None}
    return {
        "count": len(clean),
        "min": _round(min(clean)),
        "median": _round(statistics.median(clean)),
        "mean": _round(statistics.mean(clean)),
        "max": _round(max(clean)),
    }


def _dt_stats(values):
    if not values:
        return {"min": None, "p50": None, "p90": None, "p95": None,
                "p99": None, "max": None}
    ordered = sorted(float(v) for v in values)
    return {
        "min": _round(ordered[0]),
        "p50": _round(percentile(ordered, 0.50)),
        "p90": _round(percentile(ordered, 0.90)),
        "p95": _round(percentile(ordered, 0.95)),
        "p99": _round(percentile(ordered, 0.99)),
        "max": _round(ordered[-1]),
    }


def _source_label(path, keep_paths):
    if path is None:
        return None
    return str(path) if keep_paths else Path(path).name


def _parse_ps_time(text):
    if not isinstance(text, str):
        return None
    value = text.strip()
    if not value:
        return None
    days = 0
    if "-" in value:
        day_text, rest = value.split("-", 1)
        try:
            days = int(day_text)
        except ValueError:
            return None
        value = rest
    parts = value.split(":")
    try:
        if len(parts) == 2:
            hours = 0
            minutes = int(parts[0])
            seconds = float(parts[1])
        elif len(parts) == 3:
            hours = int(parts[0])
            minutes = int(parts[1])
            seconds = float(parts[2])
        else:
            return None
    except ValueError:
        return None
    if (minutes < 0 or hours < 0 or seconds < 0 or not math.isfinite(seconds)
            or minutes >= 60):
        return None
    return days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds


def _parse_log_timestamp(text):
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    return None


def _parse_wall_utc_ns(text):
    if not isinstance(text, str) or not text:
        return None
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(round(parsed.timestamp() * 1_000_000_000))


def _read_jsonl_tolerant(path):
    raw = Path(path).read_bytes()
    lines = raw.splitlines()
    rows = []
    truncated = False
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            if index == len(lines) - 1 and not raw.endswith(b"\n"):
                truncated = True
                continue
            raise ValueError(
                "invalid JSON at line {} of {}".format(index + 1, Path(path).name))
    return rows, truncated


def _redact_string(value):
    def replace(match):
        token = match.group(0).rstrip("/")
        base = os.path.basename(token)
        return base or token
    return PATH_TOKEN_RE.sub(replace, value)


def _sanitize_paths(value, keep_paths):
    if keep_paths:
        return value
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, list):
        return [_sanitize_paths(item, keep_paths) for item in value]
    if isinstance(value, dict):
        return {key: _sanitize_paths(item, keep_paths)
                for key, item in value.items()}
    return value


# ---------------------------------------------------------------------------
# Game log and console log parsing
# ---------------------------------------------------------------------------

def parse_game_log(path, keep_paths=False):
    lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    first_epoch = None
    last_epoch = None
    timestamps_seen = 0
    audio_endpoint = None
    pipeline_epochs = []
    pipeline_total = 0
    cadence_raw = []
    present_calls = 0
    present_timeouts = 0
    present_lines = 0
    capture = {"enabled": 0, "paused": 0, "ok": 0, "failed": 0,
               "enabled_epoch_s": None}
    online_line_count = 0
    wsa_epochs = []
    ntcreatefile_failed = 0
    queue_callback_failed = 0
    resolve_wait_totals = {}

    for line in lines:
        match = LOG_TS_RE.match(line)
        line_epoch = None
        if match:
            line_epoch = _parse_log_timestamp(match.group(1))
            if line_epoch is not None:
                timestamps_seen += 1
                if first_epoch is None:
                    first_epoch = line_epoch
                last_epoch = line_epoch

        if "audio endpoint" in line and audio_endpoint is None:
            start = line.find("audio endpoint")
            audio_endpoint = line[start:].strip()

        if "Creating graphics pipeline state" in line:
            pipeline_total += 1
            if line_epoch is not None:
                pipeline_epochs.append(line_epoch)

        if "VulkanFrameCadence:" in line:
            cadence_match = FRAME_CADENCE_RE.search(line)
            if cadence_match:
                cadence_raw.append((line_epoch, cadence_match))

        if "VulkanPresentTiming:" in line:
            present_match = PRESENT_TIMING_RE.search(line)
            if present_match:
                present_lines += 1
                present_calls += int(present_match.group(1))
                present_timeouts += int(present_match.group(2))

        if "Vulkan resolve wait:" in line:
            resolve_match = RESOLVE_WAIT_RE.search(line)
            if resolve_match:
                try:
                    key_int = int(resolve_match.group(1), 16)
                    wait_calls = int(resolve_match.group(2))
                    wait_ms = float(resolve_match.group(3))
                except ValueError:
                    wait_ms = None
                if wait_ms is not None and math.isfinite(wait_ms):
                    entry = resolve_wait_totals.setdefault(key_int, {
                        "reports": 0,
                        "calls": 0,
                        "total_wait_ms": 0.0,
                        "max_report_wait_ms": 0.0,
                    })
                    entry["reports"] += 1
                    entry["calls"] += wait_calls
                    entry["total_wait_ms"] += wait_ms
                    entry["max_report_wait_ms"] = max(
                        entry["max_report_wait_ms"], wait_ms)

        if "Frame capture:" in line:
            if "Frame capture: enabled" in line:
                capture["enabled"] += 1
                if line_epoch is not None and capture["enabled_epoch_s"] is None:
                    capture["enabled_epoch_s"] = line_epoch
            elif "Frame capture: paused" in line:
                capture["paused"] += 1
            elif "Frame capture: latest frame" in line:
                if "failed after" in line or " failed" in line:
                    capture["failed"] += 1
                else:
                    capture["ok"] += 1

        if "[ONLINE]" in line:
            online_line_count += 1
            if "WSAWaitForMultipleEvents" in line and line_epoch is not None:
                wsa_epochs.append(line_epoch)

        if "[NtCreateFile] FAILED" in line:
            ntcreatefile_failed += 1
        if "QueueUserCallback: signal delivery failed" in line:
            queue_callback_failed += 1

    duration_s = None
    if first_epoch is not None and last_epoch is not None:
        duration_s = _round(max(0.0, last_epoch - first_epoch))

    pipeline_timestamps_s = []
    after_30s = 0
    after_60s = 0
    buckets = Counter()
    if first_epoch is not None:
        for epoch in pipeline_epochs:
            rel = max(0.0, epoch - first_epoch)
            pipeline_timestamps_s.append(_round(rel))
            if rel >= 30.0:
                after_30s += 1
            if rel >= 60.0:
                after_60s += 1
            buckets[int(rel // 30.0)] += 1
    bursts_30s = [
        {"start_s": index * 30, "end_s": (index + 1) * 30, "count": count}
        for index, count in sorted(buckets.items())
    ]
    pipeline = {
        "total": pipeline_total,
        "after_30s": after_30s,
        "after_60s": after_60s,
        "bursts_30s": bursts_30s,
        "max_burst_30s": max(buckets.values()) if buckets else 0,
        "timestamps_s": pipeline_timestamps_s,
        "alignment_valid": False,
        "during_active_gameplay_phase12": None,
        "pre_match": None,
        "after_active_gameplay": None,
        "alignment_note": "unmeasured: requires pitch phase timeline and live-samples wall-mono offset",
    }

    cadence_windows = []
    for line_epoch, cadence_match in cadence_raw:
        seconds, presents, repeated, skipped, median_ms, p95_ms, max_ms = (
            cadence_match.groups())
        window_s = float(seconds)
        presents_i = int(presents)
        repeated_i = int(repeated)
        if window_s <= 0:
            continue
        window = {
            "elapsed_s": (_round(line_epoch - first_epoch)
                          if line_epoch is not None and first_epoch is not None
                          else None),
            "window_s": _round(window_s),
            "presents": presents_i,
            "repeated": repeated_i,
            "skipped": int(skipped),
            "host_presents_per_s": _round(presents_i / window_s),
            "observed_new_outputs_per_s": _round(
                (presents_i - repeated_i) / window_s),
            "new_frame_gap_median_ms": _round(float(median_ms)),
            "new_frame_gap_p95_ms": _round(float(p95_ms)),
            "new_frame_gap_max_ms": _round(float(max_ms)),
        }
        cadence_windows.append(window)
    total_cadence_s = sum(window["window_s"] for window in cadence_windows)
    total_presents = sum(window["presents"] for window in cadence_windows)
    total_repeated = sum(window["repeated"] for window in cadence_windows)
    total_skipped = sum(window["skipped"] for window in cadence_windows)
    frame_cadence = {
        "windows": cadence_windows,
        "window_count": len(cadence_windows),
        "total_seconds": _round(total_cadence_s),
        "total_presents": total_presents,
        "total_repeated": total_repeated,
        "total_skipped": total_skipped,
        "host_presents_per_s": (
            _round(total_presents / total_cadence_s) if total_cadence_s > 0 else None),
        "observed_new_outputs_per_s": (
            _round((total_presents - total_repeated) / total_cadence_s)
            if total_cadence_s > 0 else None),
        "new_frame_gap_max_ms": (
            max((window["new_frame_gap_max_ms"] for window in cadence_windows))
            if cadence_windows else None),
        "new_frame_gap_median_ms": (
            _round(statistics.median(
                window["new_frame_gap_median_ms"] for window in cadence_windows))
            if cadence_windows else None),
    }

    wsa_rate = None
    if duration_s is not None and duration_s > 0:
        wsa_rate = _round(len(wsa_epochs) / duration_s)
    wsa_max_gap_ms = None
    if len(wsa_epochs) >= 2:
        wsa_max_gap_ms = _round(max(
            (b - a) * 1000.0 for a, b in zip(wsa_epochs, wsa_epochs[1:])))
    online = {
        "online_line_count": online_line_count,
        "wsa_wait_count": len(wsa_epochs),
        "wsa_wait_rate_per_s": wsa_rate,
        "wsa_wait_max_gap_ms": wsa_max_gap_ms,
    }

    resolve_wait_keys = []
    for key_int, entry in resolve_wait_totals.items():
        address = key_int >> 32
        length = key_int & 0xFFFFFFFF
        reports = entry["reports"]
        calls = entry["calls"]
        resolve_wait_keys.append({
            "key": "{:016X}".format(key_int),
            "address": "0x{:08X}".format(address),
            "length": length,
            "length_mib": _round(length / (1024.0 * 1024.0)),
            "reports": reports,
            "calls": calls,
            "total_wait_ms": _round(entry["total_wait_ms"]),
            "mean_wait_ms": (
                _round(entry["total_wait_ms"] / calls) if calls > 0 else None),
            "max_report_wait_ms": _round(entry["max_report_wait_ms"]),
            "_raw_total_wait_ms": entry["total_wait_ms"],
        })
    resolve_wait_keys.sort(
        key=lambda item: (-item["_raw_total_wait_ms"], item["key"]))
    for item in resolve_wait_keys:
        item.pop("_raw_total_wait_ms", None)
    resolve_waits_summary = {
        "present": bool(resolve_wait_keys),
        "total_reports": sum(item["reports"] for item in resolve_wait_keys),
        "total_calls": sum(item["calls"] for item in resolve_wait_keys),
        "total_wait_ms": _round(sum(
            entry["total_wait_ms"]
            for entry in resolve_wait_totals.values())),
        "top_keys": resolve_wait_keys[:16],
    }

    return {
        "source": _source_label(path, keep_paths),
        "line_count": len(lines),
        "timestamped_lines": timestamps_seen,
        "duration_s": duration_s,
        "first_timestamp_epoch_s": first_epoch,
        "audio_endpoint": audio_endpoint,
        "pipeline_creation": pipeline,
        "frame_cadence": frame_cadence,
        "present_timing": {
            "lines": present_lines,
            "calls": present_calls,
            "timeouts": present_timeouts,
        },
        "frame_capture": capture,
        "online_log": online,
        "resolve_waits": resolve_waits_summary,
        "ntcreatefile_failed_count": ntcreatefile_failed,
        "queue_user_callback_failed_count": queue_callback_failed,
    }


def parse_console_log(path, keep_paths=False):
    lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    swapchain_events = []
    mvk_warn = 0
    mvk_error = 0
    cal_tokens = Counter()
    cal_count = 0
    for line in lines:
        swap_match = SWAPCHAIN_RE.search(line)
        if swap_match:
            swapchain_events.append({
                "images": int(swap_match.group(1)),
                "width": int(swap_match.group(2)),
                "height": int(swap_match.group(3)),
            })
        mvk_warn += line.count("mvk-warn")
        mvk_error += line.count("mvk-error")
        for token in CAL_DEBUG_RE.findall(line):
            cal_count += 1
            cal_tokens[token] += 1
    return {
        "source": _source_label(path, keep_paths),
        "line_count": len(lines),
        "swapchain_lines": len(swapchain_events),
        "swapchain_recreations": max(0, len(swapchain_events) - 1),
        "swapchain_events": swapchain_events,
        "swapchain_sizes": sorted({
            "{}x{}".format(event["width"], event["height"])
            for event in swapchain_events
        }),
        "mvk_warn_count": mvk_warn,
        "mvk_error_count": mvk_error,
        "cal_debug_count": cal_count,
        "cal_debug_tokens": dict(sorted(cal_tokens.items())),
    }


# ---------------------------------------------------------------------------
# runtime.jsonl parsing
# ---------------------------------------------------------------------------

def parse_runtime_jsonl(path, keep_paths=False):
    rows, truncated = _read_jsonl_tolerant(path)
    if not rows or not isinstance(rows[0], dict) or rows[0].get("type") != "session":
        raise ValueError("runtime JSONL is missing its session header")
    meta = rows[0]
    if meta.get("version") not in (None, 1):
        raise ValueError("unsupported runtime diagnostics session version")

    previous = {}
    clients = {}
    stages = {}
    stage_event_counts = Counter()
    fence_reasons = {}
    point_counts = Counter()
    present_keys = set()
    present_total = 0
    present_with_key = 0
    repeated_presents = 0
    frame_summary_reports = 0
    dropped_points = None
    thread_rows = defaultdict(list)
    thread_status_rows = []
    record_counts = Counter()

    for row in rows[1:]:
        if not isinstance(row, dict):
            continue
        kind = row.get("type")
        record_counts[kind] += 1
        if kind == "audio":
            client = row.get("id", 0)
            elapsed_us = row.get("elapsed_us")
            if not isinstance(elapsed_us, (int, float)) or elapsed_us < 0:
                raise ValueError("audio record has invalid elapsed_us")
            before = previous.get(client)
            if before is None:
                before = {"elapsed_us": 0}
            window_s = (elapsed_us - before.get("elapsed_us", 0)) / 1_000_000.0
            if window_s < 0:
                raise ValueError("audio client timestamps regressed")
            deltas = {}
            for key in AUDIO_COUNTERS:
                old = before.get(key, 0)
                new = row.get(key, 0)
                if not isinstance(old, (int, float)) or not isinstance(new, (int, float)):
                    raise ValueError("audio record has non-numeric counter")
                delta = new - old
                if delta < 0:
                    raise ValueError("audio client counters regressed")
                deltas[key] = int(delta)
            total_audio = deltas["consumed"] + deltas["silence_blocks"]
            window = {
                "elapsed_s": _round(elapsed_us / 1_000_000.0),
                "window_s": _round(window_s),
                "submitted_blocks": deltas["submitted"],
                "consumed_blocks": deltas["consumed"],
                "silence_blocks": deltas["silence_blocks"],
                "silent_pcm_blocks": deltas["silent_pcm_blocks"],
                "nonzero_repeated_lag1": deltas["nonzero_repeated_lag1"],
                "nonzero_repeated_lag4": deltas["nonzero_repeated_lag4"],
                "pcm_samples": deltas["pcm_samples"],
                "pcm_nonfinite_samples": deltas["pcm_nonfinite_samples"],
                "pcm_out_of_range_samples": deltas["pcm_out_of_range_samples"],
                "callbacks": deltas["callbacks"],
                "submitted_blocks_per_s": (
                    _round(deltas["submitted"] / window_s)
                    if window_s > 0 else None),
                "consumed_blocks_per_s": (
                    _round(deltas["consumed"] / window_s)
                    if window_s > 0 else None),
                "inserted_silence_fraction": (
                    _round(deltas["silence_blocks"] / total_audio, 9)
                    if total_audio > 0 else None),
                "submit_gap_max_ms": (
                    _round(row.get("submit_gap_max_us") / 1000.0)
                    if isinstance(row.get("submit_gap_max_us"), (int, float)) else None),
                "callback_gap_max_ms": (
                    _round(row.get("callback_gap_max_us") / 1000.0)
                    if isinstance(row.get("callback_gap_max_us"), (int, float)) else None),
                "callback_max_ms": (
                    _round(row.get("callback_max_us") / 1000.0)
                    if isinstance(row.get("callback_max_us"), (int, float)) else None),
                "queue_depth": row.get("queue_depth"),
                "queue_max": row.get("queue_max"),
            }
            # Older traces have cumulative maxima only. Leave new fields
            # absent there so an unmeasured gap cannot be mistaken for zero.
            for key in ("window_submit_gap_max_us", "window_callback_gap_max_us",
                        "window_callback_max_us", "window_queue_min", "window_queue_max",
                        "window_submit_gaps_gt_21ms", "window_submit_gaps_gt_42ms",
                        "window_callback_gaps_gt_42ms"):
                if key in row:
                    if type(row[key]) is not int or row[key] < 0:
                        raise ValueError("invalid audio window counter")
                    window[key] = row[key]
            entry = clients.setdefault(client, {
                "id": client,
                "windows": [],
                "last": None,
                "fields_seen": set(),
            })
            entry["windows"].append(window)
            entry["last"] = row
            entry["fields_seen"].update(row.keys())
            previous[client] = row
        elif kind == "stage_summary":
            stage = row.get("stage")
            if isinstance(stage, str):
                item = dict(row)
                item.pop("type", None)
                item["total_ms"] = _round(row.get("total_us", 0) / 1000.0)
                item["max_ms"] = _round(row.get("max_us", 0) / 1000.0)
                item["cpu_ms"] = _round(row.get("cpu_us", 0) / 1000.0)
                stages[stage] = item
        elif kind == "stage_event":
            stage = row.get("stage")
            stage_event_counts[stage] += 1
            start_us = row.get("start_us")
            end_us = row.get("end_us")
            duration_us = row.get("duration_us")
            if (isinstance(start_us, (int, float)) and isinstance(end_us, (int, float))
                    and isinstance(duration_us, (int, float))
                    and start_us <= end_us and duration_us == end_us - start_us):
                duration = int(duration_us)
            elif (isinstance(start_us, (int, float)) and isinstance(end_us, (int, float))
                  and end_us >= start_us):
                duration = int(end_us - start_us)
            else:
                duration = int(duration_us) if isinstance(duration_us, (int, float)) else 0
            if stage == "fence_wait":
                raw_key = row.get("key2", 0)
                try:
                    key2 = int(raw_key)
                except (TypeError, ValueError):
                    key2 = 0
                entry = fence_reasons.setdefault(key2, {
                    "key2": key2,
                    "reason": FENCE_WAIT_REASONS.get(key2, "Unknown_{}".format(key2)),
                    "count": 0, "total_us": 0, "max_us": 0, "cpu_us": 0,
                })
                entry["count"] += 1
                entry["total_us"] += duration
                entry["max_us"] = max(entry["max_us"], duration)
                cpu_us = row.get("cpu_us", 0)
                if isinstance(cpu_us, (int, float)):
                    entry["cpu_us"] += int(cpu_us)
        elif kind == "frame_point":
            point = row.get("point")
            point_counts[point] += 1
            if point == "present_queued":
                present_total += 1
                key = row.get("key1", 0)
                if key:
                    present_with_key += 1
                    if key in present_keys:
                        repeated_presents += 1
                    else:
                        present_keys.add(key)
        elif kind == "frame_summary":
            frame_summary_reports += 1
            value = row.get("dropped_points")
            if isinstance(value, (int, float)):
                dropped_points = int(value)
        elif kind == "thread_cpu":
            thread_id = row.get("thread_id")
            if thread_id is not None:
                thread_rows[thread_id].append(row)
        elif kind == "thread_cpu_status":
            thread_status_rows.append(row)

    client_list = []
    aggregate = {
        "clients": 0, "window_count": 0,
        "silence_blocks": 0, "consumed_blocks": 0, "submitted_blocks": 0,
        "silent_pcm_blocks": 0, "nonzero_repeated_lag1": 0,
        "nonzero_repeated_lag4": 0, "pcm_samples": 0,
        "pcm_nonfinite_samples": 0, "pcm_out_of_range_samples": 0,
        "windows_with_silence_blocks_gt_0": 0,
        "windows_with_submitted_blocks_per_s_lt_175": 0,
        "submit_gap_max_ms": None, "callback_gap_max_ms": None,
        "callback_max_ms": None, "missing_counters": [],
    }
    missing_union = set()
    for client in sorted(clients, key=lambda value: str(value)):
        entry = clients[client]
        last = entry["last"]
        windows = entry["windows"]
        missing = sorted(
            field for field in AUDIO_REQUIRED_FIELDS
            if field not in entry["fields_seen"])
        missing_union.update(missing)
        total_audio = last.get("consumed", 0) + last.get("silence_blocks", 0)
        silence_fraction = (
            _round(last.get("silence_blocks", 0) / total_audio, 9)
            if total_audio else None)
        submit_gap_ms = (
            _round(last.get("submit_gap_max_us", 0) / 1000.0)
            if isinstance(last.get("submit_gap_max_us"), (int, float)) else None)
        callback_gap_ms = (
            _round(last.get("callback_gap_max_us", 0) / 1000.0)
            if isinstance(last.get("callback_gap_max_us"), (int, float)) else None)
        callback_max_ms = (
            _round(last.get("callback_max_us", 0) / 1000.0)
            if isinstance(last.get("callback_max_us"), (int, float)) else None)
        device_frames = last.get("device_frames")
        device_rate = last.get("device_rate")
        nominal_chunk_ms = (
            _round(device_frames * 1000.0 / device_rate)
            if isinstance(device_frames, (int, float))
            and isinstance(device_rate, (int, float)) and device_rate else None)
        rates_below = [
            w for w in windows
            if w["submitted_blocks_per_s"] is not None
            and w["submitted_blocks_per_s"] < 175.0
        ]
        windows_with_silence = [
            w for w in windows if w["silence_blocks"] > 0]
        cumulative = {
            "submitted": last.get("submitted"),
            "consumed": last.get("consumed"),
            "silence_blocks": last.get("silence_blocks"),
            "silent_pcm_blocks": last.get("silent_pcm_blocks"),
            "nonzero_repeated_lag1": last.get("nonzero_repeated_lag1"),
            "nonzero_repeated_lag4": last.get("nonzero_repeated_lag4"),
            "pcm_samples": last.get("pcm_samples"),
            "pcm_nonfinite_samples": last.get("pcm_nonfinite_samples"),
            "pcm_out_of_range_samples": last.get("pcm_out_of_range_samples"),
            "submit_gap_max_us": last.get("submit_gap_max_us"),
            "callback_gap_max_us": last.get("callback_gap_max_us"),
            "callback_max_us": last.get("callback_max_us"),
            "queue_depth": last.get("queue_depth"),
            "queue_max": last.get("queue_max"),
            "device_frames": device_frames,
            "device_rate": device_rate,
        }
        summary = {
            "submitted_blocks": last.get("submitted"),
            "consumed_blocks": last.get("consumed"),
            "silence_blocks": last.get("silence_blocks"),
            "inserted_silence_fraction": silence_fraction,
            "silent_pcm_blocks": last.get("silent_pcm_blocks"),
            "nonzero_repeated_lag1": last.get("nonzero_repeated_lag1"),
            "nonzero_repeated_lag4": last.get("nonzero_repeated_lag4"),
            "pcm_samples": last.get("pcm_samples"),
            "pcm_nonfinite_samples": last.get("pcm_nonfinite_samples"),
            "pcm_out_of_range_samples": last.get("pcm_out_of_range_samples"),
            "submit_gap_max_ms": submit_gap_ms,
            "callback_gap_max_ms": callback_gap_ms,
            "callback_max_ms": callback_max_ms,
            "queue_depth": last.get("queue_depth"),
            "queue_max": last.get("queue_max"),
            "device_frames": device_frames,
            "device_rate": device_rate,
            "nominal_device_chunk_ms": nominal_chunk_ms,
            "windows": len(windows),
            "windows_with_silence_blocks_gt_0": len(windows_with_silence),
            "windows_with_submitted_blocks_per_s_lt_175": len(rates_below),
            "min_submitted_blocks_per_s": (
                min((w["submitted_blocks_per_s"] for w in windows
                     if w["submitted_blocks_per_s"] is not None), default=None)),
            "min_consumed_blocks_per_s": (
                min((w["consumed_blocks_per_s"] for w in windows
                     if w["consumed_blocks_per_s"] is not None), default=None)),
            "missing_counters": missing,
        }
        client_list.append({
            "id": client,
            "stream_channels": last.get("stream_channels"),
            "device_channels": last.get("device_channels"),
            "device_rate": device_rate,
            "device_frames": device_frames,
            "windows": windows,
            "cumulative": cumulative,
            "summary": summary,
        })
        aggregate["clients"] += 1
        aggregate["window_count"] += len(windows)
        aggregate["silence_blocks"] += int(last.get("silence_blocks", 0) or 0)
        aggregate["consumed_blocks"] += int(last.get("consumed", 0) or 0)
        aggregate["submitted_blocks"] += int(last.get("submitted", 0) or 0)
        aggregate["silent_pcm_blocks"] += int(last.get("silent_pcm_blocks", 0) or 0)
        aggregate["nonzero_repeated_lag1"] += int(last.get("nonzero_repeated_lag1", 0) or 0)
        aggregate["nonzero_repeated_lag4"] += int(last.get("nonzero_repeated_lag4", 0) or 0)
        aggregate["pcm_samples"] += int(last.get("pcm_samples", 0) or 0)
        aggregate["pcm_nonfinite_samples"] += int(last.get("pcm_nonfinite_samples", 0) or 0)
        aggregate["pcm_out_of_range_samples"] += int(last.get("pcm_out_of_range_samples", 0) or 0)
        aggregate["windows_with_silence_blocks_gt_0"] += len(windows_with_silence)
        aggregate["windows_with_submitted_blocks_per_s_lt_175"] += len(rates_below)
        for key, value in (("submit_gap_max_ms", submit_gap_ms),
                           ("callback_gap_max_ms", callback_gap_ms),
                           ("callback_max_ms", callback_max_ms)):
            if value is not None:
                current = aggregate[key]
                aggregate[key] = value if current is None else max(current, value)
    aggregate["missing_counters"] = sorted(missing_union)
    total_audio = aggregate["consumed_blocks"] + aggregate["silence_blocks"]
    aggregate["inserted_silence_fraction"] = (
        _round(aggregate["silence_blocks"] / total_audio, 9)
        if total_audio else None)

    fence_list = []
    for key2 in sorted(fence_reasons):
        item = fence_reasons[key2]
        fence_list.append({
            "key2": key2,
            "reason": item["reason"],
            "count": item["count"],
            "total_us": item["total_us"],
            "total_ms": _round(item["total_us"] / 1000.0),
            "max_us": item["max_us"],
            "max_ms": _round(item["max_us"] / 1000.0),
            "cpu_ms": _round(item["cpu_us"] / 1000.0),
        })
    fence_list.sort(key=lambda item: item["total_us"], reverse=True)

    thread_cpu = []
    for thread_id, samples in thread_rows.items():
        samples.sort(key=lambda row: row.get("elapsed_us", 0))
        names = sorted({row.get("name") for row in samples
                        if isinstance(row.get("name"), str)})
        total_cpu = 0
        total_wall = 0
        max_percent = None
        prev = None
        for sample in samples:
            if prev is not None:
                dt = sample.get("elapsed_us", 0) - prev.get("elapsed_us", 0)
                dc = sample.get("cpu_us", 0) - prev.get("cpu_us", 0)
                if dt > 0 and dc >= 0:
                    total_cpu += dc
                    total_wall += dt
                    pct = 100.0 * dc / dt
                    max_percent = pct if max_percent is None else max(max_percent, pct)
            prev = sample
        thread_cpu.append({
            "thread_id": thread_id,
            "names": names,
            "samples": len(samples),
            "observed_cpu_us": total_cpu,
            "mean_cpu_percent": (
                _round(100.0 * total_cpu / total_wall) if total_wall > 0 else None),
            "max_cpu_percent": _round(max_percent),
        })
    thread_cpu.sort(key=lambda item: item["observed_cpu_us"], reverse=True)

    return {
        "source": _source_label(path, keep_paths),
        "truncated_final_record": truncated,
        "session": {
            "version": meta.get("version"),
            "steady_anchor_us": meta.get("steady_anchor_us"),
            "unix_anchor_us": meta.get("unix_anchor_us"),
            "audio_block_frames": meta.get("audio_block_frames"),
            "audio_rate": meta.get("audio_rate"),
            "frame_trace_version": meta.get("frame_trace_version"),
            "stage_detail_threshold_us": meta.get("stage_detail_threshold_us"),
        },
        "record_counts": dict(record_counts),
        "audio": {
            "clients": client_list,
            "summary": aggregate,
        },
        "stage_summary": stages,
        "stage_events": {
            "counts_by_stage": dict(stage_event_counts),
            "fence_wait_reasons": fence_list,
        },
        "frame_summary": {
            "reports": frame_summary_reports,
            "dropped_points": dropped_points,
        },
        "frame_points": {
            "counts_by_point": dict(point_counts),
            "present_queued_total": present_total,
            "present_queued_with_output_key": present_with_key,
            "unique_present_keys": len(present_keys),
            "repeated_presents": repeated_presents,
        },
        "thread_cpu": thread_cpu,
        "thread_cpu_status": {
            "records": len(thread_status_rows),
            "last": (
                {key: thread_status_rows[-1].get(key)
                 for key in ("elapsed_us", "result", "threads", "failures",
                             "collection_us")}
                if thread_status_rows else None),
        },
    }


# ---------------------------------------------------------------------------
# Pitch JSONL parsing
# ---------------------------------------------------------------------------

def _optional_int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _normalize_pitch_row(raw):
    if isinstance(raw, dict):
        seq = raw.get("seq")
        mono = raw.get("mono_ns", raw.get("monotonic_ns"))
        tick = _optional_int(raw.get("tick"))
        play = _optional_int(raw.get("play_ticks", raw.get("half")))
        phase = raw.get("phase")
        paused = raw.get("paused")
        clock = _optional_int(raw.get("clock"))
        if (not isinstance(seq, int) or isinstance(seq, bool) or seq < 0
                or not isinstance(mono, int) or isinstance(mono, bool) or mono < 0
                or not isinstance(phase, int) or isinstance(phase, bool)
                or not isinstance(paused, int) or isinstance(paused, bool)):
            return None
        return {
            "seq": seq,
            "mono_ns": mono,
            "tick": tick,
            "play_ticks": play,
            "phase": phase,
            "paused": paused,
            "clock": clock,
        }
    if isinstance(raw, list):
        if len(raw) < 8:
            return None
        seq = _optional_int(raw[0])
        mono = _optional_int(raw[1])
        tick = _optional_int(raw[2])
        play = _optional_int(raw[3])
        phase = _optional_int(raw[4])
        paused = _optional_int(raw[5])
        clock = _optional_int(raw[6])
        if (seq is None or mono is None or phase is None or paused is None
                or seq < 0 or mono < 0):
            return None
        return {
            "seq": seq,
            "mono_ns": mono,
            "tick": tick,
            "play_ticks": play,
            "phase": phase,
            "paused": paused,
            "clock": clock,
        }
    return None


def _interval_stats(intervals):
    count = len(intervals)
    duration_ms = sum(interval["dt_ms"] for interval in intervals)
    duration_s = duration_ms / 1000.0
    dts = [interval["dt_ms"] for interval in intervals]
    dtick_values = [interval["dtick"] for interval in intervals
                    if interval["dtick"] is not None]
    dplay_values = [interval["dplay"] for interval in intervals
                    if interval["dplay"] is not None]

    def rate(total, duration):
        if not duration > 0:
            return None
        return _round(total / duration)

    return {
        "count": count,
        "duration_s": _round(duration_s),
        "pub_rate_per_s": rate(count, duration_s),
        "tick_rate_per_s": rate(sum(dtick_values), duration_s) if dtick_values else None,
        "play_tick_rate_per_s": (
            rate(sum(dplay_values), duration_s) if dplay_values else None),
        "dt_ms": _dt_stats(dts),
        "hitch_counts": {
            "gt_40ms": sum(1 for value in dts if value > 40.0),
            "gt_50ms": sum(1 for value in dts if value > 50.0),
            "gt_67ms": sum(1 for value in dts if value > 67.0),
            "gt_100ms": sum(1 for value in dts if value > 100.0),
            "gt_200ms": sum(1 for value in dts if value > 200.0),
            "gt_500ms": sum(1 for value in dts if value > 500.0),
        },
    }


def _active_extras(intervals):
    hitches = []
    catch_count = 0
    for index, interval in enumerate(intervals):
        if interval["dt_ms"] <= 50.0:
            continue
        caught = False
        catch_offset = None
        catch_dt = None
        for next_index in range(index + 1, min(index + 9, len(intervals))):
            previous = intervals[next_index - 1]
            current = intervals[next_index]
            if current["start_seq"] != previous["end_seq"]:
                break
            if current["dt_ms"] < 22.0:
                caught = True
                catch_offset = next_index - index
                catch_dt = current["dt_ms"]
                break
        entry = {
            "start_seq": interval["start_seq"],
            "end_seq": interval["end_seq"],
            "start_mono_ns": interval["start_mono_ns"],
            "end_mono_ns": interval["end_mono_ns"],
            "dt_ms": _round(interval["dt_ms"]),
            "dtick": interval["dtick"],
            "dplay": interval["dplay"],
            "catch_up_within_8": caught,
        }
        if caught:
            entry["first_catch_up_dt_ms"] = _round(catch_dt)
            entry["catch_up_offset"] = catch_offset
            catch_count += 1
        hitches.append(entry)
    top_stalls = sorted(intervals, key=lambda item: item["dt_ms"],
                        reverse=True)[:15]
    top_stalls_out = [{
        "start_seq": item["start_seq"],
        "end_seq": item["end_seq"],
        "start_mono_ns": item["start_mono_ns"],
        "end_mono_ns": item["end_mono_ns"],
        "dt_ms": _round(item["dt_ms"]),
        "dtick": item["dtick"],
        "dplay": item["dplay"],
    } for item in top_stalls]
    return {
        "stalls_gt_50ms": hitches,
        "catch_up": {
            "hitch_count_gt_50ms": len(hitches),
            "followed_within_8_intervals_by_lt_22ms": catch_count,
            "window_intervals": 8,
            "catch_up_threshold_ms": 22.0,
            "hitch_threshold_ms": 50.0,
        },
        "top_stalls": top_stalls_out,
    }


def _active_windows_5s(intervals):
    if not intervals:
        return []
    anchor = intervals[0]["start_mono_ns"]
    buckets = defaultdict(list)
    for interval in intervals:
        bucket = max(0, int((interval["start_mono_ns"] - anchor)
                            // 5_000_000_000))
        buckets[bucket].append(interval)
    windows = []
    for bucket in sorted(buckets):
        items = buckets[bucket]
        stats = _interval_stats(items)
        windows.append({
            "window_index": bucket,
            "start_s": _round(bucket * 5.0),
            "start_mono_ns": anchor + bucket * 5_000_000_000,
            "count": stats["count"],
            "duration_s": stats["duration_s"],
            "pub_rate_per_s": stats["pub_rate_per_s"],
            "tick_rate_per_s": stats["tick_rate_per_s"],
            "play_tick_rate_per_s": stats["play_tick_rate_per_s"],
            "dt_ms": stats["dt_ms"],
            "hitch_counts": stats["hitch_counts"],
        })
    return windows


def _sample_ranges(rows):
    ranges = []
    current = None
    previous_seq = None
    for row in rows:
        if row["phase"] != ACTIVE_PHASE or row["paused"] != 0:
            current = None
            previous_seq = None
            continue
        if current is None or previous_seq is None or row["seq"] != previous_seq + 1:
            current = {
                "start_seq": row["seq"],
                "end_seq": row["seq"],
                "start_mono_ns": row["mono_ns"],
                "end_mono_ns": row["mono_ns"],
                "rows": 1,
            }
            ranges.append(current)
        else:
            current["end_seq"] = row["seq"]
            current["end_mono_ns"] = row["mono_ns"]
            current["rows"] += 1
        previous_seq = row["seq"]
    return ranges


def parse_pitch_inputs(paths, capture_pause_range=None, keep_paths=False):
    merged = {}
    duplicates = 0
    malformed = 0
    truncated_records = 0
    source_labels = []
    for path in paths:
        rows, truncated = _read_jsonl_tolerant(path)
        source_labels.append(_source_label(path, keep_paths))
        truncated_records += int(truncated)
        for raw in rows:
            normalized = _normalize_pitch_row(raw)
            if normalized is None:
                malformed += 1
                continue
            if normalized["seq"] in merged:
                duplicates += 1
                continue
            merged[normalized["seq"]] = normalized
    rows = sorted(merged.values(), key=lambda row: row["seq"])

    gap_examples = []
    gap_count = 0
    missing_sequences = 0
    for before, after in zip(rows, rows[1:]):
        difference = after["seq"] - before["seq"]
        if difference != 1:
            gap_count += 1
            missing = max(0, difference - 1)
            missing_sequences += missing
            if len(gap_examples) < 20:
                gap_examples.append({
                    "after_seq": before["seq"],
                    "before_seq": after["seq"],
                    "missing": missing,
                })

    intervals = []
    clock_regressions = 0
    transition_intervals = 0
    for before, after in zip(rows, rows[1:]):
        if after["seq"] != before["seq"] + 1:
            continue
        if after["mono_ns"] < before["mono_ns"]:
            clock_regressions += 1
            continue
        if before["phase"] != after["phase"] or before["paused"] != after["paused"]:
            transition_intervals += 1
            continue
        dtick = (
            after["tick"] - before["tick"]
            if before["tick"] is not None and after["tick"] is not None else None)
        dplay = (
            after["play_ticks"] - before["play_ticks"]
            if before["play_ticks"] is not None
            and after["play_ticks"] is not None else None)
        intervals.append({
            "start_seq": before["seq"],
            "end_seq": after["seq"],
            "start_mono_ns": before["mono_ns"],
            "end_mono_ns": after["mono_ns"],
            "dt_ms": (after["mono_ns"] - before["mono_ns"]) / 1_000_000.0,
            "dtick": dtick,
            "dplay": dplay,
            "phase": before["phase"],
            "paused": before["paused"],
        })

    groups = defaultdict(list)
    for interval in intervals:
        groups[(interval["phase"], interval["paused"])].append(interval)
    states = []
    for key in sorted(groups):
        phase, paused = key
        stats = _interval_stats(groups[key])
        stats["phase"] = phase
        stats["paused"] = paused
        if key == (ACTIVE_PHASE, 0):
            stats.update(_active_extras(groups[key]))
        states.append(stats)

    active_intervals = groups.get((ACTIVE_PHASE, 0), [])
    active_stats = _interval_stats(active_intervals)
    active_stats["phase"] = ACTIVE_PHASE
    active_stats["paused"] = 0
    active_stats.update(_active_extras(active_intervals))
    active_stats["sample_ranges"] = _sample_ranges(rows)
    active_rows = [
        row for row in rows
        if row["phase"] == ACTIVE_PHASE and row["paused"] == 0
    ]
    active_stats["row_count"] = len(active_rows)

    capture_pause = None
    if capture_pause_range is not None:
        first, last = capture_pause_range
        paused_intervals = [
            interval for interval in active_intervals
            if interval["start_seq"] >= first and interval["end_seq"] <= last
        ]
        active_side = [
            interval for interval in active_intervals
            if not (interval["start_seq"] >= first and interval["end_seq"] <= last)
        ]
        paused_stats = _interval_stats(paused_intervals)
        paused_stats["top_stalls"] = sorted(
            paused_intervals, key=lambda item: item["dt_ms"],
            reverse=True)[:15]
        paused_stats["top_stalls"] = [{
            "start_seq": item["start_seq"],
            "end_seq": item["end_seq"],
            "dt_ms": _round(item["dt_ms"]),
        } for item in paused_stats["top_stalls"]]
        active_side_stats = _interval_stats(active_side)
        active_side_stats["top_stalls"] = sorted(
            active_side, key=lambda item: item["dt_ms"], reverse=True)[:15]
        active_side_stats["top_stalls"] = [{
            "start_seq": item["start_seq"],
            "end_seq": item["end_seq"],
            "dt_ms": _round(item["dt_ms"]),
        } for item in active_side_stats["top_stalls"]]
        capture_pause = {
            "first_seq": first,
            "last_seq": last,
            "paused_rows": sum(
                1 for row in active_rows if first <= row["seq"] <= last),
            "capture_paused": paused_stats,
            "capture_active": active_side_stats,
        }

    return {
        "sources": source_labels,
        "files": len(paths),
        "rows": len(rows),
        "unique_seq": len(merged),
        "duplicate_seq_count": duplicates,
        "malformed_rows": malformed,
        "truncated_final_records": truncated_records,
        "seq_min": rows[0]["seq"] if rows else None,
        "seq_max": rows[-1]["seq"] if rows else None,
        "sequence_gaps": {
            "count": gap_count,
            "missing_sequences": missing_sequences,
            "examples": gap_examples,
        },
        "clock_regressions": clock_regressions,
        "transition_intervals": transition_intervals,
        "states": states,
        "active_gameplay": active_stats,
        "windows_5s": _active_windows_5s(active_intervals),
        "capture_pause": capture_pause,
        "capture_phase_bins": None,
        "capture_phase_alignment": None,
    }, active_intervals


# ---------------------------------------------------------------------------
# live-samples JSONL parsing
# ---------------------------------------------------------------------------

def _resolve_live_paths(path):
    if path is None:
        return []
    path = Path(path)
    if path.is_dir():
        return sorted(path.glob("live-samples*.jsonl"))
    return [path] if path.is_file() else []


def _parse_frame_meta_line(line):
    if not isinstance(line, str) or not line:
        return None
    fields = {}
    for token in line.split():
        if "=" not in token:
            continue
        key, value = token.split("=", 1)
        fields[key] = value
    frame = _optional_int(int(fields["frame"])) if fields.get("frame", "").isdigit() else None
    elapsed_s = None
    elapsed_raw = fields.get("elapsed")
    if isinstance(elapsed_raw, str) and elapsed_raw.endswith("s"):
        try:
            elapsed_s = float(elapsed_raw[:-1])
        except ValueError:
            elapsed_s = None
    interval_ms = None
    interval_raw = fields.get("interval_ms")
    if isinstance(interval_raw, str) and interval_raw.isdigit():
        interval_ms = int(interval_raw)
    timestamp_epoch_ns = _parse_wall_utc_ns(fields.get("timestamp"))
    checksum = fields.get("checksum")
    return {
        "frame": frame,
        "elapsed_s": elapsed_s,
        "timestamp_epoch_ns": timestamp_epoch_ns,
        "interval_ms": interval_ms,
        "result": fields.get("result"),
        "new_frame": fields.get("new_frame") == "yes",
        "checksum": checksum.lower() if isinstance(checksum, str) else None,
        "width": _optional_int(int(fields["width"])) if fields.get("width", "").isdigit() else None,
        "height": _optional_int(int(fields["height"])) if fields.get("height", "").isdigit() else None,
    }


def _parse_host_health_record(raw):
    if not isinstance(raw, dict):
        return None
    result = {field: None for field in (
        ("thermal_state", "low_power_mode", "page_size_bytes")
        + HOST_HEALTH_VM_COUNTERS)}
    thermal = raw.get("thermal_state")
    if isinstance(thermal, str) and thermal in THERMAL_STATE_VALUES:
        result["thermal_state"] = thermal
    low_power = raw.get("low_power_mode")
    if isinstance(low_power, bool):
        result["low_power_mode"] = low_power
    page_size = raw.get("page_size_bytes")
    if (isinstance(page_size, int) and not isinstance(page_size, bool)
            and page_size > 0):
        result["page_size_bytes"] = page_size
    for field in HOST_HEALTH_VM_COUNTERS:
        value = raw.get(field)
        if (isinstance(value, int) and not isinstance(value, bool)
                and value >= 0):
            result[field] = value
    if all(value is None for value in result.values()):
        return None
    return result


def _summarize_host_health(records, anchor_mono_ns):
    vm_deltas = {}
    for field in HOST_HEALTH_VM_COUNTERS:
        vm_deltas[field] = {
            "total_delta": None,
            "non_monotonic": None,
            "max_interval_delta": None,
            "max_interval_elapsed_s": None,
            "max_interval_dt_s": None,
        }
    summary = {
        "present": False,
        "sample_count": 0,
        "thermal_counts": {},
        "thermal_transitions": [],
        "low_power_mode_seen": [],
        "vm_deltas": vm_deltas,
    }
    if not records:
        return summary
    summary["present"] = True
    summary["sample_count"] = len(records)

    thermal_counts = Counter()
    thermal_transitions = []
    low_power_seen = set()
    previous_thermal = None
    for record in records:
        health = record["health"]
        thermal = health["thermal_state"]
        if thermal is not None:
            thermal_counts[thermal] += 1
            if previous_thermal is not None and thermal != previous_thermal:
                mono_ns = record["mono_ns"]
                elapsed_s = None
                if (mono_ns is not None and anchor_mono_ns is not None
                        and mono_ns >= anchor_mono_ns):
                    elapsed_s = _round((mono_ns - anchor_mono_ns) / 1e9)
                thermal_transitions.append({
                    "mono_ns": mono_ns,
                    "elapsed_s": elapsed_s,
                    "from": previous_thermal,
                    "to": thermal,
                })
            previous_thermal = thermal
        low_power = health["low_power_mode"]
        if low_power is not None:
            low_power_seen.add(low_power)
    summary["thermal_counts"] = dict(sorted(thermal_counts.items()))
    summary["thermal_transitions"] = thermal_transitions
    summary["low_power_mode_seen"] = sorted(low_power_seen)

    for field in HOST_HEALTH_VM_COUNTERS:
        series = [
            (record["mono_ns"], record["wall_epoch_ns"],
             record["health"][field])
            for record in records
            if record["health"][field] is not None
        ]
        if not series:
            continue
        entry = vm_deltas[field]
        non_monotonic = False
        intervals = []
        for previous, current in zip(series, series[1:]):
            delta = current[2] - previous[2]
            if delta < 0:
                non_monotonic = True
            intervals.append((delta, previous, current))
        total_delta = series[-1][2] - series[0][2]
        if total_delta < 0:
            non_monotonic = True
        entry["non_monotonic"] = non_monotonic
        entry["total_delta"] = None if non_monotonic else total_delta
        non_negative = [item for item in intervals if item[0] >= 0]
        if non_negative:
            best_delta, best_previous, best_current = max(
                non_negative, key=lambda item: item[0])
            dt_s = None
            if (best_previous[0] is not None and best_current[0] is not None
                    and best_current[0] > best_previous[0]):
                dt_s = (best_current[0] - best_previous[0]) / 1e9
            elif (best_previous[1] is not None
                  and best_current[1] is not None
                  and best_current[1] > best_previous[1]):
                dt_s = (best_current[1] - best_previous[1]) / 1e9
            elapsed_s = None
            if (best_current[0] is not None and anchor_mono_ns is not None
                    and best_current[0] >= anchor_mono_ns):
                elapsed_s = (best_current[0] - anchor_mono_ns) / 1e9
            entry["max_interval_delta"] = best_delta
            entry["max_interval_elapsed_s"] = _round(elapsed_s)
            entry["max_interval_dt_s"] = _round(dt_s)
    return summary


def parse_live_samples(path, keep_paths=False):
    paths = _resolve_live_paths(path)
    if not paths:
        return None
    samples = []
    host_health_records = []
    events_ignored = 0
    malformed = 0
    truncated_records = 0
    source_labels = []
    for file_path in paths:
        rows, truncated = _read_jsonl_tolerant(file_path)
        source_labels.append(_source_label(file_path, keep_paths))
        truncated_records += int(truncated)
        for row in rows:
            if not isinstance(row, dict):
                malformed += 1
                continue
            if row.get("event"):
                events_ignored += 1
                continue
            proc = row.get("proc")
            if not isinstance(proc, dict):
                malformed += 1
                continue
            wall_epoch_ns = _parse_wall_utc_ns(row.get("wall_utc"))
            mono_ns = row.get("mono_ns")
            if isinstance(mono_ns, bool) or not isinstance(mono_ns, (int, float)):
                mono_ns = None
            else:
                mono_ns = int(mono_ns)
            cpu_pct = proc.get("cpu_pct")
            if isinstance(cpu_pct, bool) or not isinstance(cpu_pct, (int, float)):
                cpu_pct = None
            else:
                cpu_pct = float(cpu_pct) if math.isfinite(cpu_pct) else None
            rss_kib = proc.get("rss_kib")
            if isinstance(rss_kib, bool) or not isinstance(rss_kib, (int, float)):
                rss_kib = None
            else:
                rss_kib = float(rss_kib)
            rss_mib = rss_kib / 1024.0 if rss_kib is not None else None
            proc_time_s = _parse_ps_time(proc.get("time"))
            threads = {}
            raw_threads = row.get("active_threads")
            if isinstance(raw_threads, list):
                for position, item in enumerate(raw_threads):
                    if not isinstance(item, dict):
                        continue
                    tid = item.get("i", item.get("thread_id", item.get("tid")))
                    if tid is None:
                        tid = position
                    thread_cpu = item.get("cpu")
                    if isinstance(thread_cpu, bool) or not isinstance(thread_cpu, (int, float)):
                        thread_cpu = None
                    else:
                        thread_cpu = float(thread_cpu)
                    ut = _parse_ps_time(item.get("ut"))
                    st = _parse_ps_time(item.get("st"))
                    total = ut + st if ut is not None and st is not None else None
                    threads[tid] = {
                        "cpu": thread_cpu,
                        "stat": item.get("stat"),
                        "pri": item.get("pri"),
                        "ut_s": ut,
                        "st_s": st,
                        "total_cpu_s": total,
                    }
            frame_meta = row.get("frame_meta")
            samples.append({
                "index": len(samples),
                "wall_utc": row.get("wall_utc"),
                "wall_epoch_ns": wall_epoch_ns,
                "mono_ns": mono_ns,
                "cpu_pct": cpu_pct,
                "rss_mib": rss_mib,
                "proc_time_s": proc_time_s,
                "thread_count": row.get("thread_count"),
                "threads": threads,
                "frame_meta": frame_meta if isinstance(frame_meta, str) else None,
            })
            health = _parse_host_health_record(row.get("host_health"))
            if health is not None:
                host_health_records.append({
                    "mono_ns": mono_ns,
                    "wall_epoch_ns": wall_epoch_ns,
                    "health": health,
                })

    offsets = [
        sample["wall_epoch_ns"] - sample["mono_ns"]
        for sample in samples
        if sample["wall_epoch_ns"] is not None and sample["mono_ns"] is not None
    ]
    wall_offset_ns = int(round(statistics.median(offsets))) if offsets else None

    cpu_values = [sample["cpu_pct"] for sample in samples
                  if sample["cpu_pct"] is not None]
    rss_values = [sample["rss_mib"] for sample in samples
                  if sample["rss_mib"] is not None]
    process_cpu = _numeric_stats(cpu_values)
    if rss_values:
        rss_summary = {
            "count": len(rss_values),
            "min": _round(min(rss_values)),
            "median": _round(statistics.median(rss_values)),
            "max": _round(max(rss_values)),
            "first": _round(rss_values[0]),
            "last": _round(rss_values[-1]),
        }
    else:
        rss_summary = {"count": 0, "min": None, "median": None,
                       "max": None, "first": None, "last": None}

    abrupt_rss_drops = []
    for prev, current in zip(samples, samples[1:]):
        if prev["rss_mib"] is None or current["rss_mib"] is None:
            continue
        delta = current["rss_mib"] - prev["rss_mib"]
        if delta <= -15.0:
            abrupt_rss_drops.append({
                "sample_index": current["index"],
                "wall_utc": current["wall_utc"],
                "start_mono_ns": prev["mono_ns"],
                "end_mono_ns": current["mono_ns"],
                "start_wall_epoch_ns": prev["wall_epoch_ns"],
                "end_wall_epoch_ns": current["wall_epoch_ns"],
                "delta_rss_mib": _round(delta),
                "from_rss_mib": _round(prev["rss_mib"]),
                "to_rss_mib": _round(current["rss_mib"]),
            })

    priority_events = []
    for sample in samples:
        for tid, thread in sample["threads"].items():
            if thread["cpu"] is None or thread["cpu"] < 15.0:
                continue
            match = PRI_RE.match(str(thread.get("pri") or ""))
            if not match:
                continue
            priority = int(match.group(1))
            if priority < 31:
                priority_events.append({
                    "sample_index": sample["index"],
                    "wall_utc": sample["wall_utc"],
                    "mono_ns": sample["mono_ns"],
                    "thread_id": tid,
                    "cpu_pct": _round(thread["cpu"]),
                    "pri": thread.get("pri"),
                    "priority": priority,
                    "stat": thread.get("stat"),
                })

    proc_time_deltas = []
    derived_cpu = []
    parse_failures = sum(1 for sample in samples if sample["proc_time_s"] is None)
    for prev, current in zip(samples, samples[1:]):
        if prev["proc_time_s"] is None or current["proc_time_s"] is None:
            continue
        delta_time = current["proc_time_s"] - prev["proc_time_s"]
        dt_s = None
        if (prev["mono_ns"] is not None and current["mono_ns"] is not None
                and current["mono_ns"] > prev["mono_ns"]):
            dt_s = (current["mono_ns"] - prev["mono_ns"]) / 1_000_000_000.0
        elif (prev["wall_epoch_ns"] is not None
              and current["wall_epoch_ns"] is not None
              and current["wall_epoch_ns"] > prev["wall_epoch_ns"]):
            dt_s = (current["wall_epoch_ns"] - prev["wall_epoch_ns"]) / 1_000_000_000.0
        if dt_s and dt_s > 0 and delta_time >= 0:
            proc_time_deltas.append(delta_time)
            derived_cpu.append(100.0 * delta_time / dt_s)

    transitions = []
    comparable_intervals = 0
    mismatch_intervals = 0
    for index, (prev, current) in enumerate(zip(samples, samples[1:])):
        matches = (
            prev["thread_count"] is not None
            and current["thread_count"] is not None
            and prev["thread_count"] == current["thread_count"])
        if not matches:
            mismatch_intervals += 1
        dt_s = None
        if (prev["mono_ns"] is not None and current["mono_ns"] is not None
                and current["mono_ns"] > prev["mono_ns"]):
            dt_s = (current["mono_ns"] - prev["mono_ns"]) / 1_000_000_000.0
        elif (prev["wall_epoch_ns"] is not None
              and current["wall_epoch_ns"] is not None
              and current["wall_epoch_ns"] > prev["wall_epoch_ns"]):
            dt_s = (current["wall_epoch_ns"] - prev["wall_epoch_ns"]) / 1_000_000_000.0
        transition = {
            "index": index,
            "thread_count_matches": matches,
            "dt_s": dt_s,
            "prev": prev,
            "current": current,
            "actual": {},
        }
        if matches and dt_s and dt_s > 0:
            for tid in set(prev["threads"]) & set(current["threads"]):
                before = prev["threads"][tid]
                after = current["threads"][tid]
                if (before["total_cpu_s"] is None
                        or after["total_cpu_s"] is None):
                    continue
                delta_cpu = after["total_cpu_s"] - before["total_cpu_s"]
                if delta_cpu < 0:
                    continue
                transition["actual"][tid] = {
                    "actual_pct": 100.0 * delta_cpu / dt_s,
                    "delta_cpu_s": delta_cpu,
                    "prev_thread": before,
                    "curr_thread": after,
                }
            if transition["actual"]:
                comparable_intervals += 1
        transitions.append(transition)

    actual_history = defaultdict(list)
    cpu_drop_events = []
    for transition in transitions:
        actual = transition["actual"]
        if actual:
            prev_sample = transition["prev"]
            curr_sample = transition["current"]
            candidates = []
            for tid, info in actual.items():
                prev_thread = info["prev_thread"]
                reported = prev_thread.get("cpu")
                if reported is None:
                    reported = info["curr_thread"].get("cpu")
                if reported is not None and reported >= 15.0:
                    candidates.append((reported, tid))
            candidates.sort(key=lambda item: (-item[0], str(item[1])))
            top_two = [tid for _, tid in candidates[:2]]
            if transition["thread_count_matches"] and len(top_two) == 2:
                infos = []
                for tid in top_two:
                    info = actual[tid]
                    history = actual_history.get(tid, [])
                    prev_actual = history[-1] if history else None
                    baseline = max(history[-3:]) if history else None
                    infos.append({
                        "i": tid,
                        "actual_pct": _round(info["actual_pct"]),
                        "prev_actual_pct": _round(prev_actual),
                        "baseline_pct": _round(baseline),
                        "prev_reported_cpu": _round(
                            info["prev_thread"].get("cpu")),
                        "reported_cpu": _round(info["curr_thread"].get("cpu")),
                        "pri": info["curr_thread"].get("pri"),
                        "prev_pri": info["prev_thread"].get("pri"),
                        "stat": info["curr_thread"].get("stat"),
                        "raw_actual_pct": info["actual_pct"],
                        "raw_prev_actual_pct": prev_actual,
                        "raw_baseline_pct": baseline,
                    })
                both_drop_10 = all(
                    item["raw_prev_actual_pct"] is not None
                    and item["raw_prev_actual_pct"] - item["raw_actual_pct"] >= 10.0
                    for item in infos)
                both_below_80 = all(
                    item["raw_baseline_pct"] is not None
                    and item["raw_baseline_pct"] >= 90.0
                    and item["raw_actual_pct"] < 80.0
                    for item in infos)
                if both_drop_10 or both_below_80:
                    reasons = []
                    if both_drop_10:
                        reasons.append("both_drop_ge_10_percentage_points")
                    if both_below_80:
                        reasons.append("both_below_80_vs_baseline_ge_90")
                    cpu_drop_events.append({
                        "sample_index": curr_sample["index"],
                        "wall_utc": curr_sample["wall_utc"],
                        "start_mono_ns": prev_sample["mono_ns"],
                        "end_mono_ns": curr_sample["mono_ns"],
                        "start_wall_epoch_ns": prev_sample["wall_epoch_ns"],
                        "end_wall_epoch_ns": curr_sample["wall_epoch_ns"],
                        "window_s": _round(transition["dt_s"]),
                        "threads": infos,
                        "reasons": reasons,
                    })
            for tid, info in actual.items():
                actual_history[tid].append(info["actual_pct"])

    parsed_meta = []
    for sample in samples:
        meta = _parse_frame_meta_line(sample["frame_meta"])
        if meta is not None:
            parsed_meta.append(meta)
    if parsed_meta:
        frame_numbers = [meta["frame"] for meta in parsed_meta
                         if meta["frame"] is not None]
        checksums = {meta["checksum"] for meta in parsed_meta
                     if meta["checksum"]}
        interval_values = sorted({
            meta["interval_ms"] for meta in parsed_meta
            if meta["interval_ms"] is not None
        })
        elapsed_values = [meta["elapsed_s"] for meta in parsed_meta
                          if meta["elapsed_s"] is not None]
        ok_meta = [meta for meta in parsed_meta if meta["result"] == "ok"]
        frame_span = (
            frame_numbers[-1] - frame_numbers[0]
            if len(frame_numbers) >= 2 and frame_numbers[-1] >= frame_numbers[0]
            else None)
        elapsed_span_s = (
            elapsed_values[-1] - elapsed_values[0]
            if len(elapsed_values) >= 2 and elapsed_values[-1] > elapsed_values[0]
            else None)
        if frame_span is not None and elapsed_span_s is not None:
            observed_rate = _round(frame_span / elapsed_span_s)
        elif elapsed_span_s is not None:
            observed_rate = _round((len(elapsed_values) - 1) / elapsed_span_s)
        else:
            observed_rate = None
        capture_cadence = {
            "measured": True,
            "not_fps": True,
            "samples_with_meta": len(parsed_meta),
            "unique_frames": len(set(frame_numbers)),
            "frame_index_span": frame_span,
            "unique_checksums": len(checksums),
            "ok_samples": len(ok_meta),
            "failed_samples": len(parsed_meta) - len(ok_meta),
            "new_frame_samples": sum(1 for meta in parsed_meta if meta["new_frame"]),
            "interval_ms": interval_values[0] if len(interval_values) == 1 else None,
            "interval_ms_values": interval_values,
            "elapsed_span_s": _round(elapsed_span_s),
            "observed_capture_rate_per_s": observed_rate,
            "latest_frame": parsed_meta[-1],
            "note": (
                "latest-frame.txt capture cadence is bounded by the capture "
                "interval and is not simulation or display FPS."),
        }
    else:
        capture_cadence = {
            "measured": False,
            "not_fps": True,
            "samples_with_meta": 0,
            "unique_frames": None,
            "unique_checksums": None,
            "ok_samples": 0,
            "failed_samples": 0,
            "new_frame_samples": 0,
            "interval_ms": None,
            "interval_ms_values": [],
            "elapsed_span_s": None,
            "observed_capture_rate_per_s": None,
            "latest_frame": None,
            "note": "No latest-frame.txt metadata was present in live samples; capture cadence is unmeasured and is not FPS.",
        }

    elapsed_seconds = None
    if len(samples) >= 2:
        if (samples[0]["mono_ns"] is not None
                and samples[-1]["mono_ns"] is not None
                and samples[-1]["mono_ns"] >= samples[0]["mono_ns"]):
            elapsed_seconds = _round(
                (samples[-1]["mono_ns"] - samples[0]["mono_ns"]) / 1e9)
        elif (samples[0]["wall_epoch_ns"] is not None
              and samples[-1]["wall_epoch_ns"] is not None):
            elapsed_seconds = _round(
                (samples[-1]["wall_epoch_ns"] - samples[0]["wall_epoch_ns"]) / 1e9)

    anchor_mono_ns = next(
        (sample["mono_ns"] for sample in samples
         if sample["mono_ns"] is not None), None)
    host_health = _summarize_host_health(host_health_records, anchor_mono_ns)

    return {
        "sources": source_labels,
        "sample_count": len(samples),
        "event_records_ignored": events_ignored,
        "malformed_records": malformed,
        "truncated_final_records": truncated_records,
        "elapsed_seconds": elapsed_seconds,
        "wall_offset_ns": wall_offset_ns,
        "wall_offset_samples": len(offsets),
        "process_cpu_pct": process_cpu,
        "rss_mib": rss_summary,
        "abrupt_rss_drops": {
            "threshold_mib": -15.0,
            "count": len(abrupt_rss_drops),
            "events": abrupt_rss_drops,
        },
        "priority_decay": {
            "threshold_pri": 31,
            "min_cpu_pct": 15.0,
            "observations": len(priority_events),
            "events": priority_events,
        },
        "proc_time": {
            "parsed_samples": len(samples) - parse_failures,
            "parse_failures": parse_failures,
            "delta_seconds": _numeric_stats(proc_time_deltas),
            "derived_cpu_percent": _numeric_stats(derived_cpu),
        },
        "thread_cpu_drops": {
            "comparable_intervals": comparable_intervals,
            "thread_count_mismatch_intervals": mismatch_intervals,
            "cpu_drop_seconds": len(cpu_drop_events),
            "events": cpu_drop_events,
        },
        "capture_cadence": capture_cadence,
        "host_health": host_health,
        "pitch_correlation": {
            "available": False,
            "active_gameplay_hitches_gt_50ms": None,
            "inside_cpu_drop_seconds": None,
            "inside_rss_drop_seconds": None,
            "inside_either_drop_second": None,
            "matched_start_seqs": [],
            "note": "unmeasured: pitch JSONL was not provided",
        },
    }


# ---------------------------------------------------------------------------
# guest-perf.csv parsing
# ---------------------------------------------------------------------------

def parse_guest_perf_csv(path, keep_paths=False):
    rows_total = 0
    values = []
    with Path(path).open("r", encoding="utf-8", errors="replace", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            rows_total += 1
            raw = row.get("frame_time_us")
            if raw is None:
                continue
            try:
                usec = float(raw)
            except ValueError:
                continue
            if math.isfinite(usec) and usec > 0:
                values.append(usec / 1000.0)
    if values:
        stats = {
            "min": _round(min(values)),
            "median": _round(statistics.median(values)),
            "p95": _round(percentile(values, 0.95)),
            "max": _round(max(values)),
            "mean": _round(statistics.mean(values)),
        }
    else:
        stats = {"min": None, "median": None, "p95": None,
                 "max": None, "mean": None}
    return {
        "source": _source_label(path, keep_paths),
        "rows_total": rows_total,
        "row_count": len(values),
        "frame_time_ms": stats,
    }


# ---------------------------------------------------------------------------
# Cross-input alignment and correlation
# ---------------------------------------------------------------------------

def align_pipeline_phases(game_details, pitch_details, live_details):
    pipeline = game_details["pipeline_creation"]
    if (pitch_details is None or live_details is None
            or live_details.get("wall_offset_ns") is None):
        pipeline["alignment_valid"] = False
        pipeline["alignment_note"] = (
            "unmeasured: requires pitch phase timeline and live-samples wall-mono offset")
        return
    ranges = pitch_details.get("active_gameplay", {}).get("sample_ranges") or []
    if not ranges:
        pipeline["alignment_valid"] = False
        pipeline["alignment_note"] = (
            "unmeasured: no active phase=12 paused=0 pitch samples")
        return
    offset_ns = live_details["wall_offset_ns"]
    active_windows = [
        ((item["start_mono_ns"] + offset_ns) / 1e9,
         (item["end_mono_ns"] + offset_ns) / 1e9)
        for item in ranges
    ]
    first_active = min(start for start, _ in active_windows)
    last_active = max(end for _, end in active_windows)
    timestamps_s = pipeline.get("timestamps_s") or []
    if not timestamps_s or game_details.get("first_timestamp_epoch_s") is None:
        pipeline["alignment_valid"] = False
        pipeline["alignment_note"] = (
            "unmeasured: game.log has no timestamped pipeline records or timestamps")
        return
    base_epoch = game_details["first_timestamp_epoch_s"]
    active_count = 0
    pre_match = 0
    after_active = 0
    for rel_s in timestamps_s:
        epoch_s = base_epoch + rel_s
        if any(start <= epoch_s <= end for start, end in active_windows):
            active_count += 1
        elif epoch_s < first_active:
            pre_match += 1
        elif epoch_s > last_active:
            after_active += 1
    pipeline["alignment_valid"] = True
    pipeline["during_active_gameplay_phase12"] = active_count
    pipeline["pre_match"] = pre_match
    pipeline["after_active_gameplay"] = after_active
    pipeline["alignment_note"] = (
        "pipeline timestamps aligned to pitch phase=12 wall time via live-samples wall_offset_ns")


def compute_capture_phase_bins(pitch_details, active_intervals, live_details,
                               game_details, capture_pause_range):
    if pitch_details is None:
        return
    alignment = {
        "valid": False,
        "reason": None,
        "wall_offset_ns": None,
        "anchor_epoch_ns": None,
        "anchor_source": None,
        "interval_ms": None,
        "frame_interval_ms": None,
        "enabled_epoch_s": None,
        "latest_frame_elapsed_s": None,
        "frame_anchor_epoch_ns": None,
        "anchor_delta_ms": None,
        "active_intervals_binned": 0,
        "excluded_paused_intervals": 0,
    }
    pitch_details["capture_phase_alignment"] = alignment
    if live_details is None or live_details.get("wall_offset_ns") is None:
        alignment["reason"] = "unmeasured: live-samples wall-mono offset missing"
        return
    if game_details is None:
        alignment["reason"] = "unmeasured: game.log missing"
        return
    wall_offset_ns = live_details["wall_offset_ns"]
    alignment["wall_offset_ns"] = wall_offset_ns
    capture = game_details.get("frame_capture", {})
    enabled_epoch_s = capture.get("enabled_epoch_s")
    alignment["enabled_epoch_s"] = _round(enabled_epoch_s)
    latest_frame = live_details.get("capture_cadence", {}).get("latest_frame") or {}
    frame_elapsed_s = latest_frame.get("elapsed_s")
    frame_interval_ms = latest_frame.get("interval_ms")
    frame_timestamp_ns = latest_frame.get("timestamp_epoch_ns")
    alignment["latest_frame_elapsed_s"] = _round(frame_elapsed_s)
    alignment["frame_interval_ms"] = frame_interval_ms
    frame_anchor_epoch_ns = None
    if frame_timestamp_ns is not None and frame_elapsed_s is not None:
        frame_anchor_epoch_ns = int(round(
            frame_timestamp_ns - frame_elapsed_s * 1_000_000_000))
        alignment["frame_anchor_epoch_ns"] = frame_anchor_epoch_ns
    anchor_epoch_ns = None
    anchor_source = None
    if enabled_epoch_s is not None and frame_elapsed_s is not None:
        # Adding latest_frame elapsed_s tracks post-pause/resume phase shifts
        # while staying identical modulo interval_ms when no pause occurred.
        anchor_epoch_ns = int(round(
            (enabled_epoch_s + frame_elapsed_s) * 1_000_000_000))
        anchor_source = "game_log_frame_capture_enabled"
    elif enabled_epoch_s is not None:
        anchor_epoch_ns = int(round(enabled_epoch_s * 1_000_000_000))
        anchor_source = "game_log_frame_capture_enabled"
    elif frame_anchor_epoch_ns is not None:
        anchor_epoch_ns = frame_anchor_epoch_ns
        anchor_source = "latest_frame_elapsed"
    alignment["anchor_epoch_ns"] = anchor_epoch_ns
    alignment["anchor_source"] = anchor_source
    if frame_anchor_epoch_ns is not None and anchor_epoch_ns is not None:
        alignment["anchor_delta_ms"] = _round(
            (anchor_epoch_ns - frame_anchor_epoch_ns) / 1_000_000.0)
    interval_ms = frame_interval_ms if isinstance(frame_interval_ms, (int, float)) and frame_interval_ms > 0 else 500
    alignment["interval_ms"] = interval_ms
    if anchor_epoch_ns is None:
        alignment["reason"] = (
            "unmeasured: no Frame capture: enabled timestamp or latest-frame elapsed")
        return
    if not active_intervals:
        alignment["reason"] = "unmeasured: no active gameplay intervals"
        return
    selected = active_intervals
    excluded = 0
    if capture_pause_range is not None:
        first, last = capture_pause_range
        selected = [
            interval for interval in active_intervals
            if not (interval["start_seq"] >= first and interval["end_seq"] <= last)
        ]
        excluded = len(active_intervals) - len(selected)
    if not selected:
        alignment["reason"] = "unmeasured: no capture-active gameplay intervals"
        return
    interval_ns = int(round(interval_ms * 1_000_000.0))
    if interval_ns <= 0:
        alignment["reason"] = "invalid capture interval"
        return
    anchor_mono_ns = anchor_epoch_ns - wall_offset_ns
    bins = [[] for _ in range(10)]
    for interval in selected:
        offset = (interval["start_mono_ns"] - anchor_mono_ns) % interval_ns
        bin_index = min(9, int((offset * 10) // interval_ns))
        bins[bin_index].append(interval["dt_ms"])
    out = []
    for index, values in enumerate(bins):
        stats = _dt_stats(values)
        out.append({
            "bin": index,
            "start_ms": _round(index * (interval_ms / 10.0)),
            "end_ms": _round((index + 1) * (interval_ms / 10.0)),
            "count": len(values),
            "dt_ms": stats,
            "hitch_counts": {
                "gt_40ms": sum(1 for value in values if value > 40.0),
                "gt_50ms": sum(1 for value in values if value > 50.0),
                "gt_100ms": sum(1 for value in values if value > 100.0),
            },
        })
    alignment["valid"] = True
    alignment["reason"] = "ok"
    alignment["active_intervals_binned"] = len(selected)
    alignment["excluded_paused_intervals"] = excluded
    pitch_details["capture_phase_bins"] = out


def correlate_pitch_hitches(live_details, pitch_details):
    if live_details is None:
        return
    if pitch_details is None:
        return
    hitches = pitch_details.get("active_gameplay", {}).get("stalls_gt_50ms") or []
    cpu_events = live_details.get("thread_cpu_drops", {}).get("events") or []
    rss_events = live_details.get("abrupt_rss_drops", {}).get("events") or []
    wall_offset_ns = live_details.get("wall_offset_ns")

    def overlaps_cpu(hitch):
        start = hitch["start_mono_ns"]
        end = hitch["end_mono_ns"]
        for event in cpu_events:
            if (event.get("start_mono_ns") is not None
                    and event.get("end_mono_ns") is not None):
                if start < event["end_mono_ns"] and end >= event["start_mono_ns"]:
                    return True
            elif (wall_offset_ns is not None
                  and event.get("end_wall_epoch_ns") is not None
                  and event.get("start_wall_epoch_ns") is not None):
                h_start = start + wall_offset_ns
                h_end = end + wall_offset_ns
                if (h_start < event["end_wall_epoch_ns"]
                        and h_end >= event["start_wall_epoch_ns"]):
                    return True
        return False

    def overlaps_rss(hitch):
        start = hitch["start_mono_ns"]
        end = hitch["end_mono_ns"]
        for event in rss_events:
            if (event.get("start_mono_ns") is not None
                    and event.get("end_mono_ns") is not None):
                if start < event["end_mono_ns"] and end >= event["start_mono_ns"]:
                    return True
            elif (wall_offset_ns is not None
                  and event.get("end_wall_epoch_ns") is not None
                  and event.get("start_wall_epoch_ns") is not None):
                h_start = start + wall_offset_ns
                h_end = end + wall_offset_ns
                if (h_start < event["end_wall_epoch_ns"]
                        and h_end >= event["start_wall_epoch_ns"]):
                    return True
        return False

    inside_cpu = []
    inside_rss = []
    inside_either = []
    for hitch in hitches:
        cpu_match = overlaps_cpu(hitch)
        rss_match = overlaps_rss(hitch)
        if cpu_match:
            inside_cpu.append(hitch["start_seq"])
        if rss_match:
            inside_rss.append(hitch["start_seq"])
        if cpu_match or rss_match:
            inside_either.append(hitch["start_seq"])
    live_details["pitch_correlation"] = {
        "available": True,
        "active_gameplay_hitches_gt_50ms": len(hitches),
        "inside_cpu_drop_seconds": len(inside_cpu),
        "inside_rss_drop_seconds": len(inside_rss),
        "inside_either_drop_second": len(inside_either),
        "matched_start_seqs": sorted(set(inside_either)),
        "cpu_drop_matched_start_seqs": sorted(set(inside_cpu)),
        "rss_drop_matched_start_seqs": sorted(set(inside_rss)),
        "note": (
            "Counts hitches overlapping 1 Hz ps sample windows tagged as "
            "CPU-drop or RSS-drop; overlap does not establish causation."),
    }


# ---------------------------------------------------------------------------
# Axes, limits, confounds, and report assembly
# ---------------------------------------------------------------------------

def _make_axis(status, summary, findings):
    return {"status": status, "summary": summary, "findings": list(findings)}


def _build_axes(details, capture_pause_range):
    runtime = details["runtime_jsonl"]
    pitch = details["pitch"]
    live = details["live_samples"]
    game = details["game_log"]
    console = details["console_log"]
    guest = details["guest_perf_csv"]

    audio_clients = runtime["audio"]["clients"] if runtime else []
    audio_summary = runtime["audio"]["summary"] if runtime else None
    audio_fields_missing = (
        set(audio_summary.get("missing_counters", []))
        if audio_summary else set())
    runtime_audio = bool(audio_clients)

    # 1. SDL inserted silence
    if not runtime_audio:
        silence_status = "unmeasured"
        silence_summary = {
            "measured": False,
            "silence_blocks": None,
            "consumed_blocks": None,
            "inserted_silence_fraction": None,
            "windows_with_silence_blocks_gt_0": None,
            "reason": "unmeasured: no runtime.jsonl audio counters were provided",
        }
        silence_findings = [
            "SDL inserted silence is unmeasured: runtime.jsonl audio counters were not provided.",
        ]
        if game and game.get("audio_endpoint"):
            silence_findings.append(
                "Logs only report audio endpoint information; endpoint selection does not measure inserted silence or audible quality.")
    elif "silence_blocks" in audio_fields_missing:
        silence_status = "partial"
        silence_summary = {
            "measured": False,
            "silence_blocks": None,
            "consumed_blocks": audio_summary.get("consumed_blocks"),
            "inserted_silence_fraction": None,
            "windows_with_silence_blocks_gt_0": None,
            "reason": "silence_blocks counter absent from runtime.jsonl schema",
        }
        silence_findings = [
            "SDL inserted silence is partially unmeasured: silence_blocks was absent from the runtime.jsonl audio record.",
        ]
    else:
        silence_status = "measured"
        silence_blocks = audio_summary.get("silence_blocks")
        silence_summary = {
            "measured": True,
            "silence_blocks": silence_blocks,
            "consumed_blocks": audio_summary.get("consumed_blocks"),
            "submitted_blocks": audio_summary.get("submitted_blocks"),
            "inserted_silence_fraction": audio_summary.get("inserted_silence_fraction"),
            "windows_with_silence_blocks_gt_0": audio_summary.get("windows_with_silence_blocks_gt_0"),
            "windows": audio_summary.get("window_count"),
        }
        if silence_blocks and silence_blocks > 0:
            silence_findings = [
                "SDL inserted silence detected: {} inserted silence block(s), fraction {}.".format(
                    silence_blocks, audio_summary.get("inserted_silence_fraction")),
                "Inserted silence means the SDL buffer was empty during a device callback; this is measured backend insertion, not proof of the audible quality impact.",
            ]
        else:
            silence_findings = [
                "No SDL inserted silence blocks were counted in the provided runtime.jsonl audio window.",
                "Zero inserted silence does not prove clean physical audio playback or audible quality; the audible quality is not proven by this counter alone.",
            ]

    # 2. Guest audio submission
    submission_fields = {
        "submitted", "consumed", "submit_gap_max_us", "silent_pcm_blocks",
        "nonzero_repeated_lag1", "nonzero_repeated_lag4", "pcm_samples",
        "pcm_nonfinite_samples", "pcm_out_of_range_samples",
    }
    missing_submission = sorted(submission_fields & audio_fields_missing)
    if not runtime_audio:
        submission_status = "unmeasured"
        submission_summary = {
            "measured": False,
            "windows_with_submitted_blocks_per_s_lt_175": None,
            "submit_gap_max_ms": None,
            "nonzero_repeated_lag1": None,
            "nonzero_repeated_lag4": None,
            "pcm_nonfinite_samples": None,
            "pcm_out_of_range_samples": None,
            "reason": "unmeasured: no runtime.jsonl audio counters were provided",
        }
        submission_findings = [
            "Guest audio submission rate, gaps and PCM content are unmeasured: runtime.jsonl audio counters were not provided.",
        ]
    elif missing_submission:
        submission_status = "partial"
        submission_summary = {
            "measured": False,
            "missing_fields": missing_submission,
            "windows_with_submitted_blocks_per_s_lt_175": audio_summary.get("windows_with_submitted_blocks_per_s_lt_175"),
            "submit_gap_max_ms": audio_summary.get("submit_gap_max_ms"),
            "nonzero_repeated_lag1": audio_summary.get("nonzero_repeated_lag1"),
            "nonzero_repeated_lag4": audio_summary.get("nonzero_repeated_lag4"),
            "pcm_nonfinite_samples": audio_summary.get("pcm_nonfinite_samples"),
            "pcm_out_of_range_samples": audio_summary.get("pcm_out_of_range_samples"),
        }
        submission_findings = [
            "Guest audio submission is partially measured; missing counters: {}.".format(
                ", ".join(missing_submission)),
        ]
    else:
        submission_status = "measured"
        under = audio_summary.get("windows_with_submitted_blocks_per_s_lt_175", 0)
        min_sub = None
        min_con = None
        for client in audio_clients:
            value = client["summary"].get("min_submitted_blocks_per_s")
            if value is not None:
                min_sub = value if min_sub is None else min(min_sub, value)
            value = client["summary"].get("min_consumed_blocks_per_s")
            if value is not None:
                min_con = value if min_con is None else min(min_con, value)
        submission_summary = {
            "measured": True,
            "submitted_blocks": audio_summary.get("submitted_blocks"),
            "consumed_blocks": audio_summary.get("consumed_blocks"),
            "submit_gap_max_ms": audio_summary.get("submit_gap_max_ms"),
            "callback_gap_max_ms": audio_summary.get("callback_gap_max_ms"),
            "callback_max_ms": audio_summary.get("callback_max_ms"),
            "windows_with_submitted_blocks_per_s_lt_175": under,
            "min_submitted_blocks_per_s": min_sub,
            "min_consumed_blocks_per_s": min_con,
            "silent_pcm_blocks": audio_summary.get("silent_pcm_blocks"),
            "nonzero_repeated_lag1": audio_summary.get("nonzero_repeated_lag1"),
            "nonzero_repeated_lag4": audio_summary.get("nonzero_repeated_lag4"),
            "pcm_nonfinite_samples": audio_summary.get("pcm_nonfinite_samples"),
            "pcm_out_of_range_samples": audio_summary.get("pcm_out_of_range_samples"),
            "nominal_blocks_per_s": 187.5,
            "queue_capacity_ms": 42.67,
        }
        submission_findings = []
        if under:
            submission_findings.append(
                "Guest audio submission starvation signature: {} window(s) had submitted_blocks_per_s < 175.0 (nominal 187.5 blocks/s; min {}).".format(
                    under, min_sub))
        if (audio_summary.get("submit_gap_max_ms") is not None
                and audio_summary["submit_gap_max_ms"] > 42.67):
            submission_findings.append(
                "submit_gap_max_ms {} exceeds the 42.67 ms full queue capacity (8 blocks of 5.333 ms); this is a run-wide latched maximum, not a per-window maximum.".format(
                    audio_summary["submit_gap_max_ms"]))
        if audio_summary.get("nonzero_repeated_lag1"):
            submission_findings.append(
                "nonzero_repeated_lag1={} nonzero repeated source PCM blocks observed.".format(
                    audio_summary.get("nonzero_repeated_lag1")))
        if audio_summary.get("nonzero_repeated_lag4"):
            submission_findings.append(
                "nonzero_repeated_lag4={} nonzero repeated source PCM blocks at lag 4 observed.".format(
                    audio_summary.get("nonzero_repeated_lag4")))
        if audio_summary.get("silent_pcm_blocks"):
            submission_findings.append(
                "silent_pcm_blocks={} silent source PCM blocks observed.".format(
                    audio_summary.get("silent_pcm_blocks")))
        if audio_summary.get("pcm_nonfinite_samples"):
            submission_findings.append(
                "pcm_nonfinite_samples={} non-finite source PCM samples observed.".format(
                    audio_summary.get("pcm_nonfinite_samples")))
        if audio_summary.get("pcm_out_of_range_samples"):
            submission_findings.append(
                "pcm_out_of_range_samples={} out-of-range source PCM samples observed.".format(
                    audio_summary.get("pcm_out_of_range_samples")))
        if not submission_findings:
            submission_findings.append(
                "No guest audio submission starvation signature was observed in the provided runtime.jsonl counters.")
        if audio_summary.get("callback_gap_max_ms") is not None:
            submission_findings.append(
                "Unprefixed gap fields are run-wide latched maxima. Use window_* fields when present to isolate individual reporting intervals.")
    if (not runtime_audio and pitch is not None
            and pitch.get("active_gameplay", {}).get("hitch_counts", {}).get("gt_50ms", 0) > 0):
        submission_findings.append(
            "Pitch active gameplay has {} intervals >50 ms, exceeding the 42.67 ms audio queue capacity, so guest audio starvation cannot be excluded without runtime.jsonl audio counters.".format(
                pitch["active_gameplay"]["hitch_counts"]["gt_50ms"]))

    # 3. Callback and scheduling
    callback_fields = {"callback_gap_max_us", "callback_max_us"}
    callback_runtime_available = bool(
        runtime_audio and not (callback_fields & audio_fields_missing))
    live_sched_available = bool(
        live is not None and live.get("sample_count", 0) >= 2
        and (live.get("thread_cpu_drops", {}).get("comparable_intervals", 0) > 0
             or live.get("priority_decay", {}).get("observations", 0) > 0
             or live.get("abrupt_rss_drops", {}).get("count", 0) > 0))
    if callback_runtime_available and live_sched_available:
        callback_status = "measured"
    elif callback_runtime_available or live_sched_available:
        callback_status = "partial"
    else:
        callback_status = "unmeasured"
    callback_summary = {
        "callback_gap_max_ms": (
            audio_summary.get("callback_gap_max_ms") if runtime_audio else None),
        "callback_max_ms": (
            audio_summary.get("callback_max_ms") if runtime_audio else None),
        "callback_counters_measured": callback_runtime_available,
        "live_scheduling_measured": live_sched_available,
        "priority_decay_observations": (
            live.get("priority_decay", {}).get("observations")
            if live is not None else None),
        "abrupt_rss_drops": (
            live.get("abrupt_rss_drops", {}).get("count")
            if live is not None else None),
        "simultaneous_cpu_drop_seconds": (
            live.get("thread_cpu_drops", {}).get("cpu_drop_seconds")
            if live is not None else None),
        "host_health": (
            live.get("host_health") if live is not None else None),
        "pitch_catch_up_bursts": (
            pitch.get("active_gameplay", {}).get("catch_up", {}).get(
                "followed_within_8_intervals_by_lt_22ms")
            if pitch is not None else None),
        "pitch_hitches_in_drop_seconds": (
            live.get("pitch_correlation", {}).get("inside_either_drop_second")
            if live is not None and live.get("pitch_correlation", {}).get("available")
            else None),
        "note": "callback_gap_max_us/callback_max_us are run-wide latched maxima in the current SDK, not per-window maxima.",
    }
    callback_findings = []
    if callback_runtime_available:
        gap = audio_summary.get("callback_gap_max_ms")
        duration = audio_summary.get("callback_max_ms")
        if gap is not None and gap > 42.67:
            callback_findings.append(
                "Runtime callback gap max {} ms exceeds 42.67 ms audio queue capacity; run-wide latched maximum, not per-window.".format(gap))
        elif gap is not None:
            callback_findings.append(
                "Runtime callback_gap_max_ms={} (run-wide latched maximum) and callback_max_ms={}.".format(
                    gap, duration))
        if gap is not None:
            callback_findings.append(
                "callback_gap_max_us and callback_max_us are run-wide latched maxima in the current SDK, so a single startup gap can hide later in-match jitter.")
    else:
        callback_findings.append(
            "Runtime audio callback timing is unmeasured (no runtime.jsonl callback_gap_max_us/callback_max_us).")
    if live is not None:
        drops = live.get("thread_cpu_drops", {})
        if drops.get("cpu_drop_seconds", 0) > 0:
            callback_findings.append(
                "Simultaneous multi-thread CPU drop seconds observed: {}; top-2 hot threads both lost >=10 percentage points or both fell below 80% actual ut+st CPU delta from a >=90% recent baseline.".format(
                    drops["cpu_drop_seconds"]))
        else:
            callback_findings.append(
                "No simultaneous multi-thread CPU drop seconds detected by the 1 Hz ps ut+st delta rule (thread_count-matched intervals only).")
        rss_drop = live.get("abrupt_rss_drops", {})
        if rss_drop.get("count", 0) > 0:
            callback_findings.append(
                "Abrupt RSS drop observations (delta <= -15.0 MiB): {}.".format(
                    rss_drop["count"]))
        decay = live.get("priority_decay", {})
        if decay.get("observations", 0) > 0:
            callback_findings.append(
                "Mach priority decay observations (pri numeric prefix <31 on active threads with cpu >=15%): {}.".format(
                    decay["observations"]))
        correlation = live.get("pitch_correlation", {})
        if correlation.get("available"):
            callback_findings.append(
                "Of {} active-gameplay >50 ms pitch hitches, {} fall inside a CPU-drop second and {} inside an RSS-drop second ({} inside either); timing overlap is not causation.".format(
                    correlation["active_gameplay_hitches_gt_50ms"],
                    correlation["inside_cpu_drop_seconds"],
                    correlation["inside_rss_drop_seconds"],
                    correlation["inside_either_drop_second"]))
        else:
            callback_findings.append(
                "Pitch-hitch overlap with live CPU/RSS drop seconds is unmeasured (pitch JSONL missing).")
    else:
        callback_findings.append(
            "External per-thread scheduling and RSS observations are unmeasured (no live-samples JSONL).")
    if pitch is not None:
        catch_up = pitch.get("active_gameplay", {}).get("catch_up", {})
        if catch_up.get("hitch_count_gt_50ms", 0) > 0:
            callback_findings.append(
                "Pitch active gameplay catch-up signature: {} of {} >50 ms hitches were followed within 8 consecutive intervals by a <22 ms catch-up interval.".format(
                    catch_up.get("followed_within_8_intervals_by_lt_22ms", 0),
                    catch_up.get("hitch_count_gt_50ms", 0)))
    if game is not None:
        online = game.get("online_log", {})
        if online.get("online_line_count"):
            callback_findings.append(
                "[ONLINE] log line count {} ({} WSAWaitForMultipleEvents; rate {} /s; max gap {} ms); background log I/O is a candidate confound, not proven causal.".format(
                    online.get("online_line_count"), online.get("wsa_wait_count"),
                    online.get("wsa_wait_rate_per_s"), online.get("wsa_wait_max_gap_ms")))
        if game.get("queue_user_callback_failed_count"):
            callback_findings.append(
                "QueueUserCallback signal delivery failed count: {}.".format(
                    game["queue_user_callback_failed_count"]))

    # 4. GPU stalls
    runtime_gpu = bool(
        runtime is not None and (
            runtime.get("stage_summary")
            or runtime.get("stage_events", {}).get("counts_by_stage")))
    log_gpu = bool(
        (game is not None and (
            game.get("pipeline_creation", {}).get("total", 0) > 0
            or any(game.get("frame_capture", {}).get(key, 0) > 0
                   for key in ("enabled", "paused", "ok", "failed"))))
        or (console is not None and (
            console.get("swapchain_lines", 0) > 0
            or console.get("mvk_warn_count", 0) > 0)))
    if runtime_gpu:
        gpu_status = "measured"
    elif log_gpu:
        gpu_status = "partial"
    else:
        gpu_status = "unmeasured"
    pipeline = game.get("pipeline_creation", {}) if game else {}
    fence_reasons = (
        runtime.get("stage_events", {}).get("fence_wait_reasons", [])
        if runtime else [])
    stages = runtime.get("stage_summary", {}) if runtime else {}
    fence_total_us = sum(item.get("total_us", 0) for item in fence_reasons)
    top_reason = fence_reasons[0] if fence_reasons else None
    capture_pause = pitch.get("capture_pause") if pitch else None
    phase_bins = pitch.get("capture_phase_bins") if pitch else None
    bin_medians = [item["dt_ms"]["p50"] for item in phase_bins
                   if item and item["dt_ms"]["p50"] is not None] if phase_bins else []
    gpu_summary = {
        "pipeline_total": pipeline.get("total") if game else None,
        "pipeline_after_30s": pipeline.get("after_30s") if game else None,
        "pipeline_after_60s": pipeline.get("after_60s") if game else None,
        "pipeline_bursts_30s": pipeline.get("bursts_30s") if game else None,
        "pipeline_during_active_gameplay_phase12": (
            pipeline.get("during_active_gameplay_phase12")
            if game and pipeline.get("alignment_valid") else None),
        "pipeline_pre_match": (
            pipeline.get("pre_match")
            if game and pipeline.get("alignment_valid") else None),
        "pipeline_alignment_valid": bool(
            game and pipeline.get("alignment_valid")),
        "fence_wait_count": (
            stages.get("fence_wait", {}).get("count") if stages else None),
        "fence_wait_total_ms": (
            stages.get("fence_wait", {}).get("total_ms") if stages else None),
        "fence_wait_dominant_reason": (
            top_reason.get("reason") if top_reason else None),
        "fence_wait_dominant_total_ms": (
            top_reason.get("total_ms") if top_reason else None),
        "fence_wait_dominant_share": (
            _round(top_reason.get("total_us", 0) / fence_total_us)
            if top_reason and fence_total_us > 0 else None),
        "register_wait_total_ms": (
            stages.get("register_wait", {}).get("total_ms") if stages else None),
        "queue_acquire_total_ms": (
            stages.get("queue_acquire", {}).get("total_ms") if stages else None),
        "graphics_pipeline_stage_count": (
            stages.get("graphics_pipeline", {}).get("count") if stages else None),
        "host_present_total_ms": (
            stages.get("host_present", {}).get("total_ms") if stages else None),
        "frame_capture": game.get("frame_capture") if game else None,
        "capture_phase_bins_valid": bool(
            phase_bins is not None
            and (pitch.get("capture_phase_alignment") or {}).get("valid")),
        "capture_phase_bin_median_range_ms": (
            [_round(min(bin_medians)), _round(max(bin_medians))]
            if bin_medians else None),
        "capture_pause_seq": (
            [capture_pause["first_seq"], capture_pause["last_seq"]]
            if capture_pause else None),
        "capture_paused_max_dt_ms": (
            capture_pause["capture_paused"]["dt_ms"]["max"]
            if capture_pause else None),
        "capture_active_max_dt_ms": (
            capture_pause["capture_active"]["dt_ms"]["max"]
            if capture_pause else None),
        "capture_paused_hitches_gt_50ms": (
            capture_pause["capture_paused"]["hitch_counts"]["gt_50ms"]
            if capture_pause else None),
        "capture_active_hitches_gt_50ms": (
            capture_pause["capture_active"]["hitch_counts"]["gt_50ms"]
            if capture_pause else None),
        "swapchain_lines": console.get("swapchain_lines") if console else None,
        "mvk_warn_count": console.get("mvk_warn_count") if console else None,
        "mvk_error_count": console.get("mvk_error_count") if console else None,
        "resolve_waits": game.get("resolve_waits") if game else None,
    }
    gpu_findings = []
    if game is not None and pipeline.get("total", 0) > 0:
        gpu_findings.append(
            "Graphics pipeline state creation total {} (after 30 s: {}, after 60 s: {}; max 30 s bucket burst {}).".format(
                pipeline["total"], pipeline["after_30s"],
                pipeline["after_60s"], pipeline.get("max_burst_30s")))
        if pipeline.get("alignment_valid"):
            active_pipes = pipeline.get("during_active_gameplay_phase12")
            pre_pipes = pipeline.get("pre_match")
            gpu_findings.append(
                "Pipeline creations aligned by pitch/live wall offset: {} pre-match vs {} during active phase=12 gameplay.".format(
                    pre_pipes, active_pipes))
            if active_pipes == 0:
                gpu_findings.append(
                    "Zero pipeline creations occurred during active gameplay, so cold-cache pipeline compilation does not explain active-gameplay hitches in this trace.")
            elif active_pipes:
                gpu_findings.append(
                    "{} pipeline creation(s) occurred during active gameplay and are a candidate contributor.".format(
                        active_pipes))
        else:
            gpu_findings.append(
                "Pipeline creations during active gameplay vs pre-match are unmeasured; phase alignment requires pitch JSONL and live-samples wall-mono offset.")
    elif game is not None:
        gpu_findings.append(
            "No Creating graphics pipeline state lines were present in game.log.")
    if runtime_gpu:
        if top_reason is not None:
            gpu_findings.append(
                "Fence wait stage count={} total_ms={}; dominant reason {} ({} ms, share {}).".format(
                    stages.get("fence_wait", {}).get("count"),
                    stages.get("fence_wait", {}).get("total_ms"),
                    top_reason["reason"], top_reason["total_ms"],
                    gpu_summary["fence_wait_dominant_share"]))
        else:
            gpu_findings.append(
                "Fence wait stage summary present with count={} total_ms={}, but no >=1 ms fence_wait stage_event details are present for reason classification.".format(
                    stages.get("fence_wait", {}).get("count"),
                    stages.get("fence_wait", {}).get("total_ms")))
        if stages.get("queue_acquire"):
            gpu_findings.append(
                "Queue acquire stage count={} total_ms={} max_ms={}.".format(
                    stages["queue_acquire"].get("count"),
                    stages["queue_acquire"].get("total_ms"),
                    stages["queue_acquire"].get("max_ms")))
        if stages.get("register_wait"):
            gpu_findings.append(
                "Register wait stage count={} total_ms={} max_ms={}.".format(
                    stages["register_wait"].get("count"),
                    stages["register_wait"].get("total_ms"),
                    stages["register_wait"].get("max_ms")))
        for stage_name in ("graphics_pipeline", "host_present"):
            if stages.get(stage_name):
                gpu_findings.append(
                    "Stage {} count={} total_ms={} max_ms={}.".format(
                        stage_name, stages[stage_name].get("count"),
                        stages[stage_name].get("total_ms"),
                        stages[stage_name].get("max_ms")))
    else:
        gpu_findings.append(
            "Runtime stage timings (fence_wait, register_wait, queue_acquire, graphics_pipeline, host_present) are unmeasured: no runtime.jsonl stage records.")
    if game is not None and game.get("frame_capture", {}).get("enabled", 0) > 0:
        cap = game["frame_capture"]
        gpu_findings.append(
            "Frame capture lifecycle: enabled={} paused={} ok={} failed={}.".format(
                cap.get("enabled"), cap.get("paused"), cap.get("ok"),
                cap.get("failed")))
        if phase_bins is not None and (pitch or {}).get("capture_phase_alignment", {}).get("valid"):
            align = pitch["capture_phase_alignment"]
            gpu_findings.append(
                "500 ms capture-cycle phase binning valid: {} active intervals across 10 bins (median dt_ms range {}).".format(
                    align.get("active_intervals_binned"),
                    gpu_summary["capture_phase_bin_median_range_ms"]))
            if len(bin_medians) >= 2:
                gpu_findings.append(
                    "Capture-phase bin medians span {} ms to {} ms; periodic readback jitter is observable but is not established as the cause of larger stalls.".format(
                        min(bin_medians), max(bin_medians)))
        else:
            gpu_findings.append(
                "500 ms capture-cycle phase binning is unmeasured or invalid; requires pitch JSONL, live-samples frame metadata and a Frame capture: enabled timestamp.")
    if capture_pause:
        gpu_findings.append(
            "Capture pause seq {}:{} split: paused n={} max_dt_ms={} >50ms={} vs capture-active n={} max_dt_ms={} >50ms={}.".format(
                capture_pause["first_seq"], capture_pause["last_seq"],
                capture_pause["capture_paused"]["count"],
                capture_pause["capture_paused"]["dt_ms"]["max"],
                capture_pause["capture_paused"]["hitch_counts"]["gt_50ms"],
                capture_pause["capture_active"]["count"],
                capture_pause["capture_active"]["dt_ms"]["max"],
                capture_pause["capture_active"]["hitch_counts"]["gt_50ms"]))
    if console is not None:
        if console.get("swapchain_lines", 0) > 0:
            gpu_findings.append(
                "Console swapchain creation/recreation lines: {} (sizes {}).".format(
                    console["swapchain_lines"],
                    ", ".join(console.get("swapchain_sizes", [])) or "unknown"))
        if console.get("mvk_warn_count", 0) or console.get("mvk_error_count", 0):
            gpu_findings.append(
                "MoltenVK console counts: mvk-warn={} mvk-error={}.".format(
                    console.get("mvk_warn_count"), console.get("mvk_error_count")))
        if console.get("cal_debug_count", 0) > 0:
            gpu_findings.append(
                "Experimental CAL* debug printf occurrences: {} (tokens {}); candidate telemetry-build confound.".format(
                    console["cal_debug_count"], console.get("cal_debug_tokens")))
    if game is not None and game.get("resolve_waits", {}).get("present"):
        resolve = game["resolve_waits"]
        top_keys = resolve.get("top_keys") or []
        top = top_keys[0] if top_keys else None
        if top is not None:
            gpu_findings.append(
                "Vulkan resolve wait log lines: {} report(s), {} call(s), {} ms total; top key {} address={} length={} MiB had {} call(s) in {} report(s), total {} ms, mean {} ms, max report {} ms.".format(
                    resolve["total_reports"], resolve["total_calls"],
                    resolve["total_wait_ms"], top["key"], top["address"],
                    top["length_mib"], top["calls"], top["reports"],
                    top["total_wait_ms"], top["mean_wait_ms"],
                    top["max_report_wait_ms"]))
        else:
            gpu_findings.append(
                "Vulkan resolve wait log lines were present ({} report(s)).".format(
                    resolve["total_reports"]))
    if game is not None and game.get("ntcreatefile_failed_count", 0) > 0:
        gpu_findings.append(
            "[NtCreateFile] FAILED count {} (VFS probe failures during startup/loading; not proven causal for gameplay stalls).".format(
                game["ntcreatefile_failed_count"]))
    if gpu_status == "unmeasured":
        gpu_findings = [
            "GPU stalls are unmeasured: no runtime.jsonl stage timings and no game/console GPU lines were provided.",
        ]

    # 5. FPS and cadence
    host_cadence_measured = bool(
        game is not None
        and game.get("frame_cadence", {}).get("window_count", 0) > 0)
    guest_swap_measured = bool(
        guest is not None and guest.get("row_count", 0) > 0)
    capture_measured = bool(
        live is not None
        and live.get("capture_cadence", {}).get("measured"))
    pitch_measured = bool(pitch is not None and pitch.get("rows", 0) > 0)
    repeated_measured = bool(
        runtime is not None and runtime.get("record_counts", {}).get("frame_point", 0) > 0)
    if host_cadence_measured or guest_swap_measured or repeated_measured:
        fps_status = "measured"
    elif capture_measured or pitch_measured:
        fps_status = "partial"
    else:
        fps_status = "unmeasured"
    active_game = (
        pitch.get("active_gameplay") if pitch is not None else {
            "phase": ACTIVE_PHASE, "paused": 0, "count": 0,
            "duration_s": 0.0, "pub_rate_per_s": None,
            "tick_rate_per_s": None, "play_tick_rate_per_s": None,
            "dt_ms": _dt_stats([]),
            "hitch_counts": {"gt_40ms": 0, "gt_50ms": 0, "gt_67ms": 0,
                             "gt_100ms": 0, "gt_200ms": 0, "gt_500ms": 0},
            "catch_up": {"hitch_count_gt_50ms": 0,
                         "followed_within_8_intervals_by_lt_22ms": 0},
            "top_stalls": [],
        })
    phase_states = []
    if pitch is not None:
        for state in pitch.get("states", []):
            phase_states.append({
                "phase": state.get("phase"),
                "paused": state.get("paused"),
                "count": state.get("count"),
                "duration_s": state.get("duration_s"),
                "pub_rate_per_s": state.get("pub_rate_per_s"),
                "tick_rate_per_s": state.get("tick_rate_per_s"),
                "play_tick_rate_per_s": state.get("play_tick_rate_per_s"),
                "dt_ms": state.get("dt_ms"),
                "hitch_counts": state.get("hitch_counts"),
            })
    cadence_summary = {
        "guest_simulation": {
            "measured": pitch_measured,
            "phase": ACTIVE_PHASE,
            "paused": 0,
            "interval_count": active_game.get("count"),
            "duration_s": active_game.get("duration_s"),
            "pub_rate_per_s": active_game.get("pub_rate_per_s"),
            "tick_rate_per_s": active_game.get("tick_rate_per_s"),
            "play_tick_rate_per_s": active_game.get("play_tick_rate_per_s"),
            "dt_ms": active_game.get("dt_ms"),
            "hitch_counts": active_game.get("hitch_counts"),
            "catch_up_bursts": active_game.get("catch_up", {}).get(
                "followed_within_8_intervals_by_lt_22ms"),
            "note": "Guest simulation publication/tick rate is not display FPS.",
        },
        "host_presentation": {
            "measured": host_cadence_measured,
            "window_count": (
                game.get("frame_cadence", {}).get("window_count")
                if game else None),
            "total_seconds": (
                game.get("frame_cadence", {}).get("total_seconds")
                if game else None),
            "host_presents_per_s": (
                game.get("frame_cadence", {}).get("host_presents_per_s")
                if game else None),
            "observed_new_outputs_per_s": (
                game.get("frame_cadence", {}).get("observed_new_outputs_per_s")
                if game else None),
            "total_presents": (
                game.get("frame_cadence", {}).get("total_presents")
                if game else None),
            "total_repeated": (
                game.get("frame_cadence", {}).get("total_repeated")
                if game else None),
            "total_skipped": (
                game.get("frame_cadence", {}).get("total_skipped")
                if game else None),
            "new_frame_gap_max_ms": (
                game.get("frame_cadence", {}).get("new_frame_gap_max_ms")
                if game else None),
            "note": "Host presents/new outputs are queued presentation cadence, not physical scanout.",
        },
        "guest_swap": {
            "measured": guest_swap_measured,
            "row_count": guest.get("row_count") if guest else None,
            "frame_time_ms": guest.get("frame_time_ms") if guest else None,
            "note": "guest-perf.csv frame_time_us measures guest swap timings, not simulation or display FPS.",
        },
        "repeated_presents": {
            "measured": repeated_measured,
            "present_queued_total": (
                runtime.get("frame_points", {}).get("present_queued_total")
                if runtime else None),
            "repeated_presents": (
                runtime.get("frame_points", {}).get("repeated_presents")
                if runtime else None),
            "unique_present_keys": (
                runtime.get("frame_points", {}).get("unique_present_keys")
                if runtime else None),
            "dropped_points": (
                runtime.get("frame_summary", {}).get("dropped_points")
                if runtime else None),
            "note": "Repeated host present points count duplicate queued presents and must not be reported as new frames.",
        },
        "capture_cadence": (
            live.get("capture_cadence") if live is not None else {
                "measured": False, "not_fps": True, "interval_ms": None,
                "unique_frames": None,
                "note": "No live-samples JSONL was provided; capture cadence is unmeasured and is not FPS.",
            }),
        "phase_states": phase_states,
    }
    fps_findings = []
    if pitch is not None:
        sim = cadence_summary["guest_simulation"]
        if sim["interval_count"]:
            fps_findings.append(
                "Guest simulation active gameplay (phase=12, paused=0): n={} intervals over {} s, pub_rate={}/s, tick_rate={}/s, play_tick_rate={}/s, dt_ms median={} p95={} max={}.".format(
                    sim["interval_count"], sim["duration_s"], sim["pub_rate_per_s"],
                    sim["tick_rate_per_s"], sim["play_tick_rate_per_s"],
                    sim["dt_ms"]["p50"] if sim["dt_ms"] else None,
                    sim["dt_ms"]["p95"] if sim["dt_ms"] else None,
                    sim["dt_ms"]["max"] if sim["dt_ms"] else None))
            fps_findings.append(
                "Active gameplay hitch counts (>40/>50/>67/>100/>200/>500 ms): {} / {} / {} / {} / {} / {}; catch-up bursts after >50 ms hitches: {}.".format(
                    sim["hitch_counts"]["gt_40ms"], sim["hitch_counts"]["gt_50ms"],
                    sim["hitch_counts"]["gt_67ms"], sim["hitch_counts"]["gt_100ms"],
                    sim["hitch_counts"]["gt_200ms"], sim["hitch_counts"]["gt_500ms"],
                    sim["catch_up_bursts"]))
            fps_findings.append(
                "Guest simulation average rates are not display FPS; catch-up bursts can preserve average tick rate while the displayed output cadence drops.")
        else:
            fps_findings.append(
                "No active phase=12 paused=0 gameplay intervals were present in pitch JSONL; active simulation rate is measured as zero intervals.")
        other_states = [
            state for state in phase_states
            if not (state["phase"] == ACTIVE_PHASE and state["paused"] == 0)
            and state.get("count")
        ]
        if other_states:
            fps_findings.append(
                "Other (phase, paused) states are kept separate from active gameplay: {}.".format(
                    "; ".join(
                        "phase={},paused={} n={} dt_p50={}".format(
                            state["phase"], state["paused"], state["count"],
                            state["dt_ms"]["p50"] if state["dt_ms"] else None)
                        for state in other_states)))
        fps_findings.append(
            "Pitch sequence gaps are excluded from dt_ms and rate statistics; phase=12 paused=0 is reported separately from phase=10 paused=1 and other states.")
        if pitch.get("sequence_gaps", {}).get("count"):
            fps_findings.append(
                "Pitch sequence gaps observed: {} gap(s), {} missing sequence(s); no dt_ms was computed across a gap.".format(
                    pitch["sequence_gaps"]["count"],
                    pitch["sequence_gaps"]["missing_sequences"]))
    else:
        fps_findings.append(
            "Guest simulation rate is unmeasured: no pitch JSONL was provided.")
    if host_cadence_measured:
        host = cadence_summary["host_presentation"]
        fps_findings.append(
            "Host presentation cadence: {} windows, host_presents_per_s={}, observed_new_outputs_per_s={}, repeated={}, skipped={}, new-frame gap max={} ms.".format(
                host["window_count"], host["host_presents_per_s"],
                host["observed_new_outputs_per_s"], host["total_repeated"],
                host["total_skipped"], host["new_frame_gap_max_ms"]))
    else:
        fps_findings.append(
            "Host presentation FPS/new-output cadence is unmeasured (no VulkanFrameCadence windows).")
    if guest_swap_measured:
        swap = cadence_summary["guest_swap"]
        fps_findings.append(
            "Guest swap cadence from guest-perf.csv: {} positive rows; frame_time_ms median={} p95={} max={} (not display FPS).".format(
                swap["row_count"], swap["frame_time_ms"]["median"],
                swap["frame_time_ms"]["p95"], swap["frame_time_ms"]["max"]))
    else:
        fps_findings.append(
            "Guest swap cadence is unmeasured (no guest-perf.csv rows).")
    if repeated_measured:
        rep = cadence_summary["repeated_presents"]
        fps_findings.append(
            "Runtime frame_point repeated presents={} (present_queued={}, unique keys={}, dropped_points={}); repeated presents are distinct from new displayed outputs.".format(
                rep["repeated_presents"], rep["present_queued_total"],
                rep["unique_present_keys"], rep["dropped_points"]))
    else:
        fps_findings.append(
            "Repeated-present frame_point counters are unmeasured (no runtime.jsonl frame_point records).")
    capture = cadence_summary["capture_cadence"]
    if capture.get("measured"):
        fps_findings.append(
            "Capture metadata cadence: interval_ms={}, unique_frames={}, samples={}, observed_capture_rate={}/s, not_fps=true; capture cadence is never FPS.".format(
                capture.get("interval_ms"), capture.get("unique_frames"),
                capture.get("samples_with_meta"),
                capture.get("observed_capture_rate_per_s")))
    else:
        fps_findings.append(
            "Capture metadata cadence is unmeasured (no latest-frame.txt metadata in live samples).")
    if capture_pause:
        fps_findings.append(
            "Capture-paused vs capture-active active gameplay split: paused n={} >50ms={} max={} ms; active n={} >50ms={} max={} ms.".format(
                capture_pause["capture_paused"]["count"],
                capture_pause["capture_paused"]["hitch_counts"]["gt_50ms"],
                capture_pause["capture_paused"]["dt_ms"]["max"],
                capture_pause["capture_active"]["count"],
                capture_pause["capture_active"]["hitch_counts"]["gt_50ms"],
                capture_pause["capture_active"]["dt_ms"]["max"]))
    if pitch is not None and pitch.get("capture_phase_alignment"):
        align = pitch["capture_phase_alignment"]
        if align.get("valid"):
            fps_findings.append(
                "Capture cycle phase binning valid using {} (interval {} ms, anchor {}); 10 phase bins computed for capture-active gameplay.".format(
                    align.get("anchor_source"), align.get("interval_ms"),
                    align.get("anchor_epoch_ns")))
        else:
            fps_findings.append(
                "Capture cycle phase binning is unmeasured/invalid: {}.".format(
                    align.get("reason")))

    axes = {
        "sdl_inserted_silence": _make_axis(
            silence_status, silence_summary, silence_findings),
        "guest_audio_submission": _make_axis(
            submission_status, submission_summary, submission_findings),
        "callback_and_scheduling": _make_axis(
            callback_status, callback_summary, callback_findings),
        "gpu_stalls": _make_axis(gpu_status, gpu_summary, gpu_findings),
        "fps_and_cadence": _make_axis(
            fps_status, cadence_summary, fps_findings),
    }
    return axes


def _build_confounds(details):
    confounds = []
    console = details["console_log"]
    if console and console.get("cal_debug_count", 0) > 0:
        confounds.append(
            "Experimental CAL* debug printfs are present in console.log ({} occurrences: {}); candidate telemetry-build confound, do not equate results with the canonical non-telemetry release build.".format(
                console["cal_debug_count"], console.get("cal_debug_tokens")))
    game = details["game_log"]
    if game:
        capture = game.get("frame_capture", {})
        if capture.get("enabled", 0) > 0:
            confounds.append(
                "Frame capture readback was enabled during this session; compare capture-paused and capture-active windows before attributing periodic jitter to gameplay.")
        online = game.get("online_log", {})
        if online.get("online_line_count", 0) > 0:
            confounds.append(
                "[ONLINE] logging volume ({} lines, {} WSAWaitForMultipleEvents, rate {} /s) is a candidate background I/O confound, not established causal.".format(
                    online["online_line_count"], online["wsa_wait_count"],
                    online.get("wsa_wait_rate_per_s")))
        if game.get("ntcreatefile_failed_count", 0) > 0:
            confounds.append(
                "[NtCreateFile] FAILED lines ({}) indicate missing-file VFS probes during startup/loading and may overlap cold-cache pipeline work.".format(
                    game["ntcreatefile_failed_count"]))
    runtime = details["runtime_jsonl"]
    if runtime is None:
        confounds.append(
            "No runtime.jsonl was provided: SDL inserted silence and guest audio submission counters are unmeasured and cannot be inferred from logs alone.")
    if details["live_samples"] is None:
        confounds.append(
            "No live-samples JSONL was provided: external per-thread CPU/RSS scheduling and capture metadata cadence are unmeasured.")
    return confounds


def _build_limits(details):
    limits = [
        "Current SDK submit_gap_max_us, callback_gap_max_us and callback_max_us are run-wide latched maxima, not per-window maxima; a single startup gap can hide later in-match jitter.",
        "Missing signals are reported as unmeasured and do not imply absence of a failure mechanism; synthetic or sparse fixtures cannot establish real gameplay causation.",
        "Guest simulation publication/tick rate, guest swap cadence, host new-output cadence, repeated host presents and latest-frame capture cadence measure different layers and are never interchangeable.",
        "Capture cadence is bounded by the 500 ms capture interval and is never FPS; repeated host presents are not new displayed frames.",
        "Pitch dt_ms is computed only between adjacent sequence numbers; intervals across a sequence gap are excluded.",
        "Runtime stage_event details are filtered below 1 ms except failures, so event counts may differ from aggregate stage_summary counts; nested stages overlap and must not be summed.",
        "Fence wait stage_event reason classification uses key2 enum values; stage_summary alone does not identify a reason.",
        "External 1 Hz ps/ps -M samples cannot by themselves distinguish host preemption/memory compression from short in-process Vulkan waits, and thread_count mismatches skip per-thread comparisons.",
        "RSS is macOS ps resident size, distinct from physical footprint; abrupt RSS drops are observations, not proof of memory compression or causation.",
        "Priority decay observations (pri numeric prefix <31 on active threads with cpu >=15%) are external scheduling hints, not direct preemption attribution.",
        "Audio endpoint logs and zero inserted silence do not prove clean physical audio playback or audible quality.",
        "Capture-paused windows may be too short to prove absence of rare hitches; frame_capture phase bins show periodic jitter, not proof of a specific stall cause.",
        "Overlap between pitch hitches and CPU/RSS drop seconds is correlational and does not establish causation.",
        "GPU stage timings describe instrumented principal commands, not the whole frame; host presents are queued presentations, not physical scanout or input latency.",
    ]
    if details["game_log"] is None:
        limits.append("No game.log or fifastreet.log was provided; log-derived pipeline, cadence, capture and online signals are unmeasured.")
    if details["console_log"] is None:
        limits.append("No console.log was provided; MoltenVK swapchain/warn/error and CAL* debug counts are unmeasured.")
    if details["pitch"] is None:
        limits.append("No pitch JSONL was provided; guest simulation timing, sequence gaps and catch-up bursts are unmeasured.")
    if details["guest_perf_csv"] is None:
        limits.append("No guest-perf.csv was provided; guest swap cadence is unmeasured.")
    return limits


def _discover_session(session_dir):
    if session_dir is None:
        return {}
    base = Path(session_dir)
    discovered = {"game_log": None, "console_log": None,
                  "runtime_jsonl": None, "guest_perf_csv": None}
    for name in ("game.log", "fifastreet.log"):
        candidate = base / name
        if candidate.is_file():
            discovered["game_log"] = candidate
            break
    for key, name in (("console_log", "console.log"),
                      ("runtime_jsonl", "runtime.jsonl"),
                      ("guest_perf_csv", "guest-perf.csv")):
        candidate = base / name
        if candidate.is_file():
            discovered[key] = candidate
    return discovered


def analyze(session_dir=None, game_log_path=None, console_log_path=None,
            runtime_jsonl_path=None, guest_perf_csv_path=None,
            pitch_jsonl_paths=None, live_samples_path=None,
            capture_pause_seq=None, keep_paths=False):
    discovered = _discover_session(session_dir)
    game_path = Path(game_log_path) if game_log_path else discovered.get("game_log")
    console_path = Path(console_log_path) if console_log_path else discovered.get("console_log")
    runtime_path = Path(runtime_jsonl_path) if runtime_jsonl_path else discovered.get("runtime_jsonl")
    guest_path = Path(guest_perf_csv_path) if guest_perf_csv_path else discovered.get("guest_perf_csv")

    game = None
    if game_path is not None and Path(game_path).is_file():
        game = parse_game_log(game_path, keep_paths=keep_paths)
    console = None
    if console_path is not None and Path(console_path).is_file():
        console = parse_console_log(console_path, keep_paths=keep_paths)
    runtime = None
    if runtime_path is not None and Path(runtime_path).is_file():
        runtime = parse_runtime_jsonl(runtime_path, keep_paths=keep_paths)
    guest = None
    if guest_path is not None and Path(guest_path).is_file():
        guest = parse_guest_perf_csv(guest_path, keep_paths=keep_paths)
    live = None
    if live_samples_path is not None:
        live = parse_live_samples(live_samples_path, keep_paths=keep_paths)
    pitch_paths = [Path(path) for path in (pitch_jsonl_paths or [])
                   if Path(path).is_file()]
    pitch = None
    active_intervals = []
    if pitch_paths:
        pitch, active_intervals = parse_pitch_inputs(
            pitch_paths, capture_pause_range=capture_pause_seq,
            keep_paths=keep_paths)
        if pitch.get("rows", 0) == 0:
            # Files existed but contained no usable rows; keep details but note.
            pass
    if game is not None and pitch is not None:
        align_pipeline_phases(game, pitch, live)
    if pitch is not None:
        compute_capture_phase_bins(
            pitch, active_intervals, live, game, capture_pause_seq)
    if live is not None:
        correlate_pitch_hitches(live, pitch)

    details = {
        "game_log": game,
        "console_log": console,
        "runtime_jsonl": runtime,
        "pitch": pitch,
        "live_samples": live,
        "guest_perf_csv": guest,
    }
    axes = _build_axes(details, capture_pause_seq)
    inputs_present = {
        "game_log": game is not None,
        "console_log": console is not None,
        "runtime_jsonl": runtime is not None,
        "pitch_jsonl": bool(pitch_paths),
        "live_samples": live is not None,
        "guest_perf_csv": guest is not None,
        "session_dir": session_dir is not None,
    }
    report = {
        "schema_version": SCHEMA_VERSION,
        "inputs_present": inputs_present,
        "axes": axes,
        "details": details,
        "confounds": _build_confounds(details),
        "limits": _build_limits(details),
    }
    return _sanitize_paths(report, keep_paths)


def format_report(report):
    lines = [
        "ReStreet match stutter offline analysis",
        "Inputs present: " + ", ".join(
            "{}={}".format(key, "yes" if value else "no")
            for key, value in report["inputs_present"].items()),
        "",
    ]
    order = (
        "sdl_inserted_silence",
        "guest_audio_submission",
        "callback_and_scheduling",
        "gpu_stalls",
        "fps_and_cadence",
    )
    for index, name in enumerate(order, 1):
        axis = report["axes"][name]
        lines.append("[{}] {}: {}".format(index, name, axis["status"]))
        summary = axis.get("summary")
        if summary:
            lines.append("    summary: " + json.dumps(
                summary, sort_keys=True, separators=(",", ":"),
                allow_nan=False))
        for finding in axis.get("findings", []):
            lines.append("    - " + finding)
        lines.append("")
    lines.append("Confounds:")
    if report.get("confounds"):
        for item in report["confounds"]:
            lines.append("  - " + item)
    else:
        lines.append("  - none flagged")
    lines.append("")
    lines.append("Limits:")
    for item in report.get("limits", []):
        lines.append("  - " + item)
    return "\n".join(lines)


def _parse_capture_pause(value):
    if not value:
        return None
    match = re.fullmatch(r"(\d+):(\d+)", str(value))
    if not match:
        raise argparse.ArgumentTypeError(
            "--capture-pause-seq must look like FIRST:LAST")
    first, last = int(match.group(1)), int(match.group(2))
    if first > last:
        raise argparse.ArgumentTypeError(
            "--capture-pause-seq requires FIRST <= LAST")
    return (first, last)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="diagnose-match-stutter.py",
        description="Offline ReStreet match-stutter analyzer (stdlib only).",
    )
    parser.add_argument("--session-dir", default=None,
                        help="session directory for auto-discovered logs/traces")
    parser.add_argument("--game-log", default=None)
    parser.add_argument("--console-log", default=None)
    parser.add_argument("--runtime-jsonl", default=None)
    parser.add_argument("--guest-perf-csv", default=None)
    parser.add_argument("--pitch-jsonl", action="append", default=[],
                        help="pitch JSONL (object or list format); repeatable")
    parser.add_argument("--live-samples", default=None,
                        help="live-samples JSONL file or directory of live-samples*.jsonl")
    parser.add_argument("--capture-pause-seq", type=_parse_capture_pause,
                        default=None, help="FIRST:LAST capture pause sequence range")
    parser.add_argument("--json-out", default=None,
                        help="write full JSON report to this path")
    parser.add_argument("--json-only", action="store_true",
                        help="print only JSON report to stdout")
    parser.add_argument("--keep-paths", action="store_true",
                        help="keep full input paths in report sources instead of basenames")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    report = analyze(
        session_dir=args.session_dir,
        game_log_path=args.game_log,
        console_log_path=args.console_log,
        runtime_jsonl_path=args.runtime_jsonl,
        guest_perf_csv_path=args.guest_perf_csv,
        pitch_jsonl_paths=args.pitch_jsonl,
        live_samples_path=args.live_samples,
        capture_pause_seq=args.capture_pause_seq,
        keep_paths=args.keep_paths,
    )
    if args.json_out:
        output_path = Path(args.json_out)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(report, indent=2, allow_nan=False) + "\n",
            encoding="utf-8")
    if args.json_only:
        print(json.dumps(report, indent=2, allow_nan=False))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
