#!/usr/bin/env bash
#
# test-macos-spin-hooks.sh - offline behavioral tests for the opt-in guest
# spin-sleep hooks.
#
# Compiles the core policy header alone, then compiles guest_spin_hooks.cpp
# against the real ReXGlue hook/context/clock headers with stub original
# __imp__sub_* bodies and a deterministic fake guest clock. Each binary runs
# under -O2 and -O2 -fsanitize=address,undefined. Checks sleep policy bounds,
# fence backoff reset behavior, exact opt-in parsing, pass-through when
# disabled, and bounded sleep plus exact original delegation when enabled. No
# game data, built runtime, or game launch is used.
#
# Usage: scripts/test-macos-spin-hooks.sh
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CORE_HDR="${ROOT}/Installer/recomp-template/src/guest_spin_hooks_core.h"
HOOK_SRC="${ROOT}/Installer/recomp-template/src/guest_spin_hooks.cpp"
NOTIFIER_SRC="${ROOT}/ReXGlue/src/core/guest_fence_notifier.cpp"
CXX="${CXX:-/usr/bin/clang++}"

SDK_INC="${ROOT}/ReXGlue/include"
SIMDE_INC="${ROOT}/ReXGlue/thirdparty/simde"
SPDLOG_INC="${ROOT}/ReXGlue/thirdparty/spdlog/include"
FMT_INC="${ROOT}/ReXGlue/thirdparty/fmt/include"
HOOK_HDR="${SDK_INC}/rex/hook.h"

for file in "${CORE_HDR}" "${HOOK_SRC}" "${HOOK_HDR}"; do
  [[ -f "${file}" ]] || { echo "missing required file: ${file}" >&2; exit 2; }
done
for dir in "${SDK_INC}" "${SIMDE_INC}" "${SPDLOG_INC}" "${FMT_INC}"; do
  [[ -d "${dir}" ]] || { echo "missing ReXGlue dependency headers: ${dir}" >&2; exit 2; }
done
command -v "${CXX}" >/dev/null 2>&1 || { echo "C++ compiler not found: ${CXX}" >&2; exit 2; }

BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "${BUILD_DIR}"' EXIT

cat > "${BUILD_DIR}/spin_hooks_core_test.cpp" <<'EOF'
#include "guest_spin_hooks_core.h"

#include <cstdint>
#include <cstdio>
#include <limits>

using namespace restreet::spin;

namespace {

int g_failures = 0;

#define CHECK(cond)                                               \
  do {                                                            \
    if (!(cond)) {                                                \
      std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
      ++g_failures;                                               \
    }                                                             \
  } while (0)

void TestEnvParsing() {
  CHECK(EnabledFromEnvValue("1"));
  const char* disabled[] = {
      nullptr, "", "0", "00", "01", "10", " 1", "1 ", "true", "yes", "on", "2", "1\n",
  };
  for (const char* value : disabled) {
    CHECK(!EnabledFromEnvValue(value));
  }
}

void TestAddressPolicy() {
  // Timer timer+0..+31 must not touch zero page, MMIO, 0xE0000000 edge, or wrap.
  CHECK(!IsPlainTimerAddress(0x00000000u));
  CHECK(IsPlainTimerAddress(0x00010000u));
  CHECK(IsPlainTimerAddress(0x7EFFFFE0u));
  CHECK(!IsPlainTimerAddress(0x7EFFFFE1u));
  CHECK(!IsPlainTimerAddress(0x7EFFFFFFu));
  CHECK(!IsPlainTimerAddress(0x7F000000u));
  CHECK(!IsPlainTimerAddress(0x7F000020u));
  CHECK(!IsPlainTimerAddress(0x7FFFFFFFu));
  CHECK(IsPlainTimerAddress(0x80000000u));
  CHECK(!IsPlainTimerAddress(0xDFFFFFE8u));
  CHECK(IsPlainTimerAddress(0xE0000000u));
  CHECK(IsPlainTimerAddress(0xFFCFFFE0u));
  CHECK(!IsPlainTimerAddress(0xFFCFFFE1u));
  CHECK(!GuestReadableRange(0xFFD00000u, 4));
  CHECK(!IsPlainTimerAddress(0xFFFFFFE0u));
  CHECK(!IsPlainTimerAddress(0xFFFFFFE1u));
  CHECK(!IsPlainTimerAddress(0xFFFFFFFFu));

  CHECK(GuestReadableRange(0x00010000u, 4));
  CHECK(GuestReadableRange(0x7EFFFFFCu, 4));
  CHECK(!GuestReadableRange(0x0000FFFFu, 4));
  CHECK(!GuestReadableRange(0x7EFFFFFEu, 4));
  CHECK(!GuestReadableRange(0x7F000000u, 4));
  CHECK(GuestReadableRange(0x80000000u, 4));
  CHECK(!GuestReadableRange(0xDFFFFFFEu, 4));
  CHECK(GuestReadableRange(0xE0000000u, 4));
  CHECK(!GuestReadableRange(0xFFFFFFFFu, 4));
}

void TestLimitFrameratePolicy() {
  constexpr uint64_t kHz = 50'000'000ull;

  // Disabled, zero/negative rate, zero frequency.
  CHECK(ComputeLimitFramerateSleepNs(false, 1000, kHz, 60, 1000, kHz) == 0);
  CHECK(ComputeLimitFramerateSleepNs(true, 1000, kHz, 0, 1000, kHz) == 0);
  CHECK(ComputeLimitFramerateSleepNs(true, 1000, kHz, -60, 1000, kHz) == 0);
  CHECK(ComputeLimitFramerateSleepNs(true, 1000, 0, 60, 1000, kHz) == 0);

  // Past or exactly-at deadline.
  const uint64_t target = 1000 + kHz / 60;
  CHECK(ComputeLimitFramerateSleepNs(true, 1000, kHz, 60, target - 1, kHz) ==
        (0));  // remaining 1 tick = 20 ns, inside guard
  CHECK(ComputeLimitFramerateSleepNs(true, 1000, kHz, 60, target, kHz) == 0);
  CHECK(ComputeLimitFramerateSleepNs(true, 1000, kHz, 60, target + 100, kHz) == 0);

  // Inside or at the 1.5 ms guard: no sleep.
  CHECK(ComputeLimitFramerateSleepNs(true, 0, 50'000, 1, 0, kHz) == 0);
  CHECK(ComputeLimitFramerateSleepNs(true, 0, 75'000, 1, 0, kHz) == 0);
  // 1.50002 ms remaining leaves exactly 20 ns of allowed sleep.
  CHECK(ComputeLimitFramerateSleepNs(true, 0, 75'001, 1, 0, kHz) == 20);

  // Normal 16.67 ms frame gap: sleeps rem - guard, never overshoots.
  constexpr uint64_t kPeriodNs = 16'666'660;
  constexpr uint64_t kNormalSleep = kPeriodNs - kGuardNs;
  const uint64_t normal = ComputeLimitFramerateSleepNs(true, 123456, kHz, 60, 123456, kHz);
  CHECK(normal == 15'166'660);
  CHECK(normal == kNormalSleep);
  CHECK(normal + kGuardNs == kPeriodNs);
  CHECK(normal < kPeriodNs);
  // Zero tick frequency falls back to the 50 MHz guest clock.
  CHECK(ComputeLimitFramerateSleepNs(true, 123456, kHz, 60, 123456, 0) == normal);

  // Sanity cap: exactly 200 ms is allowed; anything above is left to the
  // original body rather than stalling.
  CHECK(ComputeLimitFramerateSleepNs(true, 0, 10'000'000, 1, 0, kHz) ==
        200'000'000ull - kGuardNs);
  CHECK(ComputeLimitFramerateSleepNs(true, 0, 10'000'001, 1, 0, kHz) == 0);
  CHECK(ComputeLimitFramerateSleepNs(true, 0, kHz, 1, 0, kHz) == 0);

  // Overflow safety on target addition and nanosecond conversion.
  constexpr uint64_t kMax = std::numeric_limits<uint64_t>::max();
  CHECK(ComputeLimitFramerateSleepNs(true, kMax - 100, kHz, 60, 0, kHz) == 0);
  CHECK(ComputeLimitFramerateSleepNs(true, 0, kMax, 1, 0, kHz) == 0);
  CHECK(ComputeLimitFramerateSleepNs(true, 0, 1ull << 40, 1, 0, kHz) == 0);
  CHECK(ComputeLimitFramerateSleepNs(true, 0, 1'000'000, 1, 0, 1) == 0);
}

void TestFenceBackoff() {
  CHECK(kFenceGuardedPolls == 8);
  CHECK(kFenceBackoffNs == 200'000);

  FenceSpinBackoff backoff;

  // First 8 unchanged polls return 0; poll 9+ sleeps 200 us.
  for (int i = 0; i < 8; ++i) {
    CHECK(backoff.Observe(0x1000, true, 10) == 0);
  }
  CHECK(backoff.Observe(0x1000, true, 10) == kFenceBackoffNs);
  CHECK(backoff.Observe(0x1000, true, 10) == kFenceBackoffNs);

  CHECK(backoff.Observe(0x1000, true, 10, 100) == 0);
  CHECK(backoff.Observe(0x1000, true, 10, 0) == 0);

  // Fence progress resets the count to zero.
  CHECK(backoff.Observe(0x1000, true, 11) == 0);
  for (int i = 0; i < 8; ++i) {
    CHECK(backoff.Observe(0x1000, true, 11) == 0);
  }
  CHECK(backoff.Observe(0x1000, true, 11) == kFenceBackoffNs);

  // A different wait context resets the count to zero.
  CHECK(backoff.Observe(0x2000, true, 11) == 0);
  for (int i = 0; i < 8; ++i) {
    CHECK(backoff.Observe(0x2000, true, 11) == 0);
  }
  CHECK(backoff.Observe(0x2000, true, 11) == kFenceBackoffNs);

  // An unreadable fence pointer resets the count and returns 0.
  CHECK(backoff.Observe(0x2000, false, 0) == 0);
  for (int i = 0; i < 8; ++i) {
    CHECK(backoff.Observe(0x2000, true, 11) == 0);
  }
  CHECK(backoff.Observe(0x2000, true, 11) == kFenceBackoffNs);
}

}  // namespace

int main() {
  TestEnvParsing();
  TestAddressPolicy();
  TestLimitFrameratePolicy();
  TestFenceBackoff();
  if (g_failures != 0) {
    std::printf("FAIL %d core spin-hook check(s) failed\n", g_failures);
    return 1;
  }
  std::printf("PASS core spin-hook policy tests\n");
  return 0;
}
EOF

cat > "${BUILD_DIR}/spin_hooks_test.cpp" <<'EOF'
#include "guest_spin_hooks_core.h"

#include <rex/chrono/clock.h>
#include <rex/hook.h>
#include <rex/memory/utils.h>

#include <sys/mman.h>

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>

#ifndef MAP_ANONYMOUS
#define MAP_ANONYMOUS MAP_ANON
#endif

REX_EXTERN(sub_82613E70);
REX_EXTERN(sub_826FCC30);
REX_EXTERN(__imp__sub_82613E70);
REX_EXTERN(__imp__sub_826FCC30);

namespace {

using HostClock = std::chrono::steady_clock;
using namespace restreet::spin;

constexpr uint64_t kTickHz = 50'000'000ull;
constexpr uint64_t kTickBase = 1'000'000'000ull;
constexpr size_t kMapSize = 0x100000;

constexpr uint32_t kTimerAddr = 0x20000;
constexpr uint32_t kWaitCtxAddr = 0x30000;
constexpr uint32_t kDeviceAddr = 0x40000;
constexpr uint32_t kFenceAddr = 0x50000;
constexpr uint32_t kWaitCtxAddr2 = 0x31000;
constexpr uint32_t kDeviceAddr2 = 0x41000;
constexpr uint32_t kFenceAddr2 = 0x51000;
constexpr uint32_t kUnreadableWaitCtx = 0x12000;

constexpr uint64_t kFastLimitNs = 5'000'000;
constexpr uint64_t kNoSleepBatchNs = 1'200'000;
constexpr uint64_t kBackoffMinNs = 100'000;
constexpr uint64_t kBackoffMaxNs = 100'000'000;
constexpr uint64_t kTimerMinNs = 5'000'000;
constexpr uint64_t kTimerMaxNs = 150'000'000;

int g_failures = 0;

#define CHECK(cond)                                               \
  do {                                                            \
    if (!(cond)) {                                                \
      std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
      ++g_failures;                                               \
    }                                                             \
  } while (0)

uint64_t FakeGuestTickCount() {
  static const HostClock::time_point origin = HostClock::now();
  const auto elapsed_ns =
      std::chrono::duration_cast<std::chrono::nanoseconds>(HostClock::now() - origin).count();
  const uint64_t ns = elapsed_ns < 0 ? 0 : static_cast<uint64_t>(elapsed_ns);
  return kTickBase + static_cast<uint64_t>(static_cast<__uint128_t>(ns) * kTickHz / 1'000'000'000ull);
}

uint64_t ElapsedNs(HostClock::time_point start, HostClock::time_point end) {
  const auto elapsed = std::chrono::duration_cast<std::chrono::nanoseconds>(end - start).count();
  return elapsed < 0 ? 0 : static_cast<uint64_t>(elapsed);
}

struct StubCall {
  uint64_t r3;
  uint64_t r4;
  uint64_t r5;
  uint8_t* base;
};

constexpr int kMaxCalls = 256;
StubCall g_timer_calls[kMaxCalls];
int g_timer_call_count = 0;
StubCall g_fence_calls[kMaxCalls];
int g_fence_call_count = 0;

void ClearTimerCalls() { g_timer_call_count = 0; }
void ClearFenceCalls() { g_fence_call_count = 0; }

void RecordCall(StubCall* calls, int* count, PPCContext& ctx, uint8_t* base) {
  if (*count < kMaxCalls) {
    calls[*count] = {ctx.r3.u64, ctx.r4.u64, ctx.r5.u64, base};
  }
  ++*count;
}

void WriteBe32(uint8_t* base, uint32_t address, uint32_t value) {
  rex::memory::store_and_swap<uint32_t>(base + address, value);
}

void WriteBe64(uint8_t* base, uint32_t address, uint64_t value) {
  rex::memory::store_and_swap<uint64_t>(base + address, value);
}

uint64_t CallTimer(uint8_t* base, uint32_t timer_addr, uint32_t rate) {
  ClearTimerCalls();
  const uint64_t expected_r3 = 0xCAFEBABE00000000ull | timer_addr;
  const uint64_t expected_r4 = 0xDEADBEEF00000000ull | rate;
  const uint64_t expected_r5 = 0x1122334455667788ull;
  PPCContext ctx{};
  ctx.r3.u64 = expected_r3;
  ctx.r4.u64 = expected_r4;
  ctx.r5.u64 = expected_r5;
  const auto start = HostClock::now();
  sub_82613E70(ctx, base);
  const auto end = HostClock::now();
  CHECK(g_timer_call_count == 1);
  if (g_timer_call_count == 1) {
    CHECK(g_timer_calls[0].r3 == expected_r3);
    CHECK(g_timer_calls[0].r4 == expected_r4);
    CHECK(g_timer_calls[0].r5 == expected_r5);
    CHECK(g_timer_calls[0].base == base);
  }
  CHECK(ctx.r3.u64 == expected_r3);
  CHECK(ctx.r4.u64 == expected_r4);
  CHECK(ctx.r5.u64 == expected_r5);
  return ElapsedNs(start, end);
}

uint64_t CallFence(uint8_t* base, uint32_t wait_ctx) {
  ClearFenceCalls();
  const uint64_t expected_r3 = 0xBEEFCAFE00000000ull | wait_ctx;
  const uint64_t expected_r4 = 0x0102030405060708ull;
  const uint64_t expected_r5 = 0x99AABBCCDDEEFF00ull;
  PPCContext ctx{};
  ctx.r3.u64 = expected_r3;
  ctx.r4.u64 = expected_r4;
  ctx.r5.u64 = expected_r5;
  const auto start = HostClock::now();
  sub_826FCC30(ctx, base);
  const auto end = HostClock::now();
  CHECK(g_fence_call_count == 1);
  if (g_fence_call_count == 1) {
    CHECK(g_fence_calls[0].r3 == expected_r3);
    CHECK(g_fence_calls[0].r4 == expected_r4);
    CHECK(g_fence_calls[0].r5 == expected_r5);
    CHECK(g_fence_calls[0].base == base);
  }
  CHECK(ctx.r3.u64 == expected_r3);
  CHECK(ctx.r4.u64 == expected_r4);
  CHECK(ctx.r5.u64 == expected_r5);
  return ElapsedNs(start, end);
}

void ConfigureFence(uint8_t* base, uint32_t wait_ctx, uint32_t device_addr, uint32_t fence_addr,
                    uint32_t word) {
  WriteBe32(base, wait_ctx, device_addr);
  WriteBe32(base, device_addr + kFencePointerOffset, fence_addr);
  WriteBe32(base, fence_addr, word);
}

void TestDisabled(uint8_t* base) {
  // A normal 16.67 ms timer deadline must pass straight through without sleep.
  WriteBe64(base, kTimerAddr, FakeGuestTickCount());
  WriteBe64(base, kTimerAddr + 24, kTickHz);
  const uint64_t timer_elapsed = CallTimer(base, kTimerAddr, 60);
  CHECK(timer_elapsed < kFastLimitNs);

  // Fence polling must pass straight through without any backoff sleeps.
  ConfigureFence(base, kWaitCtxAddr, kDeviceAddr, kFenceAddr, 100);
  ClearFenceCalls();
  const auto start = HostClock::now();
  for (int i = 0; i < 64; ++i) {
    PPCContext ctx{};
    ctx.r3.u64 = 0xBEEFCAFE00000000ull | kWaitCtxAddr;
    sub_826FCC30(ctx, base);
  }
  const uint64_t fence_elapsed = ElapsedNs(start, HostClock::now());
  CHECK(g_fence_call_count == 64);
  CHECK(fence_elapsed < kFastLimitNs);
}

void TestEnabledTimer(uint8_t* base) {
  // Normal 60 Hz deadline: bounded sleep then exact delegation.
  WriteBe64(base, kTimerAddr, FakeGuestTickCount());
  WriteBe64(base, kTimerAddr + 24, kTickHz);
  const uint64_t normal_elapsed = CallTimer(base, kTimerAddr, 60);
  CHECK(normal_elapsed >= kTimerMinNs);
  CHECK(normal_elapsed <= kTimerMaxNs);

  // Zero rate, zero frequency, past deadline, and >200 ms sanity cap: no sleep,
  // still exactly one original delegation.
  WriteBe64(base, kTimerAddr, FakeGuestTickCount());
  WriteBe64(base, kTimerAddr + 24, kTickHz);
  CHECK(CallTimer(base, kTimerAddr, 0) < kFastLimitNs);

  WriteBe64(base, kTimerAddr, FakeGuestTickCount());
  WriteBe64(base, kTimerAddr + 24, 0);
  CHECK(CallTimer(base, kTimerAddr, 60) < kFastLimitNs);

  WriteBe64(base, kTimerAddr, 0);
  WriteBe64(base, kTimerAddr + 24, kTickHz);
  CHECK(CallTimer(base, kTimerAddr, 60) < kFastLimitNs);

  WriteBe64(base, kTimerAddr, FakeGuestTickCount());
  WriteBe64(base, kTimerAddr + 24, kTickHz);
  CHECK(CallTimer(base, kTimerAddr, 1) < kFastLimitNs);

  // Invalid timer addresses are rejected before any guest read or sleep.
  CHECK(CallTimer(base, 0x7F000000u, 60) < kFastLimitNs);
  CHECK(CallTimer(base, 0xFFFFFFE1u, 60) < kFastLimitNs);
}

void TestEnabledFence(uint8_t* base) {
  // Fresh fence: first 8 unchanged polls do not sleep, poll 9+ sleeps 200 us.
  ConfigureFence(base, kWaitCtxAddr, kDeviceAddr, kFenceAddr, 100);
  const auto first_batch_start = HostClock::now();
  for (int i = 0; i < 8; ++i) {
    CallFence(base, kWaitCtxAddr);
  }
  CHECK(ElapsedNs(first_batch_start, HostClock::now()) < kNoSleepBatchNs);

  const uint64_t poll9 = CallFence(base, kWaitCtxAddr);
  CHECK(poll9 >= kBackoffMinNs);
  CHECK(poll9 <= kBackoffMaxNs);
  const uint64_t poll10 = CallFence(base, kWaitCtxAddr);
  CHECK(poll10 >= kBackoffMinNs);
  CHECK(poll10 <= kBackoffMaxNs);

  // Fence progress resets the backoff and returns to zero-latency polling.
  WriteBe32(base, kFenceAddr, 101);
  const auto reset_batch_start = HostClock::now();
  CallFence(base, kWaitCtxAddr);  // fence word changed: reset, no sleep
  for (int i = 0; i < 8; ++i) {
    CallFence(base, kWaitCtxAddr);
  }
  CHECK(ElapsedNs(reset_batch_start, HostClock::now()) < kNoSleepBatchNs);
  const uint64_t progress_poll9 = CallFence(base, kWaitCtxAddr);
  CHECK(progress_poll9 >= kBackoffMinNs);
  CHECK(progress_poll9 <= kBackoffMaxNs);

  // A different wait context resets the backoff too.
  ConfigureFence(base, kWaitCtxAddr2, kDeviceAddr2, kFenceAddr2, 200);
  const auto ctx_batch_start = HostClock::now();
  CallFence(base, kWaitCtxAddr2);  // wait ctx changed: reset, no sleep
  for (int i = 0; i < 8; ++i) {
    CallFence(base, kWaitCtxAddr2);
  }
  CHECK(ElapsedNs(ctx_batch_start, HostClock::now()) < kNoSleepBatchNs);
  const uint64_t ctx_poll9 = CallFence(base, kWaitCtxAddr2);
  CHECK(ctx_poll9 >= kBackoffMinNs);
  CHECK(ctx_poll9 <= kBackoffMaxNs);

  // Unreadable fence pointer never sleeps and still delegates every poll.
  const auto unreadable_start = HostClock::now();
  for (int i = 0; i < 10; ++i) {
    CallFence(base, kUnreadableWaitCtx);
  }
  CHECK(ElapsedNs(unreadable_start, HostClock::now()) < kNoSleepBatchNs);
}

}  // namespace

namespace rex::chrono {

uint64_t Clock::QueryGuestTickCount() { return FakeGuestTickCount(); }
uint64_t Clock::guest_tick_frequency() { return kTickHz; }

}  // namespace rex::chrono

extern "C" REX_FUNC(__imp__sub_82613E70) {
  RecordCall(g_timer_calls, &g_timer_call_count, ctx, base);
}

extern "C" REX_FUNC(__imp__sub_826FCC30) {
  RecordCall(g_fence_calls, &g_fence_call_count, ctx, base);
}

int main(int argc, char** argv) {
  const bool enabled_mode = argc >= 2 && std::strcmp(argv[1], "enabled") == 0;
  const bool disabled_mode = argc >= 2 && std::strcmp(argv[1], "disabled") == 0;
  if (!enabled_mode && !disabled_mode) {
    std::printf("usage: %s [enabled|disabled]\n", argv[0]);
    return 2;
  }

  void* mapped = ::mmap(nullptr, kMapSize, PROT_READ | PROT_WRITE,
                        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
  if (mapped == MAP_FAILED) {
    std::printf("FAIL unable to map synthetic guest memory\n");
    return 1;
  }
  uint8_t* base = static_cast<uint8_t*>(mapped);
  std::memset(base, 0, kMapSize);

  if (enabled_mode) {
    TestEnabledTimer(base);
    TestEnabledFence(base);
  } else {
    TestDisabled(base);
  }

  ::munmap(mapped, kMapSize);

  if (g_failures != 0) {
    std::printf("FAIL %d spin-hook check(s) failed\n", g_failures);
    return 1;
  }
  const char* label = argc >= 3 ? argv[2] : "";
  std::printf("PASS spin hooks %s%s%s\n", enabled_mode ? "enabled" : "disabled",
              label[0] ? " " : "", label);
  return 0;
}
EOF

compile_and_run_core() {
  local mode="$1"
  local bin="${BUILD_DIR}/spin_hooks_core_test_${mode}"
  echo ">>> Compiling core spin-hook tests (${mode})..."
  if [[ "${mode}" == "sanitize" ]]; then
    "${CXX}" -std=c++23 -Wall -Wextra -Werror -O2 \
      -fsanitize=address,undefined -fno-sanitize-recover=all \
      -I "${ROOT}/Installer/recomp-template/src" \
      "${BUILD_DIR}/spin_hooks_core_test.cpp" -o "${bin}"
  else
    "${CXX}" -std=c++23 -Wall -Wextra -Werror -O2 \
      -I "${ROOT}/Installer/recomp-template/src" \
      "${BUILD_DIR}/spin_hooks_core_test.cpp" -o "${bin}"
  fi
  echo ">>> Running core spin-hook tests (${mode})..."
  "${bin}"
}

compile_and_run_hooks() {
  local mode="$1"
  local bin="${BUILD_DIR}/spin_hooks_test_${mode}"
  echo ">>> Compiling guest spin-hook integration test (${mode})..."
  if [[ "${mode}" == "sanitize" ]]; then
    "${CXX}" -std=c++23 -fno-char8_t -DSPDLOG_FMT_EXTERNAL -Wall -Wextra -Werror -O2 \
      -fsanitize=address,undefined -fno-sanitize-recover=all \
      -isystem "${SDK_INC}" -isystem "${SIMDE_INC}" \
      -isystem "${SPDLOG_INC}" -isystem "${FMT_INC}" \
      -I "${ROOT}/Installer/recomp-template/src" \
      "${HOOK_SRC}" "${NOTIFIER_SRC}" "${BUILD_DIR}/spin_hooks_test.cpp" -o "${bin}"
  else
    "${CXX}" -std=c++23 -fno-char8_t -DSPDLOG_FMT_EXTERNAL -Wall -Wextra -Werror -O2 \
      -isystem "${SDK_INC}" -isystem "${SIMDE_INC}" \
      -isystem "${SPDLOG_INC}" -isystem "${FMT_INC}" \
      -I "${ROOT}/Installer/recomp-template/src" \
      "${HOOK_SRC}" "${NOTIFIER_SRC}" "${BUILD_DIR}/spin_hooks_test.cpp" -o "${bin}"
  fi

  echo ">>> Running disabled / non-exact opt-in fallback cases (${mode})..."
  env -u RESTREET_SPIN_SLEEP "${bin}" disabled "unset"
  RESTREET_SPIN_SLEEP=0 "${bin}" disabled "value=0"
  for value in "" "true" "01" " 1" "1 "; do
    RESTREET_SPIN_SLEEP="${value}" "${bin}" disabled "value=${value}"
  done

  echo ">>> Running enabled spin-hook cases (${mode})..."
  RESTREET_SPIN_SLEEP=1 "${bin}" enabled
}

compile_and_run_core optimize
compile_and_run_core sanitize
compile_and_run_hooks optimize
compile_and_run_hooks sanitize

echo "OK   guest spin-hook behavioral tests passed"
