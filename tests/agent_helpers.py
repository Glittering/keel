"""Shared temporary git-repo fixture for M4 Agent workflow tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from tests.helpers import EXAMPLES, PYTHON_SRC, run_keel

SAMPLE_TESTS = """import unittest


class SampleTests(unittest.TestCase):
    def test_add(self):
        self.assertEqual(1 + 1, 2)

    def test_sub(self):
        self.assertEqual(3 - 1, 2)


if __name__ == "__main__":
    unittest.main()
"""


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({result.returncode}): "
            f"{result.stdout}\n{result.stderr}"
        )
    return result


class AgentRepo:
    """A throwaway git repo with the acceptance example and two passing tests."""

    def __init__(self, prefix: str = "keel-agent-flow-"):
        self.root = Path(tempfile.mkdtemp(prefix=prefix))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "examples").mkdir()
        shutil.copy2(
            EXAMPLES / "hello_hotloop.py",
            self.repo / "examples" / "hello_hotloop.py",
        )
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_sample.py").write_text(
            SAMPLE_TESTS, encoding="utf-8"
        )
        (self.repo / ".gitignore").write_text(
            ".keel/\n__pycache__/\n*.pyc\n", encoding="utf-8"
        )
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test User")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "initial")

        self.out_root = self.root / "out"
        self.out_root.mkdir()
        self.env = {
            "KEEL_HOME": str(self.root / "home"),
            "KEEL_CACHE_DIR": str(self.root / "cache"),
        }

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    @property
    def script_rel(self) -> str:
        return "examples/hello_hotloop.py"

    def source(self) -> str:
        return (self.repo / self.script_rel).read_text(encoding="utf-8")

    def test_file(self) -> str:
        return (self.repo / "tests" / "test_sample.py").read_text(encoding="utf-8")

    def annotated_source(self) -> str:
        return self.source().replace(
            "    total = 0.0\n", "    total: float = 0.0\n", 1
        )

    def write_proposal(
        self,
        *,
        changes: list[dict] | None = None,
        transform: str = "local-annotation",
        summary: str = "Add a float annotation to dot's accumulator",
        diagnosis: str | None = "Baseline report points at dot; add a local annotation only.",
        evaluation: dict | None = None,
        name: str = "proposal.json",
    ) -> Path:
        proposal: dict = {
            "schema": "keel.m4.proposal.v1",
            "summary": summary,
            "transform": transform,
            "changes": changes
            if changes is not None
            else [
                {
                    "path": self.script_rel,
                    "content": self.annotated_source(),
                }
            ],
        }
        if diagnosis is not None:
            proposal["diagnosis"] = diagnosis
        if evaluation is not None:
            proposal["evaluation"] = evaluation
        path = self.root / name
        path.write_text(json.dumps(proposal, indent=2), encoding="utf-8")
        return path

    def agent(
        self,
        *,
        mode: str | None = None,
        proposal: Path | str | None = None,
        out: Path | None = None,
        tests: str | None = "tests",
        timeout: float = 90.0,
    ) -> subprocess.CompletedProcess[str]:
        args = ["agent", self.script_rel, "--out", str(out or self.out_root / "agent")]
        if mode is not None:
            args += ["--mode", mode]
        if proposal is not None:
            args += ["--proposal", str(proposal)]
        if tests is not None:
            args += ["--tests", tests]
        return run_keel(args, env_extra=self.env, timeout=timeout, cwd=self.repo)

    def read_json(self, out: Path, name: str) -> dict:
        return json.loads((out / name).read_text(encoding="utf-8"))

    def read_audit(self, out: Path) -> list[dict]:
        path = out / "audit.jsonl"
        if not path.is_file():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def branches(self) -> list[str]:
        result = git(self.repo, "branch", "--format=%(refname:short)")
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def agent_branches(self) -> list[str]:
        return [name for name in self.branches() if name.startswith("keel/agent-")]

    def status(self) -> str:
        return git(self.repo, "status", "--porcelain").stdout

    def current_branch(self) -> str:
        return git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

    def head(self, ref: str = "HEAD") -> str:
        return git(self.repo, "rev-parse", ref).stdout.strip()
