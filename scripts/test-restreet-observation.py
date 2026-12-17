#!/usr/bin/env python3
"""Headless synthetic tests for scripts/restreet_env/observation.py.

Creates disposable capture directories in the system temp directory. No game,
SDK, network, GUI or repository build output is used.
"""

import json
import os
import stat
import struct
import sys
import tempfile
import threading
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from restreet_env import observation  # noqa: E402

WIDTH = 4
HEIGHT = 3
INTERVAL_MS = 250
FNV_OFFSET = 0xCBF29CE484222325
FNV_PRIME = 1099511628211
MASK64 = (1 << 64) - 1
failures = []


def check(condition, message):
    if not condition:
        failures.append(message)
        print("FAIL " + message)


def fnv1a(data):
    value = FNV_OFFSET
    for byte in data:
        value = ((value ^ byte) * FNV_PRIME) & MASK64
    return value


def frame_rgb(frame, width=WIDTH, height=HEIGHT, mode="changing"):
    pixels = bytearray()
    for index in range(width * height):
        if mode == "blank":
            red = green = blue = 0
        else:
            red = 20 + ((frame * 37 + index * 13) % 200)
            green = 30 + ((frame * 17 + index * 29) % 180)
            blue = 50 + ((frame * 53 + index * 7) % 150)
        pixels.extend((red & 255, green & 255, blue & 255))
    return bytes(pixels)


def ppm_bytes(rgb, width=WIDTH, height=HEIGHT):
    return f"P6\n{width} {height}\n255\n".encode("ascii") + rgb


def metadata_line(frame, rgb, previous_checksum=None, *, width=WIDTH, height=HEIGHT,
                  interval_ms=INTERVAL_MS, nonblack=None, max_channel=None,
                  checksum=None, new_frame=None, elapsed=None, timestamp=None,
                  result="ok"):
    stride = width * 4
    if nonblack is None:
        nonblack = sum(1 for offset in range(0, len(rgb), 3)
                       if rgb[offset] or rgb[offset + 1] or rgb[offset + 2])
    if max_channel is None:
        max_channel = max(rgb) if rgb else 0
    if checksum is None:
        checksum = fnv1a(rgb)
    if new_frame is None:
        new_frame = previous_checksum is None or checksum != previous_checksum
    if elapsed is None:
        elapsed = 0.250 + frame * 0.250
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if result != "ok":
        return (
            f"frame={frame} elapsed={elapsed:.3f}s timestamp={timestamp} "
            f"interval_ms={interval_ms} result={result}\n"
        ).encode("ascii")
    return (
        f"frame={frame} elapsed={elapsed:.3f}s timestamp={timestamp} "
        f"interval_ms={interval_ms} result=ok width={width} height={height} "
        f"stride={stride} data_bytes={height * stride} nonblack={nonblack}/{width * height} "
        f"max_channel={max_channel} checksum={checksum:x} "
        f"new_frame={'yes' if new_frame else 'no'} file=latest.ppm\n"
    ).encode("ascii")


def write_atomic(path, data):
    temp = path.with_name("." + path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    with open(temp, "wb") as handle:
        handle.write(data)
        handle.flush()
    os.replace(temp, path)


class Capture:
    def __init__(self, directory, interval_ms=INTERVAL_MS, session=True):
        self.directory = Path(directory)
        self.interval_ms = interval_ms
        if session:
            header = (
                "# ReStreet guest frame capture pid=4242 started=2026-01-01T00:00:00Z "
                f"mode=continuous interval_ms={interval_ms} target=latest.ppm "
                "source=presenter::CaptureGuestOutput\n"
            )
            (self.directory / "capture-metadata.txt").write_text(header)
        self.previous = None

    def publish(self, frame, rgb=None, *, write_image=True, **kwargs):
        width = kwargs.get("width", WIDTH)
        height = kwargs.get("height", HEIGHT)
        if rgb is None:
            rgb = frame_rgb(frame, width, height)
        if write_image:
            write_atomic(self.directory / "latest.ppm", ppm_bytes(rgb, width, height))
        meta = metadata_line(frame, rgb, self.previous, interval_ms=self.interval_ms, **kwargs)
        write_atomic(self.directory / "latest-frame.txt", meta)
        self.previous = fnv1a(rgb)
        return meta

    def fail(self, frame, result):
        meta = metadata_line(frame, b"", result=result, interval_ms=self.interval_ms)
        write_atomic(self.directory / "latest-frame.txt", meta)


def decode_png(path):
    data = Path(path).read_bytes()
    check(data[:8] == b"\x89PNG\r\n\x1a\n", "png signature")
    pos = 8
    chunks = []
    while pos < len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        payload = data[pos + 8:pos + 8 + length]
        crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
        check(crc == (zlib.crc32(kind + payload) & 0xFFFFFFFF), "png chunk crc")
        chunks.append((kind, payload))
        pos += 12 + length
    check(chunks and chunks[0][0] == b"IHDR" and chunks[-1][0] == b"IEND", "png structure")
    width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", chunks[0][1])
    check((depth, color, interlace) == (8, 2, 0), "png rgb8 format")
    compressed = b"".join(payload for kind, payload in chunks if kind == b"IDAT")
    filtered = zlib.decompress(compressed)
    row_bytes = width * 3
    check(len(filtered) == (row_bytes + 1) * height, "png raw size")
    pixels = bytearray()
    for row in range(height):
        start = row * (row_bytes + 1)
        check(filtered[start] == 0, "png filter byte")
        pixels.extend(filtered[start + 1:start + 1 + row_bytes])
    return width, height, bytes(pixels)


def check_success(result, frame, rgb, width=WIDTH, height=HEIGHT):
    check(result.get("ok") is True, f"success ok frame {frame}: {result}")
    check(result.get("frame") == frame, f"success frame {frame}: {result}")
    check(result.get("width") == width and result.get("height") == height, "success dimensions")
    check(result.get("checksum") == f"{fnv1a(rgb):x}", "success checksum")
    check(isinstance(result.get("elapsed"), float) and result["elapsed"] >= 0, "success elapsed")
    image_path = result.get("image_path")
    check(isinstance(image_path, str) and os.path.isabs(image_path) and image_path.endswith(".png"),
          "success absolute image_path")
    check(isinstance(image_path, str) and Path(image_path).is_file(), "success png exists")
    if not isinstance(image_path, str) or not Path(image_path).is_file():
        return
    check(stat.S_IMODE(Path(image_path).stat().st_mode) == 0o600, "png mode 0600")
    png_width, png_height, pixels = decode_png(image_path)
    check((png_width, png_height) == (width, height), "png dimensions")
    check(pixels == rgb, "png pixels match ppm")
    check(json.loads(json.dumps(result)) == result, "result json serialisable")


def expect_failure(result, category, detail=None):
    check(result.get("ok") is False, f"failure ok false: {result}")
    check(result.get("elapsed", -1) >= 0, "failure elapsed")
    check(result.get("image_path") is None, "failure has no image_path")
    check(result.get("error") == category, f"failure error {category}: {result}")
    if detail is not None:
        check(result.get("detail") == detail, f"failure detail {detail}: {result}")


def test_basic_and_bounded_disk(root):
    directory = Path(root) / "basic"
    directory.mkdir()
    capture = Capture(directory)
    rgb1 = frame_rgb(1)
    capture.publish(1, rgb1, elapsed=1.25)
    capture_files = [directory / name for name in ("latest.ppm", "latest-frame.txt", "capture-metadata.txt")]
    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in capture_files]

    result = observation.observe(directory, after=0, timeout=0.5)
    check_success(result, 1, rgb1)
    check(result.get("capture_elapsed") == 1.25, "capture_elapsed from metadata")
    png = Path(result["image_path"])
    check(png.name == observation.OUTPUT_NAME and png.parent == directory.resolve(), "png in session")
    first_inode = png.stat().st_ino

    after = [(p.read_bytes(), p.stat().st_mtime_ns) for p in capture_files]
    check(before == after, "input captures unmodified")

    rgb2 = frame_rgb(2)
    capture.publish(2, rgb2)
    before2 = [(p.read_bytes(), p.stat().st_mtime_ns) for p in capture_files]
    result2 = observation.observe(directory, after=1, timeout=0.5)
    check_success(result2, 2, rgb2)
    check(Path(result2["image_path"]) == png, "single overwritten png path")
    check(png.stat().st_ino != first_inode or decode_png(png)[2] == rgb2, "png replaced")
    pngs = [p.name for p in directory.iterdir() if p.suffix == ".png"]
    temps = [p.name for p in directory.iterdir() if ".tmp" in p.name]
    check(pngs == [observation.OUTPUT_NAME], f"one png only: {pngs}")
    check(temps == [], f"no temp leftovers: {temps}")
    after2 = [(p.read_bytes(), p.stat().st_mtime_ns) for p in capture_files]
    check(before2 == after2, "input captures still unmodified")

    # Frame must be strictly newer than `after`.
    check(observation.observe(directory, after=2, timeout=0.12)["error"] == "stale_capture",
          "frame <= after rejected")
    # Frame present before `after` is also not accepted.
    result3 = observation.observe(directory, after=-1, timeout=0.5)
    check(result3["ok"] is True and result3["frame"] == 2, "after=-1 accepts frame 0+")


def test_poll_fresh_frame(root):
    directory = Path(root) / "poll"
    directory.mkdir()
    capture = Capture(directory)
    old_rgb = frame_rgb(3)
    capture.publish(3, old_rgb)

    def writer():
        time.sleep(0.12)
        capture.publish(4, frame_rgb(4))

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    result = observation.observe(directory, after=3, timeout=1.5)
    thread.join()
    check_success(result, 4, frame_rgb(4))
    check(result["elapsed"] < 1.5, "poll returned before deadline")


def test_failure_states(root):
    directory = Path(root) / "failures"
    directory.mkdir()
    capture = Capture(directory)
    rgb = frame_rgb(1)
    capture.publish(1, rgb)

    capture.fail(2, "no_guest_output")
    result = observation.observe(directory, timeout=0.12)
    expect_failure(result, "capture_failed", "no_guest_output")

    capture.fail(3, "write_failed")
    expect_failure(observation.observe(directory, timeout=0.12), "capture_failed", "write_failed")

    # Nonblack metadata with all-black pixels.
    blank = frame_rgb(1, mode="blank")
    capture.publish(4, blank, write_image=True)
    expect_failure(observation.observe(directory, timeout=0.12), "blank_output", "all_black")

    # Torn pair: metadata for frame 6 with frame 5 image still in place.
    rgb5 = frame_rgb(5)
    capture.publish(5, rgb5)
    capture.publish(6, frame_rgb(6), write_image=False)
    expect_failure(observation.observe(directory, timeout=0.12), "torn_pair")

    # Malformed metadata and missing image.
    (directory / "latest-frame.txt").write_bytes(b"garbage\n")
    expect_failure(observation.observe(directory, timeout=0.12), "malformed_metadata")
    capture.publish(7, frame_rgb(7))
    (directory / "latest.ppm").unlink()
    expect_failure(observation.observe(directory, timeout=0.12), "malformed_image", "missing_image")

    # Fixed-mode session metadata is not a continuous stream.
    directory2 = Path(root) / "fixed"
    directory2.mkdir()
    fixed = Capture(directory2, session=False)
    (directory2 / "capture-metadata.txt").write_text(
        "# ReStreet guest frame capture pid=1 started=2026-01-01T00:00:00Z "
        "mode=fixed interval_ms=0 target=latest.ppm source=presenter::CaptureGuestOutput\n")
    fixed.publish(1, frame_rgb(1))
    expect_failure(observation.observe(directory2, timeout=0.12), "malformed_session")

    missing = observation.observe(Path(root) / "does-not-exist")
    expect_failure(missing, "missing_directory")
    expect_failure(observation.observe(directory, timeout=-1), "bad_arguments", "timeout")
    expect_failure(observation.observe(directory, after="1"), "bad_arguments", "after")


def test_stale_ages(root):
    directory = Path(root) / "stale"
    directory.mkdir()
    capture = Capture(directory)
    capture.publish(1, frame_rgb(1))
    old = time.time() - 60
    for name in ("latest-frame.txt", "latest.ppm"):
        path = directory / name
        os.utime(path, (old, old))
    result = observation.observe(directory, timeout=0.15)
    expect_failure(result, "stale_capture")
    check(result["detail"] in ("metadata_stale", "image_stale"), "stale detail")

    # Fresh metadata but old image is also rejected.
    stale_image = Path(root) / "stale-image"
    stale_image.mkdir()
    capture2 = Capture(stale_image)
    capture2.publish(1, frame_rgb(1))
    path = capture2.directory / "latest.ppm"
    os.utime(path, (old, old))
    expect_failure(observation.observe(capture2.directory, timeout=0.15), "stale_capture", "image_stale")

    # Future mtime beyond skew is rejected rather than treated as fresh.
    future_image = Path(root) / "future-image"
    future_image.mkdir()
    capture3 = Capture(future_image)
    capture3.publish(1, frame_rgb(1))
    future = time.time() + 60
    os.utime(capture3.directory / "latest.ppm", (future, future))
    expect_failure(observation.observe(capture3.directory, timeout=0.15), "stale_capture", "image_future")


def test_races(root):
    directory = Path(root) / "race"
    directory.mkdir()
    capture = Capture(directory)
    capture.publish(1, frame_rgb(1))
    stop = threading.Event()
    errors = []

    def writer():
        frame = 2
        while not stop.is_set():
            try:
                capture.publish(frame, frame_rgb(frame))
            except OSError as exc:
                errors.append(exc)
                return
            frame += 1
            time.sleep(0.02)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        last = 1
        successes = 0
        attempts = 0
        failure = None
        while successes < 8 and attempts < 50:
            attempts += 1
            result = observation.observe(directory, after=last, timeout=1.0)
            if not result["ok"]:
                failure = result
                break
            successes += 1
            last = result["frame"]
            rgb = frame_rgb(last)
            check_success(result, last, rgb)
            time.sleep(0.002)
        check(successes >= 8, f"race observes succeeded: {successes} failure={failure}")
        check(not errors, f"race writer errors: {errors}")
    finally:
        stop.set()
        thread.join(timeout=2.0)
    leftovers = [p.name for p in directory.iterdir() if ".tmp" in p.name]
    check(leftovers == [], f"race no temp leftovers: {leftovers}")


def test_native_fallback_720p(root):
    directory = Path(root) / "large"
    directory.mkdir()
    capture = Capture(directory, interval_ms=1000)
    width, height = 1280, 720
    rgb = bytearray(width * height * 3)
    for offset in range(0, len(rgb), 3):
        index = offset // 3
        rgb[offset] = (index * 7 + 13) & 255
        rgb[offset + 1] = (index * 11 + 29) & 255
        rgb[offset + 2] = (index * 17 + 41) & 255
    rgb = bytes(rgb)
    capture.publish(10, rgb, width=width, height=height)

    native = observation.observe(directory, after=9, timeout=1.0)
    check_success(native, 10, rgb, width, height)
    native_elapsed = native["elapsed"]
    native_decoded = decode_png(native["image_path"])

    os.environ[observation.NATIVE_ENV_DISABLE] = "1"
    try:
        fallback = observation.observe(directory, after=9, timeout=1.0)
    finally:
        os.environ.pop(observation.NATIVE_ENV_DISABLE, None)
    check_success(fallback, 10, rgb, width, height)
    check(decode_png(fallback["image_path"]) == native_decoded,
          "native and fallback png pixels match")
    check(observation._native_helper(time.monotonic() + 5.0) is not None, "native fast path available")
    check(native_elapsed < 0.25, f"native 720p observe under 0.25s: {native_elapsed}")
    print(f"720p native observe: {native_elapsed:.3f}s, fallback: {fallback['elapsed']:.3f}s")

    # Deadline applies to both backends: neither may publish or succeed past it.
    os.environ[observation.NATIVE_ENV_DISABLE] = "1"
    try:
        slow = observation.observe(directory, after=9, timeout=0.05)
    finally:
        os.environ.pop(observation.NATIVE_ENV_DISABLE, None)
    expect_failure(slow, "timeout", "deadline")
    check(slow["elapsed"] < 0.25, f"fallback deadline bounded: {slow['elapsed']}")
    native_tiny = observation.observe(directory, after=9, timeout=0.001)
    expect_failure(native_tiny, "timeout")
    check(native_tiny["elapsed"] < 0.15, f"native deadline bounded: {native_tiny['elapsed']}")


def test_deadline_preserves_evidence(root):
    directory = Path(root) / "deadline-evidence"
    directory.mkdir()
    verifier = observation._verifier()
    saved_inspect = observation._inspect
    try:
        calls = []

        def reject_then_deadline(*args):
            calls.append(len(calls))
            if len(calls) == 1:
                raise verifier.Rejected("malformed_session", "fixed_mode")
            raise observation._DeadlineExceeded()

        observation._inspect = reject_then_deadline
        result = observation.observe(directory, timeout=1.0)
        expect_failure(result, "malformed_session", "fixed_mode")
        check(result["attempts"] == 2, f"deadline attempts preserved: {result}")
        check(result["rejections"] == {"malformed_session": 1, "timeout": 1},
              f"deadline rejections preserved: {result}")
        check(result["rejected_attempts"] == 2, f"deadline rejected_attempts preserved: {result}")

        calls.clear()

        def pure_deadline(*args):
            raise observation._DeadlineExceeded()

        observation._inspect = pure_deadline
        result = observation.observe(directory, timeout=1.0)
        expect_failure(result, "timeout", "deadline")
        check(result["attempts"] == 1 and result["rejections"] == {"timeout": 1},
              f"pure timeout stays timeout: {result}")

        calls.clear()

        def not_newer_then_deadline(*args):
            if not calls:
                calls.append(1)
                return ("not_newer", {"frame": 1})
            raise observation._DeadlineExceeded()

        observation._inspect = not_newer_then_deadline
        result = observation.observe(directory, timeout=1.0)
        expect_failure(result, "stale_capture", "no_new_frames")
        check(result["attempts"] == 2 and result["rejections"] == {"timeout": 1},
              f"stale no-new-frames evidence preserved: {result}")
    finally:
        observation._inspect = saved_inspect


def test_private_cache_validation(root):
    saved_state = observation._NATIVE_STATE
    saved_checked = observation._NATIVE_CHECKED
    saved_cache_dir = observation._native_cache_dir
    try:
        target = Path(root) / "cache-target"
        target.mkdir(mode=0o700)
        link = Path(root) / "cache-link"
        os.symlink(target, link)
        observation._NATIVE_STATE = None
        observation._NATIVE_CHECKED = False
        observation._native_cache_dir = lambda: link
        check(observation._native_helper(time.monotonic() + 5.0) is None,
              "symlinked cache directory refused")

        open_dir = Path(root) / "open-cache"
        open_dir.mkdir()
        os.chmod(open_dir, 0o755)
        observation._NATIVE_STATE = None
        observation._NATIVE_CHECKED = False
        observation._native_cache_dir = lambda: open_dir
        check(observation._native_helper(time.monotonic() + 5.0) is None,
              "non-private cache directory refused")
        check(not list(open_dir.iterdir()), "refused cache directory untouched")
    finally:
        observation._native_cache_dir = saved_cache_dir
        observation._NATIVE_STATE = saved_state
        observation._NATIVE_CHECKED = saved_checked


def warm_native():
    try:
        observation._native_helper(time.monotonic() + 30.0)
    except Exception:
        pass


def main():
    with tempfile.TemporaryDirectory(prefix="restreet-obs-test-") as root:
        warm_native()
        test_private_cache_validation(root)
        test_deadline_preserves_evidence(root)
        test_basic_and_bounded_disk(root)
        test_poll_fresh_frame(root)
        test_failure_states(root)
        test_stale_ages(root)
        test_races(root)
        test_native_fallback_720p(root)
    if failures:
        print(f"{len(failures)} failure(s)")
        return 1
    print("all observation tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
