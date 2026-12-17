// Opt-in pitch-state publish hook for the macOS fifadllzf guest.
//
// Compiled only when RESTREET_BUILD_PITCH=ON on Apple. sub_82A054B0 receives
// the authoritative simulation Snapshot as r4. This hook decodes that Snapshot
// before unconditionally calling the original publish exactly once and, when
// RESTREET_PITCH_FILE names an absolute path and RESTREET_CAPTURE_ALLOW_PAUSE
// is exactly "1", writes the decoded sample into a fixed-size shared-memory
// ring. The ring is opened and mapped once; publishing does no I/O and starts
// no threads.

#include "agent_pitch_core.h"

#include <fcntl.h>
#include <sys/mman.h>
#include <unistd.h>

#include <atomic>
#include <bit>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <ctime>

#include <rex/hook.h>

REX_EXTERN(__imp__sub_82A054B0);

namespace {

using restreet::pitch::Sample;

static_assert(std::endian::native == std::endian::little,
              "the pitch ring format is little-endian");
static_assert(sizeof(Sample) == 736, "unexpected decoded pitch sample size");

inline constexpr size_t kHeaderBytes = 64;
inline constexpr size_t kSlotCount = 1024;
inline constexpr size_t kSlotBytes = 768;
inline constexpr size_t kStampOffset = 0;
inline constexpr size_t kMonotonicOffset = 8;
inline constexpr size_t kSampleOffset = 16;
inline constexpr size_t kSlotPayloadBytes = kSampleOffset + sizeof(Sample);
static_assert(kSlotPayloadBytes <= kSlotBytes);
inline constexpr uint64_t kFileBytes = kHeaderBytes + kSlotCount * kSlotBytes;
static_assert(kFileBytes == 786496);

struct Header {
  char magic[8];
  uint64_t latest_seq;
  uint64_t total_rejected;
  uint8_t reserved[40];
};
static_assert(sizeof(Header) == kHeaderBytes);
static_assert(offsetof(Header, magic) == 0);
static_assert(offsetof(Header, latest_seq) == 8);
static_assert(offsetof(Header, total_rejected) == 16);

constexpr char kMagic[8] = {'R', 'S', 'P', 'I', 'T', 'C', 'H', '1'};

bool AllowPauseFromEnv(const char* value) {
  return value != nullptr && std::strcmp(value, "1") == 0;
}

bool AbsolutePathFromEnv(const char* value) {
  return value != nullptr && value[0] == '/';
}

uint64_t MonotonicNanoseconds() {
  timespec ts{};
  if (::clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
    return 0;
  }
  return static_cast<uint64_t>(ts.tv_sec) * 1000000000ull +
         static_cast<uint64_t>(ts.tv_nsec);
}

class Capture {
 public:
  Capture() {
    const char* path = std::getenv("RESTREET_PITCH_FILE");
    const char* allow_pause = std::getenv("RESTREET_CAPTURE_ALLOW_PAUSE");
    if (!AbsolutePathFromEnv(path) || !AllowPauseFromEnv(allow_pause)) {
      return;
    }

    const int fd = ::open(path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    if (fd < 0) {
      return;
    }
    if (::ftruncate(fd, static_cast<off_t>(kFileBytes)) != 0) {
      ::close(fd);
      ::unlink(path);
      return;
    }
    void* mapped = ::mmap(nullptr, static_cast<size_t>(kFileBytes),
                          PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (mapped == MAP_FAILED) {
      ::close(fd);
      ::unlink(path);
      return;
    }
    ::close(fd);

    header_ = static_cast<Header*>(mapped);
    mapping_ = static_cast<uint8_t*>(mapped);
    std::memcpy(header_->magic, kMagic, sizeof(kMagic));
    __atomic_store_n(&header_->latest_seq, uint64_t{0}, __ATOMIC_RELAXED);
    __atomic_store_n(&header_->total_rejected, uint64_t{0}, __ATOMIC_RELAXED);
    active_ = true;
  }

  bool active() const { return active_; }

  bool TryLockWriter() {
    return !writer_guard_.test_and_set(std::memory_order_acquire);
  }

  void UnlockWriter() { writer_guard_.clear(std::memory_order_release); }

  void Publish(const Sample& sample) {
    const uint64_t seq = ++seq_;
    uint8_t* const slot =
        mapping_ + kHeaderBytes +
        static_cast<size_t>(seq % kSlotCount) * kSlotBytes;

    auto* stamp = reinterpret_cast<uint64_t*>(slot + kStampOffset);
    __atomic_store_n(stamp, uint64_t{0}, __ATOMIC_RELAXED);
    // Release stores order earlier operations, not following stores. Fence the
    // cleared stamp before touching the payload so the reader never sees a
    // half-written slot under the new sequence stamp.
    __atomic_thread_fence(__ATOMIC_SEQ_CST);

    const uint64_t monotonic_ns = MonotonicNanoseconds();
    std::memcpy(slot + kMonotonicOffset, &monotonic_ns, sizeof(monotonic_ns));
    std::memcpy(slot + kSampleOffset, &sample, sizeof(Sample));
    std::memset(slot + kSlotPayloadBytes, 0, kSlotBytes - kSlotPayloadBytes);

    __atomic_store_n(stamp, seq, __ATOMIC_RELEASE);
    __atomic_store_n(&header_->latest_seq, seq, __ATOMIC_RELEASE);
  }

  void Reject() {
    __atomic_fetch_add(&header_->total_rejected, uint64_t{1}, __ATOMIC_RELAXED);
  }

 private:
  Header* header_ = nullptr;
  uint8_t* mapping_ = nullptr;
  uint64_t seq_ = 0;
  bool active_ = false;
  std::atomic_flag writer_guard_ = ATOMIC_FLAG_INIT;
};

Capture& GetCapture() {
  static Capture capture;
  return capture;
}

}  // namespace

REX_HOOK_RAW(sub_82A054B0) {
  const uint32_t snapshot = ctx.r4.u32;
  Capture& capture = GetCapture();
  if (capture.active()) {
    if (capture.TryLockWriter()) {
      Sample sample{};
      if (restreet::pitch::Decode(base, snapshot, sample)) {
        capture.Publish(sample);
      } else {
        capture.Reject();
      }
      capture.UnlockWriter();
    } else {
      capture.Reject();
    }
  }
  __imp__sub_82A054B0(ctx, base);
}
