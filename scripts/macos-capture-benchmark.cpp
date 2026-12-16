// Controlled synthetic benchmark for the macOS opt-in guest-frame capture path.
//
// Compares the pre-optimization two-pass ComputeStats + SerializePpm path with
// the fused single-pass SerializePpmAndComputeStats path on deterministic
// 1280x720 R8G8B8X8 frames. Both tight (stride 5120) and padded (stride 5376)
// layouts are measured, alternating variant order across rounds so thermal and
// cache drift do not favor one implementation.
//
// Build/run: scripts/macos-capture-benchmark.sh

#include "../Installer/recomp-template/src/guest_frame_capture_core.h"

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <string>
#include <system_error>
#include <vector>

namespace fc = restreet::frame_capture;

namespace {

volatile uint64_t g_sink = 0;

// Exact pre-optimization implementations, kept here as the benchmark baseline.
namespace baseline {

inline fc::Validation ValidateImage(const fc::ImageView& image) {
  if (image.data == nullptr || image.width == 0 || image.height == 0) {
    return fc::Validation::kEmpty;
  }
  const size_t row_bytes = size_t(image.width) * 4;
  if (image.stride < row_bytes) {
    return fc::Validation::kBadStride;
  }
  const size_t needed = size_t(image.height - 1) * image.stride + row_bytes;
  if (image.data_size < needed) {
    return fc::Validation::kTruncated;
  }
  return fc::Validation::kOk;
}

inline fc::Stats ComputeStats(const fc::ImageView& image) {
  fc::Stats stats;
  stats.total_pixels = uint64_t(image.width) * image.height;
  for (uint32_t y = 0; y < image.height; ++y) {
    const uint8_t* row = image.data + size_t(y) * image.stride;
    for (uint32_t x = 0; x < image.width; ++x) {
      const uint8_t* pixel = row + size_t(x) * 4;
      const uint8_t red = pixel[0];
      const uint8_t green = pixel[1];
      const uint8_t blue = pixel[2];
      if (red | green | blue) {
        ++stats.non_black_pixels;
      }
      stats.max_channel = std::max({stats.max_channel, red, green, blue});
      for (uint8_t channel : {red, green, blue}) {
        stats.fnv1a = (stats.fnv1a ^ channel) * 1099511628211ull;
      }
    }
  }
  return stats;
}

inline bool SerializePpm(const fc::ImageView& image, std::vector<uint8_t>& out) {
  if (baseline::ValidateImage(image) != fc::Validation::kOk) {
    return false;
  }
  const std::string header = "P6\n" + std::to_string(image.width) + " " +
                             std::to_string(image.height) + "\n255\n";
  std::vector<uint8_t> bytes;
  bytes.reserve(header.size() + size_t(image.width) * image.height * 3);
  bytes.insert(bytes.end(), header.begin(), header.end());
  for (uint32_t y = 0; y < image.height; ++y) {
    const uint8_t* row = image.data + size_t(y) * image.stride;
    for (uint32_t x = 0; x < image.width; ++x) {
      const uint8_t* pixel = row + size_t(x) * 4;
      bytes.push_back(pixel[0]);
      bytes.push_back(pixel[1]);
      bytes.push_back(pixel[2]);
    }
  }
  out = std::move(bytes);
  return true;
}

}  // namespace baseline

std::vector<uint8_t> MakeFrame(uint32_t width, uint32_t height, size_t stride, uint32_t seed) {
  const size_t row_bytes = size_t(width) * 4;
  std::vector<uint8_t> data(size_t(height) * stride);
  uint64_t state = uint64_t(seed) | 1u;
  for (uint32_t y = 0; y < height; ++y) {
    uint8_t* row = data.data() + size_t(y) * stride;
    for (uint32_t x = 0; x < width; ++x) {
      state = state * 6364136223846793005ull + 1442695040888963407ull;
      uint8_t* pixel = row + size_t(x) * 4;
      pixel[0] = static_cast<uint8_t>(state >> 56);
      state = state * 6364136223846793005ull + 1442695040888963407ull;
      pixel[1] = static_cast<uint8_t>(state >> 48);
      state = state * 6364136223846793005ull + 1442695040888963407ull;
      pixel[2] = static_cast<uint8_t>(state >> 40);
      state = state * 6364136223846793005ull + 1442695040888963407ull;
      pixel[3] = static_cast<uint8_t>(state >> 32);
    }
    for (size_t i = row_bytes; i < stride; ++i) {
      row[i] = static_cast<uint8_t>(0xA5u ^ (i & 0xFFu));
    }
  }
  return data;
}

bool StatsEqual(const fc::Stats& a, const fc::Stats& b) {
  return a.total_pixels == b.total_pixels && a.non_black_pixels == b.non_black_pixels &&
         a.max_channel == b.max_channel && a.fnv1a == b.fnv1a;
}

bool VerifyCorrectness(const fc::ImageView& view, const char* label) {
  const fc::Stats baseline_stats = baseline::ComputeStats(view);
  std::vector<uint8_t> baseline_ppm;
  if (!baseline::SerializePpm(view, baseline_ppm)) {
    std::printf("FAIL %s: baseline SerializePpm failed\n", label);
    return false;
  }

  std::vector<uint8_t> fused_ppm;
  fc::Stats fused_stats;
  if (!fc::SerializePpmAndComputeStats(view, fused_ppm, &fused_stats)) {
    std::printf("FAIL %s: fused SerializePpmAndComputeStats failed\n", label);
    return false;
  }
  if (fused_ppm != baseline_ppm) {
    std::printf("FAIL %s: fused PPM bytes differ from baseline\n", label);
    return false;
  }
  if (!StatsEqual(fused_stats, baseline_stats)) {
    std::printf("FAIL %s: fused Stats differ from baseline\n", label);
    return false;
  }

  std::vector<uint8_t> serialized_ppm;
  if (!fc::SerializePpm(view, serialized_ppm) || serialized_ppm != baseline_ppm) {
    std::printf("FAIL %s: SerializePpm differs from baseline\n", label);
    return false;
  }
  if (!StatsEqual(fc::ComputeStats(view), baseline_stats)) {
    std::printf("FAIL %s: ComputeStats differs from baseline\n", label);
    return false;
  }

  const fc::Stats scalar_stats = fc::detail::ComputeStatsScalar(view);
  std::vector<uint8_t> scalar_ppm;
  fc::Stats scalar_fused_stats;
  if (!fc::detail::SerializePpmAndComputeStatsScalar(view, scalar_ppm, &scalar_fused_stats)) {
    std::printf("FAIL %s: scalar fused serialize failed\n", label);
    return false;
  }
  if (scalar_ppm != baseline_ppm || !StatsEqual(scalar_fused_stats, baseline_stats) ||
      !StatsEqual(scalar_stats, baseline_stats)) {
    std::printf("FAIL %s: scalar reference differs from baseline\n", label);
    return false;
  }
  return true;
}

struct TimingSummary {
  double median_ms = 0;
  double mean_ms = 0;
  double min_ms = 0;
  double max_ms = 0;
  double mbps = 0;
};

TimingSummary Summarize(std::vector<double> samples, size_t frame_bytes) {
  TimingSummary summary;
  if (samples.empty()) {
    return summary;
  }
  std::sort(samples.begin(), samples.end());
  const size_t count = samples.size();
  summary.min_ms = samples.front();
  summary.max_ms = samples.back();
  summary.median_ms = count % 2 == 1 ? samples[count / 2]
                                     : 0.5 * (samples[count / 2 - 1] + samples[count / 2]);
  double total = 0;
  for (double sample : samples) {
    total += sample;
  }
  summary.mean_ms = total / static_cast<double>(count);
  if (summary.mean_ms > 0) {
    summary.mbps = static_cast<double>(frame_bytes) / (summary.mean_ms / 1000.0) / 1.0e6;
  }
  return summary;
}

template <typename Body>
void TimeFrames(int frames, std::vector<double>& samples, Body&& body) {
  for (int i = 0; i < frames; ++i) {
    const auto start = std::chrono::steady_clock::now();
    body();
    const auto end = std::chrono::steady_clock::now();
    samples.push_back(std::chrono::duration<double, std::milli>(end - start).count());
  }
}

void PrintVariant(const char* name, const TimingSummary& summary) {
  std::printf("%-34s %10.3f %10.3f %10.3f %10.3f %10.1f\n", name, summary.median_ms,
              summary.mean_ms, summary.min_ms, summary.max_ms, summary.mbps);
}

void RunScenario(const char* label, uint32_t width, uint32_t height, size_t stride, int rounds,
                 int frames_per_round) {
  constexpr int kWarmupFrames = 10;
  std::vector<uint8_t> frame_data =
      MakeFrame(width, height, stride, 0xC0FFEEu + static_cast<uint32_t>(stride));
  const fc::ImageView view{width, height, stride, frame_data.data(), frame_data.size()};

  std::vector<uint8_t> fused_ppm;
  std::vector<uint8_t> serialize_ppm;
  uint64_t sink = 0;

  auto baseline_two_pass_fresh = [&]() {
    const fc::Stats stats = baseline::ComputeStats(view);
    std::vector<uint8_t> ppm;
    const bool ok = baseline::SerializePpm(view, ppm);
    const uint64_t sample = ok && !ppm.empty() ? ppm[ppm.size() / 2] : 0;
    sink ^= stats.fnv1a ^ stats.total_pixels ^ stats.non_black_pixels ^ stats.max_channel ^
            static_cast<uint64_t>(ppm.size()) ^ sample ^ (ok ? 1u : 0u);
  };
  auto optimized_fused_reused = [&]() {
    fc::Stats stats;
    const bool ok = fc::SerializePpmAndComputeStats(view, fused_ppm, &stats);
    const uint64_t sample = ok && !fused_ppm.empty() ? fused_ppm[fused_ppm.size() / 2] : 0;
    sink ^= stats.fnv1a ^ stats.total_pixels ^ stats.non_black_pixels ^ stats.max_channel ^
            static_cast<uint64_t>(fused_ppm.size()) ^ sample ^ (ok ? 1u : 0u);
  };
  auto baseline_serialize_only_fresh = [&]() {
    std::vector<uint8_t> ppm;
    const bool ok = baseline::SerializePpm(view, ppm);
    const uint64_t sample = ok && !ppm.empty() ? ppm[ppm.size() / 2] : 0;
    sink ^= static_cast<uint64_t>(ppm.size()) ^ sample ^ (ok ? 1u : 0u);
  };
  auto optimized_serialize_only_reused = [&]() {
    const bool ok = fc::SerializePpm(view, serialize_ppm);
    const uint64_t sample =
        ok && !serialize_ppm.empty() ? serialize_ppm[serialize_ppm.size() / 2] : 0;
    sink ^= static_cast<uint64_t>(serialize_ppm.size()) ^ sample ^ (ok ? 1u : 0u);
  };

  for (int i = 0; i < kWarmupFrames; ++i) {
    baseline_two_pass_fresh();
    optimized_fused_reused();
    baseline_serialize_only_fresh();
    optimized_serialize_only_reused();
  }

  const size_t ppm_bytes = fused_ppm.size();
  const char* names[] = {"baseline_2pass_fresh", "optimized_fused_reused",
                         "baseline_serialize_only_fresh", "optimized_serialize_only_reused"};
  std::vector<double> samples[4];
  for (auto& variant_samples : samples) {
    variant_samples.reserve(static_cast<size_t>(rounds * frames_per_round));
  }

  for (int round = 0; round < rounds; ++round) {
    if ((round & 1) == 0) {
      TimeFrames(frames_per_round, samples[0], baseline_two_pass_fresh);
      TimeFrames(frames_per_round, samples[1], optimized_fused_reused);
      TimeFrames(frames_per_round, samples[2], baseline_serialize_only_fresh);
      TimeFrames(frames_per_round, samples[3], optimized_serialize_only_reused);
    } else {
      TimeFrames(frames_per_round, samples[3], optimized_serialize_only_reused);
      TimeFrames(frames_per_round, samples[2], baseline_serialize_only_fresh);
      TimeFrames(frames_per_round, samples[1], optimized_fused_reused);
      TimeFrames(frames_per_round, samples[0], baseline_two_pass_fresh);
    }
  }
  g_sink = sink;

  TimingSummary summaries[4];
  for (size_t i = 0; i < 4; ++i) {
    summaries[i] = Summarize(samples[i], ppm_bytes);
  }

  std::printf("\n[%s] %ux%u R8G8B8X8, stride=%zu (row=%zu, padding=%zu), %d rounds x %d frames\n",
              label, static_cast<unsigned>(width), static_cast<unsigned>(height), stride,
              size_t(width) * 4, stride - size_t(width) * 4, rounds, frames_per_round);
  std::printf("%-34s %10s %10s %10s %10s %10s\n", "variant", "median_ms", "mean_ms", "min_ms",
              "max_ms", "MB/s");
  for (size_t i = 0; i < 4; ++i) {
    PrintVariant(names[i], summaries[i]);
  }
  if (summaries[1].median_ms > 0) {
    std::printf("speedup optimized_fused_reused vs baseline_2pass_fresh: %.3fx (median)\n",
                summaries[0].median_ms / summaries[1].median_ms);
  }
  if (summaries[3].median_ms > 0) {
    std::printf(
        "speedup optimized_serialize_only_reused vs baseline_serialize_only_fresh: %.3fx "
        "(median)\n",
        summaries[2].median_ms / summaries[3].median_ms);
  }
}

bool RunAtomicWriteCheck(uint32_t width, uint32_t height, size_t stride) {
  constexpr int kWarmup = 2;
  constexpr int kIterations = 20;
  std::vector<uint8_t> frame_data = MakeFrame(width, height, stride, 0x5EEDu);
  const fc::ImageView view{width, height, stride, frame_data.data(), frame_data.size()};
  fc::Stats stats;
  std::vector<uint8_t> ppm;
  if (!fc::SerializePpmAndComputeStats(view, ppm, &stats)) {
    std::printf("FAIL atomic write check: fused serialize failed\n");
    return false;
  }
  const std::string unique =
      std::to_string(std::chrono::steady_clock::now().time_since_epoch().count());
  const std::filesystem::path dir =
      std::filesystem::temp_directory_path() / ("restreet-capture-bench-" + unique);
  std::error_code error;
  if (!std::filesystem::create_directory(dir, error)) {
    std::printf("FAIL atomic write check: could not acquire a fresh directory\n");
    return false;
  }
  const std::filesystem::path target = dir / "latest.ppm";
  for (int i = 0; i < kWarmup; ++i) {
    if (!fc::SerializePpmAndComputeStats(view, ppm, &stats) ||
        !fc::AtomicWriteFile(target, ppm)) {
      std::filesystem::remove_all(dir, error);
      std::printf("FAIL atomic write check: warmup write failed\n");
      return false;
    }
  }

  std::vector<double> cpu_samples;
  std::vector<double> total_samples;
  cpu_samples.reserve(kIterations);
  total_samples.reserve(kIterations);
  for (int i = 0; i < kIterations; ++i) {
    const auto start = std::chrono::steady_clock::now();
    const bool encoded = fc::SerializePpmAndComputeStats(view, ppm, &stats);
    const auto encoded_at = std::chrono::steady_clock::now();
    const bool wrote = encoded && fc::AtomicWriteFile(target, ppm);
    const auto written_at = std::chrono::steady_clock::now();
    if (!wrote) {
      std::filesystem::remove_all(dir, error);
      std::printf("FAIL atomic write check: iteration %d failed\n", i);
      return false;
    }
    cpu_samples.push_back(
        std::chrono::duration<double, std::milli>(encoded_at - start).count());
    total_samples.push_back(
        std::chrono::duration<double, std::milli>(written_at - start).count());
  }

  std::ifstream file(target, std::ios::binary);
  const std::vector<uint8_t> written((std::istreambuf_iterator<char>(file)),
                                     std::istreambuf_iterator<char>());
  const bool content_matches = written == ppm;
  std::filesystem::remove_all(dir, error);
  if (!content_matches) {
    std::printf("FAIL atomic write check: written file differs from encoded PPM\n");
    return false;
  }

  const TimingSummary cpu = Summarize(cpu_samples, ppm.size());
  const TimingSummary total = Summarize(total_samples, ppm.size());
  std::printf("\n[atomic write end-to-end] %ux%u stride=%zu, %d iterations\n",
              static_cast<unsigned>(width), static_cast<unsigned>(height), stride, kIterations);
  std::printf("%-34s %10s %10s %10s %10s %10s\n", "variant", "median_ms", "mean_ms", "min_ms",
              "max_ms", "MB/s");
  PrintVariant("cpu_encode_stats_fused_reused", cpu);
  PrintVariant("end_to_end_with_atomic_write", total);
  if (total.median_ms > 0) {
    const double write_share =
        100.0 * (total.median_ms - cpu.median_ms) / total.median_ms;
    std::printf("AtomicWriteFile share (median end-to-end minus CPU): %.1f%%\n", write_share);
  }
  return true;
}

}  // namespace

int main() {
  constexpr uint32_t kWidth = 1280;
  constexpr uint32_t kHeight = 720;
  constexpr size_t kTightStride = size_t(kWidth) * 4;
  constexpr size_t kPaddedStride = kTightStride + 256;
  constexpr int kRounds = 6;
  constexpr int kFramesPerRound = 100;

  {
    std::vector<uint8_t> tight = MakeFrame(kWidth, kHeight, kTightStride, 0x11111111u);
    const fc::ImageView tight_view{kWidth, kHeight, kTightStride, tight.data(), tight.size()};
    if (!VerifyCorrectness(tight_view, "tight")) {
      return 1;
    }
    std::vector<uint8_t> padded = MakeFrame(kWidth, kHeight, kPaddedStride, 0x22222222u);
    const fc::ImageView padded_view{kWidth, kHeight, kPaddedStride, padded.data(), padded.size()};
    if (!VerifyCorrectness(padded_view, "padded")) {
      return 1;
    }
  }
  std::printf(
      "Correctness verified: baseline and optimized PPM bytes and all Stats fields match "
      "bit-for-bit.\n");

  RunScenario("tight", kWidth, kHeight, kTightStride, kRounds, kFramesPerRound);
  RunScenario("padded", kWidth, kHeight, kPaddedStride, kRounds, kFramesPerRound);
  if (!RunAtomicWriteCheck(kWidth, kHeight, kTightStride)) {
    return 1;
  }
  return 0;
}
