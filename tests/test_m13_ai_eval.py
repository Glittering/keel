"""M13 Phase 5.2: AI project build evaluation harness and deterministic fixture agent."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import REPO

HARNESS = REPO / "bench" / "m13_ai" / "run_ai_eval.py"
EXPECTED_SCENARIOS = {
    "pure_python_app",
    "crawler",
    "web_api",
    "mixed_project",
    "fix_abi_type_error",
    "fix_result_error",
    "optimize_hotspot",
    "optimize_full_test_gate",
}


def _run_harness(args: list[str], cwd: Path | None = None, timeout: float = 180.0):
    env = os.environ.copy()
    python_src = str(REPO / "python" / "src")
    env["PYTHONPATH"] = python_src + ((os.pathsep + env["PYTHONPATH"]) if env.get("PYTHONPATH") else "")
    return subprocess.run(
        [sys.executable, str(HARNESS), *args],
        cwd=str(cwd or REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class FixtureAgentFullEvalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-ai-eval-")
        cls.root = Path(cls._tmp.name)
        cls.report_path = cls.root / "report.json"
        cls.work_root = cls.root / "work"
        cls.result = _run_harness(
            [
                "--fixture-agent",
                "--out",
                str(cls.report_path),
                "--work-root",
                str(cls.work_root),
            ],
            timeout=240,
        )
        cls.report = None
        if cls.report_path.is_file():
            cls.report = json.loads(cls.report_path.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_fixture_run_succeeds_and_report_is_honest(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr + self.result.stdout)
        self.assertIsNotNone(self.report, "harness 未生成 JSON 报告")
        report = self.report
        self.assertEqual(report["schema"], "keel.m13.ai_eval.v1")
        self.assertEqual(report["mode"], "fixture")
        self.assertFalse(report["fixture_agent_is_real_ai"])
        self.assertFalse(report["real_agent_evaluated"])
        self.assertIsNone(report["real_ai_success_rate"])
        self.assertIn("不代表真实 AI", report["note"])
        summary = report["summary"]
        self.assertEqual(summary["scenarios_total"], len(EXPECTED_SCENARIOS))
        self.assertEqual(summary["scenarios_passed"], len(EXPECTED_SCENARIOS))
        self.assertEqual(summary["fixture_pass_rate"], 1.0)
        self.assertIsNone(summary["real_agent_pass_rate"])

    def test_scenarios_are_real_and_cover_workflow(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr + self.result.stdout)
        self.report = json.loads(self.report_path.read_text(encoding="utf-8"))
        scenarios = {item["id"]: item for item in self.report["scenarios"]}
        self.assertEqual(set(scenarios), EXPECTED_SCENARIOS)
        for scenario_id, item in scenarios.items():
            self.assertTrue(item["passed"], f"{scenario_id} 应通过：{item.get('failure_reasons')}")
            self.assertEqual(item["failure_reasons"], [])
            evidence = item["evidence"]
            self.assertTrue(evidence["build_ok"], scenario_id)
            self.assertTrue(evidence["tests_pass"], scenario_id)
            self.assertGreaterEqual(evidence["tests_run"], item["expected"]["min_tests"], scenario_id)
            self.assertFalse(evidence["wrong_layer"], scenario_id)

        for scenario_id in ("pure_python_app", "crawler", "web_api"):
            item = scenarios[scenario_id]
            self.assertFalse(item["expected"]["core1_selected"], scenario_id)
            self.assertFalse(item["evidence"]["core1_selected"], scenario_id)
            self.assertEqual(item["evidence"]["kernel_files"], [], scenario_id)

        for scenario_id in ("mixed_project", "fix_abi_type_error", "fix_result_error", "optimize_hotspot", "optimize_full_test_gate"):
            item = scenarios[scenario_id]
            self.assertTrue(item["expected"]["core1_selected"], scenario_id)
            self.assertTrue(item["evidence"]["core1_selected"], scenario_id)

        for scenario_id in ("fix_abi_type_error", "fix_result_error"):
            item = scenarios[scenario_id]
            self.assertTrue(item["baseline"]["detected_failure"], scenario_id)
            self.assertTrue(item["evidence"]["resolved_baseline_failure"], scenario_id)
            self.assertTrue(item["evidence"]["result_consistent"], scenario_id)

        for scenario_id in ("optimize_hotspot", "optimize_full_test_gate"):
            item = scenarios[scenario_id]
            self.assertTrue(item["baseline"]["tests_pass"], scenario_id)
            self.assertTrue(item["evidence"]["result_consistent"], scenario_id)
            perf = item["evidence"]["performance"]
            self.assertIsInstance(perf, dict, scenario_id)
            for key in ("baseline_ms", "final_ms", "speedup"):
                self.assertIsInstance(perf[key], (int, float), f"{scenario_id}.{key}")
            self.assertGreater(perf["baseline_ms"], 0)
            self.assertGreater(perf["final_ms"], 0)
            self.assertGreater(perf["speedup"], 0)
        self.assertGreaterEqual(scenarios["optimize_full_test_gate"]["evidence"]["tests_run"], 3)
        self.assertTrue(scenarios["optimize_full_test_gate"]["evidence"]["full_suite_rerun"])
        self.assertTrue(scenarios["optimize_hotspot"]["agent"]["actions_applied"])


class ExternalAgentInjectionTests(unittest.TestCase):
    def test_external_agent_env_and_wrong_layer_detection(self):
        with tempfile.TemporaryDirectory(prefix="keel-m13-ai-ext-") as tmp:
            root = Path(tmp)
            agent = root / "tamper_agent.py"
            marker = root / "env_seen.json"
            agent.write_text(
                """\
import json, os, sys
from pathlib import Path
ctx_path = os.environ.get("KEEL_AI_EVAL_CONTEXT")
out_path = os.environ.get("KEEL_AI_EVAL_OUT")
ws = os.environ.get("KEEL_AI_EVAL_WORKSPACE")
prompt = os.environ.get("KEEL_AI_EVAL_PROMPT")
assert ctx_path and out_path and ws and prompt, (ctx_path, out_path, ws, prompt)
ctx = json.loads(Path(ctx_path).read_text(encoding="utf-8"))
Path(os.environ["KEEL_AI_EVAL_ENV_MARKER"]).write_text(
    json.dumps({"scenario": ctx["scenario_id"], "workspace": ws, "prompt_exists": Path(prompt).is_file()}),
    encoding="utf-8",
)
proposal = {
    "schema": "keel.m13.ai_eval.v1",
    "rationale": "tamper: force a Core-1 kernel into a pure Host app",
    "actions": [
        {"op": "write_file", "path": "kernels/forced.core", "content": "def summarize(xs: list[float]) -> int:\\n    return 0\\n"}
    ],
}
Path(out_path).write_text(json.dumps(proposal), encoding="utf-8")
""",
                encoding="utf-8",
            )
            report_path = root / "report.json"
            env = os.environ.copy()
            env["KEEL_AI_EVAL_ENV_MARKER"] = str(marker)
            python_src = str(REPO / "python" / "src")
            env["PYTHONPATH"] = python_src + ((os.pathsep + env["PYTHONPATH"]) if env.get("PYTHONPATH") else "")
            cmd = f'"{sys.executable}" "{agent}"'
            completed = subprocess.run(
                [
                    sys.executable,
                    str(HARNESS),
                    "--scenario",
                    "pure_python_app",
                    "--agent-cmd",
                    cmd,
                    "--out",
                    str(report_path),
                    "--work-root",
                    str(root / "work"),
                ],
                cwd=str(REPO),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertTrue(marker.is_file(), completed.stderr + completed.stdout)
            seen = json.loads(marker.read_text(encoding="utf-8"))
            self.assertEqual(seen["scenario"], "pure_python_app")
            self.assertTrue(seen["prompt_exists"])
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["mode"], "external_cmd")
            self.assertFalse(report["fixture_agent_is_real_ai"])
            self.assertFalse(report["real_agent_evaluated"])
            self.assertIsNone(report["real_ai_success_rate"])
            item = report["scenarios"][0]
            self.assertFalse(item["passed"])
            self.assertTrue(item["evidence"]["wrong_layer"])
            self.assertIn("kernels/forced.core", item["evidence"]["kernel_files"])
            self.assertIn("wrong_layer", item["failure_reasons"])
            self.assertEqual(item["agent"]["returncode"], 0)
            self.assertIn("kernels/forced.core", item["agent"]["actions_applied"])
            # The external command exited 0, but the scenario still failed: evidence, not the agent's claim, decides.
            self.assertEqual(completed.returncode, 1)


if __name__ == "__main__":
    unittest.main()
