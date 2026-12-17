#pragma once

#include <bit>
#include <cmath>
#include <cstddef>
#include <cstdint>

namespace restreet::pitch {

struct Player {
  int32_t slot;
  int32_t team;
  float xyz[3];
};

struct Sample {
  uint32_t tick;
  uint32_t play_ticks;
  uint32_t phase;
  uint32_t paused;
  int32_t clock;
  float tick_fraction;
  int32_t score[2];
  int32_t attempted[2];
  int32_t completed[2];
  int32_t active[2];
  int32_t handler;
  int32_t candidate_team;
  int32_t candidate_slot;
  float ball[3];
  float vector32[3];
  uint32_t count;
  Player players[32];
};

namespace detail {

inline constexpr uint32_t kSnapshotBytes = 49920u;
inline constexpr uint32_t kMinSnapshotAddress = 0x10000u;

inline constexpr uint32_t kOffTick = 0x004u;
inline constexpr uint32_t kOffPlayTicks = 0x010u;
inline constexpr uint32_t kOffTickFraction = 0x014u;
inline constexpr uint32_t kOffPhase = 0x018u;
inline constexpr uint32_t kOffClock = 0x01Cu;
inline constexpr uint32_t kOffPaused = 0x031u;
inline constexpr uint32_t kOffScore0 = 0x03Cu;
inline constexpr uint32_t kOffScore1 = 0x040u;

inline constexpr uint32_t kOffTeamStatsAttempted = 0x0F4u;
inline constexpr uint32_t kOffTeamStatsCompleted = 0x0F8u;

inline constexpr uint32_t kOffBallPos = 0x010u;
inline constexpr uint32_t kOffBallVector32 = 0x020u;
inline constexpr uint32_t kOffBallCandidateTeam = 0x06Cu;
inline constexpr uint32_t kOffBallCandidateSlot = 0x070u;
inline constexpr uint32_t kOffBallCandidateCount = 0x100u;
inline constexpr uint32_t kOffBallHandler = 0x110u;

inline constexpr uint32_t kOffUserSlot = 0x000u;
inline constexpr uint32_t kOffUserPad = 0x004u;
inline constexpr uint32_t kOffUserTeam = 0x008u;
inline constexpr uint32_t kOffUserActiveSlot = 0x00Cu;
inline constexpr uint32_t kOffUserStatus = 0x010u;

inline constexpr uint32_t kOffPlayerSlot = 0x000u;
inline constexpr uint32_t kOffPlayerTeam = 0x004u;
inline constexpr uint32_t kOffPlayerPos = 0x1D0u;
inline constexpr uint32_t kOffPlayerOnPitch = 0x094u;

struct VectorSpec {
  uint32_t header_offset;
  uint32_t pointers_offset;
  uint32_t capacity;
  uint32_t region_offset;
  uint32_t stride;
};

// Vector headers and their inline pointer arrays (verified in sub_82A115A8).
inline constexpr VectorSpec kBalls{0x9A4u, 0x9B4u, 8u, 4368u, 768u};
inline constexpr VectorSpec kUsers{0x9D4u, 0x9E4u, 24u, 10512u, 112u};
inline constexpr VectorSpec kTeams{0xA44u, 0xA54u, 2u, 13200u, 656u};
inline constexpr VectorSpec kPlayers{0xA5Cu, 0xA6Cu, 46u, 14512u, 752u};

inline uint32_t LoadBe32(const uint8_t* p) noexcept {
  return (static_cast<uint32_t>(p[0]) << 24) |
         (static_cast<uint32_t>(p[1]) << 16) |
         (static_cast<uint32_t>(p[2]) << 8) |
         static_cast<uint32_t>(p[3]);
}

inline int32_t LoadBeS32(const uint8_t* p) noexcept {
  return std::bit_cast<int32_t>(LoadBe32(p));
}

inline float LoadBeF32(const uint8_t* p) noexcept {
  return std::bit_cast<float>(LoadBe32(p));
}

inline bool Finite(float v) noexcept { return std::isfinite(v); }

// Only entries below end are populated. A normal match uses one ball
// even though the vector has space for eight. Reject any header or element that does not resolve
// exactly to that in-snapshot backing slot.
inline bool ValidateVector(const uint8_t* snap, uint32_t snapshot_address,
                           const VectorSpec& v) noexcept {
  const uint32_t begin = LoadBe32(snap + v.header_offset);
  const uint32_t end = LoadBe32(snap + v.header_offset + 4u);
  const uint32_t cap = LoadBe32(snap + v.header_offset + 8u);

  const uint64_t expected_begin =
      static_cast<uint64_t>(snapshot_address) + v.pointers_offset;
  const uint64_t expected_cap =
      expected_begin + static_cast<uint64_t>(v.capacity) * 4u;
  if (static_cast<uint64_t>(begin) != expected_begin ||
      static_cast<uint64_t>(cap) != expected_cap ||
      static_cast<uint64_t>(end) < expected_begin ||
      static_cast<uint64_t>(end) > expected_cap ||
      ((end - begin) & 3u) != 0u) {
    return false;
  }

  for (uint32_t i = 0; i < (end - begin) / 4u; ++i) {
    const uint32_t ptr =
        LoadBe32(snap + v.pointers_offset + static_cast<size_t>(i) * 4u);
    const uint64_t expected = static_cast<uint64_t>(snapshot_address) +
                              v.region_offset +
                              static_cast<uint64_t>(i) * v.stride;
    if (static_cast<uint64_t>(ptr) != expected) {
      return false;
    }
  }
  return true;
}

}  // namespace detail

// Decodes the authoritative simulation snapshot passed as r4 to sub_82A054B0.
// `base` is the guest memory origin; `address` is the guest address of the
// snapshot. Guest memory is big-endian; decoded output uses native layout.
// The snapshot is read-only and all pointer validation stays inside its
// 49920-byte inline storage.
inline bool Decode(const uint8_t* base, uint32_t address,
                   Sample& out) noexcept {
  using namespace detail;

  Sample tmp{};

  auto fail = [&out]() noexcept {
    out = Sample{};
    return false;
  };

  if (base == nullptr) {
    return fail();
  }
  if (address < kMinSnapshotAddress ||
      static_cast<uint64_t>(address) + kSnapshotBytes > 0xE0000000ull) {
    return fail();
  }

  const uintptr_t host_base = reinterpret_cast<uintptr_t>(base);
  const uintptr_t host_snapshot = host_base + static_cast<uint64_t>(address);
  if (host_snapshot < host_base ||
      host_snapshot > static_cast<uintptr_t>(UINTPTR_MAX) - kSnapshotBytes) {
    return fail();
  }
  const uint8_t* const snap = reinterpret_cast<const uint8_t*>(host_snapshot);

  if (!ValidateVector(snap, address, kBalls) ||
      !ValidateVector(snap, address, kUsers) ||
      !ValidateVector(snap, address, kTeams) ||
      !ValidateVector(snap, address, kPlayers)) {
    return fail();
  }

  const auto size = [snap](const VectorSpec& spec) {
    return (LoadBe32(snap + spec.header_offset + 4) - LoadBe32(snap + spec.header_offset)) / 4u;
  };
  if (!size(kBalls) || size(kTeams) != 2) return fail();
  tmp.tick = LoadBe32(snap + kOffTick);
  tmp.play_ticks = LoadBe32(snap + kOffPlayTicks);
  tmp.phase = LoadBe32(snap + kOffPhase);
  tmp.paused = snap[kOffPaused] != 0 || snap[50] != 0;
  tmp.clock = LoadBeS32(snap + kOffClock);
  tmp.tick_fraction = LoadBeF32(snap + kOffTickFraction);
  if (!Finite(tmp.tick_fraction)) {
    return fail();
  }
  tmp.score[0] = LoadBeS32(snap + kOffScore0);
  tmp.score[1] = LoadBeS32(snap + kOffScore1);

  for (uint32_t team = 0; team < 2u; ++team) {
    const uint8_t* const stats =
        snap + kTeams.region_offset + static_cast<size_t>(team) * kTeams.stride;
    tmp.attempted[team] = LoadBeS32(stats + kOffTeamStatsAttempted);
    tmp.completed[team] = LoadBeS32(stats + kOffTeamStatsCompleted);
  }

  const uint8_t* const ball = snap + kBalls.region_offset;
  for (uint32_t i = 0; i < 3u; ++i) {
    tmp.ball[i] = LoadBeF32(ball + kOffBallPos + i * 4u);
    tmp.vector32[i] = LoadBeF32(ball + kOffBallVector32 + i * 4u);
    if (!Finite(tmp.ball[i]) || !Finite(tmp.vector32[i])) {
      return fail();
    }
  }

  const uint32_t candidate_count = LoadBe32(ball + kOffBallCandidateCount);
  if (candidate_count > 5u) {
    return fail();
  }
  if (candidate_count != 0u) {
    const int32_t candidate_team = LoadBeS32(ball + kOffBallCandidateTeam);
    const int32_t candidate_slot = LoadBeS32(ball + kOffBallCandidateSlot);
    tmp.candidate_team = (candidate_team == 0 || candidate_team == 1) ? candidate_team : -1;
    tmp.candidate_slot = (candidate_slot >= 0 && candidate_slot < 46) ? candidate_slot : -1;
  } else {
    tmp.candidate_team = -1;
    tmp.candidate_slot = -1;
  }

  const int32_t handler = LoadBeS32(ball + kOffBallHandler);
  tmp.handler = (handler >= 0 && handler < 46) ? handler : -1;

  tmp.count = 0;
  for (uint32_t i = 0; i < size(kPlayers); ++i) {
    const uint8_t* const player =
        snap + kPlayers.region_offset +
        static_cast<size_t>(i) * kPlayers.stride;
    if (player[kOffPlayerOnPitch] == 0u) {
      continue;
    }
    if (tmp.count >= 32u) {
      return fail();
    }

    const int32_t slot = LoadBeS32(player + kOffPlayerSlot);
    const int32_t team = LoadBeS32(player + kOffPlayerTeam);
    if (slot < 0 || slot >= 46 || (team != 0 && team != 1)) {
      return fail();
    }

    Player& dst = tmp.players[tmp.count];
    dst.slot = slot;
    dst.team = team;
    for (uint32_t axis = 0; axis < 3u; ++axis) {
      dst.xyz[axis] = LoadBeF32(player + kOffPlayerPos + axis * 4u);
      if (!Finite(dst.xyz[axis])) {
        return fail();
      }
    }
    ++tmp.count;
  }

  tmp.active[0] = -1;
  tmp.active[1] = -1;
  for (uint32_t i = 0; i < size(kUsers); ++i) {
    const uint8_t* const user =
        snap + kUsers.region_offset + static_cast<size_t>(i) * kUsers.stride;

    const int32_t user_slot = LoadBeS32(user + kOffUserSlot);
    if (user_slot < 0) {
      continue;
    }
    if (user_slot >= static_cast<int32_t>(kUsers.capacity)) {
      return fail();
    }

    const int32_t pad = LoadBeS32(user + kOffUserPad);
    const int32_t team = LoadBeS32(user + kOffUserTeam);
    const int32_t active_slot = LoadBeS32(user + kOffUserActiveSlot);
    const uint32_t status = LoadBe32(user + kOffUserStatus);

    if (pad < 0 || pad > 1 || (team != 0 && team != 1) || status != 0u ||
        active_slot < 0) {
      continue;
    }
    if (tmp.active[team] >= 0) {
      continue;
    }
    for (uint32_t p = 0; p < tmp.count; ++p) {
      if (tmp.players[p].slot == active_slot &&
          tmp.players[p].team == team) {
        tmp.active[team] = active_slot;
        break;
      }
    }
  }

  out = tmp;
  return true;
}

}  // namespace restreet::pitch
