// Design R5: Event-Driven Fence Wakeup & Adaptive Precision Guest Spin-Sleep
// Pacing (pure header-only core, free of ReXGlue dependencies).
//
// Drop-in upgrade for Installer/recomp-template/src/guest_spin_hooks_core.h.
// Preserves all safety invariants from v1:
//   * Top 3 MiB unmapped guard, zero page, MMIO gap, and 0xE0000000 alias guard
//   * Reused-address wait_start timestamp guard in FenceSpinBackoff
//   * Zero guest-clock speedup (always sleeps strictly less than remaining time
//     and delegates final spin, trap checks, and timer updates to guest body)
//   * Strict opt-in env parsing (RESTREET_SPIN_SLEEP must be exactly "1")
//
// Upgrades over v1:
//   1. Event-driven fence wakeup (GuestFenceHub):
//      - Producer calls NotifyGuestFenceProgress() after writing a guest fence
//        or completing a GPU submission.
//      - Lock-free fast path when no thread is waiting (~10 ns, zero mutex).
//      - Formal seq_cst Dekker handshake between waiters_ and generation_ so
//        zero wakeups can be lost.
//      - Consumer waits with a bounded safety timeout (condvar wait_for), so
//        an external/unhooked fence update can never deadlock.
//   2. Adaptive precision timer pacing (AdaptiveSleepGuard + MachWaitUntilNs):
//      - Uses macOS mach_wait_until() with absolute Mach monotonic deadline
//        and exact mach_timebase_info() 128-bit rational scaling.
//      - Tracks per-thread wakeup overshoot via asymmetric integer EWMA
//        (fast attack on late wakes, slow decay on tight wakes) plus EWMA
//        deviation margin, eliminating 33.3 ms -> 50 ms VSync cliff misses
//        caused by fixed-guard nanosleep overshoots.

#pragma once

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <mutex>
#include <thread>

#if defined(__APPLE__)
#include <mach/mach_time.h>
#endif

namespace restreet::spin {

// ---------------------------------------------------------------------------
// Opt-in configuration
// ---------------------------------------------------------------------------

inline constexpr const char* kHooksEnvVar = "RESTREET_SPIN_SLEEP";
inline constexpr const char* kHooksModeEnvVar = "RESTREET_SPIN_SLEEP_MODE";

enum class SpinPolicyMode : uint8_t {
  kDisabled = 0,
  kV1Coarse = 1,
  kV2AdaptiveEvent = 2,
};

// The experiment is strictly opt-in: only the exact value "1" enables it.
inline bool EnabledFromEnvValue(const char* value) {
  return value != nullptr && std::strcmp(value, "1") == 0;
}

inline bool ReadHooksEnabledFromEnv() {
  return EnabledFromEnvValue(std::getenv(kHooksEnvVar));
}

inline SpinPolicyMode PolicyModeFromEnvValues(const char* enabled, const char* mode) {
  if (!EnabledFromEnvValue(enabled)) return SpinPolicyMode::kDisabled;
  if (mode != nullptr && std::strcmp(mode, "v1") == 0) return SpinPolicyMode::kV1Coarse;
  return SpinPolicyMode::kV2AdaptiveEvent;
}

inline SpinPolicyMode ReadPolicyModeFromEnv() {
  return PolicyModeFromEnvValues(std::getenv(kHooksEnvVar), std::getenv(kHooksModeEnvVar));
}

// ---------------------------------------------------------------------------
// Constants (v1 compatible + v2 tuning)
// ---------------------------------------------------------------------------

inline constexpr uint64_t kDefaultGuestTickHz = 50'000'000ull;
inline constexpr uint64_t kGuardNs = 1'500'000ull;          // v1 static guard
inline constexpr uint64_t kMaxSleepNs = 200'000'000ull;
inline constexpr uint64_t kMaxSleepSliceNs = 10'000'000ull;
inline constexpr int kMaxSleepIterations = 25;

// Adaptive precision pacing bounds (v2).
inline constexpr uint64_t kMinAdaptiveGuardNs = 350'000ull;     // 0.35 ms floor
inline constexpr uint64_t kInitialAdaptiveGuardNs = 800'000ull; // 0.80 ms initial
inline constexpr uint64_t kMaxAdaptiveGuardNs = 3'500'000ull;   // 3.50 ms ceiling
inline constexpr uint64_t kAdaptiveBaseFloorNs = 300'000ull;    // spin cushion + wakeup overhead
inline constexpr uint64_t kAdaptiveSafetySlackNs = 150'000ull;  // constant margin over EWMA

// Fence BlockOnFence poll / event-wait policy.
inline constexpr uint32_t kFenceGuardedPolls = 8;
inline constexpr uint64_t kFenceBackoffNs = 200'000ull;                // v1 fixed poll backoff
inline constexpr uint64_t kFenceEventSafetyTimeoutNs = 1'000'000ull;   // v2 bounded safety timeout
inline constexpr uint64_t kFenceHangCheckIntervalNs = 1'000'000ull;    // max delay before delegating to D3D
inline constexpr uint32_t kFenceMaxSpuriousRewaits = 8;                // cap internal re-waits per hook call
inline constexpr uint32_t kFencePointerOffset = 11024;
inline constexpr uint32_t kFenceStripeCount = 64;

// ---------------------------------------------------------------------------
// Guest memory safety guards (preserved verbatim from v1)
// ---------------------------------------------------------------------------

// True only when [address, address + size) is a non-wrapping range inside
// ordinary guest RAM or one of the upper 32-bit guest views, never the
// zero page, the 0x7F000000..0x7FFFFFFF MMIO gap, or straddling the
// 0xE0000000 physical alias shift. The top 3 MiB (0xFFD00000..0xFFFFFFFF)
// are unmapped.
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

inline bool IsPlainTimerAddress(uint32_t address) {
  return GuestReadableRange(address, 32);
}

// ---------------------------------------------------------------------------
// Timer sleep duration math (overflow-safe 128-bit)
// ---------------------------------------------------------------------------

inline uint64_t ComputeLimitFramerateSleepNsWithGuard(bool enabled, uint64_t start,
                                                      uint64_t freq, int32_t rate,
                                                      uint64_t now, uint64_t tick_hz,
                                                      uint64_t guard_ns) {
  if (!enabled || rate <= 0 || freq == 0) return 0;

  const uint64_t period_ticks = freq / static_cast<uint64_t>(rate);
  if (period_ticks > std::numeric_limits<uint64_t>::max() - start) return 0;

  const uint64_t target = start + period_ticks;
  if (target <= now) return 0;

  const uint64_t remaining_ticks = target - now;
  const uint64_t hz = tick_hz == 0 ? kDefaultGuestTickHz : tick_hz;
  const __uint128_t rem_ns_wide =
      static_cast<__uint128_t>(remaining_ticks) * 1'000'000'000ull / hz;
  if (rem_ns_wide <= guard_ns || rem_ns_wide > kMaxSleepNs) return 0;

  return static_cast<uint64_t>(rem_ns_wide) - guard_ns;
}

// v1 signature preserved verbatim.
inline uint64_t ComputeLimitFramerateSleepNs(bool enabled, uint64_t start, uint64_t freq,
                                             int32_t rate, uint64_t now, uint64_t tick_hz) {
  return ComputeLimitFramerateSleepNsWithGuard(enabled, start, freq, rate, now, tick_hz, kGuardNs);
}

// ---------------------------------------------------------------------------
// Monotonic nanosecond clock + macOS mach_wait_until precision sleeper
// ---------------------------------------------------------------------------

struct MachTimebaseScale {
  uint32_t numer = 1;
  uint32_t denom = 1;
};

inline MachTimebaseScale QueryTimebaseScale() {
#if defined(__APPLE__)
  static const MachTimebaseScale scale = [] {
    mach_timebase_info_data_t info{};
    if (::mach_timebase_info(&info) != KERN_SUCCESS || info.numer == 0 || info.denom == 0) {
      return MachTimebaseScale{1, 1};
    }
    return MachTimebaseScale{info.numer, info.denom};
  }();
  return scale;
#else
  return MachTimebaseScale{1, 1};
#endif
}

inline uint64_t MonotonicNowNs() {
#if defined(__APPLE__)
  const MachTimebaseScale s = QueryTimebaseScale();
  const uint64_t ticks = ::mach_absolute_time();
  return static_cast<uint64_t>((static_cast<__uint128_t>(ticks) * s.numer) / s.denom);
#else
  const auto now = std::chrono::steady_clock::now().time_since_epoch();
  const auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(now).count();
  return ns < 0 ? 0 : static_cast<uint64_t>(ns);
#endif
}

struct PrecisionSleepResult {
  uint64_t requested_ns = 0;
  uint64_t actual_ns = 0;
  uint64_t overshoot_ns = 0;
};

// Sleeps until absolute monotonic deadline (now + sleep_ns) using
// mach_wait_until on Apple Silicon. Never throws, overflow-safe.
inline PrecisionSleepResult MachWaitForNs(uint64_t sleep_ns) {
  PrecisionSleepResult result{};
  result.requested_ns = sleep_ns;
  if (sleep_ns == 0) return result;

#if defined(__APPLE__)
  const MachTimebaseScale s = QueryTimebaseScale();
  const uint64_t start_ticks = ::mach_absolute_time();
  // Round delta ticks up by 1 only when needed? No: round down (floor) so we
  // do not intentionally request a deadline past now + sleep_ns.
  const __uint128_t delta_ticks_wide =
      (static_cast<__uint128_t>(sleep_ns) * s.denom) / s.numer;
  uint64_t target_ticks = 0;
  if (delta_ticks_wide >=
      static_cast<__uint128_t>(std::numeric_limits<uint64_t>::max() - start_ticks)) {
    return result;
  }
  target_ticks = start_ticks + static_cast<uint64_t>(delta_ticks_wide);
  ::mach_wait_until(target_ticks);
  const uint64_t end_ticks = ::mach_absolute_time();
  const uint64_t elapsed_ticks = end_ticks >= start_ticks ? (end_ticks - start_ticks) : 0;
  result.actual_ns =
      static_cast<uint64_t>((static_cast<__uint128_t>(elapsed_ticks) * s.numer) / s.denom);
#else
  const uint64_t start_ns = MonotonicNowNs();
  std::this_thread::sleep_for(std::chrono::nanoseconds(sleep_ns));
  const uint64_t end_ns = MonotonicNowNs();
  result.actual_ns = end_ns >= start_ns ? (end_ns - start_ns) : 0;
#endif
  result.overshoot_ns =
      result.actual_ns > sleep_ns ? (result.actual_ns - sleep_ns) : 0;
  return result;
}

// ---------------------------------------------------------------------------
// Adaptive overshoot guard (fixed-point integer asymmetric EWMA)
// ---------------------------------------------------------------------------

class AdaptiveSleepGuard {
 public:
  explicit AdaptiveSleepGuard(uint64_t initial_guard_ns = kInitialAdaptiveGuardNs,
                              uint64_t min_guard_ns = kMinAdaptiveGuardNs,
                              uint64_t max_guard_ns = kMaxAdaptiveGuardNs)
      : min_guard_ns_(min_guard_ns),
        max_guard_ns_(max_guard_ns < min_guard_ns ? min_guard_ns : max_guard_ns),
        current_guard_ns_(Clamp(initial_guard_ns, min_guard_ns_, max_guard_ns_)) {}

  uint64_t guard_ns() const { return current_guard_ns_; }
  uint64_t ewma_overshoot_ns() const { return ewma_overshoot_ns_; }
  uint64_t ewma_dev_ns() const { return ewma_dev_ns_; }
  uint64_t samples() const { return samples_; }
  uint64_t max_seen_overshoot_ns() const { return max_seen_overshoot_ns_; }

  // Feed one measured sleep overshoot (max(0, actual - requested)).
  // Asymmetric attack/decay:
  //   * Late wake (overshoot > ewma): alpha_up = 1/2 (react within 2 frames)
  //   * Clean wake (overshoot <= ewma): alpha_down = 1/16 (hold cushion briefly)
  // Deviation tracker adds 2x EWMA absolute deviation above the mean so rare
  // tail spikes stay inside the guard without inflating CPU unnecessarily.
  void RecordOvershoot(uint64_t overshoot_ns) {
    // Cap a single extreme OS preemption outlier (e.g. debugger/sleep-wake)
    // so one stall doesn't pin the guard at max forever.
    const uint64_t clamped_sample =
        overshoot_ns > max_guard_ns_ ? max_guard_ns_ : overshoot_ns;
    if (overshoot_ns > max_seen_overshoot_ns_) {
      max_seen_overshoot_ns_ = overshoot_ns;
    }

    if (samples_ == 0) {
      ewma_overshoot_ns_ = clamped_sample;
      ewma_dev_ns_ = clamped_sample / 2;
    } else {
      const uint64_t abs_dev = clamped_sample >= ewma_overshoot_ns_
                                   ? (clamped_sample - ewma_overshoot_ns_)
                                   : (ewma_overshoot_ns_ - clamped_sample);
      if (clamped_sample > ewma_overshoot_ns_) {
        // Fast attack: alpha = 1/2
        ewma_overshoot_ns_ += (clamped_sample - ewma_overshoot_ns_ + 1) / 2;
      } else {
        // Slow decay: alpha = 1/16
        ewma_overshoot_ns_ -= (ewma_overshoot_ns_ - clamped_sample) / 16;
      }

      if (abs_dev > ewma_dev_ns_) {
        // Fast attack on jitter increase: alpha = 1/2
        ewma_dev_ns_ += (abs_dev - ewma_dev_ns_ + 1) / 2;
      } else {
        // Slow decay on jitter decrease: alpha = 1/16
        ewma_dev_ns_ -= (ewma_dev_ns_ - abs_dev) / 16;
      }
    }

    ++samples_;
    const __uint128_t target =
        static_cast<__uint128_t>(kAdaptiveBaseFloorNs) +
        static_cast<__uint128_t>(ewma_overshoot_ns_) +
        static_cast<__uint128_t>(ewma_dev_ns_) * 2 +
        static_cast<__uint128_t>(kAdaptiveSafetySlackNs);
    const uint64_t target_u64 =
        target > static_cast<__uint128_t>(max_guard_ns_)
            ? max_guard_ns_
            : static_cast<uint64_t>(target);
    current_guard_ns_ = Clamp(target_u64, min_guard_ns_, max_guard_ns_);
  }

  void Reset(uint64_t initial_guard_ns = kInitialAdaptiveGuardNs) {
    ewma_overshoot_ns_ = 0;
    ewma_dev_ns_ = 0;
    max_seen_overshoot_ns_ = 0;
    samples_ = 0;
    current_guard_ns_ = Clamp(initial_guard_ns, min_guard_ns_, max_guard_ns_);
  }

 private:
  static uint64_t Clamp(uint64_t value, uint64_t lo, uint64_t hi) {
    if (value < lo) return lo;
    if (value > hi) return hi;
    return value;
  }

  uint64_t min_guard_ns_;
  uint64_t max_guard_ns_;
  uint64_t current_guard_ns_;
  uint64_t ewma_overshoot_ns_ = 0;
  uint64_t ewma_dev_ns_ = 0;
  uint64_t max_seen_overshoot_ns_ = 0;
  uint64_t samples_ = 0;
};

// Proportional macOS timer-leeway + additive jitter tracker (fixed-point integer).
// Empirically on Apple Silicon (Darwin), unprivileged timer coalescing scales
// overshoot proportionally with requested sleep duration (~25% on Apple M5 for
// normal QoS threads: ~250 us on 1 ms, ~630 us on 2.5 ms, ~2.3 ms on 9.2 ms).
// Choosing slice = (remaining - guard_ns) * 1000 / (1000 + leeway_permille)
// converges geometrically into the final ~350-500 us spin window with 2-3 sleeps
// instead of either blowing the deadline (fixed 1.5 ms guard) or spinning ~2 ms.
class LeewayAdaptiveSleepGuard {
 public:
  static constexpr uint64_t kDefaultLeewayPermille = 280;  // 28% initial (above ~25% M5 coalescing)
  static constexpr uint64_t kMinLeewayPermille = 50;       // 5% floor
  static constexpr uint64_t kMaxLeewayPermille = 800;      // 80% ceiling
  static constexpr uint64_t kDefaultFloorGuardNs = 300'000ull;  // 300 us final spin cushion
  static constexpr uint64_t kMinFloorGuardNs = 250'000ull;      // 250 us minimum
  static constexpr uint64_t kMaxFloorGuardNs = 1'200'000ull;    // 1.2 ms max additive cushion
  static constexpr uint64_t kMaxResidualSampleNs = 800'000ull;  // cap single-outlier residual
  static constexpr uint64_t kMinRecordSliceNs = 300'000ull;     // ignore tiny tail sleeps

  uint64_t leeway_permille() const { return leeway_permille_; }
  uint64_t floor_guard_ns() const { return floor_guard_ns_; }
  uint64_t samples() const { return samples_; }

  // Compute safe sleep slice in ns given remaining ns until guest deadline.
  // Returns 0 when inside the final spin cushion (delegate to original guest body).
  uint64_t ComputeSafeSliceNs(uint64_t remaining_ns) const {
    if (remaining_ns <= floor_guard_ns_ || remaining_ns > kMaxSleepNs) return 0;
    const uint64_t usable = remaining_ns - floor_guard_ns_;
    // Divide by (1 + leeway_permille/1000) so expected wake = now + usable.
    const uint64_t slice = (usable * 1000ull) / (1000ull + leeway_permille_);
    if (slice < 200'000ull) return 0;  // avoid sub-200 us kernel round-trip thrash
    return slice < kMaxSleepSliceNs ? slice : kMaxSleepSliceNs;
  }

  // Update proportional leeway and residual jitter after one sleep completes.
  void RecordSleep(uint64_t requested_ns, uint64_t overshoot_ns) {
    if (requested_ns < kMinRecordSliceNs) return;

    // Observed proportional overshoot in permille (overshoot / requested * 1000).
    // Subtract a small constant syscall overhead (50 us) so short sleeps don't
    // artificially inflate the proportional slope.
    const uint64_t excess_ns = overshoot_ns > 50'000ull ? (overshoot_ns - 50'000ull) : 0;
    uint64_t sample_permille =
        static_cast<uint64_t>((static_cast<__uint128_t>(excess_ns) * 1000ull) / requested_ns);
    if (sample_permille > kMaxLeewayPermille) sample_permille = kMaxLeewayPermille;

    // Add a small headroom buffer (+5% = +50 permille) above the observed mean.
    const uint64_t target_permille = sample_permille + 50;
    if (target_permille > leeway_permille_) {
      // Fast attack: alpha = 1/2
      leeway_permille_ += (target_permille - leeway_permille_ + 1) / 2;
    } else {
      // Slow decay: alpha = 1/16
      leeway_permille_ -= (leeway_permille_ - target_permille) / 16;
    }
    if (leeway_permille_ < kMinLeewayPermille) leeway_permille_ = kMinLeewayPermille;
    if (leeway_permille_ > kMaxLeewayPermille) leeway_permille_ = kMaxLeewayPermille;

    // Track residual overshoot beyond the proportional prediction so sudden
    // scheduler contention widens the additive floor guard immediately.
    const uint64_t predicted_os_ns =
        static_cast<uint64_t>((static_cast<__uint128_t>(requested_ns) * leeway_permille_) / 1000ull);
    const uint64_t residual_ns =
        overshoot_ns > predicted_os_ns ? (overshoot_ns - predicted_os_ns) : 0;
    const uint64_t clamped_res =
        residual_ns > kMaxResidualSampleNs ? kMaxResidualSampleNs : residual_ns;
    const uint64_t target_floor = kDefaultFloorGuardNs + clamped_res * 2;
    if (target_floor > floor_guard_ns_) {
      floor_guard_ns_ += (target_floor - floor_guard_ns_ + 1) / 2;
    } else {
      floor_guard_ns_ -= (floor_guard_ns_ - target_floor) / 16;
    }
    if (floor_guard_ns_ < kMinFloorGuardNs) floor_guard_ns_ = kMinFloorGuardNs;
    if (floor_guard_ns_ > kMaxFloorGuardNs) floor_guard_ns_ = kMaxFloorGuardNs;

    ++samples_;
  }

  // Prevents feedback starvation if an earlier OS preemption spiked floor_guard_ns_
  // above typical remaining frame budget.
  void DecayIdle() {
    if (floor_guard_ns_ > kDefaultFloorGuardNs) {
      const uint64_t step = (floor_guard_ns_ - kDefaultFloorGuardNs + 15) / 16;
      floor_guard_ns_ = (floor_guard_ns_ > kDefaultFloorGuardNs + step)
                            ? (floor_guard_ns_ - step)
                            : kDefaultFloorGuardNs;
    }
    if (leeway_permille_ > kDefaultLeewayPermille) {
      const uint64_t step = (leeway_permille_ - kDefaultLeewayPermille + 15) / 16;
      leeway_permille_ = (leeway_permille_ > kDefaultLeewayPermille + step)
                             ? (leeway_permille_ - step)
                             : kDefaultLeewayPermille;
    }
  }

  void Reset() {
    leeway_permille_ = kDefaultLeewayPermille;
    floor_guard_ns_ = kDefaultFloorGuardNs;
    samples_ = 0;
  }

 private:
  uint64_t leeway_permille_ = kDefaultLeewayPermille;
  uint64_t floor_guard_ns_ = kDefaultFloorGuardNs;
  uint64_t samples_ = 0;
};

template <typename QueryGuestTickFn>
inline uint64_t SleepLimitFramerateLeewayAdaptive(uint64_t start, uint64_t freq, int32_t rate,
                                                  uint64_t tick_hz,
                                                  LeewayAdaptiveSleepGuard& guard,
                                                  QueryGuestTickFn&& query_guest_tick,
                                                  int* out_iterations = nullptr) {
  if (rate <= 0 || freq == 0) {
    if (out_iterations) *out_iterations = 0;
    return 0;
  }
  const uint64_t hz = tick_hz == 0 ? kDefaultGuestTickHz : tick_hz;
  const uint64_t period_ticks = freq / static_cast<uint64_t>(rate);
  if (period_ticks > std::numeric_limits<uint64_t>::max() - start) {
    if (out_iterations) *out_iterations = 0;
    return 0;
  }
  const uint64_t target = start + period_ticks;

  uint64_t total_slept_ns = 0;
  int iters = 0;
  for (; iters < kMaxSleepIterations; ++iters) {
    const uint64_t now = query_guest_tick();
    if (target <= now) break;
    const __uint128_t rem_ns_wide =
        static_cast<__uint128_t>(target - now) * 1'000'000'000ull / hz;
    if (rem_ns_wide > kMaxSleepNs) break;
    const uint64_t slice = guard.ComputeSafeSliceNs(static_cast<uint64_t>(rem_ns_wide));
    if (slice == 0) {
      if (iters == 0) guard.DecayIdle();
      break;
    }
    const PrecisionSleepResult sr = MachWaitForNs(slice);
    total_slept_ns += sr.actual_ns;
    guard.RecordSleep(slice, sr.overshoot_ns);
  }

  if (out_iterations) *out_iterations = iters;
  return total_slept_ns;
}

// Sleeps toward a guest timer deadline in bounded slices using mach_wait_until
// and an adaptive overshoot guard. Always returns early enough for the caller
// to delegate the final <guard_ns spin and guest timer update to the original
// guest body.
//
// `query_guest_tick` must return the current guest tick count.
// Returns total nanoseconds spent sleeping.
template <typename QueryGuestTickFn>
inline uint64_t SleepLimitFramerateAdaptive(uint64_t start, uint64_t freq, int32_t rate,
                                            uint64_t tick_hz, AdaptiveSleepGuard& guard,
                                            QueryGuestTickFn&& query_guest_tick,
                                            int* out_iterations = nullptr) {
  if (rate <= 0 || freq == 0) {
    if (out_iterations) *out_iterations = 0;
    return 0;
  }
  const uint64_t hz = tick_hz == 0 ? kDefaultGuestTickHz : tick_hz;
  uint64_t total_slept_ns = 0;
  int iters = 0;

  for (; iters < kMaxSleepIterations; ++iters) {
    const uint64_t now = query_guest_tick();
    const uint64_t sleep_ns = ComputeLimitFramerateSleepNsWithGuard(
        true, start, freq, rate, now, hz, guard.guard_ns());
    if (sleep_ns == 0) break;
    const uint64_t slice = sleep_ns < kMaxSleepSliceNs ? sleep_ns : kMaxSleepSliceNs;
    const PrecisionSleepResult sr = MachWaitForNs(slice);
    total_slept_ns += sr.actual_ns;
    // Update EWMA only for meaningful waits (>= 250 us) to avoid skew from
    // sub-quantum tail micro-sleeps.
    if (slice >= 250'000ull) {
      guard.RecordOvershoot(sr.overshoot_ns);
    }
  }

  if (out_iterations) *out_iterations = iters;
  return total_slept_ns;
}

// ---------------------------------------------------------------------------
// Event-driven guest fence notification hub (zero lost wakeups + bounded wait)
// ---------------------------------------------------------------------------

enum class FenceWaitStatus : uint8_t {
  kNotified = 0,
  kTimedOut = 1,
};

// Coordinates GPU-side guest fence writes with RenderThread waits in
// sub_826FCC30 (BlockOnFence).
//
// Memory-ordering / zero-lost-wakeup proof:
//   Producer (NotifyProgress):
//     1. Guest fence word store happens-before NotifyProgress().
//     2. generation_.fetch_add(1, seq_cst)
//     3. if (waiters_.load(seq_cst) != 0) { lock(mu_); notify_all(); }
//   Consumer (WaitForProgress):
//     1. observed_gen = LoadGeneration() [acquire] BEFORE reading guest fence word.
//     2. If guest fence word unchanged:
//     3. Fast path: if (generation_.load(acquire) != observed_gen) return kNotified.
//     4. lock(mu_);
//     5. waiters_.fetch_add(1, seq_cst);
//     6. Re-check: if (generation_.load(seq_cst) != observed_gen) {
//          waiters_.fetch_sub(1, release); return kNotified;
//        }
//     7. cv_.wait_for(lk, timeout_ns, [&] {
//          return generation_.load(acquire) != observed_gen;
//        });
//     8. waiters_.fetch_sub(1, release);
//
// In the seq_cst total order, either producer's step 2 precedes consumer's
// step 6 (consumer observes the new generation and skips sleeping), or
// consumer's step 5 precedes producer's step 3 (producer sees waiters_ >= 1,
// acquires mu_, and notifies after consumer enters wait_for).
//
// Deadlock safety: cv_.wait_for always bounds sleep to timeout_ns, so even if
// a fence word is updated by an unhooked CPU path without NotifyProgress(),
// the waiter wakes promptly within timeout_ns.
class GuestFenceHub {
 public:
  GuestFenceHub() {
    for (auto& s : stripes_) {
      s.gen.store(0, std::memory_order_relaxed);
    }
  }

  uint32_t LoadGeneration() const {
    return generation_.load(std::memory_order_acquire);
  }

  uint32_t LoadStripeGeneration(uint32_t addr) const {
    return stripes_[StripeIndex(addr)].gen.load(std::memory_order_acquire);
  }

  uint64_t TotalNotifications() const {
    return notify_count_.load(std::memory_order_relaxed);
  }

  uint64_t TotalWakeMutexHits() const {
    return wake_mutex_hits_.load(std::memory_order_relaxed);
  }

  // Broadcast notification (alias-safe across all VA/PA mappings).
  void NotifyProgress() {
    generation_.fetch_add(1, std::memory_order_seq_cst);
    notify_count_.fetch_add(1, std::memory_order_relaxed);
    if (waiters_.load(std::memory_order_seq_cst) != 0) {
      wake_mutex_hits_.fetch_add(1, std::memory_order_relaxed);
      std::lock_guard<std::mutex> lk(mu_);
      cv_.notify_all();
    }
  }

  // Address-tagged notification: updates the per-address stripe AND bumps the
  // global generation so callers waiting on any VA alias of phys_addr wake up
  // safely.
  void NotifyProgressForAddress(uint32_t phys_addr) {
    stripes_[StripeIndex(phys_addr)].gen.fetch_add(1, std::memory_order_release);
    NotifyProgress();
  }

  // Timed event wait: returns kNotified if generation advanced, kTimedOut if
  // timeout_ns elapsed with no notification.
  FenceWaitStatus WaitForProgress(uint32_t observed_gen, uint64_t timeout_ns) {
    if (generation_.load(std::memory_order_acquire) != observed_gen) {
      return FenceWaitStatus::kNotified;
    }
    if (timeout_ns == 0) {
      return FenceWaitStatus::kTimedOut;
    }

    std::unique_lock<std::mutex> lk(mu_);
    waiters_.fetch_add(1, std::memory_order_seq_cst);
    if (generation_.load(std::memory_order_seq_cst) != observed_gen) {
      waiters_.fetch_sub(1, std::memory_order_release);
      return FenceWaitStatus::kNotified;
    }

    const bool notified = cv_.wait_for(
        lk, std::chrono::nanoseconds(timeout_ns),
        [&] { return generation_.load(std::memory_order_acquire) != observed_gen; });
    waiters_.fetch_sub(1, std::memory_order_release);
    return notified ? FenceWaitStatus::kNotified : FenceWaitStatus::kTimedOut;
  }

  // Optional C++20 std::atomic::wait helper (unbounded! Use ONLY in tests or
  // callers with an out-of-band watchdog. Default hook path uses
  // WaitForProgress() for zero-deadlock guarantee).
  void WaitForProgressUnboundedAtomic(uint32_t observed_gen) const {
    generation_.wait(observed_gen, std::memory_order_acquire);
  }

 private:
  static constexpr uint32_t StripeIndex(uint32_t addr) {
    return (addr >> 2) & (kFenceStripeCount - 1);
  }

  struct alignas(64) Stripe {
    std::atomic<uint32_t> gen{0};
  };

  alignas(64) std::atomic<uint32_t> generation_{0};
  alignas(64) std::atomic<uint32_t> waiters_{0};
  alignas(64) std::atomic<uint64_t> notify_count_{0};
  alignas(64) std::atomic<uint64_t> wake_mutex_hits_{0};
  alignas(64) std::mutex mu_;
  std::condition_variable cv_;
  Stripe stripes_[kFenceStripeCount];
};

// Process-local header-only singleton for offline tests & single-image builds.
// NOTE: When integrating into the real ReXGlue multi-dylib Mac build
// (librexruntime.dylib + librexgpu-xenos.dylib + consumer host), anchor ONE
// canonical GuestFenceHub instance inside librexruntime.dylib and export
// rex_notify_guest_fence_progress() / rex_get_guest_fence_hub() with default
// visibility so all Mach-O images share the exact same hub instance.
inline GuestFenceHub& GlobalGuestFenceHub() {
  static GuestFenceHub hub;
  return hub;
}

inline void NotifyGuestFenceProgress() {
  GlobalGuestFenceHub().NotifyProgress();
}

inline void NotifyGuestFenceProgressAddr(uint32_t phys_addr) {
  GlobalGuestFenceHub().NotifyProgressForAddress(phys_addr);
}

// ---------------------------------------------------------------------------
// Per-thread fence backoff policy (v1 + v2)
// ---------------------------------------------------------------------------

// v1 backoff policy preserved verbatim for compatibility and A/B benchmarking.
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

enum class FenceWaitAction : uint8_t {
  kPollImmediately = 0,
  kEventWait = 1,
};

// v2 event-driven fence wait helper. Keeps identical reset guards as v1
// (wait_start reused-address guard, wait_ctx, fence_word, !readable), and
// adds spurious-wakeup re-wait inside a bounded hang-check interval so
// unrelated GPU writes don't reset backoff or burn guest polling cycles.
class FenceSpinBackoffV2 {
 public:
  FenceWaitAction Observe(uint32_t wait_ctx, bool readable, uint32_t fence_word,
                          uint32_t wait_start = 0) {
    return inner_.Observe(wait_ctx, readable, fence_word, wait_start) > 0
               ? FenceWaitAction::kEventWait
               : FenceWaitAction::kPollImmediately;
  }

  // Called by the hook after deciding to wait.
  // `read_fence_word` re-reads the fence word safely (returning false if unreadable).
  // `expected_word` is the unchanged fence word observed before entering wait.
  // `initial_gen` is hub.LoadGeneration() sampled BEFORE reading `expected_word`.
  // Returns the wait status of the last sleep performed.
  template <typename ReadFenceWordFn>
  FenceWaitStatus EventWaitLoop(GuestFenceHub& hub, uint32_t initial_gen,
                                uint32_t expected_word, uint64_t safety_timeout_ns,
                                uint64_t hang_check_interval_ns,
                                ReadFenceWordFn&& read_fence_word,
                                uint32_t* out_rewaits = nullptr) {
    const uint64_t start_ns = MonotonicNowNs();
    const uint64_t budget_ns =
        hang_check_interval_ns == 0 ? safety_timeout_ns : hang_check_interval_ns;
    uint32_t gen = initial_gen;
    uint32_t rewaits = 0;
    FenceWaitStatus status = FenceWaitStatus::kTimedOut;

    while (true) {
      const uint64_t elapsed_ns = MonotonicNowNs() - start_ns;
      if (elapsed_ns >= budget_ns) break;
      const uint64_t remaining_ns = budget_ns - elapsed_ns;
      const uint64_t wait_ns =
          remaining_ns < safety_timeout_ns ? remaining_ns : safety_timeout_ns;

      status = hub.WaitForProgress(gen, wait_ns);
      if (status == FenceWaitStatus::kTimedOut) {
        break;
      }

      // Woken by a notification: check if OUR fence word actually changed.
      gen = hub.LoadGeneration();
      uint32_t current_word = expected_word;
      if (!read_fence_word(current_word) || current_word != expected_word) {
        // Real fence progress (or pointer became unreadable): return immediately
        // so the original guest body observes the completed fence.
        break;
      }

      // Spurious notification from an unrelated write: keep sleeping up to the
      // hang-check deadline without burning a full 8-poll guest spin burst.
      if (++rewaits >= kFenceMaxSpuriousRewaits) {
        break;
      }
    }

    if (out_rewaits) *out_rewaits = rewaits;
    return status;
  }

 private:
  FenceSpinBackoff inner_;
};

}  // namespace restreet::spin
