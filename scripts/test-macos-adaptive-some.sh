#!/usr/bin/env bash
#
# Offline unit test for the adaptive "some" resolve readback logic and the
# in-flight readback eviction guard. No game process, SDL window or GPU is
# needed. The test extracts the actual method bodies from the SDK checkout,
# compiles them with minimal stubs under -O2 and ASan/UBSan, and runs them.
#
# Usage: bash scripts/test-macos-adaptive-some.sh

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${FIFA_ADAPTIVE_SOME_TEST_OUT:-${ROOT}/build/macos/logs/adaptive-some}"
CXX="${CXX:-/usr/bin/clang++}"
mkdir -p "${OUT}"

[[ -x "${CXX}" ]] || { echo "C++ compiler not found: ${CXX}" >&2; exit 1; }

python3 - "${ROOT}" "${OUT}" <<'PY'
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
out = Path(sys.argv[2])

base_src = (root / "ReXGlue/src/graphics/command_processor.cpp").read_text()
vulkan_src = (root / "ReXGlue/src/graphics/vulkan/command_processor.cpp").read_text()
shared_h = (root / "ReXGlue/include/rex/graphics/shared_memory.h").read_text()
shared_cpp = (root / "ReXGlue/src/graphics/shared_memory.cpp").read_text()
vulkan_h = (root / "ReXGlue/include/rex/graphics/vulkan/command_processor.h").read_text()

# Verify the adaptive cvar defaults and macOS QoS hook are present.
expected_cvars = {
    "readback_some_adaptive": "true",
    "readback_some_hot_frames": "900",
    "readback_some_refresh_sporadic": "true",
    "readback_some_skip_addrs": '""',
    "readback_some_sync_addrs": '"1282B000"',
    "readback_some_sync_below": "3145728",
    "readback_some_sporadic_sync": "true",
    "readback_some_refresh_interval": "0",
    "readback_some_refresh_below": "3145728",
    "readback_some_log": "false",
}
for name, default in expected_cvars.items():
    pattern = rf"REXCVAR_DEFINE_\w+\(\s*{name}\s*,\s*{re.escape(default)}\s*,"
    if not re.search(pattern, base_src):
        raise SystemExit(f"FAIL missing cvar {name} default {default}")

if "#include <pthread/qos.h>" not in base_src:
    raise SystemExit("FAIL missing pthread/qos.h include")
worker = base_src.split("void CommandProcessor::WorkerThreadMain()", 1)[1]
worker = worker.split("if (!SetupContext())", 1)[0]
if "pthread_set_qos_class_self_np(QOS_CLASS_USER_INITIATED, 0);" not in worker:
    raise SystemExit("FAIL missing GPU Commands QoS call")

# Verify the invalidation observer path and the HOST_COHERENT / eviction guards.
if "SetInvalidationObserver" not in shared_h or "invalidation_observer_" not in shared_h:
    raise SystemExit("FAIL shared_memory.h missing invalidation observer")
setter = shared_h.split("void SetInvalidationObserver(", 1)[1].split("}", 1)[0]
if not re.search(r"global_critical_region_\.Acquire\(\);\s*invalidation_observer_ =", setter):
    raise SystemExit("FAIL invalidation observer replacement must serialize with guest writes")
if "FireWatches(page_first, page_last, false);" not in shared_cpp:
    raise SystemExit("FAIL shared_memory.cpp missing invalidation callback")
if "SetInvalidationObserver(nullptr)" not in vulkan_src:
    raise SystemExit("FAIL Vulkan shutdown does not clear invalidation observer")
if "uint32_t memory_types[kReadbackBufferSlotCount]" not in vulkan_h and "uint32_t memory_types[2]" not in vulkan_h:
    raise SystemExit("FAIL ReadbackBuffer missing memory_types")
if vulkan_src.count("InvalidateMappedMemoryRangeIfNeeded(") < 5:
    raise SystemExit("FAIL expected helper definition and four call sites")
if ("readback.submission_written[write_index] = GetCurrentSubmission();" not in vulkan_src
        and "readback.submission_written[write_index] = current_submission;" not in vulkan_src):
    raise SystemExit("FAIL expected submission_written recording in readback paths")

# Extract the actual adaptive decision methods.
address_helper = base_src.index("bool AddressInList(")
start = base_src.rfind("namespace {", 0, address_helper)
end = base_src.index("bool CommandProcessor::IsReadbackMemexportEnabled(", start)
some_block = base_src[start:end]
for required in (
    "CommandProcessor::DecideSomeRefresh",
    "CommandProcessor::NoteSomeRangeSkipped",
    "CommandProcessor::NoteSomeRangeRefreshed",
    "CommandProcessor::OnGuestInvalidatedRange",
):
    if required not in some_block:
        raise SystemExit(f"FAIL extracted some block missing {required}")
(out / "some_methods.inc").write_text(some_block)

# Extract the actual Vulkan eviction guard.
vstart = vulkan_src.index("void VulkanCommandProcessor::EvictOldReadbackBuffers(")
vend = vulkan_src.index("bool VulkanCommandProcessor::InitializeOcclusionQueryResources(", vstart)
evict_block = vulkan_src[vstart:vend]
if "GetCompletedSubmission()" not in evict_block:
    raise SystemExit("FAIL eviction function missing GetCompletedSubmission")
(out / "evict_methods.inc").write_text(evict_block)

# Extract the actual delayed readback decision helper.
hstart = vulkan_src.index(
    "namespace {\n\n"
    "struct ReadbackResolveDelayedDecision {"
)
hend = vulkan_src.index("bool VulkanCommandProcessor::IssueCopy_ReadbackResolvePath(", hstart)
helper_block = vulkan_src[hstart:hend]
for required in ("IsReadbackResolveSlotReady", "DecideReadbackResolveDelayed"):
    if required not in helper_block:
        raise SystemExit(f"FAIL delayed readback helper missing {required}")
(out / "delayed_decision_methods.inc").write_text(helper_block)

rstart = vulkan_src.index("bool VulkanCommandProcessor::IssueCopy_ReadbackResolvePath(", hend)
rend = vulkan_src.index("void VulkanCommandProcessor::EvictOldReadbackBuffers(", rstart)
resolve_block = vulkan_src[rstart:rend]
if "CheckSubmissionFenceAndDeviceLoss(0);" not in resolve_block:
    raise SystemExit("FAIL resolve path missing submission progress check")
decide_call = (
    "DecideReadbackResolveR1("
    if "DecideReadbackResolveR1(" in resolve_block
    else "DecideReadbackResolveDelayed("
)
if resolve_block.index("CheckSubmissionFenceAndDeviceLoss(0);") > resolve_block.index(
    decide_call
):
    raise SystemExit("FAIL resolve path checks submission progress after deciding")
if re.search(r"if \(copied\) \{\s*NoteSomeRangeRefreshed\(resolve_key\);", resolve_block) is None:
    raise SystemExit("FAIL resolve path can report refreshed without a completed copy")
PY

cat > "${OUT}/adaptive_some_test.cpp" <<'CPP'
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>
#include <mutex>

static int32_t g_readback_some_refresh_interval = 0;
static int32_t g_readback_some_refresh_below = 3145728;
static int32_t g_readback_some_sync_below = 3145728;
static int32_t g_readback_some_hot_frames = 900;
static bool g_readback_some_adaptive = true;
static bool g_readback_some_refresh_sporadic = true;
static bool g_readback_some_sporadic_sync = true;
static bool g_readback_some_log = false;
static std::string g_readback_some_skip_addrs;
static std::string g_readback_some_sync_addrs = "1282B000";

template <typename... Args>
inline void TestIgnoreLog(Args&&...) {}

#define REXCVAR_GET(name) (g_##name)
#define REXGPU_INFO(...) TestIgnoreLog(__VA_ARGS__)

namespace rex::graphics {

enum class ReadbackResolveMode {
  kDisabled,
  kFast,
  kSome,
  kFull,
};

class CommandProcessor {
 public:
  struct SomeDecision {
    bool refresh = false;
    bool sync = false;
  };
  SomeDecision DecideSomeRefresh(uint64_t key, uint32_t address, uint32_t length, uint64_t frame);
  void NoteSomeRangeSkipped(uint64_t key);
  void NoteSomeRangeRefreshed(uint64_t key);
  void OnGuestInvalidatedRange(uint32_t start, uint32_t length);

  struct SomeRangeInfo {
    uint32_t address = 0, length = 0;
    uint32_t calls = 0, skipped = 0, refreshed = 0, hits = 0;
    uint64_t hot_until_frame = 0;
    uint64_t last_frame = 0;
    uint64_t first_frame = 0;
    uint32_t streak = 0;
    bool stale = false;
  };
  std::mutex some_mutex_;
  std::unordered_map<uint64_t, SomeRangeInfo> some_ranges_;
  std::atomic<uint64_t> some_frame_{0};
  uint32_t some_hit_logs_ = 0;
  uint64_t some_decisions_ = 0;
  uint64_t some_last_table_frame_ = 0;
};

#include "some_methods.inc"

}  // namespace rex::graphics

namespace rex::ui::vulkan {
struct VulkanDevice {
  struct Functions {
    void (*vkUnmapMemory)(int, uint64_t) = nullptr;
    void (*vkDestroyBuffer)(int, uint64_t, const void*) = nullptr;
    void (*vkFreeMemory)(int, uint64_t, const void*) = nullptr;
  };
  Functions functions_;
  const Functions& functions() const { return functions_; }
  int device() const { return 7; }
};
}  // namespace rex::ui::vulkan

#include <rex/graphics/vulkan/readback_ring.h>

namespace rex::graphics::vulkan {
using VkBuffer = uint64_t;
using VkDeviceMemory = uint64_t;
using VkDevice = int;
constexpr uint64_t VK_NULL_HANDLE = 0;

static constexpr uint32_t kReadbackBufferSlotCount = 3;
struct ReadbackBuffer {
  VkBuffer buffers[kReadbackBufferSlotCount] = {};
  VkDeviceMemory memories[kReadbackBufferSlotCount] = {};
  uint32_t memory_types[kReadbackBufferSlotCount] = {UINT32_MAX, UINT32_MAX, UINT32_MAX};
  void* mapped_data[kReadbackBufferSlotCount] = {};
  uint32_t sizes[kReadbackBufferSlotCount] = {};
  uint64_t submission_written[kReadbackBufferSlotCount] = {};
  uint64_t frame_written[kReadbackBufferSlotCount] = {};
  uint32_t written_size[kReadbackBufferSlotCount] = {};
  uint32_t current_index = 0;
  uint64_t last_used_frame = 0;
};

#include "delayed_decision_methods.inc"

class VulkanCommandProcessor {
 public:
  static constexpr uint32_t kMaxReadbackBuffers = 256;
  static constexpr uint64_t kReadbackBufferEvictionAgeFrames = 60;
  uint64_t frame_current_ = 1;
  uint64_t submission_completed_ = 0;
  rex::ui::vulkan::VulkanDevice vulkan_device_;
  const rex::ui::vulkan::VulkanDevice* GetVulkanDevice() const { return &vulkan_device_; }
  uint64_t GetCompletedSubmission() const { return submission_completed_; }
  void EvictOldReadbackBuffers(std::unordered_map<uint64_t, ReadbackBuffer>& buffer_map);
};

#include "evict_methods.inc"
}  // namespace rex::graphics::vulkan

static int g_checks = 0;
static void Check(bool pass, const char* name) {
  if (!pass) {
    std::fprintf(stderr, "FAIL %s\n", name);
    std::exit(1);
  }
  ++g_checks;
  std::printf("PASS %s\n", name);
}

static int g_unmap_calls = 0;
static int g_destroy_calls = 0;
static int g_free_calls = 0;
static void TestUnmap(int, uint64_t) { ++g_unmap_calls; }
static void TestDestroy(int, uint64_t, const void*) { ++g_destroy_calls; }
static void TestFree(int, uint64_t, const void*) { ++g_free_calls; }

static constexpr uint32_t kLargeLength = 4u * 1024u * 1024u;  // > 3 MiB
static constexpr uint32_t kSmallLength = 1u * 1024u * 1024u;  // < 3 MiB
static constexpr uint32_t kDefaultAddress = 0x20000000u;
static constexpr uint32_t kOtherAddress = 0x24000000u;
static constexpr uint32_t kSyncAddress = 0x1282B000u;

static uint64_t MakeKey(uint32_t address, uint32_t length) {
  return (uint64_t(address) << 32) | uint64_t(length);
}

static void ResetSomeCvars() {
  g_readback_some_adaptive = true;
  g_readback_some_hot_frames = 900;
  g_readback_some_refresh_sporadic = true;
  g_readback_some_skip_addrs.clear();
  g_readback_some_sync_addrs = "1282B000";
  g_readback_some_sync_below = 3145728;
  g_readback_some_sporadic_sync = true;
  g_readback_some_refresh_interval = 0;
  g_readback_some_refresh_below = 3145728;
  g_readback_some_log = false;
}

static void TestSomeDecisionLogic() {
  using rex::graphics::CommandProcessor;

  {
    ResetSomeCvars();
    CommandProcessor cp;
    const uint64_t key = MakeKey(kDefaultAddress, kLargeLength);
    auto decision =
        cp.DecideSomeRefresh(key, kDefaultAddress, kLargeLength, 1);
    Check(decision.refresh && decision.sync,
          "first resolve of a large range refreshes synchronously (sporadic)");
    const auto& info = cp.some_ranges_.at(key);
    Check(info.calls == 1 && info.refreshed == 0,
          "first resolve is counted before note refreshed");
    cp.NoteSomeRangeRefreshed(key);
    Check(cp.some_ranges_.at(key).refreshed == 1 && !cp.some_ranges_.at(key).stale,
          "NoteSomeRangeRefreshed clears stale and increments refreshed");
  }

  {
    ResetSomeCvars();
    CommandProcessor cp;
    const uint64_t key = MakeKey(kDefaultAddress, kLargeLength);
    uint64_t first_skip_frame = 0;
    bool all_after_first_skip_skipped = true;
    for (uint64_t frame = 1; frame <= 1400; ++frame) {
      auto decision =
          cp.DecideSomeRefresh(key, kDefaultAddress, kLargeLength, frame);
      if (decision.refresh) {
        if (first_skip_frame != 0) {
          // Once every-frame skipping starts, it must not come back without a
          // guest invalidation (the range stays stale).
          all_after_first_skip_skipped = false;
        }
        cp.NoteSomeRangeRefreshed(key);
      } else {
        if (!first_skip_frame) {
          first_skip_frame = frame;
        }
        cp.NoteSomeRangeSkipped(key);
      }
    }
    Check(first_skip_frame == 1201,
          "continuous per-frame resolves stop refreshing at the upstream streak/age threshold");
    Check(all_after_first_skip_skipped,
          "a large range stays skipped once the every-frame path is active");
    const auto& info = cp.some_ranges_.at(key);
    Check(info.calls == 1400 && info.refreshed == 1200 && info.skipped == 200,
          "continuous large range counts all resolves, refreshes and skips");
    Check(info.streak >= 8 && info.stale,
          "continuous streak is recorded and the skipped range becomes stale");

    // A fresh (not stale) range records a hit but does not become hot.
    ResetSomeCvars();
    CommandProcessor fresh_cp;
    auto fresh = fresh_cp.DecideSomeRefresh(key, kDefaultAddress, kLargeLength, 1);
    Check(fresh.refresh, "fresh control range starts with a sporadic refresh");
    fresh_cp.NoteSomeRangeRefreshed(key);
    fresh_cp.OnGuestInvalidatedRange(kDefaultAddress, 4096);
    Check(fresh_cp.some_ranges_.at(key).hits == 1 &&
              fresh_cp.some_ranges_.at(key).hot_until_frame == 0,
          "invalidating a non-stale range does not mark it hot");

    // Overlapping invalidation of the stale range marks it hot for hot_frames
    // and makes the next resolve refresh synchronously.
    fresh_cp.NoteSomeRangeSkipped(key);
    fresh_cp.OnGuestInvalidatedRange(kDefaultAddress + 1024, 64);
    const auto& hot_info = fresh_cp.some_ranges_.at(key);
    Check(hot_info.stale && hot_info.hot_until_frame == 1 + 900 && hot_info.hits == 2,
          "guest invalidation overlapping a stale range marks it hot for hot_frames");
    auto hot_decision =
        fresh_cp.DecideSomeRefresh(key, kDefaultAddress, kLargeLength, 2);
    Check(hot_decision.refresh && hot_decision.sync,
          "hot range triggers a synchronous refresh on the next resolve");
  }

  {
    ResetSomeCvars();
    CommandProcessor cp;
    const uint64_t key_a = MakeKey(kDefaultAddress, kLargeLength);
    const uint64_t key_b = MakeKey(kOtherAddress, kLargeLength);
    for (uint64_t frame = 1; frame <= 1300; ++frame) {
      auto da = cp.DecideSomeRefresh(key_a, kDefaultAddress, kLargeLength, frame);
      if (da.refresh) {
        cp.NoteSomeRangeRefreshed(key_a);
      } else {
        cp.NoteSomeRangeSkipped(key_a);
      }
      auto db = cp.DecideSomeRefresh(key_b, kOtherAddress, kLargeLength, frame);
      if (db.refresh) {
        cp.NoteSomeRangeRefreshed(key_b);
      } else {
        cp.NoteSomeRangeSkipped(key_b);
      }
    }
    Check(cp.some_ranges_.at(key_a).stale && cp.some_ranges_.at(key_b).stale,
          "two independent large ranges are stale before invalidation");
    cp.OnGuestInvalidatedRange(kDefaultAddress + kLargeLength / 2, 128);
    const auto& info_a = cp.some_ranges_.at(key_a);
    const auto& info_b = cp.some_ranges_.at(key_b);
    Check(info_a.hits == 1 && info_a.hot_until_frame == 1300 + 900,
          "overlapping invalidation wakes only the overlapping range");
    Check(info_b.hits == 0 && info_b.hot_until_frame == 0,
          "non-overlapping invalidation does not wake an unrelated range");
    auto da = cp.DecideSomeRefresh(key_a, kDefaultAddress, kLargeLength, 1301);
    auto db = cp.DecideSomeRefresh(key_b, kOtherAddress, kLargeLength, 1301);
    Check(da.refresh && da.sync,
          "woken range refreshes synchronously at the next frame");
    Check(!db.refresh && !db.sync,
          "unrelated stale range remains skipped after the other range is woken");
  }

  {
    ResetSomeCvars();
    g_readback_some_sync_addrs = "1282B000";
    CommandProcessor cp;
    const uint64_t key = MakeKey(kSyncAddress, kLargeLength);
    bool all_refresh_sync = true;
    for (uint64_t frame = 1; frame <= 1400; ++frame) {
      auto decision = cp.DecideSomeRefresh(key, kSyncAddress, kLargeLength, frame);
      all_refresh_sync = all_refresh_sync && decision.refresh && decision.sync;
      if (decision.refresh) {
        cp.NoteSomeRangeRefreshed(key);
      } else {
        cp.NoteSomeRangeSkipped(key);
      }
    }
    Check(all_refresh_sync,
          "readback_some_sync_addrs entry always refreshes synchronously");
    Check(cp.some_ranges_.at(key).refreshed == 1400 &&
              cp.some_ranges_.at(key).skipped == 0,
          "sync_addrs range never takes the skip path");
  }

  {
    ResetSomeCvars();
    CommandProcessor cp;
    const uint64_t key = MakeKey(kDefaultAddress, kSmallLength);
    bool all_refresh_sync = true;
    for (uint64_t frame = 1; frame <= 1400; ++frame) {
      auto decision = cp.DecideSomeRefresh(key, kDefaultAddress, kSmallLength, frame);
      all_refresh_sync = all_refresh_sync && decision.refresh && decision.sync;
      if (decision.refresh) {
        cp.NoteSomeRangeRefreshed(key);
      } else {
        cp.NoteSomeRangeSkipped(key);
      }
    }
    Check(all_refresh_sync,
          "ranges below readback_some_sync_below/refresh_below refresh synchronously");
    Check(cp.some_ranges_.at(key).refreshed == 1400 &&
              cp.some_ranges_.at(key).skipped == 0,
          "small range never takes the skip path");
  }

  {
    ResetSomeCvars();
    CommandProcessor cp;
    const auto key = MakeKey(kDefaultAddress, kLargeLength);
    g_readback_some_refresh_sporadic = false;
    auto decision = cp.DecideSomeRefresh(key, kDefaultAddress, kLargeLength, 5);
    Check(!decision.refresh, "large resolve intentionally skipped");
    cp.OnGuestInvalidatedRange(kDefaultAddress, 4);
    cp.NoteSomeRangeSkipped(key);
    decision = cp.DecideSomeRefresh(key, kDefaultAddress, kLargeLength, 6);
    Check(decision.refresh && decision.sync, "write between skip and note causes sync");
    for (uint32_t i = 1; i <= 400; ++i) {
      cp.DecideSomeRefresh(i, 4096 * i, kSmallLength, i + 6);
      cp.NoteSomeRangeRefreshed(i);
    }
    Check(cp.some_ranges_.size() == 256 && !cp.some_ranges_.contains(key),
          "guest invalidation scan is bounded and oldest range is pruned");
  }

  {
    ResetSomeCvars();
    g_readback_some_skip_addrs = "1282B000";
    g_readback_some_sync_addrs = "1282B000";
    CommandProcessor cp;
    const uint64_t key = MakeKey(kSyncAddress, kSmallLength);
    bool never_refresh = true;
    for (uint64_t frame = 1; frame <= 1400; ++frame) {
      auto decision = cp.DecideSomeRefresh(key, kSyncAddress, kSmallLength, frame);
      never_refresh = never_refresh && !decision.refresh && !decision.sync;
      cp.NoteSomeRangeSkipped(key);
    }
    Check(never_refresh,
          "readback_some_skip_addrs entry never refreshes even when small and in sync_addrs");
    const auto& info = cp.some_ranges_.at(key);
    Check(info.refreshed == 0 && info.skipped == 1400 && info.stale,
          "skip_addrs range stays stale for every resolve");
  }
}

static void TestDelayedReadbackDecision() {
  using rex::graphics::CommandProcessor;
  using rex::graphics::ReadbackResolveMode;
  using rex::graphics::vulkan::DecideReadbackResolveDelayed;
  using rex::graphics::vulkan::IsReadbackResolveSlotReady;
  using rex::graphics::vulkan::ReadbackBuffer;

  constexpr uint32_t kLength = 1024;
  constexpr uint64_t kCompleted = 10;
  auto make_ready_pair = [&]() {
    ReadbackBuffer readback;
    readback.buffers[0] = 1;
    readback.buffers[1] = 2;
    readback.memories[0] = 101;
    readback.memories[1] = 102;
    readback.mapped_data[0] = reinterpret_cast<void*>(0x1000);
    readback.mapped_data[1] = reinterpret_cast<void*>(0x2000);
    readback.sizes[0] = kLength;
    readback.sizes[1] = kLength;
    readback.written_size[0] = kLength;
    readback.written_size[1] = kLength;
    readback.submission_written[0] = kCompleted;
    readback.submission_written[1] = kCompleted;
    return readback;
  };
  const CommandProcessor::SomeDecision refresh{true, false};
  const CommandProcessor::SomeDecision sync{true, true};
  const CommandProcessor::SomeDecision skip{false, false};

  {
    auto readback = make_ready_pair();
    Check(IsReadbackResolveSlotReady(readback, 1, kLength, kCompleted),
          "completed previous slot with full written data is ready");
    auto decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kFast, skip, 0,
                                                  kLength, kCompleted);
    Check(decision.use_delayed_sync && !decision.is_cache_miss && decision.should_copy &&
              decision.read_index == 1,
          "fast reuses a completed previous slot without a cache miss");
  }

  {
    auto readback = make_ready_pair();
    readback.submission_written[1] = kCompleted + 1;
    Check(!IsReadbackResolveSlotReady(readback, 1, kLength, kCompleted),
          "unfinished previous slot is not ready");
    auto fast = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kFast, skip, 0,
                                             kLength, kCompleted);
    Check(fast.is_cache_miss && fast.should_copy && fast.read_index == 0,
          "fast falls back to the current slot when the previous slot is unfinished");
    auto some_refresh = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome,
                                                     refresh, 0, kLength, kCompleted);
    Check(some_refresh.is_cache_miss && some_refresh.should_copy &&
              some_refresh.read_index == 0,
          "some refresh falls back to the current slot when the previous slot is unfinished");
    auto some_skip = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, skip, 0,
                                                  kLength, kCompleted);
    Check(!some_skip.is_cache_miss && !some_skip.should_copy && some_skip.read_index == 1,
          "some intentional skip does not wait for an unfinished previous slot");
  }

  {
    auto readback = make_ready_pair();
    readback.submission_written[1] = 0;
    auto decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, refresh, 0,
                                                  kLength, kCompleted);
    Check(decision.is_cache_miss && decision.should_copy && decision.read_index == 0,
          "some refresh treats a zero previous submission as a cache miss");
  }

  {
    auto readback = make_ready_pair();
    readback.written_size[1] = kLength - 1;
    auto decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, refresh, 0,
                                                  kLength, kCompleted);
    Check(decision.is_cache_miss && decision.should_copy && decision.read_index == 0,
          "some refresh requires the full previous written size");
  }

  {
    auto readback = make_ready_pair();
    readback.sizes[1] = kLength - 1;
    auto decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, refresh, 0,
                                                  kLength, kCompleted);
    Check(decision.is_cache_miss && decision.should_copy && decision.read_index == 0,
          "some refresh requires a large enough previous buffer");

    readback = make_ready_pair();
    readback.buffers[1] = 0;
    decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, refresh, 0,
                                             kLength, kCompleted);
    Check(decision.is_cache_miss && decision.should_copy && decision.read_index == 0,
          "some refresh rejects a null previous buffer");

    readback = make_ready_pair();
    readback.memories[1] = 0;
    decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, refresh, 0,
                                             kLength, kCompleted);
    Check(decision.is_cache_miss && decision.should_copy && decision.read_index == 0,
          "some refresh rejects a missing previous memory");

    readback = make_ready_pair();
    readback.mapped_data[1] = nullptr;
    decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, refresh, 0,
                                             kLength, kCompleted);
    Check(decision.is_cache_miss && decision.should_copy && decision.read_index == 0,
          "some refresh rejects unmapped previous memory");
  }

  {
    auto readback = make_ready_pair();
    auto decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, refresh, 0,
                                                  kLength, kCompleted);
    Check(!decision.is_cache_miss && decision.should_copy && decision.read_index == 1,
          "some refresh reuses a completed previous slot");

    decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, sync, 0,
                                             kLength, kCompleted);
    Check(decision.is_cache_miss && decision.should_copy && decision.read_index == 0,
          "explicit synchronous some refresh reads the just-written slot");

    readback.memories[1] = 0;
    decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, skip, 0,
                                             kLength, kCompleted);
    Check(!decision.is_cache_miss && !decision.should_copy,
          "some intentional skip ignores unusable previous metadata without waiting");
  }

  {
    ReadbackBuffer readback;
    auto decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kSome, skip, 0,
                                                  kLength, kCompleted);
    Check(decision.is_cache_miss && decision.should_copy && decision.read_index == 0,
          "some initial resolve with skipped copy still performs the existing first miss");
  }

  {
    ReadbackBuffer readback;
    auto decision = DecideReadbackResolveDelayed(readback, ReadbackResolveMode::kFull, skip, 0,
                                                  kLength, kCompleted);
    Check(!decision.use_delayed_sync && !decision.is_cache_miss && decision.should_copy &&
              decision.read_index == 0,
          "full readback stays synchronous on the just-written slot");
  }
}

static void TestEvictionGuard() {
  using rex::graphics::vulkan::ReadbackBuffer;
  using rex::graphics::vulkan::VulkanCommandProcessor;
  using BufferMap = std::unordered_map<uint64_t, ReadbackBuffer>;

  VulkanCommandProcessor cp;
  cp.vulkan_device_.functions_.vkUnmapMemory = TestUnmap;
  cp.vulkan_device_.functions_.vkDestroyBuffer = TestDestroy;
  cp.vulkan_device_.functions_.vkFreeMemory = TestFree;

  g_unmap_calls = g_destroy_calls = g_free_calls = 0;
  cp.frame_current_ = 200;
  cp.submission_completed_ = 50;

  auto make_slot = [](uint64_t buffer, uint64_t memory, uint64_t submission) {
    ReadbackBuffer readback;
    readback.buffers[0] = buffer;
    readback.memories[0] = memory;
    readback.mapped_data[0] = buffer ? reinterpret_cast<void*>(0x1000) : nullptr;
    readback.submission_written[0] = submission;
    return readback;
  };

  BufferMap buffer_map;
  // In-flight slot 0: old, but the GPU still owns it.
  auto in_flight0 = make_slot(1, 1001, 51);
  // In-flight slot 1: slot 0 completed, slot 1 is still referenced.
  auto in_flight1 = make_slot(2, 1002, 50);
  in_flight1.buffers[1] = 3;
  in_flight1.memories[1] = 1003;
  in_flight1.mapped_data[1] = reinterpret_cast<void*>(0x2000);
  in_flight1.submission_written[1] = 75;
  // Completed old entry: both slots at or below the completed submission.
  auto completed_old = make_slot(4, 1004, 50);
  completed_old.buffers[1] = 5;
  completed_old.memories[1] = 1005;
  completed_old.mapped_data[1] = reinterpret_cast<void*>(0x2000);
  completed_old.submission_written[1] = 49;
  // Recent entry: not old enough to evict even with an in-flight copy.
  auto recent = make_slot(6, 1006, 999);
  recent.last_used_frame = 190;
  // Null-buffer slot with a stale submission number must not pin an entry.
  ReadbackBuffer null_buffer;
  null_buffer.submission_written[0] = 999;
  null_buffer.submission_written[1] = 999;

  buffer_map.emplace(10, in_flight0);
  buffer_map.emplace(11, in_flight1);
  buffer_map.emplace(12, completed_old);
  buffer_map.emplace(13, recent);
  buffer_map.emplace(14, null_buffer);
  cp.EvictOldReadbackBuffers(buffer_map);

  Check(buffer_map.find(10) != buffer_map.end() &&
            buffer_map.at(10).buffers[0] == 1 &&
            buffer_map.at(10).submission_written[0] == 51,
        "in-flight slot 0 entry is preserved even when old");
  Check(buffer_map.find(11) != buffer_map.end() &&
            buffer_map.at(11).buffers[1] == 3 &&
            buffer_map.at(11).submission_written[1] == 75,
        "in-flight slot 1 entry is preserved while slot 0 is completed");
  Check(buffer_map.find(12) == buffer_map.end(),
        "completed old entry is evicted");
  Check(buffer_map.find(13) != buffer_map.end(),
        "recent entry is preserved by the frame-age floor");
  Check(buffer_map.find(14) == buffer_map.end(),
        "null buffer slot with stale submission count does not block eviction");
  Check(g_destroy_calls == 2 && g_free_calls == 2 && g_unmap_calls == 2,
        "only the completed old entry has its two slots destroyed and freed");

  // Soft size limit: excess recent entries are evicted, but an in-flight one
  // is still preserved.
  g_unmap_calls = g_destroy_calls = g_free_calls = 0;
  cp.frame_current_ = 10000;
  cp.submission_completed_ = 200;
  BufferMap many;
  for (uint64_t i = 0; i < 260; ++i) {
    ReadbackBuffer readback = make_slot(1000 + i, 2000 + i, 199);
    readback.last_used_frame = 10000;
    if (i == 100) {
      readback.submission_written[0] = 201;
    }
    many.emplace(i, readback);
  }
  cp.EvictOldReadbackBuffers(many);
  Check(many.size() == 256,
        "soft size limit evicts excess completed entries down to the limit");
  Check(many.find(100) != many.end() && many.at(100).buffers[0] == 1100,
        "in-flight entry survives soft size limit pressure");
}

int main() {
  TestSomeDecisionLogic();
  TestDelayedReadbackDecision();
  TestEvictionGuard();
  std::printf("PASS %d adaptive-some assertions\n", g_checks);
  return 0;
}
CPP

echo ">>> Compiling adaptive-some unit test (-O2, ASan+UBSan)"
"${CXX}" -std=c++23 -O2 -Wall -Wextra -Werror \
  -fsanitize=address,undefined -fno-omit-frame-pointer -pthread \
  -I "${OUT}" -I "${ROOT}/ReXGlue/include" "${OUT}/adaptive_some_test.cpp" -o "${OUT}/adaptive_some_test"

echo ">>> Running adaptive-some unit test"
ASAN_OPTIONS=halt_on_error=1 UBSAN_OPTIONS=halt_on_error=1:print_stacktrace=1 \
  "${OUT}/adaptive_some_test"

echo "OK   adaptive-some and in-flight eviction tests passed"
