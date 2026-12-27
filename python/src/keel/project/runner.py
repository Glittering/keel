"""Sandboxed project run/test execution for Keel's Host + Core-1 projects."""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..policy import Policy
from ..runner import _kill_group, _make_cpu_limit, _wait_with_limits
from ..sandbox import build_sandbox
from .builder import ProjectBuildResult, build_project
from .errors import ProjectError, ProjectRunError, ProjectTestError
from .manifest import KernelSpec, Project, discover_project

_TEST_DRIVER = r'''
import importlib.util
import pathlib
import sys
import unittest

root = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root))
paths = [pathlib.Path(p) for p in sys.argv[2:]]
loader = unittest.TestLoader()
suite = unittest.TestSuite()
for path in paths:
    if path.is_dir():
        suite.addTests(loader.discover(str(path), pattern="test*.py"))
    else:
        mod_name = "keel_project_test_" + path.stem
        spec = importlib.util.spec_from_file_location(mod_name, str(path))
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        suite.addTests(loader.loadTestsFromModule(module))
result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
print(
    f"KEEL_PROJECT_TEST_RESULT tests={result.testsRun} "
    f"failures={len(result.failures)} errors={len(result.errors)}"
)
sys.exit(0 if result.wasSuccessful() else 1)
'''


@dataclass
class ProjectRunResult:
    project: Project
    build: ProjectBuildResult
    target: str
    exit_code: int
    stdout: str
    stderr: str
    reason: str | None = None


@dataclass
class ProjectTestResult:
    project: Project
    build: ProjectBuildResult
    exit_code: int
    stdout: str
    stderr: str
    reason: str | None = None


def _run_sandboxed(
    argv: list[str],
    project: Project,
    policy: Policy,
    *,
    env_extra: dict[str, str] | None = None,
    read_paths_extra: tuple[Path | str, ...] = (),
) -> tuple[int, str, str, str | None]:
    tmp_dir = Path(tempfile.mkdtemp(prefix="keel-project-run-")).resolve()
    stdout_path = tmp_dir / "stdout.txt"
    stderr_path = tmp_dir / "stderr.txt"
    reason: str | None = None
    try:
        if policy.read_paths is None:
            read_paths = None
        else:
            read_paths = list(policy.read_paths)
            for extra in read_paths_extra:
                text = str(extra)
                if text and text not in read_paths:
                    read_paths.append(text)
        plan = build_sandbox(
            argv,
            workspace=project.root,
            writable_dir=tmp_dir,
            allow_network=policy.network == "allow",
            allow_workspace_write=policy.workspace == "rw",
            read_paths=read_paths,
            write_paths=policy.write_paths,
            allow_subprocess=policy.subprocess == "allow",
        )
        env = os.environ.copy()
        env.update(
            {
                "KEEL_PROJECT_ROOT": str(project.root),
                "TMPDIR": str(tmp_dir),
                "TEMP": str(tmp_dir),
                "TMP": str(tmp_dir),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        if env_extra:
            env.update(env_extra)
        cpu_soft_seconds = (
            None if policy.cpu_ms is None else max(1, math.ceil(policy.cpu_ms / 1000.0))
        )
        started = time.monotonic()
        out_fh = open(stdout_path, "wb")
        err_fh = open(stderr_path, "wb")
        try:
            try:
                proc = subprocess.Popen(
                    list(plan.argv),
                    cwd=str(project.root),
                    env=env,
                    start_new_session=True,
                    preexec_fn=None if cpu_soft_seconds is None else _make_cpu_limit(cpu_soft_seconds),
                    stdout=out_fh,
                    stderr=err_fh,
                    pass_fds=plan.pass_fds,
                )
            finally:
                plan.close()
            try:
                returncode, _rusage, reason, _peak = _wait_with_limits(proc, policy, started)
            except BaseException:
                _kill_group(proc.pid)
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
                raise
        finally:
            out_fh.close()
            err_fh.close()
        stdout = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.is_file() else ""
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
        if reason is not None and returncode == 0:
            returncode = 124 if reason == "timeout" else 137
        return returncode, stdout, stderr, reason
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _build_env(build: ProjectBuildResult) -> dict[str, str]:
    return {
        "KEEL_PROJECT_ROOT": str(build.project.root),
        "KEEL_PROJECT_BUILD_DIR": str(build.build_dir),
    }


def _run_core_kernel(project: Project, build: ProjectBuildResult, kernel: KernelSpec, policy: Policy) -> ProjectRunResult:
    from ..corelang import NativeCompileError
    from ..corelang.native_cache import compile_native_cached

    source_text = kernel.source.read_text(encoding="utf-8")
    try:
        cached = compile_native_cached(source_text, filename=kernel.source.name, workspace=project.root)
    except NativeCompileError as exc:
        raise ProjectRunError(
            "project.run.failed",
            f"内核 {kernel.name}（{kernel.source}）原生可执行文件编译失败：{exc}",
            hint="先运行 `keel project build` 检查内核，或检查 C 编译器是否可用",
            kernel=kernel.name,
            source=kernel.source,
        ) from exc
    exit_code, stdout, stderr, reason = _run_sandboxed(
        [str(cached.exe_path)],
        project,
        policy,
        env_extra=_build_env(build),
        read_paths_extra=(cached.cache_dir,),
    )
    return ProjectRunResult(
        project=project,
        build=build,
        target=f"kernel:{kernel.name}",
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        reason=reason,
    )


def run_project(
    path_or_project: str | Path | Project,
    *,
    args: tuple[str, ...] | list[str] = (),
    policy: Policy | None = None,
    out_dir: str | Path | None = None,
    kernel: str | None = None,
    cc: str | None = None,
) -> ProjectRunResult:
    """Build (cache-aware) and run a project's Host entry or pure Core-1 kernel."""

    project = path_or_project if isinstance(path_or_project, Project) else discover_project(path_or_project)
    policy = policy or Policy()
    build = build_project(project, out_dir=out_dir, cc=cc)

    if project.host_entry is not None:
        argv = [sys.executable, "-B", str(project.host_entry), *[str(a) for a in args]]
        exit_code, stdout, stderr, reason = _run_sandboxed(
            argv,
            project,
            policy,
            env_extra=_build_env(build),
        )
        return ProjectRunResult(
            project=project,
            build=build,
            target="host",
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            reason=reason,
        )

    if not project.kernels:
        raise ProjectRunError(
            "project.run.no_target",
            f"项目 {project.name} 没有可运行的 Host 入口或内核",
        )
    selected: KernelSpec | None = None
    if kernel:
        for item in project.kernels:
            if item.name == kernel:
                selected = item
                break
        if selected is None:
            raise ProjectRunError(
                "project.run.unknown_kernel",
                f"项目 {project.name} 没有内核 {kernel!r}（可用：{[k.name for k in project.kernels]}）",
                hint="检查 --kernel 名称是否与 keel.json/keel.toml 的 kernels 一致",
            )
    elif len(project.kernels) == 1:
        selected = project.kernels[0]
    else:
        raise ProjectRunError(
            "project.run.ambiguous_kernel",
            f"纯 Core-1 项目 {project.name} 有多个内核：{[k.name for k in project.kernels]}",
            hint="用 `keel project run DIR --kernel NAME` 指定要执行的内核",
        )
    return _run_core_kernel(project, build, selected, policy)


def test_project(
    path_or_project: str | Path | Project,
    *,
    policy: Policy | None = None,
    out_dir: str | Path | None = None,
    cc: str | None = None,
) -> ProjectTestResult:
    """Build kernels and execute declared project tests inside the Batch sandbox."""

    project = path_or_project if isinstance(path_or_project, Project) else discover_project(path_or_project)
    if not project.tests:
        raise ProjectTestError(
            "project.test.no_tests",
            f"项目 {project.name} 没有声明或发现测试路径（tests）",
            hint="在项目根创建 tests/ 目录，或在清单 tests 字段中显式声明相对路径",
        )
    policy = policy or Policy()
    build = build_project(project, out_dir=out_dir, cc=cc)
    argv = [
        sys.executable,
        "-B",
        "-c",
        _TEST_DRIVER,
        str(project.root),
        *[str(p) for p in project.tests],
    ]
    exit_code, stdout, stderr, reason = _run_sandboxed(
        argv,
        project,
        policy,
        env_extra=_build_env(build),
    )
    return ProjectTestResult(
        project=project,
        build=build,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        reason=reason,
    )


__all__ = ["ProjectRunResult", "ProjectTestResult", "run_project", "test_project"]
