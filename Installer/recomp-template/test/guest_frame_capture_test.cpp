// Behavioral test for the macOS guest-frame capture helpers.
//
// Drives the real validation, statistics and PPM serialization from
// src/guest_frame_capture_core.h on synthetic R8G8B8X8 images (no ReXGlue, no
// GPU, no generated guest code). It proves the layout handling and the
// failure reporting that the production worker relies on, including the padded
// last-row rule documented for rex::ui::RawImage.
//
// Build/run: scripts/test-macos-frame-capture.sh (header-only, clang++).

#include "../src/guest_frame_capture_core.h"

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <limits>
#include <string>
#include <utility>
#include <vector>

namespace fc = restreet::frame_capture;

namespace {

int g_failures = 0;

#define CHECK(cond)                                               \
  do {                                                            \
    if (!(cond)) {                                                \
      std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
      ++g_failures;                                               \
    }                                                             \
  } while (0)

std::string ReadFile(const std::filesystem::path& path) {
  std::ifstream file(path, std::ios::binary);
  return std::string(std::istreambuf_iterator<char>(file), std::istreambuf_iterator<char>());
}

// A 2x2 tightly packed image: red, green, blue, black.
std::vector<uint8_t> TightPixels() {
  return {
      0xFF, 0x00, 0x00, 0xEE,  // red
      0x00, 0xFF, 0x00, 0xEE,  // green
      0x00, 0x00, 0xFF, 0xEE,  // blue
      0x00, 0x00, 0x00, 0xEE,  // black
  };
}

std::vector<uint8_t> MakeSyntheticImage(uint32_t width, uint32_t height, size_t stride,
                                        uint32_t seed, bool tight_last_row) {
  const size_t row_bytes = size_t(width) * 4;
  const size_t data_size =
      tight_last_row ? size_t(height - 1) * stride + row_bytes : size_t(height) * stride;
  std::vector<uint8_t> data(data_size);
  uint32_t state = seed | 1u;
  for (uint32_t y = 0; y < height; ++y) {
    uint8_t* row = data.data() + size_t(y) * stride;
    for (uint32_t x = 0; x < width; ++x) {
      uint8_t* pixel = row + size_t(x) * 4;
      state = state * 1664525u + 1013904223u;
      pixel[0] = static_cast<uint8_t>(state >> 24);
      state = state * 1664525u + 1013904223u;
      pixel[1] = static_cast<uint8_t>(state >> 16);
      state = state * 1664525u + 1013904223u;
      pixel[2] = static_cast<uint8_t>(state >> 8);
      state = state * 1664525u + 1013904223u;
      pixel[3] = static_cast<uint8_t>(state);
    }
    if (stride > row_bytes && (!tight_last_row || y + 1 < height)) {
      for (size_t i = row_bytes; i < stride; ++i) {
        row[i] = static_cast<uint8_t>(0xA0u + (i & 0x0Fu));
      }
    }
  }
  return data;
}

bool StatsEqual(const fc::Stats& a, const fc::Stats& b) {
  return a.total_pixels == b.total_pixels && a.non_black_pixels == b.non_black_pixels &&
         a.max_channel == b.max_channel && a.fnv1a == b.fnv1a;
}

std::string ExpectedPpmHeader(uint32_t width, uint32_t height) {
  return "P6\n" + std::to_string(width) + " " + std::to_string(height) + "\n255\n";
}

}  // namespace

int main() {
  // 1. Valid tightly packed image: statistics and PPM bytes.
  {
    std::vector<uint8_t> pixels = TightPixels();
    const fc::ImageView view{2, 2, 8, pixels.data(), pixels.size()};
    CHECK(fc::ValidateImage(view) == fc::Validation::kOk);

    const fc::Stats stats = fc::ComputeStats(view);
    CHECK(stats.total_pixels == 4);
    CHECK(stats.non_black_pixels == 3);
    CHECK(stats.max_channel == 0xFF);

    std::vector<uint8_t> ppm;
    CHECK(fc::SerializePpm(view, ppm));
    const std::string header = "P6\n2 2\n255\n";
    CHECK(ppm.size() == header.size() + 3 * 4);
    CHECK(std::string(ppm.begin(), ppm.begin() + header.size()) == header);
    const std::vector<uint8_t> expected_payload = {0xFF, 0x00, 0x00, 0x00, 0xFF, 0x00,
                                                   0x00, 0x00, 0xFF, 0x00, 0x00, 0x00};
    CHECK(std::vector<uint8_t>(ppm.begin() + header.size(), ppm.end()) == expected_payload);
  }

  // 2. Row padding: only the last row must reach the stride; padding is not
  //    copied into the PPM.
  {
    // stride 12 for width 2 (8 used, 4 padding), height 2, last row only 8 bytes.
    std::vector<uint8_t> pixels = {
        0x11, 0x22, 0x33, 0x00, 0x44, 0x55, 0x66, 0x00, 0xAA, 0xAA, 0xAA, 0xAA,  // row 0 + pad
        0x77, 0x88, 0x99, 0x00, 0x12, 0x34, 0x56, 0x00,                          // row 1 packed
    };
    const fc::ImageView view{2, 2, 12, pixels.data(), pixels.size()};
    CHECK(fc::ValidateImage(view) == fc::Validation::kOk);

    std::vector<uint8_t> ppm;
    CHECK(fc::SerializePpm(view, ppm));
    const std::string header = "P6\n2 2\n255\n";
    const std::vector<uint8_t> expected_payload = {0x11, 0x22, 0x33, 0x44, 0x55, 0x66,
                                                   0x77, 0x88, 0x99, 0x12, 0x34, 0x56};
    CHECK(std::vector<uint8_t>(ppm.begin() + header.size(), ppm.end()) == expected_payload);

    // The X byte must not affect frame identity.
    std::vector<uint8_t> other_x = pixels;
    other_x[3] = 0x7F;
    other_x[7] = 0x01;
    other_x[15] = 0x80;
    const fc::ImageView other_view{2, 2, 12, other_x.data(), other_x.size()};
    CHECK(fc::ComputeStats(other_view).fnv1a == fc::ComputeStats(view).fnv1a);
  }

  // 3. Zero / missing image is empty, not a fabricated frame.
  {
    const fc::ImageView zero_width{0, 2, 0, nullptr, 0};
    CHECK(fc::ValidateImage(zero_width) == fc::Validation::kEmpty);
    const fc::ImageView zero_height{2, 0, 8, nullptr, 0};
    CHECK(fc::ValidateImage(zero_height) == fc::Validation::kEmpty);
    std::vector<uint8_t> pixels = TightPixels();
    const fc::ImageView no_data{2, 2, 8, nullptr, 0};
    CHECK(fc::ValidateImage(no_data) == fc::Validation::kEmpty);
  }

  // 4. Stride smaller than a tightly packed row is rejected.
  {
    std::vector<uint8_t> pixels = TightPixels();
    const fc::ImageView view{2, 2, 4, pixels.data(), pixels.size()};
    CHECK(fc::ValidateImage(view) == fc::Validation::kBadStride);
  }

  // 5. Short buffer is rejected (last row would read out of bounds).
  {
    std::vector<uint8_t> pixels(12);
    const fc::ImageView view{2, 2, 8, pixels.data(), pixels.size()};
    CHECK(fc::ValidateImage(view) == fc::Validation::kTruncated);
  }

  // 6. Serialization refuses invalid images and leaves the output untouched.
  {
    std::vector<uint8_t> pixels = TightPixels();
    const fc::ImageView bad{2, 2, 4, pixels.data(), pixels.size()};
    std::vector<uint8_t> ppm = {0xAB};
    CHECK(!fc::SerializePpm(bad, ppm));
    CHECK(ppm == std::vector<uint8_t>{0xAB});
  }

  // 7. All-black frame reports zero non-black pixels.
  {
    std::vector<uint8_t> pixels(2 * 2 * 4, 0);
    const fc::ImageView view{2, 2, 8, pixels.data(), pixels.size()};
    const fc::Stats stats = fc::ComputeStats(view);
    CHECK(stats.total_pixels == 4);
    CHECK(stats.non_black_pixels == 0);
    CHECK(stats.max_channel == 0);
  }

  // 8. Continuous mode is opt-in: unset disables it; a set value is clamped to
  //    the bounded 250..10000 ms window; junk falls back to the default.
  {
    int interval = -1;
    CHECK(!fc::ParseCaptureIntervalMs(nullptr, &interval));  // unset -> fixed schedule
    CHECK(fc::ParseCaptureIntervalMs("", &interval) && interval == fc::kDefaultCaptureIntervalMs);
    CHECK(fc::ParseCaptureIntervalMs("250", &interval) && interval == 250);
    CHECK(fc::ParseCaptureIntervalMs("500", &interval) && interval == 500);
    CHECK(fc::ParseCaptureIntervalMs("10000", &interval) && interval == 10000);
    CHECK(fc::ParseCaptureIntervalMs("0", &interval) && interval == fc::kMinCaptureIntervalMs);
    CHECK(fc::ParseCaptureIntervalMs("-5", &interval) && interval == fc::kMinCaptureIntervalMs);
    CHECK(fc::ParseCaptureIntervalMs("250000", &interval) && interval == fc::kMaxCaptureIntervalMs);
    CHECK(fc::ParseCaptureIntervalMs("abc", &interval) && interval == fc::kDefaultCaptureIntervalMs);
    CHECK(fc::ParseCaptureIntervalMs("1000ms", &interval) &&
          interval == fc::kDefaultCaptureIntervalMs);
    // A value past long range must fall back, not wrap.
    CHECK(fc::ParseCaptureIntervalMs("999999999999999999999999", &interval) &&
          interval == fc::kDefaultCaptureIntervalMs);
  }

  // 9. Atomic write: writes a complete new file, replaces an existing target
  //    whole, and never leaves the temp file behind.
  {
    const std::string unique =
        std::to_string(std::chrono::steady_clock::now().time_since_epoch().count());
    const std::filesystem::path dir =
        std::filesystem::temp_directory_path() / ("restreet-frame-test-" + unique);
    std::error_code error;
    std::filesystem::remove_all(dir, error);
    CHECK(std::filesystem::create_directories(dir, error));

    const std::filesystem::path target = dir / "latest.ppm";
    const std::vector<uint8_t> first = {'P', '6', '\n', 0x01, 0x02, 0x03};
    CHECK(fc::AtomicWriteFile(target, first));
    CHECK(ReadFile(target) == std::string(first.begin(), first.end()));

    const std::vector<uint8_t> second = {'X', 'Y', 'Z'};
    CHECK(fc::AtomicWriteFile(target, second));
    CHECK(ReadFile(target) == std::string(second.begin(), second.end()));
    CHECK(!std::filesystem::exists(dir / "latest.ppm.tmp"));

    CHECK(fc::AtomicWriteText(dir / "latest-frame.txt", "frame=1 result=ok\n"));
    CHECK(ReadFile(dir / "latest-frame.txt") == "frame=1 result=ok\n");
    CHECK(!std::filesystem::exists(dir / "latest-frame.txt.tmp"));

    // A target whose parent does not exist fails instead of writing a partial
    // file or a stray temp file.
    CHECK(!fc::AtomicWriteFile(dir / "missing" / "latest.ppm", first));
    std::filesystem::remove_all(dir, error);
  }

  // 10. Fused serialization+stats is bit-for-bit identical to the separate
  //     SerializePpm, ComputeStats and scalar reference paths across widths
  //     straddling the NEON 16-pixel main loop and the 128-iteration chunk
  //     flush (width 4113 > 255 * 16 = 4080), including 1280x720.
  {
    const std::pair<uint32_t, uint32_t> dimensions[] = {
        {1, 1},     {2, 3},     {3, 2},     {7, 5},    {15, 4},
        {16, 3},    {17, 3},    {31, 2},    {32, 2},   {33, 2},
        {63, 2},    {64, 2},    {65, 2},    {1280, 720}, {4113, 2},
    };
    uint32_t seed = 0x12345678u;
    for (const auto& [width, height] : dimensions) {
      seed += 0x9E3779B9u;
      const size_t stride = size_t(width) * 4;
      std::vector<uint8_t> pixels = MakeSyntheticImage(width, height, stride, seed, true);
      const fc::ImageView view{width, height, stride, pixels.data(), pixels.size()};
      CHECK(fc::ValidateImage(view) == fc::Validation::kOk);

      const std::string header = ExpectedPpmHeader(width, height);
      const fc::Stats computed = fc::ComputeStats(view);
      std::vector<uint8_t> serialized;
      CHECK(fc::SerializePpm(view, serialized));

      const fc::Stats scalar_stats = fc::detail::ComputeStatsScalar(view);
      std::vector<uint8_t> scalar_ppm;
      fc::Stats scalar_fused_stats;
      CHECK(fc::detail::SerializePpmAndComputeStatsScalar(view, scalar_ppm, &scalar_fused_stats));

      std::vector<uint8_t> fused_ppm;
      fc::Stats fused_stats;
      CHECK(fc::SerializePpmAndComputeStats(view, fused_ppm, &fused_stats));

      CHECK(serialized == fused_ppm);
      CHECK(serialized == scalar_ppm);
      CHECK(StatsEqual(computed, fused_stats));
      CHECK(StatsEqual(computed, scalar_stats));
      CHECK(StatsEqual(computed, scalar_fused_stats));
      CHECK(fused_stats.total_pixels == uint64_t(width) * height);
      CHECK(fused_ppm.size() == header.size() + size_t(width) * height * 3);
      CHECK(fused_ppm.size() >= header.size());
      CHECK(std::string(fused_ppm.begin(), fused_ppm.begin() + header.size()) == header);
    }
  }

  // 11. Padded stride, tightly-packed last-row rule, and X-byte invariance
  //     across every pixel position.
  {
    const uint32_t width = 19;
    const uint32_t height = 5;
    const size_t tight_stride = size_t(width) * 4;
    const size_t padded_stride = tight_stride + 12;
    const std::vector<uint8_t> tight =
        MakeSyntheticImage(width, height, tight_stride, 0xA1B2C3D4u, true);
    std::vector<uint8_t> padded =
        MakeSyntheticImage(width, height, padded_stride, 0xA1B2C3D4u, true);
    const fc::ImageView tight_view{width, height, tight_stride, tight.data(), tight.size()};
    const fc::ImageView padded_view{width, height, padded_stride, padded.data(), padded.size()};
    CHECK(fc::ValidateImage(tight_view) == fc::Validation::kOk);
    CHECK(fc::ValidateImage(padded_view) == fc::Validation::kOk);

    const fc::Stats tight_stats = fc::ComputeStats(tight_view);
    const fc::Stats padded_stats = fc::ComputeStats(padded_view);
    CHECK(StatsEqual(tight_stats, padded_stats));
    std::vector<uint8_t> tight_ppm;
    std::vector<uint8_t> padded_ppm;
    CHECK(fc::SerializePpm(tight_view, tight_ppm));
    CHECK(fc::SerializePpm(padded_view, padded_ppm));
    CHECK(tight_ppm == padded_ppm);
    std::vector<uint8_t> padded_fused_ppm;
    fc::Stats padded_fused_stats;
    CHECK(fc::SerializePpmAndComputeStats(padded_view, padded_fused_ppm, &padded_fused_stats));
    CHECK(padded_fused_ppm == tight_ppm);
    CHECK(StatsEqual(padded_fused_stats, tight_stats));

    // A full final row after the pixels is also accepted and ignored.
    std::vector<uint8_t> fully_padded =
        MakeSyntheticImage(width, height, padded_stride, 0xA1B2C3D4u, false);
    const fc::ImageView fully_padded_view{width, height, padded_stride, fully_padded.data(),
                                          fully_padded.size()};
    CHECK(fc::ValidateImage(fully_padded_view) == fc::Validation::kOk);
    std::vector<uint8_t> fully_padded_ppm;
    fc::Stats fully_padded_stats;
    CHECK(fc::SerializePpmAndComputeStats(fully_padded_view, fully_padded_ppm,
                                          &fully_padded_stats));
    CHECK(fully_padded_ppm == tight_ppm);
    CHECK(StatsEqual(fully_padded_stats, tight_stats));

    const uint32_t xw = 7;
    const uint32_t xh = 3;
    const std::vector<uint8_t> base = MakeSyntheticImage(xw, xh, size_t(xw) * 4, 0x55AA55AAu, true);
    const fc::ImageView base_view{xw, xh, size_t(xw) * 4, base.data(), base.size()};
    const fc::Stats base_stats = fc::ComputeStats(base_view);
    std::vector<uint8_t> base_ppm;
    CHECK(fc::SerializePpm(base_view, base_ppm));

    for (size_t pixel_index = 0; pixel_index < size_t(xw) * xh; ++pixel_index) {
      std::vector<uint8_t> altered = base;
      altered[pixel_index * 4 + 3] = static_cast<uint8_t>(pixel_index * 37 + 0x5A);
      const fc::ImageView altered_view{xw, xh, size_t(xw) * 4, altered.data(), altered.size()};
      CHECK(StatsEqual(fc::ComputeStats(altered_view), base_stats));
      std::vector<uint8_t> altered_ppm;
      fc::Stats altered_fused_stats;
      CHECK(fc::SerializePpmAndComputeStats(altered_view, altered_ppm, &altered_fused_stats));
      CHECK(altered_ppm == base_ppm);
      CHECK(StatsEqual(altered_fused_stats, base_stats));
    }

    std::vector<uint8_t> all_x_changed = base;
    for (size_t pixel_index = 0; pixel_index < size_t(xw) * xh; ++pixel_index) {
      all_x_changed[pixel_index * 4 + 3] = static_cast<uint8_t>(0xFF - pixel_index);
    }
    const fc::ImageView changed_view{xw, xh, size_t(xw) * 4, all_x_changed.data(),
                                     all_x_changed.size()};
    std::vector<uint8_t> changed_ppm;
    fc::Stats changed_stats;
    CHECK(fc::SerializePpmAndComputeStats(changed_view, changed_ppm, &changed_stats));
    CHECK(changed_ppm == base_ppm);
    CHECK(StatsEqual(changed_stats, base_stats));
  }

  // 12. All-black, all-0xFF, and single non-black pixels in each RGB channel at
  //     first, middle and last positions.
  {
    const uint32_t width = 17;
    const uint32_t height = 5;
    const size_t stride = size_t(width) * 4;
    const size_t pixel_count = size_t(width) * height;

    std::vector<uint8_t> black(pixel_count * 4, 0);
    const fc::ImageView black_view{width, height, stride, black.data(), black.size()};
    const fc::Stats black_stats = fc::ComputeStats(black_view);
    CHECK(black_stats.total_pixels == pixel_count);
    CHECK(black_stats.non_black_pixels == 0);
    CHECK(black_stats.max_channel == 0);
    std::vector<uint8_t> black_ppm;
    fc::Stats black_fused_stats;
    CHECK(fc::SerializePpmAndComputeStats(black_view, black_ppm, &black_fused_stats));
    CHECK(StatsEqual(black_stats, black_fused_stats));
    CHECK(StatsEqual(black_stats, fc::detail::ComputeStatsScalar(black_view)));
    std::vector<uint8_t> black_scalar_ppm;
    fc::Stats black_scalar_fused_stats;
    CHECK(fc::detail::SerializePpmAndComputeStatsScalar(black_view, black_scalar_ppm,
                                                        &black_scalar_fused_stats));
    CHECK(black_scalar_ppm == black_ppm);
    CHECK(StatsEqual(black_stats, black_scalar_fused_stats));

    std::vector<uint8_t> white(pixel_count * 4, 0xFF);
    const fc::ImageView white_view{width, height, stride, white.data(), white.size()};
    const fc::Stats white_stats = fc::ComputeStats(white_view);
    CHECK(white_stats.total_pixels == pixel_count);
    CHECK(white_stats.non_black_pixels == pixel_count);
    CHECK(white_stats.max_channel == 0xFF);
    std::vector<uint8_t> white_ppm;
    fc::Stats white_fused_stats;
    CHECK(fc::SerializePpmAndComputeStats(white_view, white_ppm, &white_fused_stats));
    CHECK(StatsEqual(white_stats, white_fused_stats));
    CHECK(StatsEqual(white_stats, fc::detail::ComputeStatsScalar(white_view)));
    std::vector<uint8_t> white_scalar_ppm;
    fc::Stats white_scalar_fused_stats;
    CHECK(fc::detail::SerializePpmAndComputeStatsScalar(white_view, white_scalar_ppm,
                                                        &white_scalar_fused_stats));
    CHECK(white_scalar_ppm == white_ppm);
    CHECK(StatsEqual(white_stats, white_scalar_fused_stats));

    const size_t positions[] = {0, pixel_count / 2, pixel_count - 1};
    for (size_t position : positions) {
      for (size_t channel = 0; channel < 3; ++channel) {
        std::vector<uint8_t> single(pixel_count * 4, 0);
        single[position * 4 + channel] = 1;
        const fc::ImageView single_view{width, height, stride, single.data(), single.size()};
        const fc::Stats single_stats = fc::ComputeStats(single_view);
        CHECK(single_stats.total_pixels == pixel_count);
        CHECK(single_stats.non_black_pixels == 1);
        CHECK(single_stats.max_channel == 1);
        std::vector<uint8_t> single_ppm;
        fc::Stats single_fused_stats;
        CHECK(fc::SerializePpmAndComputeStats(single_view, single_ppm, &single_fused_stats));
        CHECK(StatsEqual(single_stats, single_fused_stats));
        std::vector<uint8_t> single_scalar_ppm;
        fc::Stats single_scalar_fused_stats;
        CHECK(fc::detail::SerializePpmAndComputeStatsScalar(single_view, single_scalar_ppm,
                                                            &single_scalar_fused_stats));
        CHECK(single_scalar_ppm == single_ppm);
        CHECK(StatsEqual(single_stats, single_scalar_fused_stats));
      }
    }

    // Wide all-white frame exercises the 128-iteration NEON chunk flush.
    const uint32_t wide_width = 4113;
    std::vector<uint8_t> wide_white(size_t(wide_width) * 2 * 4, 0xFF);
    const fc::ImageView wide_view{wide_width, 2, size_t(wide_width) * 4, wide_white.data(),
                                  wide_white.size()};
    fc::Stats wide_fused_stats;
    std::vector<uint8_t> wide_ppm;
    CHECK(fc::SerializePpmAndComputeStats(wide_view, wide_ppm, &wide_fused_stats));
    CHECK(wide_fused_stats.total_pixels == uint64_t(wide_width) * 2);
    CHECK(wide_fused_stats.non_black_pixels == uint64_t(wide_width) * 2);
    CHECK(wide_fused_stats.max_channel == 0xFF);
    CHECK(StatsEqual(wide_fused_stats, fc::detail::ComputeStatsScalar(wide_view)));
  }

  // 13. Reused PPM buffer: same-size, shrink and grow all produce identical
  //     bytes while retaining steady-state capacity.
  {
    std::vector<uint8_t> reused;
    std::vector<uint8_t> reference;
    fc::Stats stats;

    std::vector<uint8_t> pixels_a = MakeSyntheticImage(64, 32, 64 * 4, 11, true);
    const fc::ImageView view_a{64, 32, 64 * 4, pixels_a.data(), pixels_a.size()};
    CHECK(fc::SerializePpm(view_a, reference));
    CHECK(fc::SerializePpmAndComputeStats(view_a, reused, &stats));
    CHECK(reused == reference);
    CHECK(reused.capacity() >= reused.size());
    const size_t capacity_after_first = reused.capacity();

    std::vector<uint8_t> pixels_b = MakeSyntheticImage(64, 32, 64 * 4, 22, true);
    const fc::ImageView view_b{64, 32, 64 * 4, pixels_b.data(), pixels_b.size()};
    CHECK(fc::SerializePpm(view_b, reference));
    CHECK(fc::SerializePpmAndComputeStats(view_b, reused, &stats));
    CHECK(reused == reference);
    CHECK(reused.capacity() == capacity_after_first);

    std::vector<uint8_t> pixels_c = MakeSyntheticImage(17, 5, 17 * 4, 33, true);
    const fc::ImageView view_c{17, 5, 17 * 4, pixels_c.data(), pixels_c.size()};
    CHECK(fc::SerializePpm(view_c, reference));
    CHECK(fc::SerializePpmAndComputeStats(view_c, reused, &stats));
    CHECK(reused == reference);
    CHECK(reused.capacity() == capacity_after_first);

    std::vector<uint8_t> pixels_d = MakeSyntheticImage(1280, 720, 1280 * 4, 44, true);
    const fc::ImageView view_d{1280, 720, 1280 * 4, pixels_d.data(), pixels_d.size()};
    CHECK(fc::SerializePpm(view_d, reference));
    CHECK(fc::SerializePpmAndComputeStats(view_d, reused, &stats));
    CHECK(reused == reference);
    CHECK(reused.capacity() >= reused.size());
    const size_t capacity_after_grow = reused.capacity();
    CHECK(capacity_after_grow >= capacity_after_first);

    std::vector<uint8_t> pixels_e = MakeSyntheticImage(1280, 720, 1280 * 4, 55, true);
    const fc::ImageView view_e{1280, 720, 1280 * 4, pixels_e.data(), pixels_e.size()};
    CHECK(fc::SerializePpm(view_e, reference));
    CHECK(fc::SerializePpmAndComputeStats(view_e, reused, &stats));
    CHECK(reused == reference);
    CHECK(reused.capacity() == capacity_after_grow);

    std::vector<uint8_t> pixels_f = MakeSyntheticImage(3, 2, 3 * 4, 66, true);
    const fc::ImageView view_f{3, 2, 3 * 4, pixels_f.data(), pixels_f.size()};
    CHECK(fc::SerializePpm(view_f, reference));
    CHECK(fc::SerializePpmAndComputeStats(view_f, reused, &stats));
    CHECK(reused == reference);
    CHECK(reused.capacity() == capacity_after_grow);
  }

  // 14. Invalid input leaves both out and *out_stats untouched; a null
  //     out_stats still serializes cleanly.
  {
    std::vector<uint8_t> pixels = TightPixels();
    const auto check_invalid = [](const fc::ImageView& view) {
      const std::vector<uint8_t> sentinel = {0xDE, 0xAD, 0xBE, 0xEF};
      std::vector<uint8_t> out = sentinel;
      out.reserve(128);
      const size_t capacity_before = out.capacity();
      fc::Stats stats;
      stats.total_pixels = 11;
      stats.non_black_pixels = 22;
      stats.max_channel = 33;
      stats.fnv1a = 0x1122334455667788ull;
      const fc::Stats stats_before = stats;

      CHECK(!fc::SerializePpmAndComputeStats(view, out, &stats));
      CHECK(out == sentinel);
      CHECK(out.capacity() == capacity_before);
      CHECK(StatsEqual(stats, stats_before));

      CHECK(!fc::detail::SerializePpmAndComputeStatsScalar(view, out, &stats));
      CHECK(out == sentinel);
      CHECK(out.capacity() == capacity_before);
      CHECK(StatsEqual(stats, stats_before));

      CHECK(!fc::SerializePpmAndComputeStats(view, out, nullptr));
      CHECK(out == sentinel);
      CHECK(out.capacity() == capacity_before);
      CHECK(!fc::SerializePpm(view, out));
      CHECK(out == sentinel);
      CHECK(out.capacity() == capacity_before);
    };

    check_invalid(fc::ImageView{});
    check_invalid(fc::ImageView{0, 2, 0, pixels.data(), pixels.size()});
    check_invalid(fc::ImageView{2, 0, 8, pixels.data(), pixels.size()});
    check_invalid(fc::ImageView{2, 2, 8, nullptr, 0});
    check_invalid(fc::ImageView{2, 2, 4, pixels.data(), pixels.size()});
    check_invalid(fc::ImageView{2, 2, 8, pixels.data(), 12});

    const fc::ImageView valid{2, 2, 8, pixels.data(), pixels.size()};
    std::vector<uint8_t> expected_ppm;
    CHECK(fc::SerializePpm(valid, expected_ppm));
    std::vector<uint8_t> null_stats_ppm = {0xAB};
    CHECK(fc::SerializePpmAndComputeStats(valid, null_stats_ppm, nullptr));
    CHECK(null_stats_ppm == expected_ppm);
    std::vector<uint8_t> null_stats_scalar_ppm;
    CHECK(fc::detail::SerializePpmAndComputeStatsScalar(valid, null_stats_scalar_ppm, nullptr));
    CHECK(null_stats_scalar_ppm == expected_ppm);
  }

  // 15. Overflowing dimensions or strides are rejected instead of wrapping
  //     size_t arithmetic.
  {
    const uint8_t dummy = 0;
    const size_t max_size = std::numeric_limits<size_t>::max();
    const uint32_t max_dim = std::numeric_limits<uint32_t>::max();

    const fc::ImageView huge_width{max_dim, 1, 7, &dummy, max_size};
    CHECK(fc::ValidateImage(huge_width) == fc::Validation::kBadStride);

    const fc::ImageView huge_height{2, max_dim, max_size, &dummy, max_size};
    CHECK(fc::ValidateImage(huge_height) == fc::Validation::kTruncated);

    const fc::ImageView huge_stride{2, 2, max_size, &dummy, max_size};
    CHECK(fc::ValidateImage(huge_stride) == fc::Validation::kTruncated);

    const fc::ImageView huge_stride_two_rows{3, 3, max_size - 1, &dummy, max_size};
    CHECK(fc::ValidateImage(huge_stride_two_rows) == fc::Validation::kTruncated);

    const fc::ImageView all_huge{max_dim, max_dim, max_size, &dummy, max_size};
    CHECK(fc::ValidateImage(all_huge) != fc::Validation::kOk);

    std::vector<uint8_t> out = {0xAB};
    fc::Stats sentinel;
    sentinel.total_pixels = 7;
    sentinel.non_black_pixels = 8;
    sentinel.max_channel = 9;
    sentinel.fnv1a = 0x0102030405060708ull;
    fc::Stats stats = sentinel;
    CHECK(!fc::SerializePpmAndComputeStats(huge_stride, out, &stats));
    CHECK(out == std::vector<uint8_t>{0xAB});
    CHECK(StatsEqual(stats, sentinel));
  }

  // 16. Cooperative pause opt-in: only exact "1" enables it; sentinel files
  //     follow the documented pause.request / pause.ack protocol atomically.
  {
    CHECK(!fc::ParseAllowPause(nullptr));
    CHECK(fc::ParseAllowPause("1"));
    const char* not_opt_in[] = {"", "0", "2", "true", "TRUE", " 1", "1 ", "01",
                                "1\n", "yes"};
    for (const char* value : not_opt_in) {
      CHECK(!fc::ParseAllowPause(value));
    }
    CHECK(fc::FormatPauseAck(0) == "paused next_frame=0\n");
    CHECK(fc::FormatPauseAck(42) == "paused next_frame=42\n");
    CHECK(fc::FormatPauseAck(std::numeric_limits<uint64_t>::max()) ==
          "paused next_frame=18446744073709551615\n");

    const std::string unique =
        std::to_string(std::chrono::steady_clock::now().time_since_epoch().count());
    const std::filesystem::path dir =
        std::filesystem::temp_directory_path() / ("restreet-pause-test-" + unique);
    std::error_code error;
    std::filesystem::remove_all(dir, error);
    CHECK(std::filesystem::create_directories(dir, error));

    const std::filesystem::path request = dir / fc::kPauseRequestFilename;
    const std::filesystem::path ack = dir / fc::kPauseAckFilename;

    CHECK(!fc::PauseRequested(dir));
    CHECK(fc::AtomicWriteText(request, ""));
    CHECK(fc::PauseRequested(dir));

    CHECK(fc::PublishPauseAck(dir, 0));
    CHECK(ReadFile(ack) == "paused next_frame=0\n");
    CHECK(!std::filesystem::exists(dir / "pause.ack.tmp"));

    // Republishing replaces the ack atomically and leaves no temp file.
    CHECK(fc::PublishPauseAck(dir, 123456789));
    CHECK(ReadFile(ack) == "paused next_frame=123456789\n");
    CHECK(!std::filesystem::exists(dir / "pause.ack.tmp"));

    // RemovePauseAck removes once and is idempotent when already absent.
    CHECK(fc::RemovePauseAck(dir));
    CHECK(!std::filesystem::exists(ack));
    CHECK(fc::RemovePauseAck(dir));

    CHECK(std::filesystem::remove(request, error));
    CHECK(!fc::PauseRequested(dir));

    // I/O failures fail safely: a missing parent cannot be written and leaves
    // no temp file; ack removal reports absence for a missing directory.
    const std::filesystem::path missing = dir / "missing";
    CHECK(!fc::PauseRequested(missing));
    CHECK(!fc::PublishPauseAck(missing, 7));
    CHECK(!std::filesystem::exists(missing));
    CHECK(fc::RemovePauseAck(missing));

    std::filesystem::remove_all(dir, error);
  }

  if (g_failures == 0) {
    std::printf("All guest-frame capture behavioral tests passed\n");
    return 0;
  }
  std::printf("%d check(s) failed\n", g_failures);
  return 1;
}
