#include "agent_pitch_core.h"

#include <bit>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <limits>
#include <vector>

namespace {

using restreet::pitch::Player;
using restreet::pitch::Sample;

static_assert(sizeof(Player) == 20);
static_assert(sizeof(Sample) == 736);

constexpr uint32_t kGuestSize = 0x20000u;
constexpr uint32_t kSnapshotAddress = 0x10000u;

constexpr uint32_t kBallHeader = 0x9A4u;
constexpr uint32_t kBallPointers = 0x9B4u;
constexpr uint32_t kBallBase = 4368u;
constexpr uint32_t kBallStride = 768u;

constexpr uint32_t kUserHeader = 0x9D4u;
constexpr uint32_t kUserPointers = 0x9E4u;
constexpr uint32_t kUserBase = 10512u;
constexpr uint32_t kUserStride = 112u;

constexpr uint32_t kTeamHeader = 0xA44u;
constexpr uint32_t kTeamPointers = 0xA54u;
constexpr uint32_t kTeamBase = 13200u;
constexpr uint32_t kTeamStride = 656u;

constexpr uint32_t kPlayerHeader = 0xA5Cu;
constexpr uint32_t kPlayerPointers = 0xA6Cu;
constexpr uint32_t kPlayerBase = 14512u;
constexpr uint32_t kPlayerStride = 752u;

int g_failures = 0;

#define CHECK(cond)                                               \
  do {                                                            \
    if (!(cond)) {                                                \
      std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
      ++g_failures;                                               \
    }                                                             \
  } while (0)

void StoreBe32(uint8_t* p, uint32_t value) {
  p[0] = static_cast<uint8_t>(value >> 24);
  p[1] = static_cast<uint8_t>(value >> 16);
  p[2] = static_cast<uint8_t>(value >> 8);
  p[3] = static_cast<uint8_t>(value);
}

void StoreBeS32(uint8_t* p, int32_t value) {
  StoreBe32(p, static_cast<uint32_t>(value));
}

void StoreBeF32(uint8_t* p, float value) {
  StoreBe32(p, std::bit_cast<uint32_t>(value));
}

struct Fixture {
  std::vector<uint8_t> guest;
  uint32_t address = kSnapshotAddress;

  Fixture() : guest(kGuestSize, 0) { Seed(); }

  uint8_t* Snap() { return guest.data() + address; }
  const uint8_t* Snap() const { return guest.data() + address; }

  uint8_t* Ball() { return Snap() + kBallBase; }
  uint8_t* User(uint32_t i) { return Snap() + kUserBase + i * kUserStride; }
  uint8_t* Team(uint32_t i) { return Snap() + kTeamBase + i * kTeamStride; }
  uint8_t* PlayerSlot(uint32_t i) {
    return Snap() + kPlayerBase + i * kPlayerStride;
  }

  void Put32(uint32_t offset, uint32_t value) { StoreBe32(Snap() + offset, value); }
  void PutS32(uint32_t offset, int32_t value) { StoreBeS32(Snap() + offset, value); }
  void PutF32(uint32_t offset, float value) { StoreBeF32(Snap() + offset, value); }

  void SeedVector(uint32_t header, uint32_t pointers, uint32_t capacity,
                  uint32_t region, uint32_t stride) {
    Put32(header, address + pointers);
    Put32(header + 4u, address + pointers + capacity * 4u);
    Put32(header + 8u, address + pointers + capacity * 4u);
    for (uint32_t i = 0; i < capacity; ++i) {
      Put32(pointers + i * 4u, address + region + i * stride);
    }
  }

  void Seed() {
    SeedVector(kBallHeader, kBallPointers, 8u, kBallBase, kBallStride);
    SeedVector(kUserHeader, kUserPointers, 24u, kUserBase, kUserStride);
    SeedVector(kTeamHeader, kTeamPointers, 2u, kTeamBase, kTeamStride);
    SeedVector(kPlayerHeader, kPlayerPointers, 46u, kPlayerBase,
               kPlayerStride);

    Put32(0x004, 0x11223344u);
    Put32(0x010, 2u);
    PutF32(0x014, 45.5f);
    Put32(0x018, 7u);
    PutS32(0x01C, -123);
    Snap()[0x031] = 1;
    PutS32(0x03C, 3);
    PutS32(0x040, 4);

    PutS32(kTeamBase + 0x0F4u, 5);
    PutS32(kTeamBase + 0x0F8u, 2);
    PutS32(kTeamBase + kTeamStride + 0x0F4u, 6);
    PutS32(kTeamBase + kTeamStride + 0x0F8u, 1);

    PutF32(kBallBase + 0x010u, 1.5f);
    PutF32(kBallBase + 0x014u, -2.5f);
    PutF32(kBallBase + 0x018u, 3.25f);
    PutF32(kBallBase + 0x020u, 0.5f);
    PutF32(kBallBase + 0x024u, 1.0f);
    PutF32(kBallBase + 0x028u, -1.5f);
    PutS32(kBallBase + 0x06Cu, 1);
    PutS32(kBallBase + 0x070u, 7);
    Put32(kBallBase + 0x100u, 2u);
    PutS32(kBallBase + 0x110u, 4);

    for (uint32_t i = 0; i < 24u; ++i) {
      uint8_t* u = User(i);
      StoreBeS32(u + 0x000u, -1);
      StoreBeS32(u + 0x004u, -2);
      StoreBeS32(u + 0x008u, -1);
      StoreBeS32(u + 0x00Cu, -1);
      StoreBe32(u + 0x010u, 0xFFFFFFFFu);
    }
    for (uint32_t i = 0; i < 46u; ++i) {
      uint8_t* p = PlayerSlot(i);
      StoreBeS32(p + 0x000u, -1);
      StoreBeS32(p + 0x004u, -1);
      p[0x094u] = 0;
    }
  }

  void SetUser(uint32_t index, int32_t slot, int32_t pad, int32_t team,
               int32_t active_slot, uint32_t status) {
    uint8_t* u = User(index);
    StoreBeS32(u + 0x000u, slot);
    StoreBeS32(u + 0x004u, pad);
    StoreBeS32(u + 0x008u, team);
    StoreBeS32(u + 0x00Cu, active_slot);
    StoreBe32(u + 0x010u, status);
  }

  void SetPlayer(uint32_t index, int32_t slot, int32_t team, bool on_pitch,
                 float x, float y, float z) {
    uint8_t* p = PlayerSlot(index);
    StoreBeS32(p + 0x000u, slot);
    StoreBeS32(p + 0x004u, team);
    p[0x094u] = on_pitch ? 1u : 0u;
    StoreBeF32(p + 0x1D0u, x);
    StoreBeF32(p + 0x1D4u, y);
    StoreBeF32(p + 0x1D8u, z);
  }
};

bool IsZero(const void* data, size_t size) {
  const auto* bytes = static_cast<const uint8_t*>(data);
  for (size_t i = 0; i < size; ++i) {
    if (bytes[i] != 0) {
      return false;
    }
  }
  return true;
}

bool DecodeFixture(const Fixture& f, Sample& out) {
  return restreet::pitch::Decode(f.guest.data(), f.address, out);
}

void ExpectReject(const Fixture& f) {
  Sample out;
  std::memset(&out, 0xA5, sizeof(out));
  CHECK(!DecodeFixture(f, out));
  CHECK(IsZero(&out, sizeof(out)));
}

void TestBasicDecodeAndEndianness() {
  Fixture f;
  // Verify the fixture itself is big-endian guest memory.
  CHECK(f.Snap()[0x004] == 0x11);
  CHECK(f.Snap()[0x007] == 0x44);

  f.SetPlayer(3, 3, 0, true, 10.5f, 20.25f, 0.0f);
  f.SetPlayer(7, 7, 1, true, -3.5f, 4.0f, 1.5f);
  // Non-playing rows are ignored even if their payload contains garbage.
  f.SetPlayer(10, 10, 0, false,
              std::numeric_limits<float>::quiet_NaN(), 0.0f, 0.0f);
  f.SetPlayer(20, 20, 1, true, 100.0f, 200.0f, 300.0f);

  Sample out;
  std::memset(&out, 0xA5, sizeof(out));
  CHECK(DecodeFixture(f, out));

  CHECK(out.tick == 0x11223344u);
  CHECK(out.play_ticks == 2u);
  CHECK(out.phase == 7u);
  CHECK(out.paused == 1u);
  CHECK(out.clock == -123);
  CHECK(out.tick_fraction == 45.5f);
  CHECK(out.score[0] == 3);
  CHECK(out.score[1] == 4);
  CHECK(out.attempted[0] == 5);
  CHECK(out.completed[0] == 2);
  CHECK(out.attempted[1] == 6);
  CHECK(out.completed[1] == 1);
  CHECK(out.active[0] == -1);
  CHECK(out.active[1] == -1);
  CHECK(out.handler == 4);
  CHECK(out.candidate_team == 1);
  CHECK(out.candidate_slot == 7);
  CHECK(out.ball[0] == 1.5f);
  CHECK(out.ball[1] == -2.5f);
  CHECK(out.ball[2] == 3.25f);
  CHECK(out.vector32[0] == 0.5f);
  CHECK(out.vector32[1] == 1.0f);
  CHECK(out.vector32[2] == -1.5f);
  CHECK(out.count == 3u);

  CHECK(out.players[0].slot == 3);
  CHECK(out.players[0].team == 0);
  CHECK(out.players[0].xyz[0] == 10.5f);
  CHECK(out.players[0].xyz[1] == 20.25f);
  CHECK(out.players[0].xyz[2] == 0.0f);
  CHECK(out.players[1].slot == 7);
  CHECK(out.players[1].team == 1);
  CHECK(out.players[1].xyz[0] == -3.5f);
  CHECK(out.players[1].xyz[1] == 4.0f);
  CHECK(out.players[1].xyz[2] == 1.5f);
  CHECK(out.players[2].slot == 20);
  CHECK(out.players[2].team == 1);
  CHECK(out.players[2].xyz[0] == 100.0f);
  CHECK(out.players[2].xyz[1] == 200.0f);
  CHECK(out.players[2].xyz[2] == 300.0f);

  for (uint32_t i = 3; i < 32u; ++i) {
    CHECK(IsZero(&out.players[i], sizeof(Player)));
  }
}

void TestSingleBallAndFreeze() {
  Fixture f;
  Sample out;
  f.Put32(kBallHeader + 4u, f.address + kBallPointers + 4u);
  f.Put32(kBallPointers + 4u, 0u);  // Unused capacity is not initialized.
  f.Snap()[49] = 0;
  f.Snap()[50] = 1;
  CHECK(DecodeFixture(f, out));
  CHECK(out.paused == 1);
  f.Snap()[50] = 0;
  CHECK(DecodeFixture(f, out));
  CHECK(out.paused == 0);
  f.Put32(kBallHeader + 4u, f.address + kBallPointers);
  CHECK(!DecodeFixture(f, out));
}

void TestCandidateAndHandlerUnknowns() {
  Fixture f;
  f.Put32(kBallBase + 0x100u, 0u);
  f.PutS32(kBallBase + 0x06Cu, 1);
  f.PutS32(kBallBase + 0x070u, 9);
  f.PutS32(kBallBase + 0x110u, 99);

  Sample out;
  CHECK(DecodeFixture(f, out));
  CHECK(out.candidate_team == -1);
  CHECK(out.candidate_slot == -1);
  CHECK(out.handler == -1);

  f.PutS32(kBallBase + 0x110u, -1);
  CHECK(DecodeFixture(f, out));
  CHECK(out.handler == -1);

  f.Put32(kBallBase + 0x100u, 3u);
  f.PutS32(kBallBase + 0x06Cu, 0);
  f.PutS32(kBallBase + 0x070u, 12);
  f.PutS32(kBallBase + 0x110u, 0);
  CHECK(DecodeFixture(f, out));
  CHECK(out.candidate_team == 0);
  CHECK(out.candidate_slot == 12);
  CHECK(out.handler == 0);

  f.PutS32(kBallBase + 0x06Cu, 5);
  f.PutS32(kBallBase + 0x070u, 99);
  CHECK(DecodeFixture(f, out));
  CHECK(out.candidate_team == -1);
  CHECK(out.candidate_slot == -1);
}

void TestActiveMapping() {
  Fixture f;
  f.SetPlayer(5, 5, 0, true, 1.0f, 2.0f, 3.0f);
  f.SetPlayer(9, 9, 1, true, 4.0f, 5.0f, 6.0f);
  f.SetPlayer(12, 12, 0, true, 7.0f, 8.0f, 9.0f);

  f.SetUser(0, 0, 0, 0, 5, 0u);
  f.SetUser(1, 1, 1, 1, 9, 0u);
  // Unassigned pad and non-human status are ignored.
  f.SetUser(2, 2, -2, 0, 12, 0u);
  f.SetUser(3, 3, 2, 0, 12, 1u);
  // Active slot not on the players list is ignored.
  f.SetUser(4, 4, 3, 0, 30, 0u);
  // Team mismatch is ignored.
  f.SetUser(5, 5, 0, 1, 12, 0u);

  Sample out;
  CHECK(DecodeFixture(f, out));
  CHECK(out.count == 3u);
  CHECK(out.active[0] == 5);
  CHECK(out.active[1] == 9);

  Fixture missing;
  missing.SetPlayer(5, 5, 0, true, 1.0f, 2.0f, 3.0f);
  missing.SetUser(0, 0, 0, 0, 30, 0u);
  CHECK(DecodeFixture(missing, out));
  CHECK(out.active[0] == -1);
  CHECK(out.active[1] == -1);
}

void TestArgumentExceptionAndOutputClearing() {
  Fixture f;
  f.SetPlayer(0, 0, 0, true, 0.0f, 0.0f, 0.0f);

  Sample out;
  std::memset(&out, 0x5A, sizeof(out));
  CHECK(!restreet::pitch::Decode(nullptr, f.address, out));
  CHECK(IsZero(&out, sizeof(out)));

  std::memset(&out, 0x5A, sizeof(out));
  CHECK(!restreet::pitch::Decode(f.guest.data(), 0u, out));
  CHECK(IsZero(&out, sizeof(out)));

  std::memset(&out, 0x5A, sizeof(out));
  CHECK(!restreet::pitch::Decode(f.guest.data(), 0xFFFFu, out));
  CHECK(IsZero(&out, sizeof(out)));

  std::memset(&out, 0x5A, sizeof(out));
  CHECK(!restreet::pitch::Decode(f.guest.data(), 0xFFFFFFFFu - 100u, out));
  CHECK(IsZero(&out, sizeof(out)));
}

void TestVectorAndPointerCorruption() {
  {
    Fixture f;
    f.Put32(kBallHeader + 4, f.address + kBallPointers + 4);
    f.Put32(kBallPointers + 4, 0xffffffff);
    Sample out{};
    CHECK(DecodeFixture(f, out));
    f.guest[f.address + 50] = 1;
    CHECK(DecodeFixture(f, out) && out.paused == 1);
    f.Put32(kBallHeader + 4, f.address + kBallPointers);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kBallHeader, f.address + kBallPointers + 4u);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kUserHeader + 4u, f.address + kUserPointers + 25u * 4u);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kTeamHeader + 8u, f.address + kTeamPointers + 4u);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kPlayerHeader, 0u);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kPlayerHeader + 4u, f.address + kPlayerPointers + 2u);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kPlayerHeader + 4u, f.address + kPlayerPointers - 4u);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kBallPointers, f.address + kBallBase + kBallStride);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kBallPointers + 7u * 4u, 0xFFFFFFFFu);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kUserPointers + 5u * 4u,
            f.address + kUserBase + 5u * kUserStride + 4u);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kTeamPointers + 4u, f.address + kTeamBase);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kPlayerPointers + 45u * 4u,
            f.address + kPlayerBase + 44u * kPlayerStride);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kPlayerPointers, f.address + 12u);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kPlayerPointers + 3u * 4u,
            f.address + kPlayerBase + 3u * kPlayerStride + 8u);
    ExpectReject(f);
  }
}

void TestNonFiniteAndFieldBounds() {
  {
    Fixture f;
    f.PutF32(0x014u, std::numeric_limits<float>::quiet_NaN());
    ExpectReject(f);
  }
  {
    Fixture f;
    f.PutF32(0x014u, std::numeric_limits<float>::infinity());
    ExpectReject(f);
  }
  {
    Fixture f;
    f.PutF32(kBallBase + 0x010u, std::numeric_limits<float>::infinity());
    ExpectReject(f);
  }
  {
    Fixture f;
    f.PutF32(kBallBase + 0x020u, std::numeric_limits<float>::quiet_NaN());
    ExpectReject(f);
  }
  {
    Fixture f;
    f.SetPlayer(0, 0, 0, true,
                std::numeric_limits<float>::quiet_NaN(), 1.0f, 2.0f);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.Put32(kBallBase + 0x100u, 6u);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.SetPlayer(0, 0, 2, true, 0.0f, 0.0f, 0.0f);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.SetPlayer(0, 46, 0, true, 0.0f, 0.0f, 0.0f);
    ExpectReject(f);
  }
  {
    Fixture f;
    f.SetUser(0, 24, 0, 0, 0, 0u);
    ExpectReject(f);
  }
  {
    Fixture f;
    for (uint32_t i = 0; i < 33u; ++i) {
      f.SetPlayer(i, static_cast<int32_t>(i), static_cast<int32_t>(i & 1u),
                  true, 0.0f, 0.0f, 0.0f);
    }
    ExpectReject(f);
  }
}

void TestZeroCountAndFailureZeroPadding() {
  Fixture f;
  Sample out;
  CHECK(DecodeFixture(f, out));
  CHECK(out.count == 0u);
  for (uint32_t i = 0; i < 32u; ++i) {
    CHECK(IsZero(&out.players[i], sizeof(Player)));
  }

  Fixture bad = f;
  bad.PutF32(0x014u, std::numeric_limits<float>::quiet_NaN());
  std::memset(&out, 0xFF, sizeof(out));
  CHECK(!DecodeFixture(bad, out));
  CHECK(IsZero(&out, sizeof(out)));
}

}  // namespace

int main() {
  TestBasicDecodeAndEndianness();
  TestSingleBallAndFreeze();
  TestCandidateAndHandlerUnknowns();
  TestActiveMapping();
  TestArgumentExceptionAndOutputClearing();
  TestVectorAndPointerCorruption();
  TestNonFiniteAndFieldBounds();
  TestZeroCountAndFailureZeroPadding();

  if (g_failures != 0) {
    std::printf("FAIL %d check(s) failed\n", g_failures);
    return 1;
  }
  std::printf("PASS pitch core tests\n");
  return 0;
}
