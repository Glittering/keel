"""M13 Phase 1: Core-1 shared-library ABI + Python Host binding (red first).

This file is written before implementation.  It fixes the ABI v1 contract in
docs/ABI_M13.md: exported pure Core-1 functions, scalar/array arguments and
return values, explicit output buffers, structured error codes and per-thread
runtime state.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import json
import math
import os
import platform
import resource
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SRC = """\
def add(a: int, b: int) -> int:
    return a + b


def sub_float(a: float, b: float) -> float:
    return a - b


def is_even(n: int) -> bool:
    return n % 2 == 0


def sum_ints(xs: list[int]) -> int:
    total: int = 0
    for i in range(len(xs)):
        total += xs[i]
    return total


def sum_floats(xs: list[float]) -> float:
    total: float = 0.0
    for i in range(len(xs)):
        total += xs[i]
    return total


def count_true(xs: list[bool]) -> int:
    total: int = 0
    for i in range(len(xs)):
        if xs[i]:
            total += 1
    return total


def make_pair(a: int, b: int) -> list[int]:
    out: list[int] = [a, b]
    return out


def make_empty() -> list[int]:
    out: list[int] = []
    return out


def flip_pair(xs: list[bool]) -> list[bool]:
    out: list[bool] = [not xs[0], not xs[1]]
    return out


def div_int(a: int, b: int) -> int:
    return a // b


def overflow_add(a: int, b: int) -> int:
    return a + b


def second(xs: list[int]) -> int:
    return xs[1]


def main() -> int:
    print(add(1, 2))
    return add(1, 2)
"""


_BUILD_TMP: tempfile.TemporaryDirectory | None = None
_ARTIFACT = None
_LIB = None


def _load_api():
    from keel.corelang import NativeCompileError, compile_core_library
    from keel.host.core_abi import (
        CoreAbiArgumentError,
        CoreAbiError,
        CoreAbiTypeError,
        CoreBufferTooSmallError,
        CoreLibrary,
        CoreRuntimeError,
    )

    return {
        "NativeCompileError": NativeCompileError,
        "compile_core_library": compile_core_library,
        "CoreAbiArgumentError": CoreAbiArgumentError,
        "CoreAbiError": CoreAbiError,
        "CoreAbiTypeError": CoreAbiTypeError,
        "CoreBufferTooSmallError": CoreBufferTooSmallError,
        "CoreLibrary": CoreLibrary,
        "CoreRuntimeError": CoreRuntimeError,
    }


def _get_artifact():
    global _BUILD_TMP, _ARTIFACT
    api = _load_api()
    if _ARTIFACT is None:
        _BUILD_TMP = tempfile.TemporaryDirectory(prefix="keel-m13-abi-")
        _ARTIFACT = api["compile_core_library"](SRC, out_dir=str(Path(_BUILD_TMP.name) / "lib"))
    return _ARTIFACT


def _get_lib():
    global _LIB
    api = _load_api()
    if _LIB is None:
        artifact = _get_artifact()
        _LIB = api["CoreLibrary"].load(artifact.manifest_path)
    return _LIB


def tearDownModule():
    global _BUILD_TMP, _ARTIFACT, _LIB
    _LIB = None
    _ARTIFACT = None
    if _BUILD_TMP is not None:
        _BUILD_TMP.cleanup()
        _BUILD_TMP = None


def _read_manifest(artifact) -> dict:
    return json.loads(Path(artifact.manifest_path).read_text(encoding="utf-8"))


class CoreAbiArtifactTests(unittest.TestCase):
    def test_artifact_files_header_and_manifest_contract(self):
        artifact = _get_artifact()
        root = Path(artifact.build_dir)
        for name in ("core1_lib.c", "core1.h", "manifest.json"):
            self.assertTrue((root / name).is_file(), name)
        self.assertTrue(Path(artifact.library_path).is_file())
        manifest = _read_manifest(artifact)
        self.assertEqual(manifest["schema"], "keel.m13.coreabi.v1")
        self.assertEqual(manifest["abi_version"], 1)
        self.assertEqual(manifest["library_name"], Path(artifact.library_path).name)
        funcs = {f["name"]: f for f in manifest["functions"]}
        self.assertIn("add", funcs)
        self.assertIn("sum_ints", funcs)
        self.assertIn("make_pair", funcs)
        self.assertNotIn("main", funcs)
        self.assertEqual(funcs["add"]["symbol"], "keel_core1_fn_add")
        self.assertEqual(funcs["add"]["return"], {"type": "int", "shape": "scalar"})
        self.assertEqual(funcs["sum_ints"]["params"][0]["type"], "list[int]")
        self.assertEqual(funcs["sum_ints"]["params"][0]["shape"], "array")
        self.assertEqual(funcs["make_pair"]["return"]["shape"], "array")
        header = Path(artifact.header_path).read_text(encoding="utf-8")
        self.assertIn("KEEL_CORE1_ABI_VERSION", header)
        self.assertIn("keel_core1_abi_version", header)
        self.assertIn("int32_t keel_core1_fn_add(int64_t arg0, int64_t arg1, int64_t *out);", header)
        self.assertIn(
            "int32_t keel_core1_fn_sum_ints(const int64_t *arg0, int64_t arg0_len, int64_t *out);",
            header,
        )
        self.assertIn(
            "int32_t keel_core1_fn_make_pair(int64_t arg0, int64_t arg1, int64_t *out, int64_t out_cap, int64_t *out_len);",
            header,
        )
        self.assertNotIn("int main(", header)

    def test_compile_rejects_module_without_exportable_functions(self):
        api = _load_api()
        with self.assertRaises(api["NativeCompileError"]) as ctx:
            api["compile_core_library"]("def main() -> int:\n    return 1\n")
        self.assertIn("可导出", str(ctx.exception))

    def test_library_load_and_abi_version(self):
        api = _load_api()
        lib = _get_lib()
        self.assertIsInstance(lib, api["CoreLibrary"])
        self.assertEqual(lib.abi_version, 1)
        self.assertEqual(lib.add(2, 3), 5)

    def test_core_cli_build_emit_lib(self):
        from tests.helpers import run_keel

        with tempfile.TemporaryDirectory(prefix="keel-m13-cli-") as td:
            root = Path(td)
            script = root / "kernels.py"
            script.write_text(SRC, encoding="utf-8")
            out = root / "libout"
            proc = run_keel(
                ["core", "build", str(script), "--emit-lib", str(out)],
                env_extra={"KEEL_HOME": str(root / "home"), "KEEL_CACHE_DIR": str(root / "cache")},
                cwd=root,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("ABI 共享库已构建", proc.stdout)
            self.assertTrue((out / "manifest.json").is_file())
            lib = _load_api()["CoreLibrary"].load(str(out))
            self.assertEqual(lib.add(20, 22), 42)

    def test_library_cache_hit_and_tamper_rebuild(self):
        from keel.corelang import compile_library_cached

        with tempfile.TemporaryDirectory(prefix="keel-m13-cache-") as td:
            workspace = Path(td) / "ws"
            workspace.mkdir()
            first = compile_library_cached(SRC, filename="kernels.py", workspace=workspace)
            self.assertFalse(first.hit)
            self.assertEqual(first.status, "compiled")
            self.assertTrue(Path(first.library_path).is_file())
            self.assertTrue(Path(first.manifest_path).is_file())
            api = _load_api()
            self.assertEqual(api["CoreLibrary"].load(first.manifest_path).add(2, 3), 5)

            second = compile_library_cached(SRC, filename="kernels.py", workspace=workspace)
            self.assertTrue(second.hit)
            self.assertEqual(second.status, "cache_hit")
            self.assertEqual(Path(second.library_path).read_bytes(), Path(first.library_path).read_bytes())

            lib_path = Path(second.library_path)
            lib_path.write_bytes(lib_path.read_bytes() + b"tamper")
            rebuilt = compile_library_cached(SRC, filename="kernels.py", workspace=workspace)
            self.assertFalse(rebuilt.hit)
            self.assertEqual(rebuilt.status, "rebuilt")
            self.assertEqual(api["CoreLibrary"].load(rebuilt.manifest_path).add(4, 5), 9)


class CoreAbiScalarTests(unittest.TestCase):
    def test_scalar_calls_match_reference_and_strict_types(self):
        api = _load_api()
        lib = _get_lib()
        self.assertEqual(lib.add(2, 3), 5)
        self.assertEqual(lib.add(-7, 2), -5)
        self.assertEqual(lib.add(-(1 << 63), 0), -(1 << 63))
        self.assertEqual(lib.sub_float(1.5, 0.25), 1.25)
        self.assertIs(lib.is_even(4), True)
        self.assertIs(lib.is_even(3), False)
        for args in ((1.0, 2), (True, 2), ("1", 2), (2**63, 0), (-(2**63) - 1, 0)):
            with self.subTest(fn="add", args=args):
                with self.assertRaises(api["CoreAbiTypeError"]):
                    lib.add(*args)
        for args in ((1, 2.0), (True, 2.0), ("1", 2.0)):
            with self.subTest(fn="sub_float", args=args):
                with self.assertRaises(api["CoreAbiTypeError"]):
                    lib.sub_float(*args)
        for value in (True, "4", 4.0, None):
            with self.subTest(fn="is_even", value=value):
                with self.assertRaises(api["CoreAbiTypeError"]):
                    lib.is_even(value)
        self.assertIs(lib.is_even(1), False)
        with self.assertRaises(api["CoreAbiTypeError"]):
            lib.add(1)
        with self.assertRaises(api["CoreAbiTypeError"]):
            lib.add(1, 2, 3)
        with self.assertRaises(api["CoreAbiTypeError"]):
            lib.add(1, 2, out_capacity=3)

    def test_nan_and_negative_zero_are_preserved(self):
        lib = _get_lib()
        self.assertTrue(math.isnan(lib.sub_float(float("nan"), 0.0)))
        self.assertTrue(math.isinf(lib.sub_float(float("inf"), 0.0)))
        neg_zero = lib.sub_float(0.0, 0.0)
        self.assertEqual(neg_zero, 0.0)
        pos = lib.sub_float(-0.0, 0.0)
        self.assertEqual(math.copysign(1.0, pos), -1.0)


class CoreAbiArrayTests(unittest.TestCase):
    def test_array_inputs_and_reference(self):
        api = _load_api()
        lib = _get_lib()
        self.assertEqual(lib.sum_ints([]), 0)
        self.assertEqual(lib.sum_ints([1, 2, 3]), 6)
        self.assertEqual(lib.sum_ints((4, -2, 9)), 11)
        self.assertEqual(lib.sum_floats([1.5, 2.25, -0.5]), 3.25)
        self.assertEqual(lib.count_true([True, False, True, True]), 3)
        self.assertEqual(lib.count_true([]), 0)
        self.assertEqual(lib.make_pair(7, -3), [7, -3])
        self.assertEqual(lib.make_empty(), [])
        self.assertEqual(lib.flip_pair([True, False]), [False, True])

    def test_large_array_single_call(self):
        lib = _get_lib()
        values = [1] * 100000
        self.assertEqual(lib.sum_ints(values), 100000)
        floating = [0.5] * 100000
        self.assertEqual(lib.sum_floats(floating), 50000.0)
        flags = [True, False] * 50000
        self.assertEqual(lib.count_true(flags), 50000)

    def test_input_sequence_is_not_mutated_and_invalid_elements_rejected(self):
        api = _load_api()
        lib = _get_lib()
        source = [3, 1, 4]
        self.assertEqual(lib.sum_ints(source), 8)
        self.assertEqual(source, [3, 1, 4])
        for seq in ([1, "2"], [1, 2.0], [True, False], "12", [1, None], [[1], [2]]):
            with self.subTest(fn="sum_ints", seq=seq):
                with self.assertRaises(api["CoreAbiTypeError"]):
                    lib.sum_ints(seq)
        for seq in ([1.0, 2], [True], ["1.0"], [1.0, None]):
            with self.subTest(fn="sum_floats", seq=seq):
                with self.assertRaises(api["CoreAbiTypeError"]):
                    lib.sum_floats(seq)
        for seq in ([1, 0], [True, 1], ["x", False]):
            with self.subTest(fn="count_true", seq=seq):
                with self.assertRaises(api["CoreAbiTypeError"]):
                    lib.count_true(seq)
        for seq in ([1, 0], [True, 0], "", [True, None]):
            with self.subTest(fn="flip_pair", seq=seq):
                with self.assertRaises(api["CoreAbiTypeError"]):
                    lib.flip_pair(seq)
        with self.assertRaises(api["CoreAbiTypeError"]):
            lib.sum_ints(None)

    def test_output_buffer_capacity_protocol(self):
        api = _load_api()
        lib = _get_lib()
        with self.assertRaises(api["CoreBufferTooSmallError"]) as ctx:
            lib.make_pair(5, 6, out_capacity=1)
        self.assertEqual(ctx.exception.required_length, 2)
        self.assertEqual(lib.make_pair(5, 6, out_capacity=2), [5, 6])
        self.assertEqual(lib.make_pair(5, 6, out_capacity=5), [5, 6])
        with self.assertRaises(api["CoreBufferTooSmallError"]) as ctx2:
            lib.flip_pair([True, False], out_capacity=0)
        self.assertEqual(ctx2.exception.required_length, 2)
        self.assertEqual(lib.make_empty(out_capacity=0), [])
        with self.assertRaises(api["CoreAbiTypeError"]):
            lib.make_pair(1, 2, out_capacity=-1)
        with self.assertRaises(api["CoreAbiTypeError"]):
            lib.make_pair(1, 2, out_capacity=True)


class CoreAbiErrorAndStateTests(unittest.TestCase):
    def test_runtime_errors_map_to_codes_and_recover(self):
        api = _load_api()
        lib = _get_lib()
        with self.assertRaises(api["CoreRuntimeError"]) as ctx:
            lib.div_int(1, 0)
        self.assertEqual(ctx.exception.code, "core.runtime.div_zero")
        with self.assertRaises(api["CoreRuntimeError"]) as ctx2:
            lib.div_int(-(1 << 63), -1)
        self.assertEqual(ctx2.exception.code, "core.runtime.overflow")
        with self.assertRaises(api["CoreRuntimeError"]) as ctx3:
            lib.overflow_add((1 << 63) - 1, 1)
        self.assertEqual(ctx3.exception.code, "core.runtime.overflow")
        with self.assertRaises(api["CoreRuntimeError"]) as ctx4:
            lib.second([1])
        self.assertEqual(ctx4.exception.code, "core.runtime.index_oob")
        # Recovery after errors in the same thread.
        self.assertEqual(lib.add(3, 4), 7)
        self.assertEqual(lib.make_pair(1, 2), [1, 2])

    def test_manifest_and_library_tamper_rejected(self):
        api = _load_api()
        artifact = _get_artifact()
        src_dir = Path(artifact.build_dir)
        with tempfile.TemporaryDirectory(prefix="keel-m13-tamper-") as td:
            base = Path(td) / "copy"
            shutil.copytree(src_dir, base)
            manifest_path = base / "manifest.json"
            original = json.loads(manifest_path.read_text(encoding="utf-8"))

            bad = dict(original, abi_version=999)
            manifest_path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(api["CoreAbiError"]):
                api["CoreLibrary"].load(str(base))

            bad = dict(original, schema="keel.m13.wrong")
            manifest_path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(api["CoreAbiError"]):
                api["CoreLibrary"].load(str(base))

            bad = dict(original, library_sha256="0" * 64)
            manifest_path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(api["CoreAbiError"]):
                api["CoreLibrary"].load(str(base))

            lib_path = base / Path(original["library_name"])
            lib_path.write_bytes(lib_path.read_bytes() + b"\0")
            manifest_path.write_text(json.dumps(original), encoding="utf-8")
            with self.assertRaises(api["CoreAbiError"]):
                api["CoreLibrary"].load(str(base))

    def test_symbol_visibility_limited_to_abi_exports(self):
        artifact = _get_artifact()
        if shutil.which("nm") is None:
            self.skipTest("nm not available")
        lib_path = Path(artifact.library_path)
        if sys.platform == "darwin":
            proc = subprocess.run(["nm", "-gU", str(lib_path)], capture_output=True, text=True, timeout=30)
        else:
            proc = subprocess.run(["nm", "-D", "--defined-only", str(lib_path)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        exported = set()
        for line in proc.stdout.splitlines():
            parts = line.split()
            if parts:
                exported.add(parts[-1].lstrip("_"))
        for expected in (
            "keel_core1_abi_version",
            "keel_core1_last_error_code",
            "keel_core1_last_error_message",
            "keel_core1_fn_add",
            "keel_core1_fn_sum_ints",
            "keel_core1_fn_make_pair",
        ):
            self.assertIn(expected, {name.lstrip("_") for name in exported}, exported)
        forbidden_prefixes = ("core_fn_", "core_alloc", "core_err", "core_ctx", "core_print", "core_input")
        for name in exported:
            clean = name.lstrip("_")
            self.assertFalse(clean.startswith(forbidden_prefixes), f"internal symbol leaked: {name}")


class CoreAbiLifecycleTests(unittest.TestCase):
    def test_repeated_calls_do_not_leak_unbounded_memory(self):
        lib = _get_lib()
        for _ in range(200):
            self.assertEqual(lib.make_pair(1, 2), [1, 2])
            self.assertEqual(lib.sum_ints([1, 2, 3]), 6)
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        for i in range(3000):
            self.assertEqual(lib.sum_ints([i, i + 1, i + 2]), i * 3 + 3)
            self.assertEqual(lib.make_pair(i, -i), [i, -i])
            try:
                lib.div_int(1, 0)
            except Exception:
                pass
        after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        unit = 1 if sys.platform == "darwin" else 1024
        growth_mb = max(0.0, (after - before) * unit / (1024.0 * 1024.0))
        self.assertLess(growth_mb, 64.0, f"unexpected RSS growth: {growth_mb:.2f} MB")

    def test_concurrent_calls_are_thread_safe(self):
        api = _load_api()
        lib = _get_lib()

        def worker(seed: int):
            for i in range(200):
                if lib.add(seed, i) != seed + i:
                    return ("add", seed, i)
                pair = lib.make_pair(seed, -i)
                if pair != [seed, -i]:
                    return ("pair", seed, i, pair)
                try:
                    lib.div_int(1, 0)
                except api["CoreRuntimeError"] as exc:
                    if exc.code != "core.runtime.div_zero":
                        return ("err", seed, i, exc.code)
                else:
                    return ("missing_error", seed, i)
            return ("ok", seed)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(worker, [1, 2, 3, 4]))
        self.assertEqual(results, [("ok", 1), ("ok", 2), ("ok", 3), ("ok", 4)])


RECORD_SRC = """\
class Inner:
    x: int
    y: float


class Pair:
    left: Inner
    flag: bool


def make_inner(x: int, y: float) -> Inner:
    return Inner(x, y)


def shift_inner(p: Inner, dx: int, dy: float) -> Inner:
    return Inner(p.x + dx, p.y + dy)


def make_pair(x: int, y: float, flag: bool) -> Pair:
    inner: Inner = Inner(x, y)
    return Pair(inner, flag)


def flip_pair(p: Pair) -> Pair:
    return Pair(p.left, not p.flag)


def nested_x(p: Pair) -> int:
    return p.left.x


def main() -> int:
    p: Inner = make_inner(1, 0.5)
    return p.x
"""


class CoreAbiRecordTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-record-")
        api = _load_api()
        cls.artifact = api["compile_core_library"](RECORD_SRC, out_dir=str(Path(cls._tmp.name) / "lib"))
        cls.lib = api["CoreLibrary"].load(cls.artifact.manifest_path)
        cls.api = api

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_manifest_records_and_record_types(self):
        manifest = _read_manifest(self.artifact)
        records = {r["name"]: r for r in manifest.get("records", [])}
        self.assertIn("Inner", records)
        self.assertIn("Pair", records)
        self.assertEqual(
            records["Inner"]["fields"],
            [{"name": "x", "type": "int"}, {"name": "y", "type": "float"}],
        )
        self.assertEqual(
            records["Pair"]["fields"],
            [{"name": "left", "type": "record:Inner"}, {"name": "flag", "type": "bool"}],
        )
        funcs = {f["name"]: f for f in manifest["functions"]}
        self.assertEqual(funcs["make_inner"]["return"]["shape"], "record")
        self.assertEqual(funcs["make_inner"]["return"]["name"], "Inner")
        self.assertEqual(funcs["shift_inner"]["params"][0]["shape"], "record")
        inner_t = self.lib.record_type("Inner")
        pair_t = self.lib.record_type("Pair")
        self.assertEqual(ctypes.sizeof(inner_t), 16)
        self.assertEqual(getattr(inner_t, "x").offset, 0)
        self.assertEqual(getattr(inner_t, "y").offset, 8)
        self.assertEqual(ctypes.sizeof(pair_t), 24)
        self.assertEqual(getattr(pair_t, "left").offset, 0)
        self.assertEqual(getattr(pair_t, "flag").offset, 16)
        with self.assertRaises(self.api["CoreAbiError"]):
            self.lib.record_type("Missing")

    def test_record_layout_matches_generated_c_header(self):
        manifest = _read_manifest(self.artifact)
        root = Path(self.artifact.build_dir)
        harness = Path(self._tmp.name) / "layout.c"
        harness.write_text(
            """\
#include <stddef.h>
#include <stdio.h>
#include "core1.h"
int main(void) {
    printf("%zu %zu %zu %zu %zu %zu\\n",
        sizeof(CoreT_r_Inner), offsetof(CoreT_r_Inner, x), offsetof(CoreT_r_Inner, y),
        sizeof(CoreT_r_Pair), offsetof(CoreT_r_Pair, left), offsetof(CoreT_r_Pair, flag));
    return 0;
}
""",
            encoding="utf-8",
        )
        exe = Path(self._tmp.name) / "layout"
        proc = subprocess.run(
            [self.artifact.cc, "-std=c11", f"-I{root}", str(harness), "-o", str(exe)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        c_values = [int(x) for x in run.stdout.split()]
        inner_t = self.lib.record_type("Inner")
        pair_t = self.lib.record_type("Pair")
        py_values = [
            ctypes.sizeof(inner_t),
            getattr(inner_t, "x").offset,
            getattr(inner_t, "y").offset,
            ctypes.sizeof(pair_t),
            getattr(pair_t, "left").offset,
            getattr(pair_t, "flag").offset,
        ]
        self.assertEqual(py_values, c_values)

    def test_record_calls_and_nested_values(self):
        lib = self.lib
        api = self.api
        self.assertEqual(lib.make_inner(7, 1.5), {"x": 7, "y": 1.5})
        self.assertEqual(lib.shift_inner({"x": 7, "y": 1.5}, 2, 0.25), {"x": 9, "y": 1.75})
        pair = lib.make_pair(3, 0.5, True)
        self.assertEqual(pair, {"left": {"x": 3, "y": 0.5}, "flag": True})
        self.assertEqual(lib.flip_pair(pair), {"left": {"x": 3, "y": 0.5}, "flag": False})
        self.assertEqual(lib.nested_x(pair), 3)

        bad_values = [
            {"x": 7},  # missing field
            {"x": 7, "y": 1.5, "z": 0},  # extra field
            {"x": 7, "y": 1},  # int for float
            {"x": True, "y": 1.5},  # bool for int
            {"x": 7, "y": "1.5"},
            None,
            [7, 1.5],
        ]
        for value in bad_values:
            with self.subTest(value=value):
                with self.assertRaises(api["CoreAbiTypeError"]):
                    lib.shift_inner(value, 1, 0.5)
        for value in (
            {"left": {"x": 1, "y": 0.5}},
            {"left": {"x": 1, "y": 0.5}, "flag": 1},
            {"left": None, "flag": True},
            {"left": {"x": 1, "y": 0.5}, "flag": True, "extra": 0},
        ):
            with self.subTest(value=value):
                with self.assertRaises(api["CoreAbiTypeError"]):
                    lib.flip_pair(value)


class CoreAbiPerformanceTests(unittest.TestCase):
    def test_in_process_abi_faster_than_subprocess_text_for_large_array(self):
        import resource
        import statistics
        import time
        from keel.corelang import compile_core, run_native

        lib = _get_lib()
        perf_source = """\
def sum_ints(xs: list[int]) -> int:
    total: int = 0
    for i in range(len(xs)):
        total += xs[i]
    return total


def main() -> int:
    n: int = input_int()
    xs: list[int] = input_int_array(n)
    return sum_ints(xs)
"""
        artifact = compile_core(perf_source, out_dir=str(Path(tempfile.mkdtemp(prefix="keel-m13-perf-"))))
        # 25k elements keep both paths large enough to measure real conversion
        # work while avoiding a near-tie at the Linux text-parse/startup cost.
        count = 25000
        values = [1] * count
        input_text = f"{count}\n" + " ".join(str(v) for v in values) + "\n"
        # Warm both paths.
        self.assertEqual(run_native(artifact, input_text=input_text, timeout=30).value, count)
        self.assertEqual(lib.sum_ints(values), count)
        # Compare CPU time consumed by each path so shared-runner scheduling
        # pauses cannot flip the ordering of this short benchmark.
        subprocess_ms = []
        abi_ms = []
        for _ in range(7):
            child_before = resource.getrusage(resource.RUSAGE_CHILDREN)
            res = run_native(artifact, input_text=input_text, timeout=30)
            child_after = resource.getrusage(resource.RUSAGE_CHILDREN)
            child_cpu = (child_after.ru_utime - child_before.ru_utime) + (
                child_after.ru_stime - child_before.ru_stime
            )
            subprocess_ms.append(child_cpu * 1000.0)
            self.assertEqual(res.value, count)
            t0 = time.process_time_ns()
            self.assertEqual(lib.sum_ints(values), count)
            abi_ms.append((time.process_time_ns() - t0) / 1e6)
        sub_med = statistics.median(subprocess_ms)
        abi_med = statistics.median(abi_ms)
        print(f"\n[M13-P1.4] 25k int array median CPU: subprocess-text={sub_med:.3f}ms, in-process-ABI={abi_med:.3f}ms")
        self.assertLess(abi_med, sub_med)


class CoreAbiSanitizerTests(unittest.TestCase):
    def test_sanitizer_c_harness_runs_clean(self):
        api = _load_api()
        with tempfile.TemporaryDirectory(prefix="keel-m13-abi-san-") as td:
            try:
                artifact = api["compile_core_library"](SRC, out_dir=str(Path(td) / "lib"), sanitize=True)
            except api["NativeCompileError"] as exc:
                if "sanitiz" in (exc.stderr or "").lower() or "no such file" in (exc.stderr or "").lower():
                    self.skipTest(f"host compiler does not support ASan/UBSan: {exc.stderr}")
                raise
            harness = Path(td) / "harness.c"
            harness.write_text(
                """\
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "core1.h"
int main(void) {
    int64_t out = 0;
    if (keel_core1_fn_add(40, 2, &out) != 0 || out != 42) return 1;
    int64_t xs[3] = {1, 2, 3};
    if (keel_core1_fn_sum_ints(xs, 3, &out) != 0 || out != 6) return 2;
    int64_t pair[2] = {0, 0};
    int64_t n = 0;
    if (keel_core1_fn_make_pair(7, 8, pair, 1, &n) != 3 || n != 2) return 3;
    if (keel_core1_fn_make_pair(7, 8, pair, 2, &n) != 0 || n != 2 || pair[0] != 7 || pair[1] != 8) return 4;
    if (keel_core1_fn_sum_ints(xs, 3, NULL) != 2) return 5;
    if (keel_core1_fn_sum_ints(xs, -1, &out) != 2) return 6;
    if (strcmp(keel_core1_last_error_code(), "core.abi.invalid_argument") != 0) return 7;
    if (keel_core1_fn_sum_ints(NULL, 1, &out) != 2) return 8;
    if (strcmp(keel_core1_last_error_code(), "core.abi.null_argument") != 0) return 9;
    if (keel_core1_fn_make_pair(1, 2, NULL, 0, &n) != 3 || n != 2) return 10;
    if (strcmp(keel_core1_last_error_code(), "core.abi.buffer_too_small") != 0) return 11;
    if (keel_core1_fn_make_pair(1, 2, pair, -1, &n) != 2) return 12;
    if (keel_core1_fn_make_pair(1, 2, pair, 2, NULL) != 2) return 13;
    if (keel_core1_fn_add(2, 3, NULL) != 2) return 14;
    if (strcmp(keel_core1_last_error_code(), "core.abi.null_argument") != 0) return 15;
    return 0;
}
""",
                encoding="utf-8",
            )
            exe = Path(td) / "harness"
            lib_dir = Path(artifact.build_dir)
            pc = artifact.cc
            cmd = [
                pc,
                "-std=c11",
                "-O1",
                "-g",
                "-fsanitize=address,undefined",
                "-fno-omit-frame-pointer",
                f"-I{lib_dir}",
                str(harness),
                str(artifact.library_path),
                "-Wl,-rpath," + str(lib_dir),
                "-o",
                str(exe),
                "-lm",
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if proc.returncode != 0:
                detail = (proc.stderr or "").lower()
                if "sanitiz" in detail or "no such file" in detail:
                    self.skipTest(f"host compiler does not support sanitizer link: {proc.stderr}")
                self.fail(f"harness compile failed: {proc.stderr}")
            run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            combined = (run.stdout + run.stderr).lower()
            self.assertNotIn("addresssanitizer", combined)
            self.assertNotIn("undefinedbehaviorsanitizer", combined)
            self.assertNotIn("runtime error:", combined)


if __name__ == "__main__":
    unittest.main()