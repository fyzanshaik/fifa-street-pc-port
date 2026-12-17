#!/usr/bin/env bash
#
# Offline verification suite for the macOS runtime/presenter/audio/critical-
# section/online-log performance fixes.
#
# No game launch, game data, built runtime or Vulkan/MoltenVK device is used.
#
#   bash scripts/test-macos-perf-fixes.sh
#
# Env overrides:
#   CXX  C++ compiler (default: clang++)
#   REXGLUE_PERF_FIXES_WORK  output directory
#                            (default: build/macos/logs/perf-fixes)

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="${REXGLUE_PERF_FIXES_WORK:-${ROOT}/build/macos/logs/perf-fixes}"
CXX="${CXX:-clang++}"

fail() { echo "ERROR: $*" >&2; exit 1; }

for file in \
  "${ROOT}/ReXGlue/include/rex/thread.h" \
  "${ROOT}/ReXGlue/src/core/threading_posix.cpp" \
  "${ROOT}/ReXGlue/src/audio/audio_system.cpp" \
  "${ROOT}/ReXGlue/src/audio/xma_decoder.cpp" \
  "${ROOT}/ReXGlue/src/audio/sdl/sdl_audio_driver.cpp" \
  "${ROOT}/ReXGlue/src/system/xthread.cpp" \
  "${ROOT}/ReXGlue/src/kernel/xboxkrnl/xboxkrnl_rtl.cpp" \
  "${ROOT}/ReXGlue/src/kernel/xam/xam_net.cpp" \
  "${ROOT}/ReXGlue/src/ui/imgui_drawer.cpp" \
  "${ROOT}/ReXGlue/src/ui/vulkan/vulkan_presenter.cpp" \
  "${ROOT}/scripts/test-macos-drawable-recovery.sh"; do
  [[ -f "${file}" ]] || fail "missing required file: ${file}"
done

for dir in \
  "${ROOT}/ReXGlue/thirdparty/simde" \
  "${ROOT}/ReXGlue/thirdparty/spdlog/include" \
  "${ROOT}/ReXGlue/thirdparty/fmt/include"; do
  [[ -d "${dir}" ]] || fail "missing ReXGlue dependency headers: ${dir}"
done
command -v "${CXX}" >/dev/null 2>&1 || fail "C++ compiler not found: ${CXX}"

mkdir -p "${WORK}"

# ---------------------------------------------------------------------------
# 1. Structural checks binding the behavioral tests to the actual sources.
# ---------------------------------------------------------------------------
echo ">>> [structural] checking fixed source patterns"
python3 - "${ROOT}" <<'PY'
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
failures = 0

def check(name, condition, detail=""):
    global failures
    print(("PASS " if condition else "FAIL ") + name + (f" ({detail})" if detail and not condition else ""))
    if not condition:
        failures += 1

def read(rel):
    return (root / rel).read_text()

# P1-A: macOS always waits for the acquire fence before queue acquisition.
presenter = read("ReXGlue/src/ui/vulkan/vulkan_presenter.cpp")
mac_acquire = re.search(
    r"#if REX_PLATFORM_MAC\s*\n\s*const VkFence acquire_fence = paint_submission\.acquire_fence\(\);\s*\n"
    r"#else\s*\n\s*const VkFence acquire_fence = paint_context_\.swapchain_is_fifo\s*\n"
    r"\s*\? paint_submission\.acquire_fence\(\) : VK_NULL_HANDLE;\s*\n#endif",
    presenter,
)
check("P1-A macOS acquire fence is always used", mac_acquire is not None)

# P2-1: no draw work means no immediate drawer Begin/End.
imgui = read("ReXGlue/src/ui/imgui_drawer.cpp")
render_draw = re.search(
    r"void ImGuiDrawer::RenderDrawLists\(ImDrawData\* data, UIDrawContext& ui_draw_context\) \{(.*?)"
    r"immediate_drawer_->Begin\(",
    imgui,
    re.S,
)
check(
    "P2-1 RenderDrawLists returns before Begin on empty draw data",
    render_draw is not None
    and re.search(r"if \(!data \|\| data->CmdListsCount == 0\)\s*\{\s*return;\s*\}", render_draw.group(1))
    is not None,
)

# P0-C1: thread QoS API and call sites.
thread_h = read("ReXGlue/include/rex/thread.h")
check("P0-C1 SetCurrentThreadPriority declared", "void SetCurrentThreadPriority(int priority);" in thread_h)

posix = read("ReXGlue/src/core/threading_posix.cpp")
check("P0-C1 pthread/qos.h included on Apple", "#include <pthread/qos.h>" in posix)
check(
    "P0-C1 QoS priority mapping present",
    all(token in posix for token in (
        "MapPriorityToMacQoS",
        "QOS_CLASS_USER_INTERACTIVE",
        "QOS_CLASS_USER_INITIATED",
        "QOS_CLASS_DEFAULT",
        "QOS_CLASS_UTILITY",
        "QOS_CLASS_BACKGROUND",
        "pthread_set_qos_class_self_np",
    )),
)
check(
    "P0-C1 PosixThread stores requested_priority_ and applies it at entry",
    "requested_priority_.store(new_priority, std::memory_order_relaxed);" in posix
    and "thread->handle_.ApplyRequestedPriority();"
    in posix
    and posix.find("thread->handle_.ApplyRequestedPriority")
    < posix.find("start_routine();"),
)
check(
    "P0-C1 Apple set_priority avoids SCHED_FIFO/pthread_setschedparam permission failure",
    posix.count("pthread_setschedparam(") == 1,
)

audio_system = read("ReXGlue/src/audio/audio_system.cpp")
audio_worker = re.search(r"void AudioSystem::WorkerThreadMain\(\) \{(.*?)\n\}", audio_system, re.S)
check(
    "P0-C1 AudioSystem worker sets user-interactive priority",
    audio_worker is not None and "rex::thread::SetCurrentThreadPriority(2);" in audio_worker.group(1),
)
xma = read("ReXGlue/src/audio/xma_decoder.cpp")
xma_worker = re.search(r"void XmaDecoder::WorkerThreadMain\(\) \{(.*?)\n\}", xma, re.S)
check(
    "P0-C1 XmaDecoder worker sets user-interactive priority",
    xma_worker is not None and "rex::thread::SetCurrentThreadPriority(2);" in xma_worker.group(1),
)
xthread = read("ReXGlue/src/system/xthread.cpp")
check(
    "P0-C1 EAAudioCore threads raise priority in set_name and spawned lambda",
    xthread.count('thread_name_.find("EAAudioCore") != std::string::npos') >= 2
    and xthread.count("rex::thread::SetCurrentThreadPriority(2);") >= 2,
    f"find={xthread.count('EAAudioCore')} set={xthread.count('SetCurrentThreadPriority(2)')}",
)

# P0-C2: SDL callback releases frames_mutex_ before conversion/put/release.
sdl = read("ReXGlue/src/audio/sdl/sdl_audio_driver.cpp")
callback_start = sdl.find("void SDLAudioDriver::SDLCallback(")
callback = sdl[callback_start:]
lock_guard = callback.find("std::unique_lock<std::mutex> guard(driver->frames_mutex_);")
lock_open = callback.rfind("{", 0, lock_guard)
depth = 0
lock_close = -1
for i in range(lock_open, len(callback)):
    if callback[i] == "{":
        depth += 1
    elif callback[i] == "}":
        depth -= 1
        if depth == 0:
            lock_close = i
            break
locked_block = callback[lock_open:lock_close + 1] if lock_close != -1 else ""
check(
    "P0-C2 SDL callback pop lock block is narrow",
    lock_guard != -1
    and lock_close != -1
    and "SDL_PutAudioStreamData" not in locked_block
    and "sequential_6_BE_to_interleaved_2_LE" not in locked_block
    and "sequential_6_BE_to_interleaved_6_LE" not in locked_block
    and "semaphore_->Release" not in locked_block
    and "SetQueueDepth" in locked_block,
)
check(
    "P0-C2 SDL callback returns buffers to unused pool under lock after put",
    callback.find("SDL_PutAudioStreamData(stream, data, len)") != -1
    and callback.find("driver->frames_unused_.push(buffer);")
    > callback.find("SDL_PutAudioStreamData(stream, data, len)")
    and "std::lock_guard<std::mutex> guard(driver->frames_mutex_);" in callback,
)

# P1-C: critical section spin cap, read-first load and arch pause/yield.
rtl = read("ReXGlue/src/kernel/xboxkrnl/xboxkrnl_rtl.cpp")
crit = re.search(
    r"void RtlEnterCriticalSection_entry\(.*?\n\}", rtl, re.S
)
crit_text = crit.group(0) if crit else ""
check("P1-C critical section spin count capped at 2048", "std::min<uint32_t>(spin_count, 2048)" in crit_text)
check(
    "P1-C critical section reads lock_count before CAS",
    "__atomic_load_n(&cs->lock_count, __ATOMIC_RELAXED)" in crit_text
    and "lock_count == -1 && rex::thread::atomic_cas(-1, 0, &cs->lock_count)" in crit_text,
)
check(
    "P1-C failed spin emits yield/pause",
    'asm volatile("yield" ::: "memory");' in crit_text and "__builtin_ia32_pause();" in crit_text,
)

# P2-3: high-frequency online logs downgraded to debug.
xam_net = read("ReXGlue/src/kernel/xam/xam_net.cpp")
check(
    "P2-3 WSA wait/reset online logs are debug",
    'REXKRNL_INFO(\n      "[ONLINE] WSAWaitForMultipleEvents' not in xam_net
    and 'REXKRNL_INFO("[ONLINE] WSAResetEvent' not in xam_net
    and 'REXKRNL_DEBUG(\n      "[ONLINE] WSAWaitForMultipleEvents' in xam_net
    and xam_net.count('REXKRNL_DEBUG("[ONLINE] WSAResetEvent') == 1
    and xam_net.count('REXKRNL_DEBUG(\n      "[ONLINE] WSAResetEvent leave') == 1,
)

if failures:
    sys.exit(1)
PY

# ---------------------------------------------------------------------------
# 2. macOS QoS behavior test against the real threading_posix.cpp.
# ---------------------------------------------------------------------------
cat > "${WORK}/thread_qos_test.cpp" <<'EOF'
#include <array>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <memory>

#include <pthread.h>
#include <pthread/qos.h>

#include <rex/logging.h>
#include <rex/thread.h>
#include <rex/thread/timer_queue.h>

namespace rex {
static int g_log_lookups = 0;
spdlog::logger* GetLoggerRaw(LogCategoryId) {
  ++g_log_lookups;
  return nullptr;
}
LogCategoryId RegisterLogCategory(const char*) { return LogCategoryId(0); }
LogCategoryId RegisterLogSubcategory(const char*, LogCategoryId) { return LogCategoryId(0); }
}  // namespace rex

namespace rex::chrono {
uint64_t Clock::QueryHostSystemTime() { return 0; }
}

namespace rex::thread {
void TimerQueueWaitItem::Disarm() {}
std::weak_ptr<TimerQueueWaitItem> QueueTimerOnce(std::function<void(void*)>, void*,
                                                 TimerQueueWaitItem::clock::time_point) {
  return {};
}
std::weak_ptr<TimerQueueWaitItem> QueueTimerRecurring(std::function<void(void*)>, void*,
                                                       TimerQueueWaitItem::clock::time_point,
                                                       TimerQueueWaitItem::clock::duration) {
  return {};
}
}  // namespace rex::thread

namespace {
int failures = 0;
void Check(bool pass, const char* name) {
  std::printf("%s %s\n", pass ? "PASS" : "FAIL", name);
  failures += !pass;
}

struct QosObservation {
  qos_class_t qos = QOS_CLASS_UNSPECIFIED;
  int relative = -1;
};

QosObservation CurrentQos() {
  QosObservation observation;
  if (pthread_get_qos_class_np(pthread_self(), &observation.qos, &observation.relative) != 0) {
    observation.qos = QOS_CLASS_UNSPECIFIED;
  }
  return observation;
}
}  // namespace

int main() {
  struct PriorityCase {
    int priority;
    qos_class_t expected;
  };
  const PriorityCase cases[] = {
      {2, QOS_CLASS_USER_INTERACTIVE},   {7, QOS_CLASS_USER_INTERACTIVE},
      {1, QOS_CLASS_USER_INITIATED},     {0, QOS_CLASS_DEFAULT},
      {-1, QOS_CLASS_UTILITY},           {-2, QOS_CLASS_BACKGROUND},
      {-7, QOS_CLASS_BACKGROUND},
  };

  for (const PriorityCase& c : cases) {
    rex::thread::SetCurrentThreadPriority(c.priority);
    const QosObservation got = CurrentQos();
    const bool pass = got.qos == c.expected && got.relative == 0;
    char label[128];
    std::snprintf(label, sizeof(label),
                  "SetCurrentThreadPriority(%d) maps to qos 0x%x (got 0x%x, rel %d)", c.priority,
                  static_cast<unsigned>(c.expected), static_cast<unsigned>(got.qos),
                  got.relative);
    Check(pass, label);
  }

  struct SpawnedOutcome {
    std::atomic<int> entry_qos{-1};
    std::atomic<int> entry_relative{-1};
    std::atomic<int> self_qos{-1};
    std::atomic<int> self_relative{-1};
  };

  using Priorities = rex::thread::ThreadPriority;
  const PriorityCase thread_cases[] = {
      {Priorities::kLowest, QOS_CLASS_BACKGROUND},
      {Priorities::kBelowNormal, QOS_CLASS_UTILITY},
      {Priorities::kNormal, QOS_CLASS_DEFAULT},
      {Priorities::kAboveNormal, QOS_CLASS_USER_INITIATED},
      {Priorities::kHighest, QOS_CLASS_USER_INTERACTIVE},
  };
  for (const PriorityCase& c : thread_cases) {
    auto outcome = std::make_shared<SpawnedOutcome>();
    rex::thread::Thread::CreationParameters params;
    params.create_suspended = true;
    auto thread = rex::thread::Thread::Create(params, [outcome]() {
      const QosObservation entry = CurrentQos();
      outcome->entry_qos.store(static_cast<int>(entry.qos), std::memory_order_relaxed);
      outcome->entry_relative.store(entry.relative, std::memory_order_relaxed);
      rex::thread::Thread::GetCurrentThread()->set_priority(Priorities::kBelowNormal);
      const QosObservation self = CurrentQos();
      outcome->self_qos.store(static_cast<int>(self.qos), std::memory_order_relaxed);
      outcome->self_relative.store(self.relative, std::memory_order_relaxed);
    });
    if (!thread) {
      Check(false, "Thread::Create for QoS test");
      continue;
    }
    thread->set_priority(c.priority);
    thread->Resume();
    const auto wait = rex::thread::Wait(thread.get(), false, std::chrono::seconds(5));
    const bool joined = wait == rex::thread::WaitResult::kSuccess;
    const bool pass =
        joined && outcome->entry_qos.load() == static_cast<int>(c.expected) &&
        outcome->entry_relative.load() == 0 &&
        outcome->self_qos.load() == static_cast<int>(QOS_CLASS_UTILITY) &&
        outcome->self_relative.load() == 0;
    char label[160];
    std::snprintf(label, sizeof(label),
                  "PosixThread::set_priority(%d) applies qos 0x%x at entry and self qos 0x%x "
                  "(got entry 0x%x, self 0x%x)",
                  c.priority, static_cast<unsigned>(c.expected),
                  static_cast<unsigned>(QOS_CLASS_UTILITY),
                  static_cast<unsigned>(outcome->entry_qos.load()),
                  static_cast<unsigned>(outcome->self_qos.load()));
    Check(pass, label);
  }

  {
    auto ready = std::make_shared<std::atomic<bool>>(false);
    auto change = std::make_shared<std::atomic<bool>>(false);
    auto got = std::make_shared<std::atomic<int>>(-1);
    auto thread = rex::thread::Thread::Create({}, [ready, change, got]() {
      ready->store(true);
      while (!change->load()) rex::thread::Sleep(std::chrono::milliseconds(1));
      rex::thread::Sleep(std::chrono::milliseconds(1));
      got->store(static_cast<int>(CurrentQos().qos));
    });
    for (int i = 0; thread && !ready->load() && i < 2000; ++i) {
      rex::thread::Sleep(std::chrono::milliseconds(1));
    }
    if (thread) thread->set_priority(Priorities::kAboveNormal);
    change->store(true);
    Check(thread && ready->load() &&
          rex::thread::Wait(thread.get(), false, std::chrono::seconds(5)) ==
              rex::thread::WaitResult::kSuccess &&
          got->load() == static_cast<int>(QOS_CLASS_USER_INITIATED),
          "running target applies a cross-thread request at its next sleep");
  }

  Check(rex::g_log_lookups == 0,
        "QoS/priority changes emit no warning logs (including EPERM warnings)");

  std::printf("QoS checks: %d failure(s)\n", failures);
  return failures ? 1 : 0;
}
EOF

echo ""
echo ">>> [qos] compiling thread QoS test against real threading_posix.cpp"
"${CXX}" -std=c++23 -O2 -Wall -Wextra -pthread -DFMT_HEADER_ONLY \
  -I "${ROOT}/ReXGlue/include" \
  -I "${ROOT}/ReXGlue/thirdparty/simde" \
  -I "${ROOT}/ReXGlue/thirdparty/spdlog/include" \
  -I "${ROOT}/ReXGlue/thirdparty/fmt/include" \
  "${WORK}/thread_qos_test.cpp" \
  "${ROOT}/ReXGlue/src/core/threading_posix.cpp" \
  "${ROOT}/ReXGlue/src/core/atomic_posix.cpp" \
  "${ROOT}/ReXGlue/src/core/threading.cpp" \
  -o "${WORK}/thread_qos_test"
echo ">>> [qos] running thread QoS test"
"${WORK}/thread_qos_test"

# ---------------------------------------------------------------------------
# 3. Critical-section spin/fallback contention and recursion stress test.
# ---------------------------------------------------------------------------
cat > "${WORK}/critical_section_test.cpp" <<'EOF'
#include <algorithm>
#include <atomic>
#include <cassert>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <mutex>
#include <thread>
#include <vector>

#include <rex/thread/atomic.h>

namespace {

// Mirrors the auto-reset event used by RtlEnterCriticalSection's slow path.
struct TestAutoResetEvent {
  std::mutex mutex;
  std::condition_variable condition;
  bool signaled = false;

  void Set() {
    {
      std::lock_guard<std::mutex> lock(mutex);
      signaled = true;
    }
    condition.notify_one();
  }

  void Wait() {
    std::unique_lock<std::mutex> lock(mutex);
    condition.wait(lock, [this] { return signaled; });
    signaled = false;
  }
};

struct TestCriticalSection {
  int32_t lock_count = -1;
  std::atomic<uint32_t> owning_thread{0};
  int32_t recursion_count = 0;
  TestAutoResetEvent event;
};

// The spin portion mirrors RtlEnterCriticalSection_entry:
// read-first relaxed atomic load, CAS(-1 -> 0), capped at 2048 iterations,
// and arch pause/yield on failed spins, falling back to the auto-reset event.
void Enter(TestCriticalSection& cs, uint32_t thread_id, uint32_t spin_count) {
  if (cs.owning_thread.load(std::memory_order_acquire) == thread_id) {
    rex::thread::atomic_inc(&cs.lock_count);
    cs.recursion_count++;
    return;
  }
  spin_count = std::min<uint32_t>(spin_count, 2048);
  while (spin_count--) {
    const int32_t lock_count = __atomic_load_n(&cs.lock_count, __ATOMIC_RELAXED);
    if (lock_count == -1 && rex::thread::atomic_cas(-1, 0, &cs.lock_count)) {
      cs.owning_thread.store(thread_id, std::memory_order_release);
      cs.recursion_count = 1;
      return;
    }
#if defined(__aarch64__) || defined(_M_ARM64)
    asm volatile("yield" ::: "memory");
#elif defined(__x86_64__) || defined(_M_X64) || defined(__i386__)
    __builtin_ia32_pause();
#endif
  }
  if (rex::thread::atomic_inc(&cs.lock_count) != 0) {
    cs.event.Wait();
  }
  assert(cs.owning_thread.load(std::memory_order_acquire) == 0);
  cs.owning_thread.store(thread_id, std::memory_order_release);
  cs.recursion_count = 1;
}

void Leave(TestCriticalSection& cs, uint32_t thread_id) {
  assert(cs.owning_thread.load(std::memory_order_acquire) == thread_id);
  assert(cs.recursion_count > 0);
  if (--cs.recursion_count != 0) {
    rex::thread::atomic_dec(&cs.lock_count);
    return;
  }
  cs.owning_thread.store(0, std::memory_order_release);
  if (rex::thread::atomic_dec(&cs.lock_count) != -1) {
    cs.event.Set();
  }
}

}  // namespace

int main() {
  constexpr int kThreads = 6;
  constexpr int kIterations = 20000;

  TestCriticalSection cs;
  uint64_t protected_counter = 0;
  std::atomic<int> errors{0};

  std::vector<std::thread> threads;
  for (int t = 0; t < kThreads; ++t) {
    threads.emplace_back([&, t] {
      const uint32_t id = static_cast<uint32_t>(t + 1);
      for (int i = 0; i < kIterations; ++i) {
        // Alternate zero-spin slow path and capped spin path to exercise both.
        const uint32_t spin_count = (i & 1) ? 0 : 8 * 256;
        Enter(cs, id, spin_count);
        const uint64_t before = protected_counter;
        protected_counter = before + 1;
        if (cs.recursion_count != 1) {
          errors.fetch_add(1, std::memory_order_relaxed);
        }

        // Recursive re-entry must not deadlock and must preserve exclusion.
        Enter(cs, id, spin_count);
        if (cs.recursion_count != 2) {
          errors.fetch_add(1, std::memory_order_relaxed);
        }
        protected_counter = protected_counter + 1;
        Leave(cs, id);
        if (cs.recursion_count != 1) {
          errors.fetch_add(1, std::memory_order_relaxed);
        }
        Leave(cs, id);
      }
    });
  }
  for (std::thread& thread : threads) {
    thread.join();
  }

  const uint64_t expected = static_cast<uint64_t>(kThreads) * kIterations * 2;
  const bool passed = errors.load() == 0 && protected_counter == expected &&
                      cs.lock_count == -1 && cs.owning_thread.load() == 0 &&
                      cs.recursion_count == 0;
  std::printf("%s critical-section contention: counter=%llu expected=%llu errors=%d lock=%d owner=%u "
              "recursion=%d\n",
              passed ? "PASS" : "FAIL", static_cast<unsigned long long>(protected_counter),
              static_cast<unsigned long long>(expected), errors.load(), cs.lock_count,
              cs.owning_thread.load(), cs.recursion_count);
  return passed ? 0 : 1;
}
EOF

echo ""
echo ">>> [critical-section] compiling contention stress test"
"${CXX}" -std=c++23 -O2 -Wall -Wextra -pthread \
  -I "${ROOT}/ReXGlue/include" \
  "${WORK}/critical_section_test.cpp" \
  "${ROOT}/ReXGlue/src/core/atomic_posix.cpp" \
  -o "${WORK}/critical_section_test"
echo ">>> [critical-section] running contention stress test"
"${WORK}/critical_section_test"

echo ""
echo ">>> [critical-section] compiling ThreadSanitizer contention test"
"${CXX}" -std=c++23 -O1 -g -fsanitize=thread -Wall -Wextra -pthread \
  -I "${ROOT}/ReXGlue/include" \
  "${WORK}/critical_section_test.cpp" \
  "${ROOT}/ReXGlue/src/core/atomic_posix.cpp" \
  -o "${WORK}/critical_section_test_tsan"
echo ">>> [critical-section] running ThreadSanitizer contention test"
TSAN_OPTIONS=halt_on_error=1 "${WORK}/critical_section_test_tsan"

# ---------------------------------------------------------------------------
# 4. Existing presenter acquire-recovery regression test.
# ---------------------------------------------------------------------------
echo ""
echo ">>> [drawable-recovery] running existing presenter acquire recovery test"
bash "${ROOT}/scripts/test-macos-drawable-recovery.sh"

echo ""
echo "==========================================================================="
echo "PASS: macOS perf fixes offline verification passed"
echo "==========================================================================="
