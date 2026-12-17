#!/usr/bin/env python3
"""Offline synthetic tests for optional host-health sampling.

All probe fixtures are synthetic and mocked; no game process, real logs, real
user data, real subprocess calls or real ctypes calls are used.
"""

import ctypes
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SAMPLE = load_module("diagnose_match_sample", "diagnose-match-sample.py")

BASE_EPOCH = 1_800_000_000.0
VM_STAT_TEXT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               12345.
Pages active:                            67890.
"Translation faults":                   9999999.
Compressions:                           424242.
Decompressions:                         212121.
Pageins:                                5555.
Pageouts:                               777.
Swapins:                                8.
Swapouts:                               9.
"""


class _FakeFunction:
    def __init__(self, fn):
        self._fn = fn
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self._fn(*args)


class _FakeObjcLibrary:
    def __init__(self, process=0x2000):
        self.class_calls = []
        self.selector_calls = []
        self.selectors = {
            b"processInfo": 0x101,
            b"thermalState": 0x102,
            b"isLowPowerModeEnabled": 0x103,
        }
        self.process = process
        self.objc_getClass = _FakeFunction(self._get_class)
        self.sel_registerName = _FakeFunction(self._sel_register)
        self.objc_msgSend = object()

    def _get_class(self, name):
        self.class_calls.append(name)
        return 0x1000 if name == b"NSProcessInfo" else 0

    def _sel_register(self, name):
        self.selector_calls.append(name)
        return self.selectors.get(name, 0)


class _FakeCtypes:
    def __init__(self, library, thermal=1, low_power=True):
        self.library = library
        self.thermal = thermal
        self.low_power = low_power
        self.typed = []
        self.msg_calls = []

    def cast(self, value, kind):
        self.cast_kind = kind
        return SimpleNamespace(value=0x3333)

    def cfunctype(self, restype, *argtypes):
        def factory(address):
            self.typed.append((restype, argtypes, address))

            def send(obj, selector):
                self.msg_calls.append((restype, obj, selector))
                if restype is ctypes.c_void_p:
                    if selector == 0x101:
                        return self.library.process
                    return None
                if restype is ctypes.c_long:
                    return self.thermal
                if restype is ctypes.c_bool:
                    return self.low_power
                raise AssertionError("unexpected msgSend restype")

            return send

        return factory


class HostHealthParsingTests(unittest.TestCase):
    def test_unknown_shape_and_strict_normalization(self):
        unknown = SAMPLE.unknown_host_health()
        self.assertEqual(set(unknown), {
            "thermal_state", "low_power_mode", "page_size_bytes",
            "compressions", "decompressions", "swapins", "swapouts",
            "pageouts",
        })
        self.assertTrue(all(value is None for value in unknown.values()))

        normalized = SAMPLE.normalize_host_health({
            "thermal_state": "serious",
            "low_power_mode": True,
            "page_size_bytes": 4096,
            "compressions": 0,
            "decompressions": (1 << 64) - 1,
            "swapins": True,
            "swapouts": -1,
            "pageouts": 1.5,
            "unrelated": "ignored",
        })
        self.assertEqual(normalized["thermal_state"], "serious")
        self.assertIs(normalized["low_power_mode"], True)
        self.assertEqual(normalized["page_size_bytes"], 4096)
        self.assertEqual(normalized["compressions"], 0)
        self.assertEqual(normalized["decompressions"], (1 << 64) - 1)
        self.assertIsNone(normalized["swapins"])
        self.assertIsNone(normalized["swapouts"])
        self.assertIsNone(normalized["pageouts"])

        malformed = SAMPLE.normalize_host_health({
            "thermal_state": "SERIOUS",
            "low_power_mode": 1,
            "page_size_bytes": 0,
            "compressions": 1 << 64,
            "decompressions": "12",
        })
        self.assertTrue(all(value is None for value in malformed.values()))
        self.assertEqual(SAMPLE.normalize_host_health(None), unknown)
        self.assertEqual(SAMPLE.normalize_host_health([]), unknown)

    def test_parse_vm_stat_valid_and_malformed_values(self):
        parsed = SAMPLE.parse_vm_stat_output(VM_STAT_TEXT)
        self.assertEqual(parsed, {
            "page_size_bytes": 16384,
            "compressions": 424242,
            "decompressions": 212121,
            "swapins": 8,
            "swapouts": 9,
            "pageouts": 777,
        })

        malformed = SAMPLE.parse_vm_stat_output(
            "Mach Virtual Memory Statistics: (page size of 0 bytes)\n"
            "Compressions: -5.\n"
            "Decompressions: 12.5.\n"
            "Swapins: abc.\n"
            "Swapouts: 1,234.\n"
            "Pageouts: 99999999999999999999999999.\n"
        )
        self.assertTrue(all(value is None for value in malformed.values()))

        partial = SAMPLE.parse_vm_stat_output(
            "Mach Virtual Memory Statistics: (page size of 4096 bytes)\n"
            "Compressions: 12.\n"
            "Swapins: nope.\n"
            "Pageouts: 34\n"
        )
        self.assertEqual(partial["page_size_bytes"], 4096)
        self.assertEqual(partial["compressions"], 12)
        self.assertIsNone(partial["swapins"])
        self.assertEqual(partial["pageouts"], 34)

        for bad in (None, 123, "", "Pages free: 10.", "Compressions"):
            result = SAMPLE.parse_vm_stat_output(bad)
            self.assertTrue(all(value is None for value in result.values()))


class HostHealthProbeTests(unittest.TestCase):
    def test_vm_stat_subprocess_is_c_locale_bounded_and_error_tolerant(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return SimpleNamespace(returncode=0, stdout=VM_STAT_TEXT)

        env_before = dict(SAMPLE.os.environ)
        parsed = SAMPLE.sample_vm_stat(run_fn=fake_run)
        self.assertEqual(parsed["page_size_bytes"], 16384)
        self.assertEqual(parsed["compressions"], 424242)
        self.assertEqual(len(calls), 1)
        argv, kwargs = calls[0]
        self.assertEqual(argv, ["/usr/bin/vm_stat"])
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertIs(kwargs["universal_newlines"], True)
        self.assertEqual(kwargs["timeout"], SAMPLE.VM_STAT_TIMEOUT_SECONDS)
        self.assertGreater(kwargs["timeout"], 0.0)
        self.assertLessEqual(kwargs["timeout"], 1.0)
        self.assertEqual(kwargs["env"]["LC_ALL"], "C")
        self.assertIsNot(kwargs["env"], SAMPLE.os.environ)
        self.assertEqual(SAMPLE.os.environ, env_before)

        unknown = {field: None for field in SAMPLE.VM_STAT_FIELDS}
        failures = [
            lambda *a, **k: SimpleNamespace(returncode=1, stdout=VM_STAT_TEXT),
            lambda *a, **k: SimpleNamespace(returncode=0, stdout=None),
            lambda *a, **k: (_ for _ in ()).throw(OSError("missing")),
            lambda *a, **k: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(["vm_stat"], 0.5)),
        ]
        for failure in failures:
            with self.subTest(failure=failure):
                self.assertEqual(SAMPLE.sample_vm_stat(run_fn=failure), unknown)

    def test_objc_uses_typed_msg_send_bool_and_caches_handles(self):
        library = _FakeObjcLibrary()
        fake_ctypes = _FakeCtypes(library, thermal=1, low_power=True)
        with patch.object(SAMPLE, "_OBJC_HANDLES", None), \
                patch.object(SAMPLE.ctypes.util, "find_library",
                             return_value="/fake/libobjc.A.dylib") as finder, \
                patch.object(SAMPLE.ctypes, "CDLL",
                             side_effect=lambda name: library) as cdll, \
                patch.object(SAMPLE.ctypes, "cast", side_effect=fake_ctypes.cast), \
                patch.object(SAMPLE.ctypes, "CFUNCTYPE",
                             side_effect=fake_ctypes.cfunctype):
            first = SAMPLE.sample_nsprocess_info()
            second = SAMPLE.sample_nsprocess_info()

            self.assertEqual(first, {
                "thermal_state": "fair", "low_power_mode": True})
            self.assertEqual(second, first)
            self.assertEqual(finder.call_count, 1)
            self.assertEqual(cdll.call_count, 1)
            self.assertEqual(library.class_calls, [b"NSProcessInfo"])
            self.assertEqual(set(library.selector_calls), {
                b"processInfo", b"thermalState", b"isLowPowerModeEnabled"})
            self.assertEqual(len(fake_ctypes.typed), 3)
            typed = {(restype, argtypes)
                     for restype, argtypes, _ in fake_ctypes.typed}
            self.assertIn((ctypes.c_void_p,
                           (ctypes.c_void_p, ctypes.c_void_p)), typed)
            self.assertIn((ctypes.c_long,
                           (ctypes.c_void_p, ctypes.c_void_p)), typed)
            self.assertIn((ctypes.c_bool,
                           (ctypes.c_void_p, ctypes.c_void_p)), typed)
            self.assertEqual(fake_ctypes.cast_kind, ctypes.c_void_p)
            self.assertEqual(len(fake_ctypes.msg_calls), 6)

            fake_ctypes.thermal = 3
            fake_ctypes.low_power = False
            changed = SAMPLE.sample_nsprocess_info()
            self.assertEqual(changed, {
                "thermal_state": "critical", "low_power_mode": False})

            fake_ctypes.thermal = 99
            fake_ctypes.low_power = 1
            malformed = SAMPLE.sample_nsprocess_info()
            self.assertEqual(malformed, {
                "thermal_state": None, "low_power_mode": None})

            library.process = None
            self.assertEqual(SAMPLE.sample_nsprocess_info(), {
                "thermal_state": None, "low_power_mode": None})
            self.assertEqual(cdll.call_count, 1)
            self.assertEqual(len(fake_ctypes.typed), 3)

    def test_objc_loader_and_msg_send_failures_are_unknown(self):
        with patch.object(SAMPLE, "_OBJC_HANDLES", None), \
                patch.object(SAMPLE.ctypes.util, "find_library",
                             return_value="/fake/libobjc.A.dylib"), \
                patch.object(SAMPLE.ctypes, "CDLL",
                             side_effect=OSError("no objc")):
            self.assertEqual(SAMPLE.sample_nsprocess_info(), {
                "thermal_state": None, "low_power_mode": None})
            self.assertIsNone(SAMPLE._OBJC_HANDLES)

        failing_handles = {
            "process_class": 1,
            "sel_process_info": 2,
            "sel_thermal_state": 3,
            "sel_low_power_mode": 4,
            "msg_send_object": lambda obj, sel: 5,
            "msg_send_long": lambda obj, sel: (_ for _ in ()).throw(
                RuntimeError("thermal")),
            "msg_send_bool": lambda obj, sel: True,
        }
        with patch.object(SAMPLE, "_OBJC_HANDLES", failing_handles):
            self.assertEqual(SAMPLE.sample_nsprocess_info(), {
                "thermal_state": None, "low_power_mode": True})

    def test_host_health_platform_dispatch_and_failure_isolation(self):
        unknown = SAMPLE.unknown_host_health()
        with patch.object(SAMPLE, "sample_vm_stat") as vm, \
                patch.object(SAMPLE, "sample_nsprocess_info") as objc:
            vm.side_effect = AssertionError("must not probe VM")
            objc.side_effect = AssertionError("must not probe objc")
            with patch.object(SAMPLE.sys, "platform", "linux"):
                result = SAMPLE.sample_host_health()
            self.assertEqual(result, unknown)
            vm.assert_not_called()
            objc.assert_not_called()

        def bad_objc():
            raise RuntimeError("objc failed")

        def good_vm():
            return SAMPLE.parse_vm_stat_output(VM_STAT_TEXT)

        partial = SAMPLE.sample_host_health(
            platform_name="darwin", nsprocess_info_fn=bad_objc,
            vm_stat_fn=good_vm)
        self.assertIsNone(partial["thermal_state"])
        self.assertIsNone(partial["low_power_mode"])
        self.assertEqual(partial["page_size_bytes"], 16384)
        self.assertEqual(partial["compressions"], 424242)

        partial = SAMPLE.sample_host_health(
            platform_name="darwin",
            nsprocess_info_fn=lambda: {
                "thermal_state": "nominal", "low_power_mode": False},
            vm_stat_fn=lambda: (_ for _ in ()).throw(RuntimeError("vm")))
        self.assertEqual(partial["thermal_state"], "nominal")
        self.assertIs(partial["low_power_mode"], False)
        self.assertIsNone(partial["compressions"])

        malformed = SAMPLE.sample_host_health(
            platform_name="darwin",
            nsprocess_info_fn=lambda: {
                "thermal_state": "bogus", "low_power_mode": 1},
            vm_stat_fn=lambda: {
                "page_size_bytes": -1, "compressions": float("inf")})
        self.assertEqual(malformed, unknown)


class HostHealthSamplerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def _proc_found(self, pid):
        return {
            "found": True, "exited": False, "probe_error": False,
            "state": "Rs",
            "proc": {"pid": pid, "cpu_pct": 100.0, "rss_kib": 1024,
                     "vsz_kib": 2048, "state": "Rs", "time": "0:01.00"},
        }

    def _threads_found(self, pid):
        return {
            "found": True, "exited": False, "probe_error": False,
            "thread_count": 1,
            "threads": [{"i": 1, "cpu": 50.0, "stat": "R",
                         "pri": "31T", "st": "0:00.00", "ut": "0:01.00"}],
        }

    def _clock_fns(self, clock):
        def monotonic():
            return clock["t"]

        def mono_ns():
            return int(round(clock["t"] * 1e9))

        def sleep(amount):
            clock["t"] += amount

        def wall():
            return datetime.fromtimestamp(
                BASE_EPOCH + clock["t"], timezone.utc)

        return monotonic, mono_ns, sleep, wall

    def test_flag_defaults_off_and_sampler_omits_host_health(self):
        out = str(self.dir / "out")
        self.assertIs(SAMPLE.parse_args(["--pid", "1", "--out-dir", out])
                      .host_health, False)
        self.assertIs(SAMPLE.parse_args([
            "--pid", "1", "--out-dir", out, "--host-health"]).host_health, True)

        clock = {"t": 0.0}
        monotonic, mono_ns, sleep, wall = self._clock_fns(clock)
        calls = []

        def must_not_probe():
            calls.append(1)
            raise AssertionError("host health probed while disabled")

        summary = SAMPLE.run_sampler(
            123, None, self.dir / "off", seconds=1.0, interval=1.0,
            ps_proc_fn=self._proc_found, ps_threads_fn=self._threads_found,
            monotonic_fn=monotonic, mono_ns_fn=mono_ns, sleep_fn=sleep,
            should_interrupt=lambda: False, wall_fn=wall,
            host_health_fn=must_not_probe)
        self.assertEqual(calls, [])
        self.assertEqual(summary["sample_count"], 1)
        row = json.loads((self.dir / "off" / "live-samples.jsonl")
                         .read_text().splitlines()[0])
        self.assertNotIn("host_health", row)

    def test_host_health_at_most_1hz_and_reuses_snapshot(self):
        clock = {"t": 0.0}
        monotonic, mono_ns, sleep, wall = self._clock_fns(clock)
        probe_times = []

        def host_health_fn():
            probe_times.append(clock["t"])
            call = len(probe_times)
            return {
                "thermal_state": "nominal",
                "low_power_mode": False,
                "page_size_bytes": 16384,
                "compressions": call * 10,
                "decompressions": call,
                "swapins": 0,
                "swapouts": 0,
                "pageouts": 0,
            }

        summary = SAMPLE.run_sampler(
            123, None, self.dir / "hz", seconds=2.5, interval=0.25,
            ps_proc_fn=self._proc_found, ps_threads_fn=self._threads_found,
            monotonic_fn=monotonic, mono_ns_fn=mono_ns, sleep_fn=sleep,
            should_interrupt=lambda: False, wall_fn=wall,
            host_health=True, host_health_fn=host_health_fn)
        self.assertEqual(summary["sample_count"], 10)
        self.assertEqual(summary["stop_reason"], "time_limit")
        self.assertEqual(summary["probe_errors"], 0)
        self.assertEqual(len(probe_times), 3)
        for earlier, later in zip(probe_times, probe_times[1:]):
            self.assertGreaterEqual(later - earlier, 1.0 - 1e-9)
        self.assertAlmostEqual(probe_times[0], 0.0, delta=1e-6)
        self.assertAlmostEqual(probe_times[1], 1.0, delta=1e-6)
        self.assertAlmostEqual(probe_times[2], 2.0, delta=1e-6)

        rows = [json.loads(line) for line in
                (self.dir / "hz" / "live-samples.jsonl")
                .read_text().splitlines()]
        self.assertEqual(len(rows), 10)
        self.assertEqual([row["host_health"]["compressions"] for row in rows],
                         [10] * 4 + [20] * 4 + [30] * 2)
        for row in rows:
            self.assertEqual(set(row["host_health"]),
                             set(SAMPLE.HOST_HEALTH_FIELDS))

    def test_sampler_host_health_errors_do_not_change_sampler_outcome(self):
        clock = {"t": 0.0}
        monotonic, mono_ns, sleep, wall = self._clock_fns(clock)
        calls = {"count": 0}

        def flaky_host_health():
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("probe failure")
            return {"thermal_state": "bogus", "low_power_mode": 1,
                    "compressions": -1}

        summary = SAMPLE.run_sampler(
            123, None, self.dir / "errors", seconds=2.0, interval=1.0,
            ps_proc_fn=self._proc_found, ps_threads_fn=self._threads_found,
            monotonic_fn=monotonic, mono_ns_fn=mono_ns, sleep_fn=sleep,
            should_interrupt=lambda: False, wall_fn=wall,
            host_health=True, host_health_fn=flaky_host_health)
        self.assertEqual(summary["sample_count"], 2)
        self.assertEqual(summary["stop_reason"], "time_limit")
        self.assertEqual(summary["probe_errors"], 0)
        self.assertEqual(calls["count"], 2)
        rows = [json.loads(line) for line in
                (self.dir / "errors" / "live-samples.jsonl")
                .read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["host_health"],
                             SAMPLE.unknown_host_health())
        self.assertFalse(any(row.get("event") == "process_exited"
                             for row in rows))

    def test_host_health_keeps_clean_process_exit_event(self):
        clock = {"t": 0.0}
        monotonic, mono_ns, sleep, wall = self._clock_fns(clock)
        calls = {"proc": 0, "health": 0}

        def exiting_proc(pid):
            calls["proc"] += 1
            if calls["proc"] == 1:
                return self._proc_found(pid)
            return {"found": False, "exited": True, "probe_error": False,
                    "state": None, "proc": None}

        def host_health_fn():
            calls["health"] += 1
            return {"thermal_state": "nominal"}

        summary = SAMPLE.run_sampler(
            123, None, self.dir / "exit", seconds=5.0, interval=1.0,
            ps_proc_fn=exiting_proc, ps_threads_fn=self._threads_found,
            monotonic_fn=monotonic, mono_ns_fn=mono_ns, sleep_fn=sleep,
            should_interrupt=lambda: False, wall_fn=wall,
            host_health=True, host_health_fn=host_health_fn)
        self.assertEqual(summary["sample_count"], 1)
        self.assertEqual(summary["stop_reason"], "process_exited")
        self.assertEqual(calls["health"], 1)
        rows = [json.loads(line) for line in
                (self.dir / "exit" / "live-samples.jsonl")
                .read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["host_health"]["thermal_state"], "nominal")
        self.assertEqual(rows[1]["event"], "process_exited")
        self.assertIsNone(rows[1]["proc"])
        self.assertNotIn("host_health", rows[1])


if __name__ == "__main__":
    unittest.main()
