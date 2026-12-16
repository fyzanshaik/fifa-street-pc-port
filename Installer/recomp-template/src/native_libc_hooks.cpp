// Adapted from upstream ReStreet cf5203c, native_libc_hooks.cpp (MIT).
// Mac experiment for memcpy, memset and memmove. No frame limiter override.
//
// The guest versions run byte/word loops of volatile, byte-swapped loads and
// stores. When REX_NATIVE_LIBC_HOOKS is exactly "1", these hooks use the host
// routines for ordinary guest RAM [0x10000, 0x7F000000) and fall back to the
// original recompiled bodies everywhere else: unset or any other value, zero
// page, MMIO window, XEX views, physical aliases, range wraps, and overlapping
// memcpy ranges.

#include "native_libc_hooks_core.h"

#include <cstdint>
#include <cstdlib>
#include <cstring>

#include <rex/hook.h>
#include <rex/system/xmemory.h>

REX_EXTERN(__imp__sub_82738530);  // memcpy
REX_EXTERN(__imp__sub_82737D50);  // memset
REX_EXTERN(__imp__sub_82738F80);  // memmove

namespace {

using namespace restreet::native_libc;

bool HooksEnabled() {
  static const bool enabled = [] { return ReadHooksEnabledFromEnv(); }();
  return enabled;
}

}  // namespace

REX_HOOK_RAW(sub_82738530) {
  const uint32_t destination = ctx.r3.u32;
  const uint32_t source = ctx.r4.u32;
  const uint32_t size = ctx.r5.u32;
  if (HooksEnabled() && CanUseMemcpy(destination, source, size)) {
    if (size) {
      std::memcpy(rex::memory::GuestPtr(base, destination),
                  rex::memory::GuestPtr(base, source), size);
    }
    return;  // r3 still holds the destination, matching the original return value.
  }
  __imp__sub_82738530(ctx, base);
}

REX_HOOK_RAW(sub_82737D50) {
  const uint32_t destination = ctx.r3.u32;
  const uint32_t value = ctx.r4.u32;
  const uint32_t size = ctx.r5.u32;
  if (HooksEnabled() && CanUseMemset(destination, size)) {
    if (size) {
      std::memset(rex::memory::GuestPtr(base, destination),
                  static_cast<int>(value & 0xFFu), size);
    }
    return;
  }
  __imp__sub_82737D50(ctx, base);
}

REX_HOOK_RAW(sub_82738F80) {
  const uint32_t destination = ctx.r3.u32;
  const uint32_t source = ctx.r4.u32;
  const uint32_t size = ctx.r5.u32;
  if (HooksEnabled() && CanUseMemmove(destination, source, size)) {
    if (size && destination != source) {
      std::memmove(rex::memory::GuestPtr(base, destination),
                   rex::memory::GuestPtr(base, source), size);
    }
    return;
  }
  __imp__sub_82738F80(ctx, base);
}
