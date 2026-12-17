#!/usr/bin/env bash
# Software-only callback tests. Does not initialize an audio device or window.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STANDALONE=0
if [[ "${1:-}" == "--standalone" ]]; then
  STANDALONE=1
  shift
fi
LIBS="${1:-${ROOT}/ReXGlue/out/mac-arm64/Release}"
OUT="${FIFA_RUNTIME_DIAG_TEST_OUT:-${ROOT}/build/macos/logs/runtime-diagnostics/tests}"
mkdir -p "${OUT}"

verify_offline_fixture() {
  python3 - "$1" <<'PY'
import json
import sys
from pathlib import Path

rows = [json.loads(line) for line in Path(sys.argv[1]).read_text().splitlines()]
assert rows[0]['type'] == 'session' and rows[0]['version'] == 1
assert rows[0]['steady_anchor_us'] > 0 and rows[0]['unix_anchor_us'] > 0

audio = [r for r in rows if r['type'] == 'audio']
win_rows = [r for r in audio if r['device_frames'] == 1024]
idle_rows = [r for r in audio if r['device_frames'] == 256]
assert len(win_rows) >= 2 and len(idle_rows) >= 2
assert len({r['id'] for r in win_rows}) == 1
assert len({r['id'] for r in idle_rows}) == 1
assert all(r['stream_channels'] == 6 and r['device_channels'] == 6 for r in win_rows)
assert all(r['stream_channels'] == 2 and r['device_channels'] == 2 for r in idle_rows)

new_fields = [
    'submit_gaps_gt_21ms', 'submit_gaps_gt_42ms', 'callback_gaps_gt_42ms',
    'window_submit_gap_max_us', 'window_callback_gap_max_us', 'window_callback_max_us',
    'window_queue_min', 'window_queue_max',
    'window_submit_gaps_gt_21ms', 'window_submit_gaps_gt_42ms',
    'window_callback_gaps_gt_42ms',
]
for row in audio:
    assert all(field in row for field in new_fields), row
    assert row['window_queue_min'] <= row['window_queue_max'], row

window1 = next(r for r in win_rows if r['window_submit_gap_max_us'] == 55000)
assert window1['window_callback_gap_max_us'] == 50000
assert window1['window_callback_max_us'] == 3000
assert window1['window_queue_min'] == 1 and window1['window_queue_max'] == 5
assert window1['window_submit_gaps_gt_21ms'] == 1
assert window1['window_submit_gaps_gt_42ms'] == 1
assert window1['window_callback_gaps_gt_42ms'] == 1
assert window1['submit_gap_max_us'] == 55000 and window1['callback_gap_max_us'] == 50000
assert window1['callback_max_us'] == 3000 and window1['queue_max'] == 5
assert window1['submit_gaps_gt_21ms'] == 1
assert window1['submit_gaps_gt_42ms'] == 1 and window1['callback_gaps_gt_42ms'] == 1

window2 = next(r for r in win_rows if r['window_submit_gap_max_us'] == 5000)
assert win_rows.index(window1) < win_rows.index(window2)
assert window2['window_callback_gap_max_us'] == 10000
assert window2['window_callback_max_us'] == 200
assert window2['window_queue_min'] == 2 and window2['window_queue_max'] == 3
assert window2['window_submit_gaps_gt_21ms'] == 0
assert window2['window_submit_gaps_gt_42ms'] == 0
assert window2['window_callback_gaps_gt_42ms'] == 0

last = win_rows[-1]
assert last['closed'] == 1
assert last['queue_depth'] == 2
assert last['submit_gap_max_us'] == 55000 and last['callback_gap_max_us'] == 50000
assert last['callback_max_us'] == 3000 and last['queue_max'] == 5
assert last['submit_gaps_gt_21ms'] == 1
assert last['submit_gaps_gt_42ms'] == 1 and last['callback_gaps_gt_42ms'] == 1
for field in ('submit_gaps_gt_21ms', 'submit_gaps_gt_42ms', 'callback_gaps_gt_42ms'):
    window_field = 'window_' + field
    assert sum(r[window_field] for r in win_rows) == last[field], field
    values = [r[field] for r in win_rows]
    assert values == sorted(values), field

assert idle_rows[-1]['closed'] == 1
assert idle_rows[-1]['submitted'] == 1 and idle_rows[-1]['queue_max'] == 4
for row in idle_rows:
    assert row['window_queue_min'] == 4 and row['window_queue_max'] == 4, row
    assert row['window_submit_gap_max_us'] == 0, row
    assert row['window_callback_gap_max_us'] == 0, row
    assert row['window_callback_max_us'] == 0, row
    assert row['window_submit_gaps_gt_21ms'] == 0, row
    assert row['window_submit_gaps_gt_42ms'] == 0, row
    assert row['window_callback_gaps_gt_42ms'] == 0, row

events = [r for r in rows if r['type'] == 'stage_event']
assert all(r['end_us'] >= r['start_us'] >= 0 and r['duration_us'] == r['end_us']-r['start_us'] for r in events)
summary = {r['stage']: r for r in rows if r['type'] == 'stage_summary'}
assert summary['graphics_pipeline']['count'] == 1
assert summary['shader_translation']['count'] == 1 and summary['shader_translation']['failures'] == 1
assert summary['shader_module']['count'] == 600
assert all(r['active'] == 0 for r in summary.values())
dropped = summary['shader_module']['dropped_events']
assert len(events) + dropped == 602
print('PASS offline JSONL: multi-window reset/latched audio totals, idle queue bounds, aligned stages')
PY
}

# Direct-source standalone build, runs and benchmark (no SDL or librexruntime).
clang++ -std=c++23 -O2 -Wall -Wextra -DREX_RUNTIME_DIAG_STANDALONE \
  -I "${ROOT}/ReXGlue/include" \
  "${ROOT}/scripts/runtime_diagnostics_test.cpp" \
  "${ROOT}/ReXGlue/src/core/runtime_diagnostics.cpp" \
  -o "${OUT}/standalone-runtime-diagnostics-test" > "${OUT}/standalone-compile.log" 2>&1
RESTREET_PERF_DIAG= "${OUT}/standalone-runtime-diagnostics-test" | tee "${OUT}/standalone-disabled.txt"
RESTREET_PERF_DIAG="${OUT}/standalone-fixture.jsonl" \
  "${OUT}/standalone-runtime-diagnostics-test" --enabled | tee "${OUT}/standalone-enabled.txt"
verify_offline_fixture "${OUT}/standalone-fixture.jsonl"
RESTREET_PERF_DIAG= "${OUT}/standalone-runtime-diagnostics-test" --benchmark | tee "${OUT}/standalone-benchmark-disabled.txt"
RESTREET_PERF_DIAG="${OUT}/standalone-benchmark.jsonl" \
  "${OUT}/standalone-runtime-diagnostics-test" --benchmark | tee "${OUT}/standalone-benchmark-enabled.txt"

# Enabled standalone test under ThreadSanitizer.
clang++ -std=c++23 -O1 -g -fsanitize=thread -DREX_RUNTIME_DIAG_STANDALONE \
  -I "${ROOT}/ReXGlue/include" \
  "${ROOT}/scripts/runtime_diagnostics_test.cpp" \
  "${ROOT}/ReXGlue/src/core/runtime_diagnostics.cpp" -o "${OUT}/standalone-runtime-diagnostics-tsan"
RESTREET_PERF_DIAG="${OUT}/tsan-fixture.jsonl" TSAN_OPTIONS=halt_on_error=1 \
  "${OUT}/standalone-runtime-diagnostics-tsan" --enabled | tee "${OUT}/tsan-enabled.txt"
verify_offline_fixture "${OUT}/tsan-fixture.jsonl"

# Existing recorder stress test under ThreadSanitizer.
clang++ -std=c++23 -O1 -g -fsanitize=thread -I "${ROOT}/ReXGlue/include" \
  "${ROOT}/scripts/runtime_diagnostics_stress.cpp" \
  "${ROOT}/ReXGlue/src/core/runtime_diagnostics.cpp" -o "${OUT}/recorder-stress"
RESTREET_PERF_DIAG="${OUT}/stress.jsonl" TSAN_OPTIONS=halt_on_error=1 \
  "${OUT}/recorder-stress" | tee "${OUT}/stress.txt"
python3 - "${OUT}/stress.jsonl" <<'PY'
import json, sys
from pathlib import Path

rows = [json.loads(x) for x in Path(sys.argv[1]).read_text().splitlines()]
points = sum(r['type'] == 'frame_point' for r in rows)
summary = [r for r in rows if r['type'] == 'frame_summary'][-1]
assert points + summary['dropped_points'] == 4000

audio = [r for r in rows if r['type'] == 'audio']
assert audio
required = [
    'submit_gaps_gt_21ms', 'submit_gaps_gt_42ms', 'callback_gaps_gt_42ms',
    'window_submit_gap_max_us', 'window_callback_gap_max_us', 'window_callback_max_us',
    'window_queue_min', 'window_queue_max',
    'window_submit_gaps_gt_21ms', 'window_submit_gaps_gt_42ms',
    'window_callback_gaps_gt_42ms',
]
for row in audio:
    assert all(field in row for field in required), row
    assert row['window_queue_min'] <= row['window_queue_max'], row
last = audio[-1]
for field in ('submit_gaps_gt_21ms', 'submit_gaps_gt_42ms', 'callback_gaps_gt_42ms'):
    window_field = 'window_' + field
    assert sum(row[window_field] for row in audio) == last[field], field
    values = [row[field] for row in audio]
    assert values == sorted(values), field
print('PASS concurrent frame markers and audio window fields: exact recorded-plus-dropped and threshold conservation under ThreadSanitizer')
PY

if [[ "${STANDALONE}" -eq 0 ]]; then
  # Full build linked against librexruntime plus real SDL software-stream callback tests.
  clang++ -std=c++23 -O2 -fno-char8_t -DSPDLOG_FMT_EXTERNAL \
    -I "${ROOT}/ReXGlue/include" -I "${ROOT}/ReXGlue/thirdparty/simde" \
    -I "${ROOT}/ReXGlue/thirdparty/sdl3/include" \
    -I "${ROOT}/ReXGlue/thirdparty/spdlog/include" -I "${ROOT}/ReXGlue/thirdparty/fmt/include" \
    "${ROOT}/scripts/runtime_diagnostics_test.cpp" -L "${LIBS}" -lrexruntime \
    -Wl,-rpath,"${LIBS}" -o "${OUT}/runtime-diagnostics-test" > "${OUT}/compile.log" 2>&1
  RESTREET_PERF_DIAG= "${OUT}/runtime-diagnostics-test" | tee "${OUT}/disabled.txt"
  RESTREET_PERF_DIAG="${OUT}/fixture.jsonl" "${OUT}/runtime-diagnostics-test" --enabled | tee "${OUT}/enabled.txt"
  verify_offline_fixture "${OUT}/fixture.jsonl"
  python3 - "${OUT}/fixture.jsonl" <<'PY'
import json
import sys
from pathlib import Path
rows = [json.loads(line) for line in Path(sys.argv[1]).read_text().splitlines()]
audio = {r['id']: r for r in rows if r['type'] == 'audio' and r['device_frames'] == 512}
assert len(audio) == 2
assert all(r['consumed'] == 3 and r['silence_blocks'] == 4 and r['closed'] == 1 for r in audio.values())
assert {r['stream_channels'] for r in audio.values()} == {2,6}
print('PASS SDL JSONL: two probe streams preserved alongside offline multi-window probes')
PY
  RESTREET_PERF_DIAG= "${OUT}/runtime-diagnostics-test" --benchmark | tee "${OUT}/benchmark-disabled.txt"
  RESTREET_PERF_DIAG="${OUT}/benchmark.jsonl" "${OUT}/runtime-diagnostics-test" --benchmark | tee "${OUT}/benchmark-enabled.txt"
fi
