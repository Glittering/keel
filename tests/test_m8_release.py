"""M8-S8 release checks: version/docs/CI/plan evidence, real baselines, wheel/sdist smoke.

Written before the S8 implementation and release record: these tests pin the
v0.18.0 release surface (version three places, README support matrix/limits,
CI workflow + executable gate script, PLAN_M8 evidence table with D/F refs, no
unfinished-step residue, real baseline metadata, wheel/sdist + twine + fresh
venv build/run/doctor smoke, and the recorded release facts from the real
GitHub/PyPI/tag operations).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv
import zipfile
from pathlib import Path

from tests.helpers import REPO, PYTHON_SRC, run_keel

VERSION = "0.19.0"


class VersionAndDocsTests(unittest.TestCase):
    def test_versions_are_0_18_0_in_three_places(self):
        import tomllib

        from keel import __version__
        from keel import cli

        pyproject = tomllib.loads(
            (REPO / "python" / "pyproject.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(pyproject["project"]["name"], "keel-rt")
        self.assertEqual(pyproject["project"]["version"], VERSION)
        self.assertEqual(__version__, VERSION)
        self.assertIn(VERSION, cli.STAGE)

    def test_readme_covers_m8_features_matrix_and_limits(self):
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        for needle in (
            "0.18.0",
            "keel doctor",
            "keel optimize",
            "KEEL_AGENT_CMD",
            ".keel/optimize.json",
            ".keel-aot",
            "--no-aot",
            "跨函数",
            "过滤",
            "分组",
            "I/O",
            "支持矩阵",
            "已知限制",
            "macOS",
            "Linux",
            "3.12",
            "3.13",
            "3.14",
        ):
            self.assertIn(needle, readme, needle)
        self.assertRegex(
            readme,
            r"支持矩阵[\s\S]{0,800}(macOS|Ubuntu)[\s\S]{0,800}(Linux|Ubuntu)",
        )
        self.assertRegex(readme, r"0\.18\.0[\s\S]{0,2000}(支持矩阵|已知限制)")

    def test_ci_workflow_has_doctor_tests_bench_and_executable_script(self):
        path = REPO / ".github" / "workflows" / "ci.yml"
        self.assertTrue(path.is_file(), path)
        text = path.read_text(encoding="utf-8")
        for required in (
            "macos-latest",
            "ubuntu-latest",
            '"3.12"',
            '"3.13"',
            '"3.14"',
            "unittest discover -s tests",
            "bench/run_ci.sh",
            "keel doctor",
            "keel.m7.doctor.v1",
        ):
            self.assertIn(required, text)
        self.assertRegex(text, r"(?m)^name:\s*\S+")
        self.assertRegex(text, r"(?m)^on:\s*$")
        self.assertRegex(text, r"(?m)^jobs:\s*$")
        script = REPO / "bench" / "run_ci.sh"
        self.assertTrue(script.is_file())
        self.assertTrue(os.access(script, os.X_OK), "bench/run_ci.sh must be executable")
        try:
            import yaml  # type: ignore
        except Exception:
            yaml = None
        if yaml is not None:
            parsed = yaml.safe_load(text)
            self.assertIsInstance(parsed, dict)
            matrix = parsed["jobs"]["test"]["strategy"]["matrix"]
            self.assertEqual(set(matrix["os"]), {"macos-latest", "ubuntu-latest"})
            self.assertEqual(
                set(map(str, matrix["python-version"])), {"3.12", "3.13", "3.14"}
            )

    def test_plan_evidence_table_refs_and_no_unfinished_residue(self):
        plan = (REPO / "docs" / "PLAN_M8.md").read_text(encoding="utf-8")
        self.assertIn("## 8. 总目标证据表", plan)
        for keyword in (
            "CI",
            "真实负载",
            "编译覆盖率",
            "跨函数",
            "过滤",
            "I/O",
            "冷启动",
            "AOT",
            "AI",
            "版本",
        ):
            self.assertIn(keyword, plan, keyword)
        for decision in ("D045", "D046", "D047", "D048", "D049", "D050", "D051", "D052", "D053", "D054"):
            self.assertIn(decision, plan, decision)
        for finding in ("F037", "F038", "F040", "F041", "F042", "F043", "F044", "F045", "F046"):
            self.assertIn(finding, plan, finding)
        residue = re.compile(r"(?<![\w])S\d+\s*待实施|待实施\s*S\d+")
        for path in [REPO / "README.md", REPO / "docs" / "PLAN_M8.md", REPO / "docs" / "ARCHITECTURE.md"]:
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(residue.search(text), f"unfinished residue in {path}")
        self.assertNotIn("S8 待实施", plan)
        # S7/S8 headings should not still say 待实施.
        self.assertNotRegex(plan, r"S[1-8][^\n]{0,80}待实施")


class BaselineTests(unittest.TestCase):
    def test_both_baselines_are_real_baseline_reports_with_expected_shape(self):
        for rel, min_cases in (("bench/baseline.json", 5), ("bench/workloads/baseline.json", 8)):
            data = json.loads((REPO / rel).read_text(encoding="utf-8"))
            self.assertEqual(data.get("kind"), "baseline", rel)
            self.assertIn("created_at", data, rel)
            cases = data.get("cases")
            self.assertIsInstance(cases, list, rel)
            self.assertGreaterEqual(len(cases), min_cases, rel)
            self.assertTrue(all(isinstance(case, dict) for case in cases), rel)
            self.assertIn("gate", data, rel)
        workloads = json.loads(
            (REPO / "bench" / "workloads" / "baseline.json").read_text(encoding="utf-8")
        )["cases"]
        names = {str(case.get("id")) for case in workloads}
        for expected in (
            "numeric_stats",
            "etl_rows",
            "text_clean",
            "nested_matrix",
            "mixed_io",
            "call_chain",
            "group_filter",
            "io_batch",
        ):
            self.assertIn(expected, names, names)
        compiled = sum(1 for case in workloads if case.get("compiled"))
        self.assertGreaterEqual(compiled, 7, workloads)


class ReleaseBuildTests(unittest.TestCase):
    def test_wheel_sdist_twine_and_fresh_venv_smoke(self):
        if importlib.util.find_spec("build") is None or importlib.util.find_spec("twine") is None:
            self.skipTest("build/twine not installed; release artifact smoke covered by release run")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dist = tmp_path / "dist"
            completed = subprocess.run(
                [sys.executable, "-m", "build", str(REPO / "python"), "--outdir", str(dist)],
                capture_output=True,
                text=True,
                timeout=240,
            )
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            wheel = next(dist.glob(f"keel_rt-{VERSION}-*.whl"), None)
            sdist = next(dist.glob(f"keel_rt-{VERSION}*.tar.gz"), None)
            self.assertIsNotNone(wheel, list(dist.iterdir()))
            self.assertIsNotNone(sdist, list(dist.iterdir()))
            assert wheel is not None and sdist is not None
            with zipfile.ZipFile(wheel) as zf:
                names = zf.namelist()
                metadata_name = next(n for n in names if n.endswith(".dist-info/METADATA"))
                metadata = zf.read(metadata_name).decode("utf-8")
                self.assertRegex(metadata, rf"(?m)^Name: keel-rt$")
                self.assertRegex(metadata, rf"(?m)^Version: {re.escape(VERSION)}$")
                entry_name = next(
                    (n for n in names if n.endswith(".dist-info/entry_points.txt")), None
                )
                self.assertIsNotNone(entry_name)
                assert entry_name is not None
                entry = zf.read(entry_name).decode("utf-8")
                self.assertIn("keel = keel.cli:main", entry)

            twine_cmd = shutil.which("twine")
            if twine_cmd:
                twine = [twine_cmd, "check", str(wheel), str(sdist)]
            else:
                twine = [sys.executable, "-m", "twine", "check", str(wheel), str(sdist)]
            completed = subprocess.run(twine, capture_output=True, text=True, timeout=120)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

            fresh = tmp_path / "venv"
            venv.EnvBuilder(with_pip=True, clear=True).create(fresh)
            py = str(fresh / "bin" / "python")
            # Do not leak the editable source/egg-info via PYTHONPATH into the
            # fresh venv: pip must install the built wheel itself.
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")
            }
            install = subprocess.run(
                [py, "-m", "pip", "install", "--no-index", "--no-deps", str(wheel)],
                capture_output=True,
                text=True,
                timeout=180,
                env=clean_env,
            )
            self.assertEqual(install.returncode, 0, install.stdout + install.stderr)
            ver = subprocess.run(
                [str(fresh / "bin" / "keel"), "--version"],
                capture_output=True,
                text=True,
                timeout=30,
                env=clean_env,
            )
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            self.assertIn(VERSION, ver.stdout)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "KEEL_HOME": str(tmp_path / "home"),
                "KEEL_CACHE_DIR": str(tmp_path / "cache"),
                "KEEL_AOT_DIR": "",
            }
            doc = subprocess.run(
                [str(fresh / "bin" / "keel"), "doctor"],
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
            )
            self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
            doctor = json.loads(doc.stdout)
            self.assertEqual(doctor.get("schema"), "keel.m7.doctor.v1")
            self.assertIs(doctor.get("ok"), True)

            ws = tmp_path / "smoke"
            ws.mkdir()
            script = ws / "sum_list.py"
            script.write_text(
                'def sum_list(xs):\n'
                '    total = 0.0\n'
                '    for x in xs:\n'
                '        total += x\n'
                '    return total\n\n'
                'def main():\n'
                '    xs = [1.0, 2.0, 3.0, 4.0] * 4000\n'
                '    print(f"{sum_list(xs):.3f}")\n\n'
                'if __name__ == "__main__":\n'
                '    main()\n',
                encoding="utf-8",
            )
            out = tmp_path / "out"
            build = subprocess.run(
                [str(fresh / "bin" / "keel"), "build", str(script), "--out", str(out)],
                capture_output=True,
                text=True,
                timeout=180,
                env=env,
                cwd=str(ws),
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            self.assertIn("已加速", build.stdout)
            run = subprocess.run(
                [str(fresh / "bin" / "keel"), "run", str(script), "--out", str(out)],
                capture_output=True,
                text=True,
                timeout=120,
                env=env,
                cwd=str(ws),
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("40000.000", run.stdout)
            plain = subprocess.run(
                [py, str(script)], capture_output=True, text=True, timeout=30
            )
            self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
            self.assertIn("40000.000", plain.stdout)


class ReleaseRecordTests(unittest.TestCase):
    def test_release_record_documents_real_tag_pypi_release_and_ci(self):
        record_path = REPO / "docs" / "RELEASE_v0.18.0.md"
        self.assertTrue(record_path.is_file(), f"missing {record_path}")
        text = record_path.read_text(encoding="utf-8")
        for needle in (
            "v0.18.0",
            "keel-rt",
            "0.18.0",
            "GitHub Actions",
            "PyPI",
            "GitHub Release",
            "tag",
        ):
            self.assertIn(needle, text, needle)
        self.assertRegex(text, r"run[^\n]{0,40}\b\d{8,}\b|\b\d{8,}\b[^\n]{0,20}run")
        self.assertIn("success", text.lower())
        for placeholder in ("TODO", "待记录", "未执行"):
            self.assertNotIn(placeholder, text, placeholder)


if __name__ == "__main__":
    unittest.main()
