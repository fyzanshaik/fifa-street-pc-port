// Opt-in guest spin-sleep hooks for the macOS fifadllzf guest.
//
// Compiled only when RESTREET_BUILD_SPIN_HOOKS=ON on Apple. When
// RESTREET_SPIN_SLEEP is exactly "1", the two measured 100%-CPU busy-spin
// loops sleep in bounded slices:
//   * sub_82613E70 (Timer::LimitFramerate) sleeps toward its guest tick
//     deadline while preserving the exact rate and the original final spin,
//     trap checks and timer update.
//   * sub_826FCC30 (BlockOnFence poll body) backs off 200 us after eight
//     unchanged fence polls, while always delegating to the original body for
//     the D3D hang timeout and return-value handling.
// Unset or any other value tail-calls the originals with no sleeps.

#include "guest_spin_hooks_core.h"

#include <chrono>
#include <cstdint>
#include <thread>

#include <rex/chrono/clock.h>
#include <rex/hook.h>
#include <rex/memory/utils.h>
#include <rex/perf/guest_fence_notifier.h>
#include <rex/system/xmemory.h>

REX_EXTERN(__imp__sub_82613E70);  // Timer::LimitFramerate
REX_EXTERN(__imp__sub_826FCC30);  // D3D BlockOnFence poll body

namespace {

using namespace restreet::spin;

SpinPolicyMode HooksMode() {
  static const SpinPolicyMode mode = [] { return ReadPolicyModeFromEnv(); }();
  return mode;
}

void SleepLimitFramerate(PPCContext& ctx, uint8_t* base) {
  const uint32_t timer = ctx.r3.u32;
  const int32_t rate = static_cast<int32_t>(ctx.r4.u32);
  if (rate <= 0 || !IsPlainTimerAddress(timer)) return;

  const uint8_t* timer_mem = rex::memory::GuestPtr(base, timer);
  const uint64_t start = rex::memory::load_and_swap<uint64_t>(timer_mem);
  const uint64_t freq = rex::memory::load_and_swap<uint64_t>(timer_mem + 24);
  if (freq == 0) return;

  uint64_t tick_hz = rex::chrono::Clock::guest_tick_frequency();
  if (tick_hz == 0) tick_hz = kDefaultGuestTickHz;

  if (HooksMode() == SpinPolicyMode::kV1Coarse) {
    for (int i = 0; i < kMaxSleepIterations; ++i) {
      const uint64_t now = rex::chrono::Clock::QueryGuestTickCount();
      const uint64_t sleep_ns =
          ComputeLimitFramerateSleepNs(true, start, freq, rate, now, tick_hz);
      if (sleep_ns == 0) break;
      const uint64_t slice = sleep_ns < kMaxSleepSliceNs ? sleep_ns : kMaxSleepSliceNs;
      std::this_thread::sleep_for(std::chrono::nanoseconds(slice));
    }
    return;
  }

  thread_local LeewayAdaptiveSleepGuard leeway_guard;
  SleepLimitFramerateLeewayAdaptive(
      start, freq, rate, tick_hz, leeway_guard,
      [] { return rex::chrono::Clock::QueryGuestTickCount(); });
}

void SleepFencePoll(PPCContext& ctx, uint8_t* base) {
  const uint32_t wait_ctx = ctx.r3.u32;
  thread_local FenceSpinBackoffV2 backoff;

  bool readable = false;
  uint32_t fence_word = 0;
  uint32_t wait_start = 0;
  uint32_t fence_ptr = 0;
  // Sample generation BEFORE reading the guest fence word (zero lost wakeups).
  const uint32_t initial_gen = rex::perf::LoadGuestFenceGeneration();
  if (GuestReadableRange(wait_ctx, 24)) {
    const uint8_t* wait_mem = rex::memory::GuestPtr(base, wait_ctx);
    // The guest records the timebase at wait initialization. The same stack
    // address can otherwise carry backoff into a later, independent wait.
    wait_start = rex::memory::load_and_swap<uint32_t>(wait_mem + 20);
    const uint32_t device_ptr = rex::memory::load_and_swap<uint32_t>(wait_mem);
    const uint64_t fence_ptr_field = static_cast<uint64_t>(device_ptr) + kFencePointerOffset;
    if (fence_ptr_field <= 0xFFFFFFFFull &&
        GuestReadableRange(static_cast<uint32_t>(fence_ptr_field), 4)) {
      const uint8_t* fence_ptr_mem =
          rex::memory::GuestPtr(base, static_cast<uint32_t>(fence_ptr_field));
      fence_ptr = rex::memory::load_and_swap<uint32_t>(fence_ptr_mem);
      if (GuestReadableRange(fence_ptr, 4)) {
        const uint8_t* fence_mem = rex::memory::GuestPtr(base, fence_ptr);
        fence_word = rex::memory::load_and_swap<uint32_t>(fence_mem);
        readable = true;
      }
    }
  }

  if (backoff.Observe(wait_ctx, readable, fence_word, wait_start) ==
      FenceWaitAction::kEventWait) {
    if (HooksMode() == SpinPolicyMode::kV1Coarse) {
      std::this_thread::sleep_for(std::chrono::nanoseconds(kFenceBackoffNs));
      return;
    }
    const uint64_t start_ns = MonotonicNowNs();
    uint32_t gen = initial_gen;
    for (uint32_t rewait = 0; rewait < kFenceMaxSpuriousRewaits; ++rewait) {
      const uint64_t elapsed_ns = MonotonicNowNs() - start_ns;
      if (elapsed_ns >= kFenceHangCheckIntervalNs) break;
      const uint64_t remain_ns = kFenceHangCheckIntervalNs - elapsed_ns;
      const uint64_t wait_ns =
          remain_ns < kFenceEventSafetyTimeoutNs ? remain_ns : kFenceEventSafetyTimeoutNs;
      if (!rex::perf::WaitGuestFenceProgress(gen, wait_ns)) break;
      gen = rex::perf::LoadGuestFenceGeneration();
      if (!GuestReadableRange(fence_ptr, 4)) break;
      const uint32_t current =
          rex::memory::load_and_swap<uint32_t>(rex::memory::GuestPtr(base, fence_ptr));
      if (current != fence_word) break;
    }
  }
}

}  // namespace

REX_HOOK_RAW(sub_82613E70) {
  if (HooksMode() != SpinPolicyMode::kDisabled) {
    SleepLimitFramerate(ctx, base);
  }
  __imp__sub_82613E70(ctx, base);
}

REX_HOOK_RAW(sub_826FCC30) {
  if (HooksMode() != SpinPolicyMode::kDisabled) {
    SleepFencePoll(ctx, base);
  }
  __imp__sub_826FCC30(ctx, base);
}
