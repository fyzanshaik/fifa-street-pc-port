// Pure decision helpers for the opt-in guest spin-sleep hooks.
//
// Kept free of ReXGlue dependencies so the experimental sleep policy can be
// tested offline. The hooks themselves (src/guest_spin_hooks.cpp) only bind
// these decisions to the recompiled guest entry points using the real SDK.

#pragma once

#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <limits>

namespace restreet::spin {

inline constexpr const char* kHooksEnvVar = "RESTREET_SPIN_SLEEP";

// The experiment is strictly opt-in: only the exact value "1" enables it.
inline bool EnabledFromEnvValue(const char* value) {
  return value != nullptr && std::strcmp(value, "1") == 0;
}

inline bool ReadHooksEnabledFromEnv() {
  return EnabledFromEnvValue(std::getenv(kHooksEnvVar));
}

// Timer::LimitFramerate sleep policy. The hook never changes the guest rate;
// it only sleeps in bounded slices before delegating to the original body for
// the last <1.5 ms of spin, trap checks and timer updates.
inline constexpr uint64_t kDefaultGuestTickHz = 50'000'000ull;
inline constexpr uint64_t kGuardNs = 1'500'000ull;
inline constexpr uint64_t kMaxSleepNs = 200'000'000ull;
inline constexpr uint64_t kMaxSleepSliceNs = 10'000'000ull;
inline constexpr int kMaxSleepIterations = 25;

// Fence BlockOnFence poll backoff policy.
inline constexpr uint32_t kFenceGuardedPolls = 8;
inline constexpr uint64_t kFenceBackoffNs = 200'000ull;
inline constexpr uint32_t kFencePointerOffset = 11024;

// True only when [address, address + size) is a non-wrapping range inside
// ordinary guest RAM or one of the upper 32-bit guest views, never the
// zero page, the 0x7F000000..0x7FFFFFFF MMIO gap, or straddling the
// 0xE0000000 physical alias shift. The top 3 MiB are unmapped.
inline bool GuestReadableRange(uint32_t address, uint32_t size) {
  if (size == 0) return false;
  const uint64_t begin = address;
  const uint64_t end = begin + static_cast<uint64_t>(size);
  if (end > 0xFFD00000ull) return false;
  if (begin < 0x00010000ull) return false;
  if (begin < 0x7F000000ull) return end <= 0x7F000000ull;
  if (begin < 0x80000000ull) return false;
  if (begin < 0xE0000000ull && end > 0xE0000000ull) return false;
  return true;
}

// True only for timer addresses whose 32-byte view (+0..+31) is safely
// readable without touching zero page, MMIO, or the 0xE0000000 alias edge.
inline bool IsPlainTimerAddress(uint32_t address) {
  return GuestReadableRange(address, 32);
}

// Returns how many nanoseconds may be slept before the next guest tick query
// without crossing the kGuardNs reserve, or 0 when no sleep is allowed.
// Overflow-safe for corrupt or extreme timer values; waits above kMaxSleepNs
// are left to the original body rather than treated as a long stall.
inline uint64_t ComputeLimitFramerateSleepNs(bool enabled, uint64_t start, uint64_t freq,
                                             int32_t rate, uint64_t now, uint64_t tick_hz) {
  if (!enabled || rate <= 0 || freq == 0) return 0;

  const uint64_t period_ticks = freq / static_cast<uint64_t>(rate);
  if (period_ticks > std::numeric_limits<uint64_t>::max() - start) return 0;

  const uint64_t target = start + period_ticks;
  if (target <= now) return 0;

  const uint64_t remaining_ticks = target - now;
  const uint64_t hz = tick_hz == 0 ? kDefaultGuestTickHz : tick_hz;
  const __uint128_t rem_ns_wide =
      static_cast<__uint128_t>(remaining_ticks) * 1'000'000'000ull / hz;
  if (rem_ns_wide <= kGuardNs || rem_ns_wide > kMaxSleepNs) return 0;

  return static_cast<uint64_t>(rem_ns_wide) - kGuardNs;
}

// Per-thread fence-wait backoff state. Fast waits (fence advances within eight
// polls) never sleep. Once the same wait context and fence word repeat beyond
// the guarded polls, Observe returns the 200 us backoff for each further poll.
class FenceSpinBackoff {
 public:
  uint64_t Observe(uint32_t wait_ctx, bool readable, uint32_t fence_word,
                   uint32_t wait_start = 0) {
    if (wait_start != last_wait_start_) {
      have_sample_ = false;
      last_wait_start_ = wait_start;
    }
    if (!readable) {
      last_wait_ctx_ = wait_ctx;
      have_sample_ = false;
      consecutive_polls_ = 0;
      return 0;
    }

    if (!have_sample_) {
      last_wait_ctx_ = wait_ctx;
      last_fence_word_ = fence_word;
      have_sample_ = true;
      consecutive_polls_ = 1;
      return 0;
    }

    if (wait_ctx != last_wait_ctx_ || fence_word != last_fence_word_) {
      last_wait_ctx_ = wait_ctx;
      last_fence_word_ = fence_word;
      consecutive_polls_ = 0;
      return 0;
    }

    if (consecutive_polls_ < std::numeric_limits<uint32_t>::max()) {
      ++consecutive_polls_;
    }
    if (consecutive_polls_ <= kFenceGuardedPolls) return 0;
    return kFenceBackoffNs;
  }

 private:
  uint32_t last_wait_start_ = 0;
  uint32_t last_wait_ctx_ = 0;
  uint32_t last_fence_word_ = 0;
  uint32_t consecutive_polls_ = 0;
  bool have_sample_ = false;
};

}  // namespace restreet::spin
