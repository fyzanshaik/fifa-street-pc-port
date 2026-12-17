// Pure helpers for the macOS guest-frame capture diagnostic.
//
// The capture worker (src/guest_frame_capture.cpp) serializes the rex::ui::RawImage
// returned by Presenter::CaptureGuestOutput into a binary PPM and records frame
// statistics. Everything that can be checked without a GPU - the R8G8B8X8 layout
// validation, the row-stride handling, the PPM encoding and the frame stats -
// lives here with no ReXGlue dependency, so test/guest_frame_capture_test.cpp can
// drive it directly. See docs/BUILDING-MACOS.md, "Rendered-frame capture (macOS)".

#pragma once

#include <algorithm>
#include <cerrno>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <limits>
#include <string>
#include <system_error>
#include <utility>
#include <vector>

#if defined(__ARM_NEON) || defined(__aarch64__)
#include <arm_neon.h>
#endif

namespace restreet::frame_capture {

// Continuous latest-frame capture is opt-in through RESTREET_CAPTURE_INTERVAL_MS.
// The interval is bounded so a caller cannot spin the readback thread flat out or
// starve the renderer; the fixed six-shot schedule stays the default.
inline constexpr int kMinCaptureIntervalMs = 250;
inline constexpr int kMaxCaptureIntervalMs = 10000;
inline constexpr int kDefaultCaptureIntervalMs = 1000;

// Cooperative pause protocol for continuous capture (opt-in only).
//
// Companion CLI protocol, all files private to RESTREET_CAPTURE_DIR:
//   * Opt-in: RESTREET_CAPTURE_ALLOW_PAUSE must be exactly "1" and continuous
//     mode must be active (RESTREET_CAPTURE_INTERVAL_MS set). Any other value,
//     the fixed schedule, or continuous mode without it ignores the sentinel
//     and never creates, reads or removes pause files.
//   * Request: create the regular file "pause.request" in the capture directory
//     (contents are ignored). The worker notices it at a safe point between
//     frames, skips all CaptureGuestOutput readback, encoding and capture-file
//     writes, and atomically publishes "pause.ack" via a sibling temp rename.
//   * Ack: "pause.ack" contains exactly one ASCII line:
//         paused next_frame=<N>\n
//     where N is the next capture index the worker would attempt; frames
//     0..N-1 have already finished capture attempts (N=0 means none yet).
//     Wait for pause.ack to exist before assuming the worker is quiescent.
//   * Resume: remove "pause.request". The worker removes "pause.ack" BEFORE it
//     resumes capturing. Removing pause.ack yourself is not required and must
//     not be used as a resume signal.
//   * Cleanup: on worker shutdown pause.ack is also removed. I/O failures while
//     writing/removing ack keep the worker safely paused (or skip pause) rather
//     than crashing or resuming with a stale ack.
inline constexpr const char* kPauseRequestFilename = "pause.request";
inline constexpr const char* kPauseAckFilename = "pause.ack";

// Returns true only for the exact opt-in text "1"; null, empty, whitespace,
// "true", "01" and all other values disable pause handling.
inline bool ParseAllowPause(const char* value) {
  return value != nullptr && std::strcmp(value, "1") == 0;
}

inline std::string FormatPauseAck(uint64_t next_frame_index) {
  return "paused next_frame=" + std::to_string(next_frame_index) + "\n";
}

// True only when pause.request exists. Any filesystem error is treated as "not
// requested" so a broken sentinel cannot wedge capture.
inline bool PauseRequested(const std::filesystem::path& directory) {
  std::error_code error;
  const bool present = std::filesystem::exists(directory / kPauseRequestFilename, error);
  return !error && present;
}

// Parses RESTREET_CAPTURE_INTERVAL_MS. Returns false when `value` is null (the
// variable is unset), so the caller keeps the fixed schedule. When it is set,
// continuous mode is on and `out_interval_ms` receives a clamped 250..10000
// interval; empty or non-numeric text falls back to the default. No exceptions:
// the text is parsed with strtol and rejects trailing junk.
inline bool ParseCaptureIntervalMs(const char* value, int* out_interval_ms) {
  if (value == nullptr) {
    return false;
  }
  int interval = kDefaultCaptureIntervalMs;
  if (value[0] != '\0') {
    char* end = nullptr;
    errno = 0;
    const long parsed = std::strtol(value, &end, 10);
    if (end != value && *end == '\0' && errno == 0) {
      // Compare and clamp in `long` so a huge value never overflows the int cast.
      if (parsed < kMinCaptureIntervalMs) {
        interval = kMinCaptureIntervalMs;
      } else if (parsed > kMaxCaptureIntervalMs) {
        interval = kMaxCaptureIntervalMs;
      } else {
        interval = static_cast<int>(parsed);
      }
    }
  }
  *out_interval_ms = interval;
  return true;
}

// Writes `data` to `target` by first writing a sibling temp file and then
// renaming it over the target. A concurrent reader therefore always sees a whole
// file - the previous frame or the new one - never a half-written one. Returns
// false and removes the temp file on any IO error.
inline bool AtomicWriteFile(const std::filesystem::path& target, const uint8_t* data, size_t size) {
  std::filesystem::path temp = target;
  temp += ".tmp";
  {
    std::ofstream file(temp, std::ios::binary | std::ios::trunc);
    if (!file) {
      return false;
    }
    file.write(reinterpret_cast<const char*>(data), static_cast<std::streamsize>(size));
    file.flush();
    if (!file.good()) {
      file.close();
      std::error_code ignored;
      std::filesystem::remove(temp, ignored);
      return false;
    }
  }
  std::error_code error;
  std::filesystem::rename(temp, target, error);
  if (error) {
    std::error_code ignored;
    std::filesystem::remove(temp, ignored);
    return false;
  }
  return true;
}

inline bool AtomicWriteFile(const std::filesystem::path& target, const std::vector<uint8_t>& bytes) {
  return AtomicWriteFile(target, bytes.data(), bytes.size());
}

inline bool AtomicWriteText(const std::filesystem::path& target, const std::string& text) {
  return AtomicWriteFile(target, reinterpret_cast<const uint8_t*>(text.data()), text.size());
}

// Atomically replaces pause.ack with the quiescent acknowledgement. Returns
// false (leaving no partial ack) on any I/O error; the caller stays paused and
// retries while pause.request remains.
inline bool PublishPauseAck(const std::filesystem::path& directory,
                            uint64_t next_frame_index) {
  return AtomicWriteText(directory / kPauseAckFilename,
                         FormatPauseAck(next_frame_index));
}

// Removes pause.ack. Returns true when the ack is gone, including when it was
// already absent; a remaining/unremovable file is reported as false so the
// worker refuses to resume with a stale ack.
inline bool RemovePauseAck(const std::filesystem::path& directory) {
  const std::filesystem::path ack = directory / kPauseAckFilename;
  std::error_code remove_error;
  std::filesystem::remove(ack, remove_error);
  if (!remove_error) {
    return true;
  }
  std::error_code status_error;
  const std::filesystem::file_status status =
      std::filesystem::symlink_status(ack, status_error);
  if (!status_error && !std::filesystem::exists(status)) {
    return true;
  }
  return status_error == std::make_error_code(std::errc::no_such_file_or_directory) &&
         !std::filesystem::exists(status);
}

// R8G8B8X8 image as documented for rex::ui::RawImage: tightly packed RGBA/X
// pixels, but only the last row is required to reach the stride.
struct ImageView {
  uint32_t width = 0;
  uint32_t height = 0;
  size_t stride = 0;
  const uint8_t* data = nullptr;
  size_t data_size = 0;
};

enum class Validation {
  kOk,
  kEmpty,      // no image, zero size, or no backing data
  kBadStride,  // stride smaller than one tightly packed row
  kTruncated,  // fewer bytes than the last row requires
};

inline const char* ValidationName(Validation validation) {
  switch (validation) {
    case Validation::kOk:
      return "ok";
    case Validation::kEmpty:
      return "empty";
    case Validation::kBadStride:
      return "bad_stride";
    case Validation::kTruncated:
      return "truncated";
  }
  return "unknown";
}

// Rejects a RawImage that would read out of bounds or produce a zero-length
// frame, so a failed readback reports clearly instead of fabricating an image.
inline Validation ValidateImage(const ImageView& image) {
  if (image.data == nullptr || image.width == 0 || image.height == 0) {
    return Validation::kEmpty;
  }
  if (size_t(image.width) > std::numeric_limits<size_t>::max() / 4) {
    return Validation::kBadStride;
  }
  const size_t row_bytes = size_t(image.width) * 4;
  if (image.stride < row_bytes) {
    return Validation::kBadStride;
  }
  // Guard (height - 1) * stride + row_bytes against size_t overflow.
  const size_t max_size = std::numeric_limits<size_t>::max();
  if (size_t(image.height - 1) > (max_size - row_bytes) / image.stride) {
    return Validation::kTruncated;
  }
  const size_t needed = size_t(image.height - 1) * image.stride + row_bytes;
  if (image.data_size < needed) {
    return Validation::kTruncated;
  }
  return Validation::kOk;
}

struct Stats {
  uint64_t total_pixels = 0;
  uint64_t non_black_pixels = 0;
  uint8_t max_channel = 0;
  // FNV-1a over the RGB bytes only, so identical frames (including the X padding
  // byte, which the backend leaves undefined) hash the same.
  uint64_t fnv1a = 0xcbf29ce484222325ull;
};

namespace detail {

inline constexpr uint64_t kFnvOffsetBasis = 0xcbf29ce484222325ull;
inline constexpr uint64_t kFnvPrime = 1099511628211ull;

inline size_t FormatPpmHeader(const ImageView& image, char* header, size_t capacity) {
  const int written = std::snprintf(
      header, capacity, "P6\n%llu %llu\n255\n", static_cast<unsigned long long>(image.width),
      static_cast<unsigned long long>(image.height));
  return written > 0 ? static_cast<size_t>(written) : 0;
}

inline uint64_t HashBytes(const uint8_t* bytes, size_t count, uint64_t hash) {
  size_t i = 0;
  for (; count - i >= 8; i += 8) {
    hash = (hash ^ bytes[i + 0]) * kFnvPrime;
    hash = (hash ^ bytes[i + 1]) * kFnvPrime;
    hash = (hash ^ bytes[i + 2]) * kFnvPrime;
    hash = (hash ^ bytes[i + 3]) * kFnvPrime;
    hash = (hash ^ bytes[i + 4]) * kFnvPrime;
    hash = (hash ^ bytes[i + 5]) * kFnvPrime;
    hash = (hash ^ bytes[i + 6]) * kFnvPrime;
    hash = (hash ^ bytes[i + 7]) * kFnvPrime;
  }
  for (; i < count; ++i) {
    hash = (hash ^ bytes[i]) * kFnvPrime;
  }
  return hash;
}

inline Stats ComputeStatsScalar(const ImageView& image) {
  Stats stats;
  stats.total_pixels = uint64_t(image.width) * image.height;
  uint64_t non_black = 0;
  uint8_t max_channel = 0;
  uint64_t fnv1a = kFnvOffsetBasis;
  for (uint32_t y = 0; y < image.height; ++y) {
    const uint8_t* row = image.data + size_t(y) * image.stride;
    for (uint32_t x = 0; x < image.width; ++x) {
      const uint8_t* pixel = row + size_t(x) * 4;
      const uint8_t red = pixel[0];
      const uint8_t green = pixel[1];
      const uint8_t blue = pixel[2];
      non_black += ((red | green | blue) != 0);
      max_channel = std::max(max_channel, std::max(red, std::max(green, blue)));
      fnv1a = (fnv1a ^ red) * kFnvPrime;
      fnv1a = (fnv1a ^ green) * kFnvPrime;
      fnv1a = (fnv1a ^ blue) * kFnvPrime;
    }
  }
  stats.non_black_pixels = non_black;
  stats.max_channel = max_channel;
  stats.fnv1a = fnv1a;
  return stats;
}

inline bool SerializePpmAndComputeStatsScalar(const ImageView& image, std::vector<uint8_t>& out,
                                              Stats* out_stats) {
  if (ValidateImage(image) != Validation::kOk) {
    return false;
  }
  char header[64];
  const size_t header_size = FormatPpmHeader(image, header, sizeof(header));
  const size_t row_bytes = size_t(image.width) * 3;
  out.resize(header_size + row_bytes * image.height);
  uint8_t* dst = out.data();
  std::memcpy(dst, header, header_size);

  uint64_t non_black = 0;
  uint8_t max_channel = 0;
  uint64_t fnv1a = kFnvOffsetBasis;
  uint8_t* dst_row = dst + header_size;
  for (uint32_t y = 0; y < image.height; ++y) {
    const uint8_t* row = image.data + size_t(y) * image.stride;
    for (uint32_t x = 0; x < image.width; ++x) {
      const uint8_t* pixel = row + size_t(x) * 4;
      const uint8_t red = pixel[0];
      const uint8_t green = pixel[1];
      const uint8_t blue = pixel[2];
      uint8_t* dst_pixel = dst_row + size_t(x) * 3;
      dst_pixel[0] = red;
      dst_pixel[1] = green;
      dst_pixel[2] = blue;
      if (out_stats != nullptr) {
        non_black += ((red | green | blue) != 0);
        max_channel = std::max(max_channel, std::max(red, std::max(green, blue)));
      }
    }
    if (out_stats != nullptr) {
      fnv1a = HashBytes(dst_row, row_bytes, fnv1a);
    }
    dst_row += row_bytes;
  }
  if (out_stats != nullptr) {
    Stats stats;
    stats.total_pixels = uint64_t(image.width) * image.height;
    stats.non_black_pixels = non_black;
    stats.max_channel = max_channel;
    stats.fnv1a = fnv1a;
    *out_stats = stats;
  }
  return true;
}

inline void PackRgbRows(const ImageView& image, uint8_t* dst) {
  const size_t row_bytes = size_t(image.width) * 3;
  for (uint32_t y = 0; y < image.height; ++y) {
    const uint8_t* row = image.data + size_t(y) * image.stride;
    uint8_t* dst_row = dst + size_t(y) * row_bytes;
    uint32_t x = 0;
#if defined(__ARM_NEON) || defined(__aarch64__)
    for (; image.width - x >= 16; x += 16) {
      const uint8x16x4_t rgba = vld4q_u8(row + size_t(x) * 4);
      uint8x16x3_t rgb;
      rgb.val[0] = rgba.val[0];
      rgb.val[1] = rgba.val[1];
      rgb.val[2] = rgba.val[2];
      vst3q_u8(dst_row + size_t(x) * 3, rgb);
    }
#endif
    for (; x < image.width; ++x) {
      const uint8_t* pixel = row + size_t(x) * 4;
      uint8_t* dst_pixel = dst_row + size_t(x) * 3;
      dst_pixel[0] = pixel[0];
      dst_pixel[1] = pixel[1];
      dst_pixel[2] = pixel[2];
    }
  }
}

}  // namespace detail

inline Stats ComputeStats(const ImageView& image) {
  return detail::ComputeStatsScalar(image);
}

// Writes a binary PPM (P6) of the RGB bytes into out and returns true. The X
// byte is dropped and row padding is not copied. Returns false, leaving out
// untouched, when the image does not validate. Reuses out's existing capacity.
inline bool SerializePpm(const ImageView& image, std::vector<uint8_t>& out) {
  if (ValidateImage(image) != Validation::kOk) {
    return false;
  }
  char header[64];
  const size_t header_size = detail::FormatPpmHeader(image, header, sizeof(header));
  const size_t row_bytes = size_t(image.width) * 3;
  out.resize(header_size + row_bytes * image.height);
  uint8_t* dst = out.data();
  std::memcpy(dst, header, header_size);
  detail::PackRgbRows(image, dst + header_size);
  return true;
}

// Fused PPM serialization and statistics in a single pass. Leaves both out and
// *out_stats untouched when the image does not validate.
inline bool SerializePpmAndComputeStats(const ImageView& image, std::vector<uint8_t>& out,
                                        Stats* out_stats) {
  if (ValidateImage(image) != Validation::kOk) {
    return false;
  }
  if (out_stats == nullptr) {
    return SerializePpm(image, out);
  }
#if !(defined(__ARM_NEON) || defined(__aarch64__))
  return detail::SerializePpmAndComputeStatsScalar(image, out, out_stats);
#else
  char header[64];
  const size_t header_size = detail::FormatPpmHeader(image, header, sizeof(header));
  const size_t row_bytes = size_t(image.width) * 3;
  const size_t payload_bytes = row_bytes * image.height;
  out.resize(header_size + payload_bytes);
  uint8_t* dst = out.data();
  std::memcpy(dst, header, header_size);

  uint64_t non_black = 0;
  uint8_t scalar_max = 0;
  uint64_t fnv1a = detail::kFnvOffsetBasis;
  uint8x16_t max_vec = vdupq_n_u8(0);
  uint8x16_t nonblack_vec = vdupq_n_u8(0);
  const uint8x16_t zero = vdupq_n_u8(0);
  uint32_t chunk_iters = 0;
  uint8_t* dst_row = dst + header_size;

  for (uint32_t y = 0; y < image.height; ++y) {
    const uint8_t* row = image.data + size_t(y) * image.stride;
    uint32_t x = 0;
    for (; image.width - x >= 16; x += 16) {
      const uint8x16x4_t rgba = vld4q_u8(row + size_t(x) * 4);
      const uint8x16_t red = rgba.val[0];
      const uint8x16_t green = rgba.val[1];
      const uint8x16_t blue = rgba.val[2];
      uint8x16x3_t rgb;
      rgb.val[0] = red;
      rgb.val[1] = green;
      rgb.val[2] = blue;
      vst3q_u8(dst_row + size_t(x) * 3, rgb);
      max_vec = vmaxq_u8(max_vec, vmaxq_u8(red, vmaxq_u8(green, blue)));
      // vcgtq_u8 yields 0xFF (-1) for non-black lanes and 0x00 for black lanes,
      // so subtracting adds +1 per non-black pixel in a single instruction.
      const uint8x16_t nonzero = vcgtq_u8(vorrq_u8(red, vorrq_u8(green, blue)), zero);
      nonblack_vec = vsubq_u8(nonblack_vec, nonzero);
      ++chunk_iters;
      // Keep each 8-bit lane at or below 128 so vaddlvq_u8 cannot overflow.
      if (chunk_iters == 128) {
        non_black += vaddlvq_u8(nonblack_vec);
        nonblack_vec = zero;
        chunk_iters = 0;
      }
    }
    for (; x < image.width; ++x) {
      const uint8_t* pixel = row + size_t(x) * 4;
      const uint8_t red = pixel[0];
      const uint8_t green = pixel[1];
      const uint8_t blue = pixel[2];
      uint8_t* dst_pixel = dst_row + size_t(x) * 3;
      dst_pixel[0] = red;
      dst_pixel[1] = green;
      dst_pixel[2] = blue;
      non_black += ((red | green | blue) != 0);
      scalar_max = std::max(scalar_max, std::max(red, std::max(green, blue)));
    }
    fnv1a = detail::HashBytes(dst_row, row_bytes, fnv1a);
    dst_row += row_bytes;
  }
  if (chunk_iters != 0) {
    non_black += vaddlvq_u8(nonblack_vec);
  }
  const uint8_t vector_max = vmaxvq_u8(max_vec);
  Stats stats;
  stats.total_pixels = uint64_t(image.width) * image.height;
  stats.non_black_pixels = non_black;
  stats.max_channel = std::max(scalar_max, vector_max);
  stats.fnv1a = fnv1a;
  *out_stats = stats;
  return true;
#endif
}

}  // namespace restreet::frame_capture
