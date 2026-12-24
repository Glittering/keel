"""M2 S3 tests: cache keys and entry lookup are deterministic and strict."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from keel import cache


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.pattern = {
            "function": "dot",
            "args": ["a", "b"],
            "accumulator": "total",
            "init_value": 0.0,
            "loop_kind": "zip",
            "loop_vars": ["x", "y"],
            "iter_args": ["a", "b"],
            "expression": "x * y",
        }
        self.base = {
            "code_hash": "sha256:abc",
            "function": "dot",
            "line": 19,
            "pattern": self.pattern,
            "shapes": [[200_000], [200_000]],
            "hardware": "hw-A",
            "platform": {"system": "darwin", "machine": "arm64"},
        }

    def test_key_is_deterministic_and_depends_on_code_shape_platform_hardware(self):
        key = cache.make_key(**self.base)
        self.assertEqual(key, cache.make_key(**self.base))
        self.assertEqual(len(key), 32)
        variants = [
            {**self.base, "code_hash": "sha256:def"},
            {**self.base, "shapes": [[100], [100]]},
            {**self.base, "hardware": "hw-B"},
            {**self.base, "platform": {"system": "linux", "machine": "x86_64"}},
        ]
        for variant in variants:
            self.assertNotEqual(key, cache.make_key(**variant), variant)

    def test_store_and_load_roundtrip_and_invalid_entries_are_ignored(self):
        key = cache.make_key(**self.base)
        build = self.tmp / "build"
        build.mkdir()
        kernel_name = "kernel.dylib"
        kernel_src = build / kernel_name
        kernel_src.write_bytes(b"fake-native-library")
        meta = {
            "schema": cache.SCHEMA,
            "backend": cache.BACKEND,
            "status": "verified",
            "key": key,
            "code_hash": self.base["code_hash"],
            "function": "dot",
            "line": 19,
            "hardware": "hw-A",
            "platform": self.base["platform"],
            "shapes": self.base["shapes"],
        }
        cache_dir = self.tmp / "cache"
        entry = cache.store_entry(
            cache_dir,
            key=key,
            kernel_path=kernel_src,
            source_code="double keel_kernel(const double* a0, const double* a1, int64_t n){}",
            meta=meta,
        )
        self.assertEqual(entry, cache_dir / key)
        self.assertTrue((entry / "meta.json").is_file())
        self.assertTrue((entry / "kernel.c").is_file())
        self.assertEqual((entry / kernel_name).read_bytes(), b"fake-native-library")

        plans = cache.load_plans(
            cache_dir,
            code_hash=self.base["code_hash"],
            hardware="hw-A",
            platform=self.base["platform"],
        )
        self.assertEqual(len(plans), 1, plans)
        self.assertEqual(plans[0]["key"], key)
        self.assertEqual(plans[0]["kernel_path"], str(entry / kernel_name))
        self.assertEqual(plans[0]["shapes"], self.base["shapes"])
        stored_meta = json.loads((entry / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(stored_meta["key"], key)

        # A different hardware fingerprint or platform is a miss.
        self.assertEqual(
            cache.load_plans(
                cache_dir,
                code_hash=self.base["code_hash"],
                hardware="hw-B",
                platform=self.base["platform"],
            ),
            [],
        )
        self.assertEqual(
            cache.load_plans(
                cache_dir,
                code_hash=self.base["code_hash"],
                hardware="hw-A",
                platform={"system": "linux", "machine": "x86_64"},
            ),
            [],
        )

        # Removing the kernel artifact turns the cache entry into a miss.
        (entry / kernel_name).unlink()
        self.assertEqual(
            cache.load_plans(
                cache_dir,
                code_hash=self.base["code_hash"],
                hardware="hw-A",
                platform=self.base["platform"],
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()
