"""M9-S8 release gate: Core-1 corpus, deterministic bench gate, CI matrix and v0.19.0.

Red tests written before implementation:
- version 0.19.0 consistent in pyproject/__init__/cli and docs/README/ARCHITECTURE
  describe Core-1 status, usage and Python boundary;
- bench/core/corpus contains >=25 legal + >=30 invalid Core-1 samples covering
  syntax/type/alias/effect/data/match/boundary, and every sample's `keel core
  check --json` verdict agrees with check_source/build_ir;
- bench/core has 5 S4 benchmarks + >=2 structured record/enum benchmarks,
  deterministic JSON runner with gate failures on output mismatch, threshold
  regression and previous-run performance regression;
- CI workflow keeps six-matrix doctor/unittest/bench and adds Core-1 corpus +
  real native compile smoke + core bench gate;
- release notes record wheel/sdist install smoke and real publication status.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import read_records, run_keel

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "bench" / "core" / "corpus"
BENCH = ROOT / "bench" / "core"
REQUIRED_CATEGORIES = {"syntax", "type", "alias", "effect", "data", "match", "boundary"}


def _has_chinese(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


class VersionAndDocsTests(unittest.TestCase):
    def test_version_0190_consistent_in_metadata_and_cli(self):
        import re

        import keel
        from keel import cli

        pyproject = (ROOT / "python" / "pyproject.toml").read_text(encoding="utf-8")
        self.assertRegex(pyproject, r'(?m)^name\s*=\s*"keel-rt"')
        self.assertRegex(pyproject, r'(?m)^version\s*=\s*"0\.19\.0"')
        self.assertEqual(keel.__version__, "0.19.0")
        self.assertIn("0.19.0", cli.STAGE)
        proc = run_keel(["--version"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("keel 0.19.0", proc.stdout + proc.stderr)

    def test_docs_describe_core1_status_usage_and_python_boundary(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for needle in (
            "0.19.0",
            "Core-1",
            "keel core check",
            "keel core migrate",
            "core1-native",
            "普通 Python",
        ):
            self.assertIn(needle, readme)
        arch = (ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
        for needle in ("Core-1", "core1-native", "keel core check"):
            self.assertIn(needle, arch)
        spec = (ROOT / "docs" / "CORE1_SPEC.md").read_text(encoding="utf-8")
        for needle in ("0.19.0", "keel core check", "keel core migrate"):
            self.assertIn(needle, spec)
        decisions = (ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
        findings = (ROOT / "findings.md").read_text(encoding="utf-8")
        plan = (ROOT / "docs" / "PLAN_M9.md").read_text(encoding="utf-8")
        self.assertIn("D065", decisions)
        self.assertIn("F055", findings)
        self.assertIn("0.19.0", decisions)
        self.assertIn("S8", plan)
        for name in ("progress.md", "task_plan.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("0.19.0", text)
        release = ROOT / "docs" / "RELEASE_v0.19.0.md"
        self.assertTrue(release.is_file())
        rtext = release.read_text(encoding="utf-8")
        for needle in ("0.19.0", "keel-rt", "Core-1", "twine check", "keel core check", "keel core migrate"):
            self.assertIn(needle, rtext)


class CoreCorpusTests(unittest.TestCase):
    def test_corpus_manifest_counts_categories_and_check_consistency(self):
        from keel.corelang import build_ir, check_source

        manifest_path = CORPUS / "manifest.json"
        self.assertTrue(manifest_path.is_file(), "bench/core/corpus/manifest.json missing")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("schema"), "keel.m9.corecorpus.v1")
        entries = manifest.get("entries") or []
        legal = [e for e in entries if e.get("expect") == "ok"]
        invalid = [e for e in entries if e.get("expect") == "error"]
        self.assertGreaterEqual(len(legal), 25, f"legal corpus too small: {len(legal)}")
        self.assertGreaterEqual(len(invalid), 30, f"invalid corpus too small: {len(invalid)}")
        ids = [e.get("id") for e in entries]
        self.assertEqual(len(ids), len(set(ids)), "corpus ids must be unique")
        categories = {e.get("category") for e in entries}
        self.assertTrue(REQUIRED_CATEGORIES <= categories, categories)
        for cat in REQUIRED_CATEGORIES:
            self.assertTrue(any(e.get("category") == cat for e in invalid), f"invalid corpus lacks category {cat}")

        for entry in entries:
            with self.subTest(entry=entry.get("id")):
                file_rel = entry.get("file") or ""
                path = (CORPUS / file_rel).resolve()
                self.assertTrue(path.is_file(), path)
                self.assertTrue(str(path).startswith(str(CORPUS.resolve())), path)
                source = path.read_text(encoding="utf-8")
                diags = check_source(source, filename=str(path))
                if entry["expect"] == "ok":
                    self.assertEqual(diags, [], (path, diags))
                    build_ir(source, filename=str(path))
                else:
                    self.assertTrue(diags, f"invalid corpus unexpectedly passed: {path}")
                    codes = {d.code for d in diags}
                    expected_codes = set(entry.get("expected_codes") or [])
                    self.assertTrue(codes & expected_codes, (path, codes, expected_codes))
                    for d in diags:
                        self.assertTrue(_has_chinese(d.reason), d)
                        self.assertTrue(d.hint.strip(), d)
                proc = run_keel(["core", "check", str(path), "--json"])
                self.assertEqual(proc.returncode, 0 if entry["expect"] == "ok" else 1, proc.stdout + proc.stderr)
                payload = json.loads(proc.stdout)
                self.assertEqual(payload.get("schema"), "keel.m9.corecheck.v1")
                self.assertEqual(payload.get("ok"), entry["expect"] == "ok")
                if entry["expect"] == "error":
                    cli_codes = {d.get("code") for d in payload.get("diagnostics") or []}
                    self.assertTrue(cli_codes & set(entry.get("expected_codes") or []), payload)


class CoreBenchTests(unittest.TestCase):
    def _manifest_and_baseline(self):
        manifest = json.loads((BENCH / "bench_manifest.json").read_text(encoding="utf-8"))
        baseline = json.loads((BENCH / "baseline.json").read_text(encoding="utf-8"))
        return manifest, baseline

    def test_bench_files_manifest_and_baseline_cover_s4_plus_structured(self):
        manifest, baseline = self._manifest_and_baseline()
        self.assertEqual(manifest.get("schema"), "keel.m9.corebench.cases.v1")
        cases = manifest.get("cases") or []
        self.assertGreaterEqual(len(cases), 7)
        self.assertGreaterEqual(len([c for c in cases if c.get("origin") == "s4"]), 5)
        self.assertGreaterEqual(len([c for c in cases if c.get("origin") == "structured"]), 2)
        names = [c["name"] for c in cases]
        self.assertEqual(len(names), len(set(names)))
        for case in cases:
            for key in ("script", "c_ref", "py_ref"):
                path = BENCH / case[key]
                self.assertTrue(path.is_file(), f"missing {key}: {path}")
            self.assertTrue(str(case.get("expected_output") or "").strip(), case)
        self.assertEqual(baseline.get("schema"), "keel.m9.corebench.baseline.v1")
        thresholds = baseline.get("thresholds") or {}
        self.assertIn("geomean_vs_c_min", thresholds)
        self.assertIn("geomean_vs_python_min", thresholds)
        self.assertIn("regression_tolerance", thresholds)
        self.assertGreaterEqual(float(thresholds["geomean_vs_c_min"]), 0.85)
        self.assertEqual(set((baseline.get("expected_outputs") or {}).keys()), set(names))
        self.assertTrue((BENCH / "run_core_bench.py").is_file())
        self.assertTrue((BENCH / "ci_core1.py").is_file())

    def test_ci_smoke_script_corpus_only_passes(self):
        proc = subprocess.run(
            [sys.executable, str(BENCH / "ci_core1.py"), "--corpus-only"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": str(ROOT / "python" / "src")},
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("core corpus ok", proc.stdout)

    @unittest.skipIf(
        shutil.which("clang") is None and shutil.which("cc") is None and shutil.which("gcc") is None,
        "no C compiler for core bench",
    )
    def test_core_bench_runner_pass_and_deterministic_json(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-s8-bench-"))
        out = tmp / "bench.json"
        env = {**os.environ, "PYTHONPATH": str(ROOT / "python" / "src")}
        proc = subprocess.run(
            [
                sys.executable,
                str(BENCH / "run_core_bench.py"),
                "--out",
                str(out),
                "--baseline",
                str(BENCH / "baseline.json"),
                "--repeats",
                "1",
                "--warmup",
                "0",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=env,
            timeout=240,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(out.read_text(encoding="utf-8"))
        manifest, _ = self._manifest_and_baseline()
        self.assertEqual(payload.get("schema"), "keel.m9.corebench.v1")
        cases = payload.get("cases") or []
        self.assertEqual([c["name"] for c in cases], [c["name"] for c in manifest["cases"]])
        for case, expected in zip(cases, manifest["cases"]):
            self.assertTrue(case.get("ok"), case)
            self.assertEqual(case.get("output"), expected["expected_output"])
            self.assertGreater(float(case.get("compile_s", 0)), 0.0)
            self.assertGreater(float(case.get("native_wall_s", 0)), 0.0)
            self.assertGreater(float(case.get("ref_c_wall_s", 0)), 0.0)
            self.assertGreater(float(case.get("python_wall_s", 0)), 0.0)
            self.assertGreater(float(case.get("speedup_vs_c", 0)), 0.0)
            self.assertGreater(float(case.get("speedup_vs_python", 0)), 0.0)
        for key in ("geomean_vs_c", "geomean_vs_python", "compile_time_s"):
            self.assertIn(key, payload)
            self.assertGreater(float(payload[key]), 0.0)
        cache = payload.get("cache") or {}
        self.assertTrue(cache.get("hit"), cache)
        self.assertGreaterEqual(float(cache.get("warm_startup_ms", -1)), 0.0)
        self.assertTrue((payload.get("gate") or {}).get("ok"), payload.get("gate"))

        # A second narrow run has deterministic schema/order/output/gate.
        out2 = tmp / "bench2.json"
        proc2 = subprocess.run(
            [
                sys.executable,
                str(BENCH / "run_core_bench.py"),
                "--only",
                "s4_arithmetic_loop",
                "--out",
                str(out2),
                "--baseline",
                str(BENCH / "baseline.json"),
                "--repeats",
                "1",
                "--warmup",
                "0",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        payload2 = json.loads(out2.read_text(encoding="utf-8"))
        self.assertEqual([c["name"] for c in payload2["cases"]], ["s4_arithmetic_loop"])
        self.assertEqual(payload2["cases"][0]["output"], manifest["cases"][0]["expected_output"])
        self.assertEqual(payload2["gate"]["ok"], True)

    @unittest.skipIf(
        shutil.which("clang") is None and shutil.which("cc") is None and shutil.which("gcc") is None,
        "no C compiler for core bench",
    )
    def test_gate_fails_on_output_mismatch_threshold_and_previous_regression(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-s8-gate-"))
        manifest, baseline = self._manifest_and_baseline()
        first = manifest["cases"][0]["name"]
        env = {**os.environ, "PYTHONPATH": str(ROOT / "python" / "src")}

        def run_with(name: str, baseline_data: dict, extra: list[str] | None = None):
            bp = tmp / f"{name}.json"
            bp.write_text(json.dumps(baseline_data, ensure_ascii=False, indent=2), encoding="utf-8")
            out = tmp / f"{name}.out.json"
            cmd = [
                sys.executable,
                str(BENCH / "run_core_bench.py"),
                "--only",
                first,
                "--out",
                str(out),
                "--baseline",
                str(bp),
                "--repeats",
                "1",
                "--warmup",
                "0",
                *(extra or []),
            ]
            proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, env=env, timeout=120)
            payload = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else None
            return proc, payload

        bad_out = copy.deepcopy(baseline)
        bad_out["expected_outputs"][first] = "-999999999"
        proc, payload = run_with("mismatch", bad_out)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(payload["gate"]["ok"])
        self.assertTrue(any("输出不一致" in r for r in payload["gate"].get("reasons", [])), payload["gate"])

        bad_threshold = copy.deepcopy(baseline)
        bad_threshold["thresholds"]["geomean_vs_c_min"] = 99.0
        proc, payload = run_with("threshold", bad_threshold)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(payload["gate"]["ok"])
        self.assertTrue(any("性能" in r for r in payload["gate"].get("reasons", [])), payload["gate"])

        prev = tmp / "previous.json"
        prev.write_text(json.dumps({"schema": "keel.m9.corebench.v1", "geomean_vs_c": 999.0}), encoding="utf-8")
        proc, payload = run_with("regression", baseline, ["--previous", str(prev)])
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(payload["gate"]["ok"])
        self.assertTrue(any("性能回退" in r for r in payload["gate"].get("reasons", [])), payload["gate"])


class CiWorkflowTests(unittest.TestCase):
    def test_ci_keeps_six_matrix_and_adds_core1_corpus_native_smoke_and_bench(self):
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        for needle in ("macos-latest", "ubuntu-latest", '"3.12"', '"3.13"', '"3.14"'):
            self.assertIn(needle, text)
        for needle in (
            "doctor",
            "unittest discover",
            "bench/run_ci.sh",
            "bench/core/ci_core1.py",
            "bench/core/run_core_bench.py",
            "core1-native",
        ):
            self.assertIn(needle, text)
        self.assertIn("Core-1", text)

    def test_native_smoke_builds_and_runs_core1_on_host_compiler(self):
        if shutil.which("clang") is None and shutil.which("cc") is None and shutil.which("gcc") is None:
            self.skipTest("no C compiler for native smoke")
        tmp = Path(tempfile.mkdtemp(prefix="keel-s8-smoke-"))
        script = tmp / "smoke.py"
        script.write_text(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n\n"
            "def main() -> int:\n"
            "    total: int = add(20, 22)\n"
            "    print_int(total)\n"
            "    return total\n",
            encoding="utf-8",
        )
        env = {
            "KEEL_HOME": str(tmp / "home"),
            "KEEL_CACHE_DIR": str(tmp / "cache"),
            "KEEL_AOT_DIR": str(tmp / "aot"),
            "KEEL_CC": "",
            "CC": "",
        }
        out = tmp / "out"
        proc = run_keel(["build", str(script), "--out", str(out)], env_extra=env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        recs = read_records(out)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].get("execution_backend"), "core1-native")
        self.assertEqual(recs[0].get("status"), "ok")
        ran = run_keel(["run", str(script), "--out", str(tmp / "run-out")], env_extra=env, timeout=120)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertIn("42", ran.stdout)


if __name__ == "__main__":
    unittest.main()
