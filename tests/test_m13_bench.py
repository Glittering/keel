"""M13 Phase 6.1: Host/mixed application benchmarks and performance report (red first)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import REPO

HARNESS = REPO / "bench" / "m13_apps" / "run_app_bench.py"


class M13AppsBenchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-bench-")
        cls.root = Path(cls._tmp.name)
        cls.report_path = cls.root / "report.json"
        cls.work_root = cls.root / "work"
        env = os.environ.copy()
        python_src = str(REPO / "python" / "src")
        env["PYTHONPATH"] = python_src + ((os.pathsep + env["PYTHONPATH"]) if env.get("PYTHONPATH") else "")
        cls.result = subprocess.run(
            [
                sys.executable,
                str(HARNESS),
                "--profile",
                "quick",
                "--out",
                str(cls.report_path),
                "--work-root",
                str(cls.work_root),
            ],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        cls.report = None
        if cls.report_path.is_file():
            cls.report = json.loads(cls.report_path.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _require_report(self) -> dict:
        self.assertEqual(self.result.returncode, 0, self.result.stderr + self.result.stdout)
        self.assertIsNotNone(self.report, "benchmark harness 未生成 JSON 报告")
        return self.report

    def test_report_contract_and_a_class_preserves_original_scope(self):
        report = self._require_report()
        self.assertEqual(report["schema"], "keel.m13.apps_bench.v1")
        self.assertEqual(report["profile"], "quick")
        self.assertIn("generated_at_utc", report)
        env = report["environment"]
        for key in ("platform", "machine", "python", "cpu_count"):
            self.assertIn(key, env)
        self.assertTrue(isinstance(report.get("commands"), dict) and report["commands"])
        self.assertTrue(isinstance(report.get("parameters"), dict) and report["parameters"])

        a = report["a_core1"]
        self.assertIs(a["original_scope_preserved"], True)
        accounting = a["compile_time_accounting"]
        for key in ("core1_scenarios", "core_microbench", "suite_microbench", "e2e_workloads"):
            self.assertIn(key, accounting)
            self.assertIsInstance(accounting[key], str)
            self.assertTrue(accounting[key].strip())
        gates = a["gates"]
        for key in ("core1_scenarios", "core_microbench", "suite_microbench", "e2e_workloads"):
            self.assertIn(key, gates)
            self.assertIs(gates[key]["ok"], True, (key, gates[key]))
            self.assertIn("command", gates[key])
            self.assertGreaterEqual(gates[key]["returncode"], 0)
        self.assertIs(a["all_gates_ok"], True)
        scenario_cases = gates["core1_scenarios"]["cases"]
        self.assertEqual([c["name"] for c in scenario_cases], ["batch_metrics", "risk_rules", "mc_pricing"])
        for case in scenario_cases:
            self.assertIs(case["correct"], True)
            self.assertGreater(case["vs_python"], 0)
            self.assertGreater(case["vs_c"], 0)
        self.assertEqual(len(gates["core_microbench"]["cases"]), 7)
        self.assertEqual(gates["suite_microbench"]["summary"]["cases"], 5)
        e2e = gates["e2e_workloads"]
        self.assertGreaterEqual(len(e2e["cases"]), 1)
        self.assertIn(e2e["scope"], ("all", "subset"))

    def test_b_host_apps_are_real_measurements(self):
        report = self._require_report()
        b = report["b_host_apps"]
        self.assertIs(b["all_ok"], True)
        keys = (
            "crawler_http_fixture",
            "web_api_latency_throughput",
            "file_processing",
            "sqlite_access",
            "concurrent_requests",
        )
        for key in keys:
            item = b[key]
            self.assertIs(item["ok"], True, (key, item))
            self.assertGreaterEqual(item["repeats"], 1, key)
            self.assertIn("method", item, key)

        crawler = b["crawler_http_fixture"]
        self.assertGreater(crawler["pages"], 0)
        self.assertEqual(crawler["errors"], 0)
        self.assertGreater(crawler["elapsed_ms"], 0)
        self.assertGreater(crawler["pages_per_s"], 0)
        self.assertIn("fixture_url", crawler)

        web = b["web_api_latency_throughput"]
        self.assertGreater(web["total_requests"], 0)
        self.assertEqual(web["successes"], web["total_requests"])
        self.assertEqual(web["errors"], 0)
        self.assertGreater(web["elapsed_ms"], 0)
        self.assertGreater(web["throughput_rps"], 0)
        for stat in ("p50_ms", "p95_ms", "mean_ms"):
            self.assertGreater(web["latency_ms"][stat], 0)

        files = b["file_processing"]
        self.assertGreater(files["rows"], 0)
        self.assertGreater(files["input_bytes"], 0)
        self.assertGreater(files["elapsed_ms"], 0)
        self.assertGreater(files["throughput_mb_s"], 0)
        self.assertGreater(files["rows_per_s"], 0)

        sqlite = b["sqlite_access"]
        self.assertGreater(sqlite["rows"], 0)
        self.assertGreater(sqlite["elapsed_ms"], 0)
        self.assertGreater(sqlite["insert_ms"], 0)
        self.assertGreater(sqlite["query_ms"], 0)
        self.assertGreater(sqlite["rows_per_s"], 0)

        conc = b["concurrent_requests"]
        self.assertGreaterEqual(conc["workers"], 2)
        self.assertGreater(conc["total_requests"], 0)
        self.assertEqual(conc["successes"], conc["total_requests"])
        self.assertEqual(conc["errors"], 0)
        self.assertGreater(conc["throughput_rps"], 0)
        self.assertGreater(conc["latency_ms"]["p95_ms"], 0)

    def test_c_mixed_app_captures_sizes_cross_layer_memory_and_startup(self):
        report = self._require_report()
        c = report["c_mixed_app"]
        self.assertIs(c["all_ok"], True)
        self.assertIs(c["build"]["ok"], True)
        sizes = c["sizes"]
        self.assertIn(16, sizes)
        self.assertIn(200000, sizes)
        results = {item["values"]: item for item in c["results"]}
        self.assertEqual(set(results), set(sizes))
        for size, item in results.items():
            self.assertLessEqual(item["max_abs_diff"], 1e-9, size)
            for engine in ("python", "core1"):
                self.assertGreater(item["compute"][f"{engine}_median_ms"], 0)
                self.assertGreater(item["service"][f"{engine}_median_ms"], 0)
                self.assertGreater(item["http"][f"{engine}_median_ms"], 0)
            self.assertIn("core1_overhead_ms", item["cross_layer"])
            self.assertIn("python_overhead_ms", item["cross_layer"])
            self.assertIn("http_core1_overhead_ms", item["cross_layer"])
        self.assertGreater(results[200000]["compute"]["speedup"], 1.0)

        mem = c["memory_startup"]
        self.assertGreater(mem["python"]["peak_rss_bytes"], 0)
        self.assertGreater(mem["core1"]["peak_rss_bytes"], 0)
        self.assertGreater(mem["python"]["process_wall_ms"], 0)
        self.assertGreater(mem["core1"]["process_wall_ms"], 0)
        self.assertGreaterEqual(mem["python"]["init_ms"], 0)
        self.assertGreaterEqual(mem["core1"]["init_ms"], 0)
        self.assertGreater(mem["core1"]["abi_call_ms"], 0)
        self.assertIsNone(mem["python"]["abi_call_ms"])
        checks = c["checks"]
        self.assertIs(checks["memory_recorded"], True)
        self.assertIs(checks["startup_recorded"], True)
        self.assertIs(checks["cross_layer_recorded"], True)

    def test_architecture_complexity_and_ai_honesty(self):
        report = self._require_report()
        arch = report["architecture_complexity"]
        examples = arch["examples"]
        for name in ("m13_crawler", "m13_web_api", "m13_mixed_analytics", "m13_host_app_template"):
            self.assertIn(name, examples)
            item = examples[name]
            for key in ("host_files", "host_loc", "test_files", "test_loc", "kernel_files", "kernel_loc", "layers"):
                self.assertIn(key, item, name)
            self.assertGreater(item["host_files"], 0, name)
            self.assertGreater(item["host_loc"], 0, name)
            self.assertGreater(item["test_files"], 0, name)
            self.assertGreater(item["test_loc"], 0, name)
        for name in ("m13_crawler", "m13_web_api", "m13_host_app_template"):
            item = examples[name]
            self.assertEqual(item["kernel_files"], 0, name)
            self.assertEqual(item["layers"], ["host"], name)
        mixed = examples["m13_mixed_analytics"]
        self.assertGreater(mixed["kernel_files"], 0)
        self.assertEqual(mixed["layers"], ["host", "core1"])

        ai = report["ai_development"]
        self.assertIs(ai["fixture_agent_is_real_ai"], False)
        self.assertIs(ai["real_agent_evaluated"], False)
        self.assertIsNone(ai["real_ai_success_rate"])
        self.assertIn("不代表真实 AI", ai["note"])
        fixture = ai["fixture_eval"]
        self.assertGreaterEqual(fixture["scenarios_total"], 2)
        self.assertEqual(fixture["scenarios_passed"], fixture["scenarios_total"])
        self.assertIsNone(fixture["real_agent_pass_rate"])


if __name__ == "__main__":
    unittest.main()
