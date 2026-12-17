// Convert one captured P6 PPM frame to RGB PNG and compute the same stats as
// scripts/verify-macos-capture.py. Output is written to the path given by the
// caller (normally a temp file renamed into place by Python). Read-only on
// the PPM; no input file is modified.
//
// Usage: observe_frame <latest.ppm> <temp.png>
// Prints one JSON object on stdout when the image is valid.

#include <zlib.h>

#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <string>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <vector>

namespace {

constexpr uint64_t kMaxDimension = 16384;
constexpr uint64_t kMaxImageBytes = 256ULL * 1024 * 1024;
constexpr uint64_t kFnvOffset = 14695981039346656037ULL;
constexpr uint64_t kFnvPrime = 1099511628211ULL;

int Fail(const char* detail) {
  std::fprintf(stderr, "%s\n", detail);
  return 2;
}

void AppendU32(std::vector<uint8_t>& out, uint32_t value) {
  out.push_back(static_cast<uint8_t>(value >> 24));
  out.push_back(static_cast<uint8_t>(value >> 16));
  out.push_back(static_cast<uint8_t>(value >> 8));
  out.push_back(static_cast<uint8_t>(value));
}

void AppendChunk(std::vector<uint8_t>& out, const char type[4],
                 const uint8_t* data, size_t length) {
  AppendU32(out, static_cast<uint32_t>(length));
  const size_t crc_start = out.size();
  out.insert(out.end(), type, type + 4);
  if (length != 0) {
    out.insert(out.end(), data, data + length);
  }
  const uLong crc = crc32(crc32(0L, Z_NULL, 0), out.data() + crc_start,
                          static_cast<uInt>(length + 4));
  AppendU32(out, static_cast<uint32_t>(crc));
}

bool WriteAll(int fd, const uint8_t* data, size_t size) {
  size_t written = 0;
  while (written < size) {
    const ssize_t n = write(fd, data + written, size - written);
    if (n < 0) {
      if (errno == EINTR) {
        continue;
      }
      return false;
    }
    written += static_cast<size_t>(n);
  }
  return true;
}

}  // namespace

int main(int argc, char** argv) {
  if (argc != 3) {
    return Fail("usage");
  }

  int fd = open(argv[1], O_RDONLY);
  if (fd < 0) {
    return Fail(errno == ENOENT ? "missing" : "unreadable");
  }
  struct stat info;
  if (fstat(fd, &info) != 0) {
    close(fd);
    return Fail("unreadable");
  }
  if (!S_ISREG(info.st_mode)) {
    close(fd);
    return Fail("not_regular");
  }
  if (info.st_size <= 0 || static_cast<uint64_t>(info.st_size) > kMaxImageBytes) {
    close(fd);
    return Fail("too_large");
  }
  const size_t size = static_cast<size_t>(info.st_size);
  void* mapped = mmap(nullptr, size, PROT_READ, MAP_PRIVATE, fd, 0);
  close(fd);
  if (mapped == MAP_FAILED) {
    return Fail("unreadable");
  }
  const uint8_t* bytes = static_cast<const uint8_t*>(mapped);

  size_t pos = 0;
  auto reject_header = [&](const char* detail) {
    munmap(mapped, size);
    return Fail(detail);
  };
  if (size < 11 || bytes[0] != 'P' || bytes[1] != '6' || bytes[2] != '\n') {
    return reject_header("bad_ppm_header");
  }
  pos = 3;
  auto parse_dimension = [&](uint64_t& value) -> bool {
    if (pos >= size || bytes[pos] < '1' || bytes[pos] > '9') {
      return false;
    }
    value = 0;
    size_t digits = 0;
    while (pos < size && bytes[pos] >= '0' && bytes[pos] <= '9') {
      if (++digits > 5) {
        return false;
      }
      value = value * 10 + static_cast<uint64_t>(bytes[pos] - '0');
      if (value > kMaxDimension) {
        return false;
      }
      ++pos;
    }
    return true;
  };
  uint64_t width = 0;
  uint64_t height = 0;
  if (!parse_dimension(width)) {
    return reject_header("bad_ppm_header");
  }
  if (pos >= size || bytes[pos] != ' ') {
    return reject_header("bad_ppm_header");
  }
  ++pos;
  if (!parse_dimension(height)) {
    return reject_header("bad_ppm_header");
  }
  if (pos + 4 > size || bytes[pos] != '\n' || bytes[pos + 1] != '2' ||
      bytes[pos + 2] != '5' || bytes[pos + 3] != '5' || pos + 4 >= size ||
      bytes[pos + 4] != '\n') {
    return reject_header("bad_ppm_header");
  }
  pos += 5;
  const uint64_t row_bytes_u64 = width * 3;
  const uint64_t expected_u64 = row_bytes_u64 * height;
  if (expected_u64 > kMaxImageBytes ||
      expected_u64 != static_cast<uint64_t>(size - pos)) {
    return reject_header("ppm_size_mismatch");
  }
  const uint8_t* payload = bytes + pos;
  const size_t row_bytes = static_cast<size_t>(row_bytes_u64);
  const size_t payload_size = static_cast<size_t>(expected_u64);

  uint64_t nonblack = 0;
  unsigned max_channel = 0;
  uint64_t fnv = kFnvOffset;
  for (size_t offset = 0; offset < payload_size; offset += 3) {
    const uint8_t red = payload[offset];
    const uint8_t green = payload[offset + 1];
    const uint8_t blue = payload[offset + 2];
    if (red != 0 || green != 0 || blue != 0) {
      ++nonblack;
    }
    if (red > max_channel) {
      max_channel = red;
    }
    if (green > max_channel) {
      max_channel = green;
    }
    if (blue > max_channel) {
      max_channel = blue;
    }
    fnv = (fnv ^ red) * kFnvPrime;
    fnv = (fnv ^ green) * kFnvPrime;
    fnv = (fnv ^ blue) * kFnvPrime;
  }

  std::vector<uint8_t> filtered((row_bytes + 1) * static_cast<size_t>(height));
  uint8_t* destination = filtered.data();
  for (size_t row = 0; row < static_cast<size_t>(height); ++row) {
    *destination++ = 0;
    std::memcpy(destination, payload + row * row_bytes, row_bytes);
    destination += row_bytes;
  }

  uLongf compressed_size = compressBound(static_cast<uLong>(filtered.size()));
  std::vector<uint8_t> compressed(compressed_size);
  if (compress2(compressed.data(), &compressed_size, filtered.data(),
                static_cast<uLong>(filtered.size()), 1) != Z_OK) {
    munmap(mapped, size);
    return Fail("encode_failed");
  }
  compressed.resize(compressed_size);
  munmap(mapped, size);

  std::vector<uint8_t> png;
  png.reserve(64 + compressed.size());
  static const uint8_t kSignature[8] = {137, 80, 78, 71, 13, 10, 26, 10};
  png.insert(png.end(), kSignature, kSignature + 8);
  uint8_t ihdr[13];
  ihdr[0] = static_cast<uint8_t>(width >> 24);
  ihdr[1] = static_cast<uint8_t>(width >> 16);
  ihdr[2] = static_cast<uint8_t>(width >> 8);
  ihdr[3] = static_cast<uint8_t>(width);
  ihdr[4] = static_cast<uint8_t>(height >> 24);
  ihdr[5] = static_cast<uint8_t>(height >> 16);
  ihdr[6] = static_cast<uint8_t>(height >> 8);
  ihdr[7] = static_cast<uint8_t>(height);
  ihdr[8] = 8;
  ihdr[9] = 2;
  ihdr[10] = 0;
  ihdr[11] = 0;
  ihdr[12] = 0;
  AppendChunk(png, "IHDR", ihdr, sizeof(ihdr));
  AppendChunk(png, "IDAT", compressed.data(), compressed.size());
  AppendChunk(png, "IEND", nullptr, 0);

  const int out = open(argv[2], O_WRONLY | O_CREAT | O_TRUNC, 0600);
  if (out < 0) {
    return Fail("output_open_failed");
  }
  const bool wrote = WriteAll(out, png.data(), png.size());
  const bool closed = close(out) == 0;
  if (!wrote || !closed) {
    return Fail("output_write_failed");
  }

  std::printf(
      "{\"width\":%llu,\"height\":%llu,\"nonblack\":%llu,\"max_channel\":%u,"
      "\"checksum\":\"%llx\"}\n",
      static_cast<unsigned long long>(width),
      static_cast<unsigned long long>(height),
      static_cast<unsigned long long>(nonblack), max_channel,
      static_cast<unsigned long long>(fnv));
  return 0;
}
