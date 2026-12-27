"""M13 Phase 5.1: AI project workflow docs, skill, prompts, and project templates."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from tests.helpers import REPO, run_keel

DOC = REPO / "docs" / "AI_PROJECT_WORKFLOW.md"
TEMPLATES = REPO / "templates"
HOST_TEMPLATE = TEMPLATES / "m13_host_app"


class AiWorkflowDocsTests(unittest.TestCase):
    def test_workflow_doc_has_honest_end_to_end_process(self):
        self.assertTrue(DOC.is_file(), f"缺少工作流文档：{DOC}")
        text = DOC.read_text(encoding="utf-8")
        for heading in (
            "需求",
            "Host",
            "测试",
            "profiling",
            "热点",
            "Core-1",
            "接口",
            "类型校验",
            "构建",
            "性能对比",
            "保留",
            "回退",
            "错误修复闭环",
        ):
            self.assertIn(heading, text, f"工作流文档缺少关键章节/关键词：{heading}")
        for command in (
            "keel project build",
            "keel project test",
            "keel project run",
            "keel core check",
            "keel service start",
        ):
            self.assertIn(command, text, f"工作流文档缺少命令：{command}")
        for error_kind in ("类型错误", "结果错误", "ABI", "编译失败"):
            self.assertIn(error_kind, text, f"工作流文档缺少错误修复闭环类型：{error_kind}")
        for prohibition in ("强行重构", "牺牲正确性", "不为了使用 Core-1"):
            self.assertIn(prohibition, text, f"工作流文档缺少明确禁止项：{prohibition}")
        self.assertIn("templates/m13_host_app", text)

    def test_skill_readme_and_prompts_point_to_workflow(self):
        skill = (REPO / "skills" / "keel" / "SKILL.md").read_text(encoding="utf-8")
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        for marker in (
            "AI 项目工作流",
            "docs/AI_PROJECT_WORKFLOW.md",
            "templates/m13_host_app",
            "keel project test",
            "keel core check",
        ):
            self.assertIn(marker, skill, f"SKILL.md 缺少 M13 工作流入口：{marker}")
        for marker in (
            "AI_PROJECT_WORKFLOW.md",
            "templates/m13_host_app",
            "keel project build",
            "keel project test",
            "keel core check",
        ):
            self.assertIn(marker, readme, f"README 缺少 M13 工作流入口：{marker}")
        prompt = (TEMPLATES / "m13_ai_project" / "prompt.md").read_text(encoding="utf-8")
        recovery = (TEMPLATES / "m13_ai_project" / "error_recovery.md").read_text(encoding="utf-8")
        for marker in ("Host", "keel project test", "Core-1", "热点", "性能"):
            self.assertIn(marker, prompt, f"提示词模板缺少：{marker}")
        for marker in ("类型错误", "结果错误", "ABI", "编译失败", "keel core check"):
            self.assertIn(marker, recovery, f"错误修复模板缺少：{marker}")
        self.assertIn("不为了使用 Core-1 强行重构", prompt)
        self.assertIn("不牺牲正确性", recovery)


class HostTemplateUsableTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-template-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "app"
        self.assertTrue(HOST_TEMPLATE.is_dir(), f"缺少 Host 模板：{HOST_TEMPLATE}")
        shutil.copytree(HOST_TEMPLATE, self.root)

    def test_template_builds_tests_and_runs(self):
        build = run_keel(["project", "build", str(self.root)], timeout=30)
        self.assertEqual(build.returncode, 0, build.stderr + build.stdout)
        test = run_keel(["project", "test", str(self.root)], timeout=30)
        self.assertEqual(test.returncode, 0, test.stderr + test.stdout)
        self.assertIn("tests=2", test.stdout + test.stderr)
        run = run_keel(["project", "run", str(self.root), "--", "--count", "5"], timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        self.assertIn('"sum_squares": 55', run.stdout)

    def test_template_readme_states_when_not_to_use_core1(self):
        text = (self.root / "README.md").read_text(encoding="utf-8")
        for marker in ("先写完整 Host", "测试", "热点", "Core-1", "必须持平", "错误修复"):
            self.assertIn(marker, text, f"模板 README 缺少约束：{marker}")


if __name__ == "__main__":
    unittest.main()
