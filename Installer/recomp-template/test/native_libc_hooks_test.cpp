// Offline behavioral tests for the opt-in native memcpy/memset/memmove hooks.
//
// The production hook translation unit is compiled against the real ReXGlue
// hook/context headers, while the original __imp__sub_* guest bodies are stubs
// that record fallback calls. A large demand-paged mapping stands in for the
// guest arena so boundary addresses can be exercised without game data.

#include "../src/native_libc_hooks_core.h"

#include <rex/hook.h>

#include <sys/mman.h>

#include <cstdint>
#include <cstdio>
#include <cstring>

#ifndef MAP_ANONYMOUS
#define MAP_ANONYMOUS MAP_ANON
#endif

REX_EXTERN(sub_82738530);
REX_EXTERN(sub_82737D50);
REX_EXTERN(sub_82738F80);

REX_EXTERN(__imp__sub_82738530);
REX_EXTERN(__imp__sub_82737D50);
REX_EXTERN(__imp__sub_82738F80);

namespace {

using namespace restreet::native_libc;

constexpr uint64_t kGuestMemorySize = 0x7F000000ull;
constexpr uint64_t kR3HighBits = 0xA5A5A5A500000000ull;

int g_failures = 0;

#define CHECK(cond)                                               \
  do {                                                            \
    if (!(cond)) {                                                \
      std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
      ++g_failures;                                               \
    }                                                             \
  } while (0)

enum Op {
  kOpMemcpy = 1,
  kOpMemset = 2,
  kOpMemmove = 3,
};

struct OriginalCall {
  int op;
  uint32_t r3;
  uint32_t r4;
  uint32_t r5;
};

constexpr int kMaxCalls = 64;
OriginalCall g_calls[kMaxCalls];
int g_call_count = 0;

void ClearCalls() {
  g_call_count = 0;
  std::memset(g_calls, 0, sizeof(g_calls));
}

void RecordCall(int op, PPCContext& ctx) {
  if (g_call_count < kMaxCalls) {
    g_calls[g_call_count] = {op, ctx.r3.u32, ctx.r4.u32, ctx.r5.u32};
  }
  ++g_call_count;
}

extern "C" REX_FUNC(__imp__sub_82738530) {
  (void)base;
  RecordCall(kOpMemcpy, ctx);
}

extern "C" REX_FUNC(__imp__sub_82737D50) {
  (void)base;
  RecordCall(kOpMemset, ctx);
}

extern "C" REX_FUNC(__imp__sub_82738F80) {
  (void)base;
  RecordCall(kOpMemmove, ctx);
}

uint8_t* MapGuestMemory() {
  void* mapped = ::mmap(nullptr, static_cast<size_t>(kGuestMemorySize),
                        PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
  return mapped == MAP_FAILED ? nullptr : static_cast<uint8_t*>(mapped);
}

void UnmapGuestMemory(uint8_t* base) {
  if (base != nullptr) {
    ::munmap(base, static_cast<size_t>(kGuestMemorySize));
  }
}

PPCContext MakeContext(uint32_t r3, uint32_t r4, uint32_t r5) {
  PPCContext ctx{};
  ctx.r3.u64 = kR3HighBits | r3;
  ctx.r4.u64 = r4;
  ctx.r5.u64 = r5;
  return ctx;
}

void ExpectPreservedR3(const PPCContext& ctx, uint32_t destination) {
  CHECK(ctx.r3.u64 == (kR3HighBits | destination));
}

void ExpectSingleCall(int op, uint32_t r3, uint32_t r4, uint32_t r5) {
  CHECK(g_call_count == 1);
  CHECK(g_calls[0].op == op);
  CHECK(g_calls[0].r3 == r3);
  CHECK(g_calls[0].r4 == r4);
  CHECK(g_calls[0].r5 == r5);
}

void ExpectMemcpyFallback(uint8_t* base, uint32_t destination, uint32_t source, uint32_t size) {
  ClearCalls();
  PPCContext ctx = MakeContext(destination, source, size);
  sub_82738530(ctx, base);
  ExpectSingleCall(kOpMemcpy, destination, source, size);
  ExpectPreservedR3(ctx, destination);
}

void ExpectMemsetFallback(uint8_t* base, uint32_t destination, uint32_t value, uint32_t size) {
  ClearCalls();
  PPCContext ctx = MakeContext(destination, value, size);
  sub_82737D50(ctx, base);
  ExpectSingleCall(kOpMemset, destination, value, size);
  ExpectPreservedR3(ctx, destination);
}

void ExpectMemmoveFallback(uint8_t* base, uint32_t destination, uint32_t source, uint32_t size) {
  ClearCalls();
  PPCContext ctx = MakeContext(destination, source, size);
  sub_82738F80(ctx, base);
  ExpectSingleCall(kOpMemmove, destination, source, size);
  ExpectPreservedR3(ctx, destination);
}

void TestEnvParsing() {
  CHECK(EnabledFromEnvValue("1"));

  const char* disabled_values[] = {
      nullptr, "",       "0",     "00",   "01",     "10",   " 1",    "1 ",
      "true",  "yes",    "on",    "2",    "1\n",    "\n1",  "1x",    "x1",
  };
  for (const char* value : disabled_values) {
    CHECK(!EnabledFromEnvValue(value));
  }
}

void TestRangePolicy() {
  // Allowed ordinary RAM window: [0x10000, 0x7F000000).
  CHECK(PlainRange(0x10000u, 0));
  CHECK(PlainRange(0x10000u, 1));
  CHECK(PlainRange(0x7EFFFFFFu, 0));
  CHECK(PlainRange(0x7EFFFFFFu, 1));
  CHECK(PlainRange(0x7EF00000u, 0x00100000u));
  CHECK(PlainRange(0x7E000000u, 0x01000000u));

  // Lower edge, upper edge, and spans past either end.
  CHECK(!PlainRange(0x0000u, 0));
  CHECK(!PlainRange(0x0000u, 1));
  CHECK(!PlainRange(0xFFFFu, 0));
  CHECK(!PlainRange(0xFFFFu, 1));
  CHECK(!PlainRange(0xFFFFu, 2));
  CHECK(!PlainRange(0x7EFFFFFFu, 2));
  CHECK(!PlainRange(0x7EF00000u, 0x00100001u));
  CHECK(!PlainRange(0x7E000000u, 0x01000001u));
  CHECK(!PlainRange(0x7F000000u, 0));
  CHECK(!PlainRange(0x7F000000u, 1));
  CHECK(!PlainRange(0x7FFFFFFFu, 1));

  // Both XEX views and the rest of the 0x80000000..0xA0000000 range alias the
  // same backing file offsets, so every address there must fall back.
  CHECK(!PlainRange(0x80000000u, 0));
  CHECK(!PlainRange(0x80000000u, 1));
  CHECK(!PlainRange(0x80000000u, 0x10000000u));
  CHECK(!PlainRange(0x8FFFFFFFu, 1));
  CHECK(!PlainRange(0x90000000u, 0));
  CHECK(!PlainRange(0x90000000u, 1));
  CHECK(!PlainRange(0x90000000u, 0x10000000u));
  CHECK(!PlainRange(0x9FFFFFFFu, 1));

  // Physical alias views at 0xA0000000 and above.
  CHECK(!PlainRange(0xA0000000u, 0));
  CHECK(!PlainRange(0xA0000000u, 1));
  CHECK(!PlainRange(0xBFFFFFFFu, 1));
  CHECK(!PlainRange(0xC0000000u, 1));
  CHECK(!PlainRange(0xDFFFFFFFu, 1));
  CHECK(!PlainRange(0xE0000000u, 1));
  CHECK(!PlainRange(0xE0001000u, 1));
  CHECK(!PlainRange(0xFFFFFFFFu, 0));
  CHECK(!PlainRange(0xFFFFFFFFu, 1));

  // 32-bit wraparound and overlong spans.
  CHECK(!PlainRange(0xFFFF0000u, 0x20000u));
  CHECK(!PlainRange(0xFFFFFFF0u, 0x20u));
  CHECK(!PlainRange(0x10000u, 0xFFFFFFFFu));
  CHECK(!PlainRange(0x7E000000u, 0x02000001u));
}

void TestOverlapAndOperationPolicy() {
  CHECK(!Overlaps(0x20000u, 0x30000u, 0));
  CHECK(!Overlaps(0x20000u, 0x20010u, 0x10u));
  CHECK(!Overlaps(0x20010u, 0x20000u, 0x10u));
  CHECK(Overlaps(0x20000u, 0x20000u, 1));
  CHECK(Overlaps(0x20000u, 0x20004u, 0x10u));
  CHECK(Overlaps(0x20004u, 0x20000u, 0x10u));

  CHECK(CanUseMemcpy(0x20000u, 0x30000u, 0x100u));
  CHECK(CanUseMemcpy(0x20000u, 0x20000u, 0));
  CHECK(!CanUseMemcpy(0x20000u, 0x20000u, 0x100u));
  CHECK(!CanUseMemcpy(0x20000u, 0x20008u, 0x100u));
  CHECK(!CanUseMemcpy(0x20008u, 0x20000u, 0x100u));
  CHECK(!CanUseMemcpy(0x7F000000u, 0x30000u, 1));
  CHECK(!CanUseMemcpy(0x20000u, 0x7F000000u, 1));
  CHECK(!CanUseMemcpy(0x80000000u, 0x30000u, 1));
  CHECK(!CanUseMemcpy(0x90000000u, 0x30000u, 1));
  CHECK(!CanUseMemcpy(0x20000u, 0xA0000000u, 1));

  CHECK(CanUseMemset(0x10000u, 1));
  CHECK(CanUseMemset(0x7EFFFFFFu, 1));
  CHECK(!CanUseMemset(0x7F000000u, 1));
  CHECK(!CanUseMemset(0x80000000u, 1));
  CHECK(!CanUseMemset(0x90000000u, 1));
  CHECK(!CanUseMemset(0xA0000000u, 1));

  CHECK(CanUseMemmove(0x20000u, 0x20008u, 0x100u));
  CHECK(CanUseMemmove(0x20008u, 0x20000u, 0x100u));
  CHECK(CanUseMemmove(0x20000u, 0x20000u, 0x100u));
  CHECK(!CanUseMemmove(0x7F000000u, 0x20000u, 1));
  CHECK(!CanUseMemmove(0x20000u, 0x90000000u, 1));
}

void TestEnabledMemcpy(uint8_t* base) {
  // Normal copy and r3 preservation.
  ClearCalls();
  const uint32_t destination = 0x20000u;
  const uint32_t source = 0x30000u;
  const uint32_t size = 32;
  std::memset(base + destination - 8, 0xEE, size + 16);
  for (uint32_t i = 0; i < size; ++i) base[source + i] = uint8_t(0x40 + i);
  PPCContext ctx = MakeContext(destination, source, size);
  sub_82738530(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, destination);
  for (uint32_t i = 0; i < size; ++i) CHECK(base[destination + i] == uint8_t(0x40 + i));
  CHECK(base[destination - 1] == 0xEE);
  CHECK(base[destination + size] == 0xEE);

  // Zero-size valid-range call is a no-op fast path.
  ClearCalls();
  ctx = MakeContext(0x21000u, 0x31000u, 0);
  base[0x21000u] = 0x77;
  sub_82738530(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, 0x21000u);
  CHECK(base[0x21000u] == 0x77);

  // Last valid byte of ordinary RAM.
  ClearCalls();
  base[0x10000u] = 0x5A;
  base[0x7EFFFFFFu] = 0x00;
  ctx = MakeContext(0x7EFFFFFFu, 0x10000u, 1);
  sub_82738530(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, 0x7EFFFFFFu);
  CHECK(base[0x7EFFFFFFu] == 0x5A);

  // Invalid destinations/sources fall back to the original.
  ExpectMemcpyFallback(base, 0xFFFFu, 0x20000u, 2);          // crosses zero page edge
  ExpectMemcpyFallback(base, 0x20000u, 0xFFF0u, 0x20u);      // source crosses 0x10000
  ExpectMemcpyFallback(base, 0x7F000000u, 0x20000u, 1);      // MMIO
  ExpectMemcpyFallback(base, 0x20000u, 0x7F000000u, 1);
  ExpectMemcpyFallback(base, 0x7EFFFFFFu, 0x20000u, 2);      // crosses MMIO boundary
  ExpectMemcpyFallback(base, 0x80000000u, 0x20000u, 1);      // XEX view 0x80000000
  ExpectMemcpyFallback(base, 0x8FFFFFF0u, 0x20000u, 16);
  ExpectMemcpyFallback(base, 0x90000000u, 0x20000u, 1);      // XEX view 0x90000000
  ExpectMemcpyFallback(base, 0x9FFFFF00u, 0x20000u, 0x100);
  ExpectMemcpyFallback(base, 0x20000u, 0x80000000u, 1);
  ExpectMemcpyFallback(base, 0x20000u, 0x90000000u, 1);
  ExpectMemcpyFallback(base, 0xA0000000u, 0x20000u, 1);      // physical alias
  ExpectMemcpyFallback(base, 0xC0000000u, 0x20000u, 1);
  ExpectMemcpyFallback(base, 0xE0000000u, 0x20000u, 1);
  ExpectMemcpyFallback(base, 0xFFFFFFF0u, 0x20000u, 0x20u);  // 32-bit wrap
  ExpectMemcpyFallback(base, 0x7F000000u, 0x20000u, 0);      // zero size at invalid address

  // Overlapping memcpy in both directions and identical ranges fall back.
  ExpectMemcpyFallback(base, 0x50000u, 0x50008u, 0x10u);
  ExpectMemcpyFallback(base, 0x50008u, 0x50000u, 0x10u);
  ExpectMemcpyFallback(base, 0x50000u, 0x50000u, 0x10u);
}

void TestEnabledMemset(uint8_t* base) {
  ClearCalls();
  const uint32_t destination = 0x40000u;
  const uint32_t size = 24;
  std::memset(base + destination - 8, 0xCC, size + 16);
  PPCContext ctx = MakeContext(destination, 0x123u, size);
  ctx.r4.u64 = 0xDEADBEEF00000123ull;
  sub_82737D50(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, destination);
  for (uint32_t i = 0; i < size; ++i) CHECK(base[destination + i] == 0x23);
  CHECK(base[destination - 1] == 0xCC);
  CHECK(base[destination + size] == 0xCC);

  ClearCalls();
  ctx = MakeContext(0x41000u, 0xABu, 0);
  base[0x41000u] = 0x77;
  sub_82737D50(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, 0x41000u);
  CHECK(base[0x41000u] == 0x77);

  ClearCalls();
  base[0x7EFFFFFFu] = 0x00;
  ctx = MakeContext(0x7EFFFFFFu, 0xABu, 1);
  sub_82737D50(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, 0x7EFFFFFFu);
  CHECK(base[0x7EFFFFFFu] == 0xAB);

  ExpectMemsetFallback(base, 0xFFFFu, 0x12u, 2);
  ExpectMemsetFallback(base, 0x7F000000u, 0x12u, 1);
  ExpectMemsetFallback(base, 0x7EFFFFFFu, 0x12u, 2);
  ExpectMemsetFallback(base, 0x80000000u, 0x12u, 1);
  ExpectMemsetFallback(base, 0x90000000u, 0x12u, 1);
  ExpectMemsetFallback(base, 0xA0000000u, 0x12u, 1);
  ExpectMemsetFallback(base, 0xC0000000u, 0x12u, 1);
  ExpectMemsetFallback(base, 0xE0000000u, 0x12u, 1);
  ExpectMemsetFallback(base, 0xFFFFFFF0u, 0x12u, 0x20u);
  ExpectMemsetFallback(base, 0x7F000000u, 0x12u, 0);
}

void TestEnabledMemmove(uint8_t* base) {
  // Non-overlapping move.
  ClearCalls();
  const uint32_t src = 0x60000u;
  const uint32_t dest = 0x61000u;
  const uint32_t size = 16;
  for (uint32_t i = 0; i < size; ++i) base[src + i] = uint8_t(0x30 + i);
  std::memset(base + dest, 0xEE, size);
  PPCContext ctx = MakeContext(dest, src, size);
  sub_82738F80(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, dest);
  for (uint32_t i = 0; i < size; ++i) CHECK(base[dest + i] == uint8_t(0x30 + i));

  // Overlap with destination after source (backward copy).
  ClearCalls();
  const uint32_t right_src = 0x62000u;
  const uint32_t right_dest = 0x62004u;
  uint8_t pattern[32];
  for (uint32_t i = 0; i < sizeof(pattern); ++i) pattern[i] = uint8_t(0x80 + i);
  std::memset(base + right_src - 4, 0xCC, sizeof(pattern) + 12);
  std::memcpy(base + right_src, pattern, sizeof(pattern));
  ctx = MakeContext(right_dest, right_src, sizeof(pattern));
  sub_82738F80(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, right_dest);
  for (uint32_t i = 0; i < sizeof(pattern); ++i) CHECK(base[right_dest + i] == pattern[i]);
  for (uint32_t i = 0; i < 4; ++i) CHECK(base[right_src + i] == pattern[i]);
  CHECK(base[right_src - 1] == 0xCC);
  CHECK(base[right_dest + sizeof(pattern)] == 0xCC);

  // Overlap with destination before source (forward copy).
  ClearCalls();
  const uint32_t left_src = 0x62100u;
  const uint32_t left_dest = 0x620FCu;
  std::memset(base + left_dest - 4, 0xCC, sizeof(pattern) + 12);
  std::memcpy(base + left_src, pattern, sizeof(pattern));
  ctx = MakeContext(left_dest, left_src, sizeof(pattern));
  sub_82738F80(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, left_dest);
  for (uint32_t i = 0; i < sizeof(pattern); ++i) CHECK(base[left_dest + i] == pattern[i]);
  CHECK(base[left_dest - 1] == 0xCC);
  for (uint32_t i = 28; i < sizeof(pattern); ++i) {
    CHECK(base[left_src + i] == pattern[i]);
  }

  // Same destination/source and zero size are fast-path no-ops.
  ClearCalls();
  std::memcpy(base + right_src, pattern, sizeof(pattern));
  ctx = MakeContext(right_src, right_src, sizeof(pattern));
  sub_82738F80(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, right_src);
  for (uint32_t i = 0; i < sizeof(pattern); ++i) CHECK(base[right_src + i] == pattern[i]);

  ClearCalls();
  ctx = MakeContext(0x63000u, 0x64000u, 0);
  base[0x63000u] = 0x77;
  sub_82738F80(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, 0x63000u);
  CHECK(base[0x63000u] == 0x77);

  // Boundary addresses work on the fast path.
  ClearCalls();
  base[0x10000u] = 0x5A;
  base[0x7EFFFFFFu] = 0x00;
  ctx = MakeContext(0x7EFFFFFFu, 0x10000u, 1);
  sub_82738F80(ctx, base);
  CHECK(g_call_count == 0);
  ExpectPreservedR3(ctx, 0x7EFFFFFFu);
  CHECK(base[0x7EFFFFFFu] == 0x5A);

  ExpectMemmoveFallback(base, 0xFFFFu, 0x20000u, 2);
  ExpectMemmoveFallback(base, 0x7F000000u, 0x20000u, 1);
  ExpectMemmoveFallback(base, 0x20000u, 0x7F000000u, 1);
  ExpectMemmoveFallback(base, 0x7EFFFFFFu, 0x20000u, 2);
  ExpectMemmoveFallback(base, 0x80000000u, 0x20000u, 0x100);
  ExpectMemmoveFallback(base, 0x90000000u, 0x20000u, 0x100);
  ExpectMemmoveFallback(base, 0x20000u, 0x90000000u, 0x100);
  ExpectMemmoveFallback(base, 0xA0000000u, 0x20000u, 1);
  ExpectMemmoveFallback(base, 0xC0000000u, 0x20000u, 1);
  ExpectMemmoveFallback(base, 0xE0000000u, 0x20000u, 1);
  ExpectMemmoveFallback(base, 0xFFFFFFF0u, 0x20000u, 0x20u);
  ExpectMemmoveFallback(base, 0x7F000000u, 0x20000u, 0);
}

void TestEnabled(uint8_t* base) {
  TestEnvParsing();
  TestRangePolicy();
  TestOverlapAndOperationPolicy();
  TestEnabledMemcpy(base);
  TestEnabledMemset(base);
  TestEnabledMemmove(base);
}

void TestDisabled(uint8_t* base) {
  ClearCalls();
  std::memset(base + 0x20000u, 0xAA, 4);
  std::memset(base + 0x30000u, 0x55, 4);
  PPCContext copy_ctx = MakeContext(0x20000u, 0x30000u, 4);
  sub_82738530(copy_ctx, base);
  ExpectSingleCall(kOpMemcpy, 0x20000u, 0x30000u, 4);
  ExpectPreservedR3(copy_ctx, 0x20000u);
  for (uint32_t i = 0; i < 4; ++i) CHECK(base[0x20000u + i] == 0xAA);

  ClearCalls();
  std::memset(base + 0x40000u, 0xCC, 4);
  PPCContext set_ctx = MakeContext(0x40000u, 0x12u, 4);
  sub_82737D50(set_ctx, base);
  ExpectSingleCall(kOpMemset, 0x40000u, 0x12u, 4);
  ExpectPreservedR3(set_ctx, 0x40000u);
  for (uint32_t i = 0; i < 4; ++i) CHECK(base[0x40000u + i] == 0xCC);

  ClearCalls();
  std::memset(base + 0x50000u, 0x77, 12);
  PPCContext move_ctx = MakeContext(0x50004u, 0x50000u, 8);
  sub_82738F80(move_ctx, base);
  ExpectSingleCall(kOpMemmove, 0x50004u, 0x50000u, 8);
  ExpectPreservedR3(move_ctx, 0x50004u);
  for (uint32_t i = 0; i < 12; ++i) CHECK(base[0x50000u + i] == 0x77);
}

}  // namespace

int main(int argc, char** argv) {
  const bool enabled_mode = argc < 2 || std::strcmp(argv[1], "enabled") == 0;
  const bool disabled_mode = argc >= 2 && std::strcmp(argv[1], "disabled") == 0;
  if (!enabled_mode && !disabled_mode) {
    std::printf("usage: %s [enabled|disabled]\n", argv[0]);
    return 2;
  }

  uint8_t* base = MapGuestMemory();
  if (base == nullptr) {
    std::printf("FAIL unable to map synthetic guest memory\n");
    return 1;
  }

  if (enabled_mode) {
    TestEnabled(base);
  } else {
    TestDisabled(base);
  }

  UnmapGuestMemory(base);

  if (g_failures != 0) {
    std::printf("FAIL %d check(s) failed\n", g_failures);
    return 1;
  }
  std::printf("PASS native libc hooks %s\n", enabled_mode ? "enabled" : "disabled");
  return 0;
}
