// Offline behavioral tests for the opt-in pitch-state publish hook.
//
// agent_pitch_hook.cpp is compiled against the real ReXGlue hook/context
// headers, with a stub original sub_82A054B0 and a stub Decode provided here.
// The test checks env opt-in gating, O_EXCL multiwriter rejection, the exact
// shared-memory ring layout, ring wrap/reuse, rejected-decode accounting,
// pre-original snapshot capture, and register preservation.

#include "agent_pitch_core.h"

#include <rex/hook.h>

#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#include <cerrno>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <string>
#include <vector>

#ifndef MAP_ANONYMOUS
#define MAP_ANONYMOUS MAP_ANON
#endif

REX_EXTERN(sub_82A054B0);
REX_EXTERN(__imp__sub_82A054B0);

namespace {

using restreet::pitch::Player;
using restreet::pitch::Sample;

constexpr uint32_t kGuestSize = 0x200000u;
constexpr uint32_t kSnapshotAddress = 0x100000u;

constexpr size_t kHeaderSize = 64;
constexpr size_t kSlotCount = 1024;
constexpr size_t kSlotSize = 768;
constexpr size_t kSampleOffset = 16;
constexpr size_t kFileSize = kHeaderSize + kSlotCount * kSlotSize;

constexpr uint64_t kOriginalR3 = 0xDEADBEEF00000003ull;
constexpr uint64_t kOriginalR4 = 0xDEADBEEF00000004ull;
constexpr uint64_t kOriginalR5 = 0xDEADBEEF00000005ull;
constexpr uint64_t kOriginalR6 = 0xDEADBEEF00000006ull;

int g_failures = 0;

#define CHECK(cond)                                               \
  do {                                                            \
    if (!(cond)) {                                                \
      std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
      ++g_failures;                                               \
    }                                                             \
  } while (0)

uint8_t* g_guest_base = nullptr;
uint32_t g_guest_size = 0;

uint32_t g_decode_calls = 0;
uint32_t g_last_decode_address = 0;
const uint8_t* g_last_decode_base = nullptr;

struct OriginalRecord {
  int calls = 0;
  PPCContext entry{};
  uint8_t* base = nullptr;
};

OriginalRecord g_original;

bool AllZero(const uint8_t* bytes, size_t size) {
  for (size_t i = 0; i < size; ++i) {
    if (bytes[i] != 0) {
      return false;
    }
  }
  return true;
}

uint64_t ReadU64(const uint8_t* bytes) {
  uint64_t value = 0;
  std::memcpy(&value, bytes, sizeof(value));
  return value;
}

uint64_t MonotonicNanoseconds() {
  timespec ts{};
  if (::clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
    return 0;
  }
  return static_cast<uint64_t>(ts.tv_sec) * 1000000000ull +
         static_cast<uint64_t>(ts.tv_nsec);
}

Sample BuildSample(uint32_t seed) {
  Sample sample{};
  sample.tick = seed;
  sample.play_ticks = seed ^ 0x00000010u;
  sample.phase = seed ^ 0x00000020u;
  sample.paused = seed & 1u;
  sample.clock = static_cast<int32_t>(seed ^ 0x80000000u);
  sample.tick_fraction = static_cast<float>(seed % 1000u) + 0.25f;
  sample.score[0] = static_cast<int32_t>(seed & 0xFFu);
  sample.score[1] = static_cast<int32_t>((seed >> 8) & 0xFFu);
  sample.attempted[0] = static_cast<int32_t>((seed >> 4) & 0x3Fu);
  sample.attempted[1] = static_cast<int32_t>((seed >> 10) & 0x3Fu);
  sample.completed[0] = static_cast<int32_t>((seed >> 2) & 0x1Fu);
  sample.completed[1] = static_cast<int32_t>((seed >> 12) & 0x1Fu);
  sample.active[0] = static_cast<int32_t>((seed >> 6) & 0x7u);
  sample.active[1] = static_cast<int32_t>((seed >> 16) & 0x7u);
  sample.handler = static_cast<int32_t>(seed % 32u) - 1;
  sample.candidate_team = static_cast<int32_t>((seed >> 1) & 1u) - 1;
  sample.candidate_slot = static_cast<int32_t>(seed % 32u);
  sample.ball[0] = 1.0f + static_cast<float>(seed % 17u);
  sample.ball[1] = -2.5f - static_cast<float>(seed % 11u);
  sample.ball[2] = 0.5f + static_cast<float>(seed % 7u);
  sample.vector32[0] = -1.25f;
  sample.vector32[1] = 3.75f + static_cast<float>(seed % 5u);
  sample.vector32[2] = -0.125f;
  sample.count = 32;
  for (uint32_t i = 0; i < 32; ++i) {
    Player& player = sample.players[i];
    player.slot = static_cast<int32_t>(i);
    player.team = static_cast<int32_t>(i & 1u);
    player.xyz[0] = static_cast<float>(seed % 100u) + static_cast<float>(i) * 0.125f;
    player.xyz[1] = -static_cast<float>(i) - 0.5f;
    player.xyz[2] = static_cast<float>((seed >> 4) % 50u) + static_cast<float>(i) * 0.25f;
  }
  return sample;
}

void WriteMarker(uint32_t address, uint32_t seed) {
  std::memcpy(g_guest_base + address, "PITX", 4);
  std::memcpy(g_guest_base + address + 4, &seed, sizeof(seed));
}

void ClearMarker(uint32_t address) {
  std::memset(g_guest_base + address, 0, 8);
}

uint64_t PatternFor(uint32_t index) {
  return 0xA5A5A50000000000ull | (static_cast<uint64_t>(index) << 32) |
         (0x1000u + index);
}

void FillContext(PPCContext& ctx, uint32_t snapshot) {
  ctx = PPCContext{};
#define SET_GPR(n) ctx.r##n.u64 = PatternFor(n)
  SET_GPR(0);
  SET_GPR(1);
  SET_GPR(2);
  SET_GPR(3);
  SET_GPR(4);
  SET_GPR(5);
  SET_GPR(6);
  SET_GPR(7);
  SET_GPR(8);
  SET_GPR(9);
  SET_GPR(10);
  SET_GPR(11);
  SET_GPR(12);
  SET_GPR(13);
  SET_GPR(14);
  SET_GPR(15);
  SET_GPR(16);
  SET_GPR(17);
  SET_GPR(18);
  SET_GPR(19);
  SET_GPR(20);
  SET_GPR(21);
  SET_GPR(22);
  SET_GPR(23);
  SET_GPR(24);
  SET_GPR(25);
  SET_GPR(26);
  SET_GPR(27);
  SET_GPR(28);
  SET_GPR(29);
  SET_GPR(30);
  SET_GPR(31);
#undef SET_GPR
  ctx.r4.u64 = (ctx.r4.u64 & 0xFFFFFFFF00000000ull) | snapshot;
  ctx.lr = 0x1122334455667788ull;
  ctx.ctr.u64 = 0x99AABBCCDDEEFF00ull;
  ctx.xer.so = 1;
  ctx.xer.ov = 0;
  ctx.xer.ca = 1;
  ctx.cr0.set_raw(0x1);
  ctx.cr1.set_raw(0x2);
  ctx.cr2.set_raw(0x3);
  ctx.cr3.set_raw(0x4);
  ctx.cr4.set_raw(0x5);
  ctx.cr5.set_raw(0x6);
  ctx.cr6.set_raw(0x7);
  ctx.cr7.set_raw(0x8);
  ctx.fpscr.csr = 0x41u;
  for (uint32_t i = 0; i < 16; ++i) {
    ctx.v0.u8[i] = static_cast<uint8_t>(0x80u + i);
    ctx.v127.u8[i] = static_cast<uint8_t>(0x40u + i);
  }
  ctx.f0.u64 = PatternFor(100);
  ctx.f14.u64 = PatternFor(114);
}

bool ContextEntryMatches(const PPCContext& a, const PPCContext& b) {
  static_assert(offsetof(PPCContext, r31) - offsetof(PPCContext, r3) +
                        sizeof(PPCRegister) ==
                    32 * sizeof(PPCRegister),
                "GPR fields must be contiguous");
  if (std::memcmp(&a.r3, &b.r3, 32 * sizeof(PPCRegister)) != 0) {
    return false;
  }
  if (a.lr != b.lr || a.ctr.u64 != b.ctr.u64) {
    return false;
  }
  if (a.xer.so != b.xer.so || a.xer.ov != b.xer.ov || a.xer.ca != b.xer.ca) {
    return false;
  }
  if (a.cr0.raw() != b.cr0.raw() || a.cr1.raw() != b.cr1.raw() ||
      a.cr2.raw() != b.cr2.raw() || a.cr3.raw() != b.cr3.raw() ||
      a.cr4.raw() != b.cr4.raw() || a.cr5.raw() != b.cr5.raw() ||
      a.cr6.raw() != b.cr6.raw() || a.cr7.raw() != b.cr7.raw()) {
    return false;
  }
  if (a.fpscr.csr != b.fpscr.csr || a.msr != b.msr) {
    return false;
  }
  if (std::memcmp(a.v0.u8, b.v0.u8, 16) != 0 ||
      std::memcmp(a.v127.u8, b.v127.u8, 16) != 0) {
    return false;
  }
  return a.f0.u64 == b.f0.u64 && a.f14.u64 == b.f14.u64;
}

void InvokeHook(uint8_t* base, uint32_t snapshot) {
  PPCContext ctx{};
  FillContext(ctx, snapshot);
  const PPCContext expected_entry = ctx;
  const int calls_before = g_original.calls;

  sub_82A054B0(ctx, base);

  CHECK(g_original.calls == calls_before + 1);
  CHECK(g_original.base == base);
  CHECK(ContextEntryMatches(g_original.entry, expected_entry));
  CHECK(ctx.r3.u64 == kOriginalR3);
  CHECK(ctx.r4.u64 == kOriginalR4);
  CHECK(ctx.r5.u64 == kOriginalR5);
  CHECK(ctx.r6.u64 == kOriginalR6);
}

bool PreadAll(int fd, uint64_t offset, void* buffer, size_t size) {
  auto* out = static_cast<uint8_t*>(buffer);
  size_t done = 0;
  while (done < size) {
    const ssize_t read =
        ::pread(fd, out + done, size - done, static_cast<off_t>(offset + done));
    if (read < 0) {
      if (errno == EINTR) {
        continue;
      }
      return false;
    }
    if (read == 0) {
      return false;
    }
    done += static_cast<size_t>(read);
  }
  return true;
}

int OpenPitchFile(const std::string& path) {
  const int fd = ::open(path.c_str(), O_RDONLY);
  CHECK(fd >= 0);
  if (fd < 0) {
    return -1;
  }
  struct stat st{};
  CHECK(::fstat(fd, &st) == 0);
  CHECK(st.st_size == static_cast<off_t>(kFileSize));
  CHECK((st.st_mode & 0777) == 0600);
  return fd;
}

void CheckHeader(int fd, uint64_t expected_latest, uint64_t expected_rejected) {
  uint8_t raw[kHeaderSize];
  const bool ok = PreadAll(fd, 0, raw, sizeof(raw));
  CHECK(ok);
  if (!ok) {
    return;
  }
  CHECK(std::memcmp(raw, "RSPITCH1", 8) == 0);
  CHECK(ReadU64(raw + 8) == expected_latest);
  CHECK(ReadU64(raw + 16) == expected_rejected);
  CHECK(AllZero(raw + 24, kHeaderSize - 24));
}

void CheckSlot(int fd, uint64_t seq, const Sample& expected) {
  uint8_t raw[kSlotSize];
  const uint64_t offset =
      kHeaderSize + (seq % kSlotCount) * static_cast<uint64_t>(kSlotSize);
  const bool ok = PreadAll(fd, offset, raw, sizeof(raw));
  CHECK(ok);
  if (!ok) {
    return;
  }
  CHECK(ReadU64(raw) == seq);
  CHECK(ReadU64(raw + 8) != 0);
  CHECK(std::memcmp(raw + kSampleOffset, &expected, sizeof(Sample)) == 0);
  CHECK(AllZero(raw + kSampleOffset + sizeof(Sample),
                kSlotSize - kSampleOffset - sizeof(Sample)));
}

void CheckSlotZero(int fd, uint64_t index) {
  uint8_t raw[kSlotSize];
  const uint64_t offset = kHeaderSize + index * static_cast<uint64_t>(kSlotSize);
  const bool ok = PreadAll(fd, offset, raw, sizeof(raw));
  CHECK(ok);
  if (ok) {
    CHECK(AllZero(raw, sizeof(raw)));
  }
}

bool ReadWholeFile(const std::string& path, std::vector<uint8_t>& out) {
  const int fd = ::open(path.c_str(), O_RDONLY);
  if (fd < 0) {
    return false;
  }
  struct stat st{};
  if (::fstat(fd, &st) != 0 || st.st_size < 0) {
    ::close(fd);
    return false;
  }
  out.resize(static_cast<size_t>(st.st_size));
  const bool ok = PreadAll(fd, 0, out.data(), out.size());
  ::close(fd);
  return ok;
}

uint8_t* MapGuestMemory() {
  void* mapped = ::mmap(nullptr, static_cast<size_t>(kGuestSize),
                        PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS,
                        -1, 0);
  return mapped == MAP_FAILED ? nullptr : static_cast<uint8_t*>(mapped);
}

void UnmapGuestMemory(uint8_t* base) {
  if (base != nullptr) {
    ::munmap(base, static_cast<size_t>(kGuestSize));
  }
}

void TestEnabled(const std::string& path, uint8_t* base) {
  WriteMarker(kSnapshotAddress, 0x101u);
  const uint64_t before = MonotonicNanoseconds();
  InvokeHook(base, kSnapshotAddress);
  const uint64_t after = MonotonicNanoseconds();

  CHECK(g_decode_calls == 1);
  CHECK(g_last_decode_address == kSnapshotAddress);
  CHECK(g_last_decode_base == base);

  const int fd = OpenPitchFile(path);
  if (fd < 0) {
    return;
  }
  CheckHeader(fd, 1, 0);
  CheckSlot(fd, 1, BuildSample(0x101u));
  CheckSlotZero(fd, 0);
  CheckSlotZero(fd, 2);

  uint8_t slot_raw[kSlotSize];
  CHECK(PreadAll(fd, kHeaderSize + kSlotSize, slot_raw, sizeof(slot_raw)));
  const uint64_t timestamp = ReadU64(slot_raw + 8);
  CHECK(timestamp >= before && timestamp <= after);

  WriteMarker(kSnapshotAddress, 0x202u);
  InvokeHook(base, kSnapshotAddress);
  CHECK(g_decode_calls == 2);
  CheckHeader(fd, 2, 0);
  CheckSlot(fd, 2, BuildSample(0x202u));

  ClearMarker(kSnapshotAddress);
  InvokeHook(base, kSnapshotAddress);
  CHECK(g_decode_calls == 3);
  CHECK(g_last_decode_address == kSnapshotAddress);
  CheckHeader(fd, 2, 1);
  CheckSlotZero(fd, 3);

  InvokeHook(base, 0);
  CHECK(g_decode_calls == 4);
  CHECK(g_last_decode_address == 0);
  CheckHeader(fd, 2, 2);
  CheckSlotZero(fd, 3);

  for (uint32_t seq = 3; seq <= 1025; ++seq) {
    WriteMarker(kSnapshotAddress, 0x50000000u + seq);
    InvokeHook(base, kSnapshotAddress);
  }
  ::close(fd);

  std::vector<uint8_t> file;
  const bool whole_ok = ReadWholeFile(path, file);
  CHECK(whole_ok);
  if (!whole_ok) {
    return;
  }
  CHECK(std::memcmp(file.data(), "RSPITCH1", 8) == 0);
  CHECK(ReadU64(file.data() + 8) == 1025);
  CHECK(ReadU64(file.data() + 16) == 2);
  CHECK(AllZero(file.data() + 24, kHeaderSize - 24));

  for (uint64_t index = 0; index < kSlotCount; ++index) {
    uint64_t expected_seq = index;
    if (index == 0) {
      expected_seq = 1024;
    } else if (index == 1) {
      expected_seq = 1025;
    }
    uint32_t seed = 0;
    if (expected_seq == 1) {
      seed = 0x101u;
    } else if (expected_seq == 2) {
      seed = 0x202u;
    } else {
      seed = 0x50000000u + static_cast<uint32_t>(expected_seq);
    }
    const uint8_t* slot = file.data() + kHeaderSize + index * kSlotSize;
    CHECK(ReadU64(slot) == expected_seq);
    CHECK(ReadU64(slot + 8) != 0);
    const Sample expected = BuildSample(seed);
    CHECK(std::memcmp(slot + kSampleOffset, &expected, sizeof(Sample)) == 0);
    CHECK(AllZero(slot + kSampleOffset + sizeof(Sample),
                  kSlotSize - kSampleOffset - sizeof(Sample)));
  }
}

void TestDisabled(const std::string& path, uint8_t* base) {
  WriteMarker(kSnapshotAddress, 0x303u);
  InvokeHook(base, kSnapshotAddress);
  CHECK(g_decode_calls == 0);
  struct stat st{};
  CHECK(::stat(path.c_str(), &st) != 0);
  CHECK(errno == ENOENT);
}

void TestBlocked(const std::string& path, uint8_t* base) {
  constexpr char kSentinel[] = "sentinel-ring-file\n";
  const int create_fd =
      ::open(path.c_str(), O_RDWR | O_CREAT | O_TRUNC, 0644);
  CHECK(create_fd >= 0);
  if (create_fd < 0) {
    return;
  }
  const ssize_t written =
      ::write(create_fd, kSentinel, sizeof(kSentinel) - 1);
  CHECK(written == static_cast<ssize_t>(sizeof(kSentinel) - 1));
  ::close(create_fd);

  WriteMarker(kSnapshotAddress, 0x404u);
  InvokeHook(base, kSnapshotAddress);
  CHECK(g_decode_calls == 0);

  std::vector<uint8_t> content;
  const bool whole_ok = ReadWholeFile(path, content);
  CHECK(whole_ok);
  if (!whole_ok) {
    return;
  }
  CHECK(content.size() == sizeof(kSentinel) - 1);
  CHECK(std::memcmp(content.data(), kSentinel, sizeof(kSentinel) - 1) == 0);
}

}  // namespace

bool restreet::pitch::Decode(const uint8_t* base, uint32_t address,
                             restreet::pitch::Sample& out) noexcept {
  ++g_decode_calls;
  g_last_decode_address = address;
  g_last_decode_base = base;
  if (base == nullptr || address < 0x10000u || address > g_guest_size ||
      g_guest_size - address < 8u) {
    return false;
  }
  const uint8_t* const bytes = base + address;
  if (std::memcmp(bytes, "PITX", 4) != 0) {
    return false;
  }
  uint32_t seed = 0;
  std::memcpy(&seed, bytes + 4, sizeof(seed));
  out = BuildSample(seed);
  return true;
}

extern "C" REX_FUNC(__imp__sub_82A054B0) {
  ++g_original.calls;
  g_original.entry = ctx;
  g_original.base = base;

  const uint32_t snapshot = ctx.r4.u32;
  if (g_guest_base != nullptr && snapshot >= 0x10000u &&
      snapshot <= g_guest_size && g_guest_size - snapshot >= 8u) {
    std::memset(g_guest_base + snapshot, 0, 8);
  }

  ctx.r3.u64 = kOriginalR3;
  ctx.r4.u64 = kOriginalR4;
  ctx.r5.u64 = kOriginalR5;
  ctx.r6.u64 = kOriginalR6;
}

int main(int argc, char** argv) {
  if (argc < 3) {
    std::printf("usage: %s <enabled|disabled|blocked> <path>\n", argv[0]);
    return 2;
  }
  const std::string mode = argv[1];
  const std::string path = argv[2];
  if (mode != "enabled" && mode != "disabled" && mode != "blocked") {
    std::printf("unknown mode: %s\n", mode.c_str());
    return 2;
  }

  uint8_t* base = MapGuestMemory();
  if (base == nullptr) {
    std::printf("FAIL unable to map synthetic guest memory\n");
    return 1;
  }
  g_guest_base = base;
  g_guest_size = kGuestSize;

  if (mode == "enabled") {
    TestEnabled(path, base);
  } else if (mode == "disabled") {
    TestDisabled(path, base);
  } else {
    TestBlocked(path, base);
  }

  UnmapGuestMemory(base);

  if (g_failures != 0) {
    std::printf("FAIL %d check(s) failed\n", g_failures);
    return 1;
  }
  std::printf("PASS pitch hook %s\n", mode.c_str());
  return 0;
}
