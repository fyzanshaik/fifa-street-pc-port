"""Read fresh and retrospective native pitch telemetry samples.

The native guest owns pitch.bin: a 64-byte header followed by a 1024-slot
little-endian ring. Reads are bounded preads with before/after stamp checks,
reject stale samples, and never read images.
"""

import errno
import math
import os
import stat
import struct
import time

MAGIC = b"RSPITCH1"
HEADER_SIZE = 64
SLOT_COUNT = 1024
SLOT_SIZE = 768
SAMPLE_SIZE = 736
FILE_SIZE = HEADER_SIZE + SLOT_COUNT * SLOT_SIZE
MAX_AGE_NS = 300_000_000
PLAYER_COUNT = 32

HEADER_STRUCT = struct.Struct("<8sQQ")
SAMPLE_STRUCT = struct.Struct("<4Iif8i3i6fI")
PLAYER_STRUCT = struct.Struct("<ii3f")


def _open_regular(path):
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    fd = os.open(os.fspath(path), flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not_regular")
        if info.st_size != FILE_SIZE:
            raise ValueError("invalid_size")
    except Exception:
        os.close(fd)
        raise
    return fd


def _pread_exact(fd, size, offset):
    if offset < 0 or size < 0 or offset + size > FILE_SIZE:
        raise ValueError("out_of_bounds")
    chunks = []
    remaining = size
    position = offset
    while remaining:
        chunk = os.pread(fd, remaining, position)
        if not chunk:
            raise ValueError("truncated")
        chunks.append(chunk)
        remaining -= len(chunk)
        position += len(chunk)
    return b"".join(chunks)


def _read_header(fd):
    raw = _pread_exact(fd, HEADER_SIZE, 0)
    magic, latest_seq, rejected = HEADER_STRUCT.unpack_from(raw, 0)
    if magic != MAGIC:
        raise ValueError("bad_magic")
    return latest_seq, rejected


def _slot_offset(seq):
    return HEADER_SIZE + (seq % SLOT_COUNT) * SLOT_SIZE


def _read_slot(fd, seq):
    offset = _slot_offset(seq)
    stamp_before = struct.unpack("<Q", _pread_exact(fd, 8, offset))[0]
    if stamp_before != seq:
        raise ValueError("torn")
    payload = _pread_exact(fd, 8 + SAMPLE_SIZE, offset + 8)
    stamp_after = struct.unpack("<Q", _pread_exact(fd, 8, offset))[0]
    if stamp_after != seq:
        raise ValueError("torn")
    monotonic_ns = struct.unpack_from("<Q", payload, 0)[0]
    return monotonic_ns, payload[8:8 + SAMPLE_SIZE]


def _parse_sample(raw):
    fields = SAMPLE_STRUCT.unpack_from(raw, 0)
    (tick, play_ticks, phase, paused, clock, tick_fraction,
     s0, s1, a0, a1, c0, c1, ac0, ac1,
     handler, candidate_team, candidate_slot,
     bx, by, bz, vx, vy, vz, count) = fields
    if count > PLAYER_COUNT:
        raise ValueError("invalid_sample")
    floats = (tick_fraction, bx, by, bz, vx, vy, vz)
    if not all(math.isfinite(value) for value in floats):
        raise ValueError("invalid_sample")
    players = []
    base = SAMPLE_STRUCT.size
    for index in range(count):
        slot, team, x, y, z = PLAYER_STRUCT.unpack_from(
            raw, base + index * PLAYER_STRUCT.size)
        if not all(math.isfinite(value) for value in (x, y, z)):
            raise ValueError("invalid_sample")
        players.append([slot, team, x, y, z])
    return {
        "tick": tick, "play_ticks": play_ticks, "phase": phase, "paused": paused,
        "clock": clock, "tick_fraction": tick_fraction,
        "score": [s0, s1], "attempted": [a0, a1],
        "completed": [c0, c1], "active": [ac0, ac1],
        "handler": handler, "candidate_team": candidate_team, "candidate_slot": candidate_slot,
        "ball": [bx, by, bz], "vector32": [vx, vy, vz],
        "players": players,
    }


def _failure(error, rejected=0, **extra):
    result = {"ok": False, "error": error, "rejected": int(rejected)}
    result.update(extra)
    return result


def _success(seq, monotonic_ns, age_ms, rejected, sample):
    result = {
        "ok": True, "seq": seq, "monotonic_ns": monotonic_ns,
        "age_ms": age_ms, "rejected": int(rejected),
    }
    result.update(sample)
    return result


def read(path, *, after=0):
    """Return one fresh flat telemetry dict, or ok=False with a rejection count."""
    if isinstance(after, bool) or not isinstance(after, int) or after < 0:
        return _failure("invalid_after")
    rejected = 0
    fd = None
    try:
        fd = _open_regular(path)
        latest_seq, rejected = _read_header(fd)
        if latest_seq == 0:
            return _failure("no_sample", rejected, seq=0)
        if latest_seq <= after:
            return _failure("not_newer", rejected, seq=latest_seq)
        monotonic_ns, raw = _read_slot(fd, latest_seq)
        after_latest, rejected = _read_header(fd)
        if after_latest < latest_seq:
            raise ValueError("torn")
        now_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        age_ns = now_ns - monotonic_ns
        if age_ns < 0:
            return _failure("invalid_age", rejected, seq=latest_seq,
                            monotonic_ns=monotonic_ns,
                            age_ms=round(age_ns / 1_000_000.0, 6))
        if age_ns > MAX_AGE_NS:
            return _failure("stale_sample", rejected, seq=latest_seq,
                            monotonic_ns=monotonic_ns,
                            age_ms=round(age_ns / 1_000_000.0, 6))
        sample = _parse_sample(raw)
        return _success(latest_seq, monotonic_ns,
                        round(age_ns / 1_000_000.0, 6), rejected, sample)
    except FileNotFoundError:
        return _failure("missing", rejected)
    except OSError as exc:
        error = "not_regular" if exc.errno == errno.ELOOP else "unreadable"
        return _failure(error, rejected)
    except (ValueError, TypeError) as exc:
        return _failure(str(exc) or "invalid", rejected)
    finally:
        if fd is not None:
            os.close(fd)


def history(path, first, last):
    """Return fresh-style dicts for seq first..last inclusive, without age checks."""
    if (isinstance(first, bool) or not isinstance(first, int) or first < 1):
        raise ValueError("first must be an integer >= 1")
    if (isinstance(last, bool) or not isinstance(last, int) or last < first):
        raise ValueError("last must be an integer >= first")
    if last - first + 1 > SLOT_COUNT:
        raise ValueError("history span exceeds 1024 samples")
    rejected = 0
    fd = None
    try:
        fd = _open_regular(path)
        latest_seq, rejected = _read_header(fd)
        if latest_seq < last:
            raise ValueError("missing span")
        if latest_seq - first >= SLOT_COUNT:
            raise ValueError("overwritten span")
        now_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        results = []
        for seq in range(first, last + 1):
            if seq + SLOT_COUNT <= latest_seq:
                raise ValueError("overwritten span")
            monotonic_ns, raw = _read_slot(fd, seq)
            sample = _parse_sample(raw)
            age_ms = round((now_ns - monotonic_ns) / 1_000_000.0, 6)
            results.append(_success(seq, monotonic_ns, age_ms, rejected, sample))
        return results
    except OSError as exc:
        raise ValueError("pitch file unavailable") from exc
    except TypeError as exc:
        raise ValueError("invalid pitch path") from exc
    finally:
        if fd is not None:
            os.close(fd)
