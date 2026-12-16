// Pure decision helpers for the opt-in native memcpy/memset/memmove hooks.
//
// Kept free of ReXGlue dependencies so the experimental hook policy can be
// tested offline. The hooks themselves (src/native_libc_hooks.cpp) only bind
// these decisions to the recompiled guest entry points using the real SDK.

#pragma once

#include <cstdint>
#include <cstdlib>
#include <cstring>

namespace restreet::native_libc {

inline constexpr const char* kHooksEnvVar = "REX_NATIVE_LIBC_HOOKS";

// The experiment is strictly opt-in: only the exact value "1" enables it.
inline bool EnabledFromEnvValue(const char* value) {
  return value != nullptr && std::strcmp(value, "1") == 0;
}

inline bool ReadHooksEnabledFromEnv() {
  return EnabledFromEnvValue(std::getenv(kHooksEnvVar));
}

// True only when [address, address + size) lies entirely inside ordinary guest
// RAM at [0x10000, 0x7F000000). The zero page, MMIO window, XEX views
// (0x80000000 and 0x90000000 alias the same file offset), physical aliases at
// 0xA0000000 and above, and 32-bit wraps are all rejected.
inline bool PlainRange(uint32_t address, uint32_t size) {
  const uint64_t begin = address;
  const uint64_t end = begin + uint64_t(size);
  if (end > 0x100000000ull) return false;

  constexpr uint64_t kRamBegin = 0x00010000ull;
  constexpr uint64_t kRamEnd = 0x7F000000ull;
  return begin >= kRamBegin && begin < kRamEnd && end <= kRamEnd;
}

inline bool Overlaps(uint32_t a, uint32_t b, uint32_t size) {
  const uint64_t a_end = uint64_t(a) + uint64_t(size);
  const uint64_t b_end = uint64_t(b) + uint64_t(size);
  return uint64_t(a) < b_end && uint64_t(b) < a_end;
}

inline bool CanUseMemcpy(uint32_t destination, uint32_t source, uint32_t size) {
  return PlainRange(destination, size) && PlainRange(source, size) &&
         !Overlaps(destination, source, size);
}

inline bool CanUseMemset(uint32_t destination, uint32_t size) {
  return PlainRange(destination, size);
}

inline bool CanUseMemmove(uint32_t destination, uint32_t source, uint32_t size) {
  return PlainRange(destination, size) && PlainRange(source, size);
}

}  // namespace restreet::native_libc
